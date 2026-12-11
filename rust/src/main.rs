use actix_multipart::Multipart;
use actix_web::{web, App, Error, HttpRequest, HttpResponse, HttpServer};
use chrono::Utc;
use flate2::read::DeflateDecoder;
use futures_util::StreamExt;
use serde::{Deserialize, Serialize};
use std::collections::{HashMap, HashSet};
use std::io::Read;
use std::path::{Path, PathBuf};
use tokio::fs as tokio_fs;
use tokio::io::{AsyncReadExt, AsyncSeekExt, AsyncWriteExt};
use tokio::sync::broadcast;

// ─── 配置 ──────────────────────────────────────────────────────────
const MAX_HISTORY: usize = 50;
const FILE_EXPIRE_HOURS: u64 = 24;
const DEFAULT_PORT: u16 = 9800;
const MAX_PREVIEW_BYTES: usize = 2 * 1024 * 1024;
const MAX_ZIP_ENTRY_PREVIEW_BYTES: usize = 10 * 1024 * 1024;

// ─── 数据类型 ──────────────────────────────────────────────────────
#[derive(Debug, Clone, Serialize, Deserialize)]
struct FileInfo {
    name: String,
    size: u64,
    #[serde(rename = "sizeText")]
    size_text: String,
    icon: String,
    #[serde(rename = "isImage")]
    is_image: bool,
    #[serde(rename = "previewType")]
    preview_type: Option<String>,
    locked: bool,
    modified: String,
    url: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct TextEntry {
    text: String,
    time: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct ServerInfo {
    ip: String,
    files: Vec<FileInfo>,
    #[serde(rename = "fileCount")]
    file_count: usize,
    #[serde(rename = "totalSize")]
    total_size: String,
    #[serde(rename = "textHistory")]
    text_history: Vec<TextEntry>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct UploadResponse {
    ok: bool,
    name: String,
    size: u64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct StatusResponse {
    status: String,
    timestamp: String,
    #[serde(rename = "fileCount")]
    file_count: usize,
    #[serde(rename = "totalSize")]
    total_size: u64,
    #[serde(rename = "historyCount")]
    history_count: usize,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct QrCodeResponse {
    url: String,
    #[serde(rename = "dataUrl")]
    data_url: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct TextResponse {
    ok: bool,
    text: String,
    time: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct DeleteResponse {
    ok: bool,
    #[serde(rename = "deletedCount")]
    deleted_count: usize,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct FileDeleteResponse {
    ok: bool,
    deleted: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct TextHistoryResponse {
    history: Vec<TextEntry>,
    total: usize,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct WsMessageOut {
    #[serde(rename = "type")]
    msg_type: String,
    #[serde(flatten)]
    data: serde_json::Value,
}

#[derive(Deserialize)]
struct TextJsonRequest {
    text: String,
}

#[derive(Deserialize)]
struct TextHistoryQuery {
    limit: Option<usize>,
    q: Option<String>,
}

// ─── 应用状态 ──────────────────────────────────────────────────────
struct AppState {
    upload_dir: PathBuf,
    history_file: PathBuf,
    locked_file: PathBuf,
    port: u16,
    ws_tx: broadcast::Sender<String>,
}

impl AppState {
    fn broadcast(&self, msg: &WsMessageOut) {
        if let Ok(json) = serde_json::to_string(msg) {
            let _ = self.ws_tx.send(json);
        }
    }
}

// ─── 工具函数 ──────────────────────────────────────────────────────
fn get_local_ip() -> String {
    local_ip_address::local_ip()
        .map(|ip| ip.to_string())
        .unwrap_or_else(|_| "127.0.0.1".to_string())
}

fn format_size(size: u64) -> String {
    let units = ["B", "KB", "MB", "GB", "TB"];
    let mut s = size as f64;
    for unit in &units {
        if s < 1024.0 {
            return format!("{:.1} {}", s, unit);
        }
        s /= 1024.0;
    }
    format!("{:.1} PB", s)
}

fn file_icon(name: &str) -> String {
    let ext = Path::new(name)
        .extension()
        .and_then(|e| e.to_str())
        .unwrap_or("")
        .to_lowercase();
    match ext.as_str() {
        "pdf" => "📄",
        "doc" | "docx" => "📝",
        "xls" | "xlsx" | "csv" => "📊",
        "ppt" | "pptx" => "📽️",
        "zip" | "rar" | "7z" | "tar" | "gz" => "📦",
        "mp3" | "wav" | "ogg" | "flac" | "aac" | "m4a" | "opus" | "wma" => "🎵",
        "mp4" | "avi" | "mkv" | "mov" | "webm" | "m4v" | "ogv" => "🎬",
        "jpg" | "jpeg" | "png" | "gif" | "webp" | "bmp" | "svg" | "ico" => "🖼️",
        "md" | "markdown" => "📝",
        "txt" | "json" | "yaml" | "yml" | "xml" | "log" => "📃",
        "py" => "🐍",
        "js" | "ts" | "jsx" | "tsx" => "⚡",
        "html" | "htm" => "🌐",
        "css" | "scss" => "🎨",
        "rs" => "🦀",
        "go" => "🐹",
        "sql" => "🗄️",
        "sh" => "🐚",
        "exe" => "⚙️",
        "apk" => "📱",
        _ => "📎",
    }
    .to_string()
}

fn is_image(name: &str) -> bool {
    let ext = Path::new(name)
        .extension()
        .and_then(|e| e.to_str())
        .unwrap_or("")
        .to_lowercase();
    matches!(
        ext.as_str(),
        "jpg" | "jpeg" | "png" | "gif" | "webp" | "bmp" | "svg" | "ico"
    )
}

fn get_preview_type(name: &str) -> Option<String> {
    let ext = Path::new(name)
        .extension()
        .and_then(|e| e.to_str())
        .unwrap_or("")
        .to_lowercase();
    let pt = match ext.as_str() {
        "jpg" | "jpeg" | "png" | "gif" | "webp" | "bmp" | "svg" | "ico" => "image",
        "mp4" | "webm" | "ogv" | "mov" | "m4v" | "mkv" | "avi" => "video",
        "mp3" | "wav" | "ogg" | "flac" | "aac" | "m4a" | "opus" | "wma" => "audio",
        "md" | "markdown" => "markdown",
        "pdf" => "pdf",
        "zip" => "zip",
        "json" => "json",
        "csv" => "csv",
        "txt" | "log" | "py" | "js" | "ts" | "jsx" | "tsx" | "html" | "htm" | "css" | "scss"
        | "xml" | "yaml" | "yml" | "sh" | "bash" | "ini" | "conf" | "cfg" | "toml" | "sql"
        | "rs" | "go" | "java" | "c" | "cpp" | "h" | "hpp" | "env" | "gitignore"
        | "properties" => "text",
        _ => return None,
    };
    Some(pt.to_string())
}

fn load_locked_files(locked_file: &Path) -> HashSet<String> {
    if locked_file.exists() {
        if let Ok(data) = std::fs::read_to_string(locked_file) {
            if let Ok(list) = serde_json::from_str::<Vec<String>>(&data) {
                return list.into_iter().collect();
            }
        }
    }
    HashSet::new()
}

fn save_locked_files(locked_file: &Path, locked: &HashSet<String>) {
    let mut list: Vec<String> = locked.iter().cloned().collect();
    list.sort();
    if let Ok(data) = serde_json::to_string_pretty(&list) {
        let _ = std::fs::write(locked_file, data);
    }
}

fn get_safe_filepath(upload_dir: &Path, filename: &str) -> Option<(String, PathBuf)> {
    let safe_name = Path::new(filename)
        .file_name()
        .and_then(|n| n.to_str())
        .map(|s| s.trim().to_string())?;
    if safe_name.is_empty() || safe_name == "." || safe_name == ".." {
        return None;
    }
    let target = upload_dir.join(&safe_name);
    Some((safe_name, target))
}

fn load_history(history_file: &Path) -> Vec<TextEntry> {
    if history_file.exists() {
        if let Ok(data) = std::fs::read_to_string(history_file) {
            if let Ok(history) = serde_json::from_str::<Vec<TextEntry>>(&data) {
                return history;
            }
        }
    }
    Vec::new()
}

fn save_history(history_file: &Path, items: &[TextEntry]) {
    let to_save: Vec<_> = if items.len() > MAX_HISTORY {
        items[items.len() - MAX_HISTORY..].to_vec()
    } else {
        items.to_vec()
    };
    if let Ok(data) = serde_json::to_string_pretty(&to_save) {
        let _ = std::fs::write(history_file, data);
    }
}

fn cleanup_expired_sync(upload_dir: &Path, locked_file: &Path) {
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_secs();
    let expire_secs = FILE_EXPIRE_HOURS * 3600;
    let locked = load_locked_files(locked_file);

    if let Ok(entries) = std::fs::read_dir(upload_dir) {
        for entry in entries.flatten() {
            if let Ok(metadata) = entry.metadata() {
                if metadata.is_file() {
                    let name = entry.file_name().to_string_lossy().to_string();
                    if locked.contains(&name) {
                        continue;
                    }
                    let modified = metadata
                        .modified()
                        .ok()
                        .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
                        .map(|d| d.as_secs())
                        .unwrap_or(0);
                    if now.saturating_sub(modified) > expire_secs {
                        let _ = std::fs::remove_file(entry.path());
                    }
                }
            }
        }
    }
    let chunk_dir = upload_dir.join("chunks");
    if let Ok(entries) = std::fs::read_dir(&chunk_dir) {
        for entry in entries.flatten() {
            if let Ok(metadata) = entry.metadata() {
                if metadata.is_file() {
                    let modified = metadata
                        .modified()
                        .ok()
                        .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
                        .map(|d| d.as_secs())
                        .unwrap_or(0);
                    if now.saturating_sub(modified) > expire_secs {
                        let _ = std::fs::remove_file(entry.path());
                    }
                }
            }
        }
    }
}

// ─── API 处理器 ────────────────────────────────────────────────────

// GET / → 内嵌 HTML
async fn index() -> HttpResponse {
    HttpResponse::Ok()
        .content_type("text/html; charset=utf-8")
        .body(include_str!("index.html"))
}

// GET /api/info
async fn server_info(state: web::Data<AppState>) -> HttpResponse {
    cleanup_expired_sync(&state.upload_dir, &state.locked_file);
    let locked = load_locked_files(&state.locked_file);

    let mut file_infos = Vec::new();
    let mut total_size: u64 = 0;

    if let Ok(entries) = std::fs::read_dir(&state.upload_dir) {
        let mut file_list: Vec<(String, u64, String)> = Vec::new();
        for entry in entries.flatten() {
            if let Ok(metadata) = entry.metadata() {
                if metadata.is_file() {
                    let name = entry.file_name().to_string_lossy().to_string();
                    if name.starts_with("part_") || name == "chunks" {
                        continue;
                    }
                    let size = metadata.len();
                    let modified = metadata
                        .modified()
                        .map(|t| {
                            let dt: chrono::DateTime<chrono::Utc> = t.into();
                            dt.to_rfc3339()
                        })
                        .unwrap_or_default();
                    file_list.push((name, size, modified));
                }
            }
        }
        file_list.sort_by(|a, b| b.2.cmp(&a.2));
        for (name, size, modified) in file_list {
            total_size += size;
            file_infos.push(FileInfo {
                url: format!("/download/{}", name),
                icon: file_icon(&name),
                is_image: is_image(&name),
                preview_type: get_preview_type(&name),
                locked: locked.contains(&name),
                size_text: format_size(size),
                name,
                size,
                modified,
            });
        }
    }

    let history = load_history(&state.history_file);
    let file_count = file_infos.len();

    HttpResponse::Ok().json(ServerInfo {
        ip: get_local_ip(),
        file_count,
        total_size: format_size(total_size),
        text_history: history,
        files: file_infos,
    })
}

// GET /api/status
async fn health_check(state: web::Data<AppState>) -> HttpResponse {
    let mut file_count: usize = 0;
    let mut total_size: u64 = 0;

    if let Ok(entries) = std::fs::read_dir(&state.upload_dir) {
        for entry in entries.flatten() {
            if let Ok(metadata) = entry.metadata() {
                let name = entry.file_name().to_string_lossy().to_string();
                if metadata.is_file() && !name.starts_with("part_") {
                    file_count += 1;
                    total_size += metadata.len();
                }
            }
        }
    }

    let history = load_history(&state.history_file);

    HttpResponse::Ok().json(StatusResponse {
        status: "ok".to_string(),
        timestamp: Utc::now().to_rfc3339(),
        file_count,
        total_size,
        history_count: history.len(),
    })
}

// GET /api/qrcode
async fn get_qrcode(state: web::Data<AppState>) -> HttpResponse {
    let ip = get_local_ip();
    let url = format!("http://{}:{}", ip, state.port);

    let qr =
        qrcode_generator::to_png_to_vec(url.as_bytes(), qrcode_generator::QrCodeEcc::Medium, 8);
    match qr {
        Ok(png_data) => {
            use base64::Engine;
            let b64 = base64::engine::general_purpose::STANDARD.encode(&png_data);
            HttpResponse::Ok().json(QrCodeResponse {
                url,
                data_url: format!("data:image/png;base64,{}", b64),
            })
        }
        Err(_) => {
            HttpResponse::InternalServerError().json(serde_json::json!({"error": "生成二维码失败"}))
        }
    }
}

// GET /api/llm
async fn llm_docs(state: web::Data<AppState>) -> HttpResponse {
    let ip = get_local_ip();
    let port = state.port;
    let b = format!("http://{}:{}", ip, port);

    let docs = format!(
        r#"# 文件中转站 API
Base: {b} | Docs: {b}/docs | Health: {b}/api/status

## 文件
curl -X POST {b}/api/upload -F "file=@x.txt"     # 上传
curl {b}/api/info                                    # 列出文件 (含 locked/previewType)
curl -O {b}/download/filename                        # 下载
curl {b}/api/preview/raw/filename                    # 在线预览原始流(支持Range)
curl {b}/api/preview/text/filename                   # 在线预览文本/MD/JSON/CSV
curl {b}/api/preview/zip/filename                    # 查看ZIP压缩包目录
curl "{b}/api/preview/zip/filename/entry?path=a.txt" # 预览ZIP内单个文件
curl -X POST {b}/api/file/filename/lock -H "Content-Type: application/json" -d '{{"locked":true}}'  # 锁定/解锁文件(防自动/误删)
curl -X DELETE {b}/api/file/filename                 # 删除(已锁定返回403)
curl -X DELETE {b}/api/files                         # 清空未锁定文件(保留锁定文件)

## 文字
curl -X POST {b}/api/text/json -H "Content-Type: application/json" -d '{{"text":"hello"}}'  # 发文字(AI推荐)
curl -X POST {b}/api/text -d "text=hello"           # 发文字(表单)
curl {b}/api/text/history?limit=10&q=keyword         # 历史搜索
curl -X DELETE {b}/api/text                          # 清空历史

## 系统
curl {b}/api/status                                  # 健康检查
curl {b}/api/qrcode                                  # 二维码

## WebSocket
ws://{ip}:{port}/ws
"#
    );

    HttpResponse::Ok()
        .content_type("text/plain; charset=utf-8")
        .body(docs)
}

// POST /api/upload
async fn upload_file(
    mut payload: Multipart,
    state: web::Data<AppState>,
) -> Result<HttpResponse, Error> {
    while let Some(item) = payload.next().await {
        let mut field = item?;
        let content_disp = match field.content_disposition() {
            Some(cd) => cd.clone(),
            None => continue,
        };

        let field_name = content_disp.get_name().unwrap_or("").to_string();
        if field_name != "file" {
            continue;
        }

        let original_filename = content_disp
            .get_filename()
            .unwrap_or("unknown")
            .to_string();

        // 处理文件名冲突
        let mut dest_path = state.upload_dir.join(&original_filename);
        if dest_path.exists() {
            let stem = Path::new(&original_filename)
                .file_stem()
                .and_then(|s| s.to_str())
                .unwrap_or("file");
            let ext = Path::new(&original_filename)
                .extension()
                .and_then(|e| e.to_str())
                .map(|e| format!(".{}", e))
                .unwrap_or_default();

            let mut i: u32 = 1;
            while dest_path.exists() {
                let new_name = format!("{}({}){}", stem, i, ext);
                dest_path = state.upload_dir.join(&new_name);
                i += 1;
            }
        }

        let final_name = dest_path
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("unknown")
            .to_string();

        let mut file = tokio_fs::File::create(&dest_path).await?;
        let mut size: u64 = 0;

        while let Some(chunk) = field.next().await {
            let data = chunk?;
            size += data.len() as u64;
            file.write_all(&data).await?;
        }

        let now = Utc::now().to_rfc3339();
        let file_info = serde_json::json!({
            "name": final_name,
            "size": size,
            "sizeText": format_size(size),
            "icon": file_icon(&final_name),
            "isImage": is_image(&final_name),
            "previewType": get_preview_type(&final_name),
            "locked": false,
            "modified": now,
            "url": format!("/download/{}", final_name)
        });
        state.broadcast(&WsMessageOut {
            msg_type: "file_added".to_string(),
            data: serde_json::json!({ "file": file_info }),
        });

        return Ok(HttpResponse::Ok().json(UploadResponse {
            ok: true,
            name: final_name,
            size,
        }));
    }

    Ok(HttpResponse::BadRequest().json(serde_json::json!({"error": "缺少文件字段"})))
}

#[derive(Deserialize)]
struct ChunkCheckQuery {
    upload_id: String,
    total_chunks: usize,
}



#[derive(Deserialize)]
struct ChunkQuery {
    upload_id: String,
    chunk_index: usize,
    #[serde(default = "default_chunk_size")]
    chunk_size: u64,
}

fn default_chunk_size() -> u64 {
    32 * 1024 * 1024
}

#[derive(Deserialize)]
struct MergePayload {
    upload_id: String,
    filename: String,
    total_chunks: usize,
    #[serde(default)]
    total_size: u64,
}

// GET /api/upload/check
async fn check_upload(
    query: web::Query<ChunkCheckQuery>,
    state: web::Data<AppState>,
) -> HttpResponse {
    let safe_id = Path::new(&query.upload_id)
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or("invalid");
    let chunk_dir = state.upload_dir.join("chunks");

    let mut uploaded_chunks = Vec::new();
    for i in 0..query.total_chunks {
        let cp = chunk_dir.join(format!("{}_{}.done", safe_id, i));
        if cp.exists() {
            uploaded_chunks.push(i);
        }
    }

    HttpResponse::Ok().json(serde_json::json!({
        "upload_id": safe_id,
        "total_chunks": query.total_chunks,
        "uploaded_chunks": uploaded_chunks
    }))
}

// POST /api/upload/chunk
async fn upload_chunk(
    query: web::Query<ChunkQuery>,
    mut payload: web::Payload,
    state: web::Data<AppState>,
) -> Result<HttpResponse, Error> {
    use tokio::io::AsyncSeekExt;

    let safe_id = Path::new(&query.upload_id)
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or("invalid");
    let chunk_dir = state.upload_dir.join("chunks");
    let _ = tokio_fs::create_dir_all(&chunk_dir).await;

    let part_path = chunk_dir.join(format!("part_{}", safe_id));
    let offset = query.chunk_index as u64 * query.chunk_size;

    let mut file = tokio_fs::OpenOptions::new()
        .create(true)
        .write(true)
        .truncate(false)
        .open(&part_path)
        .await?;

    file.seek(std::io::SeekFrom::Start(offset)).await?;

    while let Some(chunk) = payload.next().await {
        let data = chunk?;
        file.write_all(&data).await?;
    }

    let done_flag = chunk_dir.join(format!("{}_{}.done", safe_id, query.chunk_index));
    let _ = tokio_fs::File::create(&done_flag).await;

    Ok(HttpResponse::Ok().json(serde_json::json!({
        "ok": true,
        "chunk_index": query.chunk_index
    })))
}

// POST /api/upload/merge
async fn merge_chunks(
    body: web::Json<MergePayload>,
    state: web::Data<AppState>,
) -> Result<HttpResponse, Error> {
    let safe_id = Path::new(&body.upload_id)
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or("invalid");
    let original_filename = Path::new(&body.filename)
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or("unknown");

    let chunk_dir = state.upload_dir.join("chunks");
    let part_path = chunk_dir.join(format!("part_{}", safe_id));
    if !part_path.exists() {
        return Ok(HttpResponse::BadRequest().json(serde_json::json!({
            "error": "上传文件流丢失"
        })));
    }

    if body.total_size > 0 {
        if let Ok(file) = tokio_fs::OpenOptions::new().write(true).open(&part_path).await {
            let _ = file.set_len(body.total_size).await;
        }
    }

    let mut dest_path = state.upload_dir.join(original_filename);
    if dest_path.exists() {
        let stem = Path::new(original_filename)
            .file_stem()
            .and_then(|s| s.to_str())
            .unwrap_or("file");
        let ext = Path::new(original_filename)
            .extension()
            .and_then(|e| e.to_str())
            .map(|e| format!(".{}", e))
            .unwrap_or_default();

        let mut i: u32 = 1;
        while dest_path.exists() {
            let new_name = format!("{}({}){}", stem, i, ext);
            dest_path = state.upload_dir.join(&new_name);
            i += 1;
        }
    }

    let final_name = dest_path
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or("unknown")
        .to_string();

    tokio_fs::rename(&part_path, &dest_path).await?;
    let metadata = tokio_fs::metadata(&dest_path).await?;
    let total_size = metadata.len();

    let chunk_dir = state.upload_dir.join("chunks");
    for i in 0..body.total_chunks {
        let done_flag = chunk_dir.join(format!("{}_{}.done", safe_id, i));
        let _ = tokio_fs::remove_file(&done_flag).await;
    }

    let now = Utc::now().to_rfc3339();
    let file_info = serde_json::json!({
        "name": final_name,
        "size": total_size,
        "sizeText": format_size(total_size),
        "icon": file_icon(&final_name),
        "isImage": is_image(&final_name),
        "previewType": get_preview_type(&final_name),
        "locked": false,
        "modified": now,
        "url": format!("/download/{}", final_name),
    });

    state.broadcast(&WsMessageOut {
        msg_type: "file_added".to_string(),
        data: serde_json::json!({ "file": file_info }),
    });

    Ok(HttpResponse::Ok().json(serde_json::json!({
        "ok": true,
        "name": final_name,
        "size": total_size
    })))
}

// GET /download/{filename}
async fn download_file(
    path: web::Path<String>,
    state: web::Data<AppState>,
) -> HttpResponse {
    let filename = path.into_inner();
    let file_path = state.upload_dir.join(&filename);

    if !file_path.exists() {
        return HttpResponse::NotFound().json(serde_json::json!({"error": "文件不存在"}));
    }

    let file = match tokio_fs::File::open(&file_path).await {
        Ok(f) => f,
        Err(_) => {
            return HttpResponse::InternalServerError()
                .json(serde_json::json!({"error": "打开文件失败"}))
        }
    };

    let metadata = file.metadata().await.unwrap();
    let stream = tokio_util::io::ReaderStream::new(file);

    HttpResponse::Ok()
        .insert_header((
            "Content-Disposition",
            format!("attachment; filename=\"{}\"", filename),
        ))
        .insert_header(("Content-Length", metadata.len()))
        .streaming(stream)
}

// GET /api/thumbnail/{filename}
async fn thumbnail(
    path: web::Path<String>,
    state: web::Data<AppState>,
) -> HttpResponse {
    let filename = path.into_inner();
    if !is_image(&filename) {
        return HttpResponse::NotFound().finish();
    }

    let file_path = state.upload_dir.join(&filename);
    if !file_path.exists() {
        return HttpResponse::NotFound().finish();
    }

    let file = match tokio_fs::File::open(&file_path).await {
        Ok(f) => f,
        Err(_) => return HttpResponse::InternalServerError().finish(),
    };

    let metadata = file.metadata().await.unwrap();
    let stream = tokio_util::io::ReaderStream::new(file);

    HttpResponse::Ok()
        .insert_header(("Content-Length", metadata.len()))
        .streaming(stream)
}

fn guess_mime(name: &str) -> &'static str {
    let ext = Path::new(name)
        .extension()
        .and_then(|e| e.to_str())
        .unwrap_or("")
        .to_lowercase();
    match ext.as_str() {
        "mp4" | "m4v" => "video/mp4",
        "webm" => "video/webm",
        "ogv" => "video/ogg",
        "mov" => "video/quicktime",
        "mkv" => "video/x-matroska",
        "avi" => "video/x-msvideo",
        "mp3" => "audio/mpeg",
        "wav" => "audio/wav",
        "ogg" | "opus" => "audio/ogg",
        "flac" => "audio/flac",
        "aac" => "audio/aac",
        "m4a" => "audio/mp4",
        "jpg" | "jpeg" => "image/jpeg",
        "png" => "image/png",
        "gif" => "image/gif",
        "webp" => "image/webp",
        "bmp" => "image/bmp",
        "svg" => "image/svg+xml",
        "ico" => "image/x-icon",
        "pdf" => "application/pdf",
        "json" => "application/json; charset=utf-8",
        "md" | "markdown" | "txt" | "log" | "csv" | "html" | "htm" | "css" | "js" | "ts"
        | "py" | "rs" | "go" | "yaml" | "yml" | "xml" | "sh" => "text/plain; charset=utf-8",
        _ => "application/octet-stream",
    }
}

struct ZipParsedEntry {
    name: String,
    is_dir: bool,
    size: u64,
    compress_size: u64,
    method: u16,
    local_header_offset: usize,
    modified: String,
}

fn read_u16_le(b: &[u8], off: usize) -> u16 {
    u16::from_le_bytes([b[off], b[off + 1]])
}

fn read_u32_le(b: &[u8], off: usize) -> u32 {
    u32::from_le_bytes([b[off], b[off + 1], b[off + 2], b[off + 3]])
}

fn parse_zip_directory(buf: &[u8]) -> Result<Vec<ZipParsedEntry>, String> {
    if buf.len() < 22 {
        return Err("无效的 ZIP 压缩包".to_string());
    }
    let min_off = buf.len().saturating_sub(65557);
    let mut eocd_off = None;
    let mut i = buf.len() - 22;
    loop {
        if read_u32_le(buf, i) == 0x06054b50 {
            eocd_off = Some(i);
            break;
        }
        if i <= min_off {
            break;
        }
        i -= 1;
    }
    let eocd = eocd_off.ok_or_else(|| "无效的 ZIP 压缩包".to_string())?;
    let total_entries = read_u16_le(buf, eocd + 10) as usize;
    let cd_offset = read_u32_le(buf, eocd + 16) as usize;

    let mut entries = Vec::new();
    let mut pos = cd_offset;
    for _ in 0..total_entries {
        if pos + 46 > buf.len() || read_u32_le(buf, pos) != 0x02014b50 {
            break;
        }
        let method = read_u16_le(buf, pos + 10);
        let mod_time = read_u16_le(buf, pos + 12);
        let mod_date = read_u16_le(buf, pos + 14);
        let compress_size = read_u32_le(buf, pos + 20) as u64;
        let file_size = read_u32_le(buf, pos + 24) as u64;
        let name_len = read_u16_le(buf, pos + 28) as usize;
        let extra_len = read_u16_le(buf, pos + 30) as usize;
        let comment_len = read_u16_le(buf, pos + 32) as usize;
        let local_header_offset = read_u32_le(buf, pos + 42) as usize;
        if pos + 46 + name_len > buf.len() {
            break;
        }
        let name = String::from_utf8_lossy(&buf[pos + 46..pos + 46 + name_len]).to_string();
        let year = ((mod_date >> 9) & 0x7f) + 1980;
        let month = (mod_date >> 5) & 0x0f;
        let day = mod_date & 0x1f;
        let hour = (mod_time >> 11) & 0x1f;
        let min = (mod_time >> 5) & 0x3f;
        let is_dir = name.ends_with('/');
        entries.push(ZipParsedEntry {
            name,
            is_dir,
            size: file_size,
            compress_size,
            method,
            local_header_offset,
            modified: format!("{:04}-{:02}-{:02} {:02}:{:02}", year, month, day, hour, min),
        });
        pos += 46 + name_len + extra_len + comment_len;
    }
    Ok(entries)
}

fn extract_zip_entry(buf: &[u8], entry: &ZipParsedEntry) -> Result<Vec<u8>, String> {
    let lh = entry.local_header_offset;
    if lh + 30 > buf.len() || read_u32_le(buf, lh) != 0x04034b50 {
        return Err("ZIP 条目头损坏".to_string());
    }
    let name_len = read_u16_le(buf, lh + 26) as usize;
    let extra_len = read_u16_le(buf, lh + 28) as usize;
    let data_start = lh + 30 + name_len + extra_len;
    let data_end = data_start.saturating_add(entry.compress_size as usize);
    if data_end > buf.len() {
        return Err("ZIP 条目数据越界".to_string());
    }
    let comp = &buf[data_start..data_end];
    match entry.method {
        0 => Ok(comp.to_vec()),
        8 => {
            let mut dec = DeflateDecoder::new(comp);
            let mut out = Vec::new();
            dec.read_to_end(&mut out)
                .map_err(|e| format!("解压失败: {}", e))?;
            Ok(out)
        }
        m => Err(format!("不支持的压缩算法 ({})", m)),
    }
}

// GET /api/preview/raw/{filename}
async fn preview_raw(
    req: HttpRequest,
    path: web::Path<String>,
    state: web::Data<AppState>,
) -> HttpResponse {
    let raw_name = path.into_inner();
    let Some((safe_name, file_path)) = get_safe_filepath(&state.upload_dir, &raw_name) else {
        return HttpResponse::BadRequest().json(serde_json::json!({"detail": "非法文件名"}));
    };
    let Ok(meta) = tokio_fs::metadata(&file_path).await else {
        return HttpResponse::NotFound().json(serde_json::json!({"detail": "文件不存在"}));
    };
    let total = meta.len();
    let mime_type = guess_mime(&safe_name);

    if let Some(range_hdr) = req.headers().get("range").and_then(|h| h.to_str().ok()) {
        if let Some(spec) = range_hdr.strip_prefix("bytes=") {
            let parts: Vec<&str> = spec.split('-').collect();
            if parts.len() == 2 && total > 0 {
                let start = parts[0].parse::<u64>().unwrap_or(0);
                let end = if parts[1].is_empty() {
                    total - 1
                } else {
                    parts[1].parse::<u64>().unwrap_or(total - 1).min(total - 1)
                };
                if start <= end && start < total {
                    let len = (end - start + 1) as usize;
                    if let Ok(mut f) = tokio_fs::File::open(&file_path).await {
                        if f.seek(std::io::SeekFrom::Start(start)).await.is_ok() {
                            let mut buf = vec![0u8; len];
                            if f.read_exact(&mut buf).await.is_ok() {
                                return HttpResponse::PartialContent()
                                    .insert_header(("Content-Type", mime_type))
                                    .insert_header(("Accept-Ranges", "bytes"))
                                    .insert_header((
                                        "Content-Range",
                                        format!("bytes {}-{}/{}", start, end, total),
                                    ))
                                    .insert_header(("X-Content-Type-Options", "nosniff"))
                                    .body(buf);
                            }
                        }
                    }
                }
            }
        }
    }

    match tokio_fs::read(&file_path).await {
        Ok(data) => HttpResponse::Ok()
            .insert_header(("Content-Type", mime_type))
            .insert_header(("Accept-Ranges", "bytes"))
            .insert_header(("X-Content-Type-Options", "nosniff"))
            .body(data),
        Err(_) => HttpResponse::InternalServerError()
            .json(serde_json::json!({"detail": "读取文件失败"})),
    }
}

// GET /api/preview/text/{filename}
async fn preview_text(
    path: web::Path<String>,
    state: web::Data<AppState>,
) -> HttpResponse {
    let raw_name = path.into_inner();
    let Some((safe_name, file_path)) = get_safe_filepath(&state.upload_dir, &raw_name) else {
        return HttpResponse::BadRequest().json(serde_json::json!({"detail": "非法文件名"}));
    };
    let Ok(meta) = tokio_fs::metadata(&file_path).await else {
        return HttpResponse::NotFound().json(serde_json::json!({"detail": "文件不存在"}));
    };
    let total_size = meta.len();
    let Ok(mut f) = tokio_fs::File::open(&file_path).await else {
        return HttpResponse::InternalServerError()
            .json(serde_json::json!({"detail": "读取文件失败"}));
    };
    let to_read = (total_size as usize).min(MAX_PREVIEW_BYTES);
    let mut buf = vec![0u8; to_read];
    if f.read_exact(&mut buf).await.is_err() {
        return HttpResponse::InternalServerError()
            .json(serde_json::json!({"detail": "读取文件失败"}));
    }
    let pt = get_preview_type(&safe_name).unwrap_or_else(|| "text".to_string());
    HttpResponse::Ok().json(serde_json::json!({
        "name": safe_name,
        "size": total_size,
        "truncated": total_size as usize > MAX_PREVIEW_BYTES,
        "previewType": pt,
        "content": String::from_utf8_lossy(&buf).to_string()
    }))
}

// GET /api/preview/zip/{filename}
async fn preview_zip(
    path: web::Path<String>,
    state: web::Data<AppState>,
) -> HttpResponse {
    let raw_name = path.into_inner();
    let Some((safe_name, file_path)) = get_safe_filepath(&state.upload_dir, &raw_name) else {
        return HttpResponse::BadRequest().json(serde_json::json!({"detail": "非法文件名"}));
    };
    let Ok(buf) = tokio_fs::read(&file_path).await else {
        return HttpResponse::NotFound().json(serde_json::json!({"detail": "文件不存在"}));
    };
    match parse_zip_directory(&buf) {
        Ok(all) => {
            let mut total_files = 0usize;
            let mut total_dirs = 0usize;
            let mut total_size = 0u64;
            let mut total_compress = 0u64;
            for e in &all {
                if e.is_dir {
                    total_dirs += 1;
                } else {
                    total_files += 1;
                    total_size += e.size;
                    total_compress += e.compress_size;
                }
            }
            let max_entries = 2000;
            let entries: Vec<_> = all
                .iter()
                .take(max_entries)
                .map(|e| {
                    serde_json::json!({
                        "name": e.name,
                        "rawName": e.name,
                        "isDir": e.is_dir,
                        "size": e.size,
                        "sizeText": format_size(e.size),
                        "compressSize": e.compress_size,
                        "modified": e.modified,
                        "previewType": if e.is_dir { None } else { get_preview_type(&e.name) }
                    })
                })
                .collect();
            HttpResponse::Ok().json(serde_json::json!({
                "name": safe_name,
                "entries": entries,
                "totalFiles": total_files,
                "totalDirs": total_dirs,
                "totalSize": total_size,
                "totalSizeText": format_size(total_size),
                "totalCompressSize": total_compress,
                "totalCompressText": format_size(total_compress),
                "truncated": all.len() > max_entries
            }))
        }
        Err(e) => HttpResponse::BadRequest().json(serde_json::json!({"detail": e})),
    }
}

#[derive(Deserialize)]
struct ZipEntryQuery {
    path: String,
    raw: Option<u8>,
}

// GET /api/preview/zip/{filename}/entry
async fn preview_zip_entry(
    path: web::Path<String>,
    query: web::Query<ZipEntryQuery>,
    state: web::Data<AppState>,
) -> HttpResponse {
    let raw_name = path.into_inner();
    let Some((_, file_path)) = get_safe_filepath(&state.upload_dir, &raw_name) else {
        return HttpResponse::BadRequest().json(serde_json::json!({"detail": "非法文件名"}));
    };
    let Ok(buf) = tokio_fs::read(&file_path).await else {
        return HttpResponse::NotFound().json(serde_json::json!({"detail": "文件不存在"}));
    };
    let entries = match parse_zip_directory(&buf) {
        Ok(e) => e,
        Err(e) => return HttpResponse::BadRequest().json(serde_json::json!({"detail": e})),
    };
    let Some(entry) = entries.iter().find(|e| e.name == query.path) else {
        return HttpResponse::NotFound().json(serde_json::json!({"detail": "压缩包内未找到该文件"}));
    };
    if entry.is_dir {
        return HttpResponse::BadRequest().json(serde_json::json!({"detail": "不支持预览文件夹"}));
    }
    if entry.size as usize > MAX_ZIP_ENTRY_PREVIEW_BYTES {
        return HttpResponse::PayloadTooLarge()
            .json(serde_json::json!({"detail": "压缩包内单文件超过 10MB，请下载后查看"}));
    }
    let data = match extract_zip_entry(&buf, entry) {
        Ok(d) => d,
        Err(e) => return HttpResponse::BadRequest().json(serde_json::json!({"detail": e})),
    };
    if query.raw.unwrap_or(0) == 1 {
        let ct = guess_mime(&entry.name);
        return HttpResponse::Ok()
            .insert_header(("Content-Type", ct))
            .insert_header(("X-Content-Type-Options", "nosniff"))
            .body(data);
    }
    let truncated = data.len() > MAX_PREVIEW_BYTES;
    let slice = &data[..data.len().min(MAX_PREVIEW_BYTES)];
    let pt = get_preview_type(&entry.name).unwrap_or_else(|| "text".to_string());
    HttpResponse::Ok().json(serde_json::json!({
        "name": entry.name,
        "size": data.len(),
        "truncated": truncated,
        "previewType": pt,
        "content": String::from_utf8_lossy(slice).to_string()
    }))
}

#[derive(Deserialize)]
struct LockBody {
    locked: Option<bool>,
}

// POST /api/file/{filename}/lock
async fn toggle_file_lock(
    path: web::Path<String>,
    body: Option<web::Json<LockBody>>,
    state: web::Data<AppState>,
) -> HttpResponse {
    let raw_name = path.into_inner();
    let Some((safe_name, file_path)) = get_safe_filepath(&state.upload_dir, &raw_name) else {
        return HttpResponse::BadRequest().json(serde_json::json!({"detail": "非法文件名"}));
    };
    if !file_path.exists() {
        return HttpResponse::NotFound().json(serde_json::json!({"detail": "文件不存在"}));
    }
    let mut locked = load_locked_files(&state.locked_file);
    let new_state = body
        .and_then(|b| b.locked)
        .unwrap_or_else(|| !locked.contains(&safe_name));
    if new_state {
        locked.insert(safe_name.clone());
    } else {
        locked.remove(&safe_name);
    }
    save_locked_files(&state.locked_file, &locked);
    state.broadcast(&WsMessageOut {
        msg_type: "file_lock_changed".to_string(),
        data: serde_json::json!({ "name": safe_name, "locked": new_state }),
    });
    HttpResponse::Ok().json(serde_json::json!({
        "ok": true,
        "name": safe_name,
        "locked": new_state
    }))
}

// DELETE /api/file/{filename}
async fn delete_file(
    path: web::Path<String>,
    state: web::Data<AppState>,
) -> HttpResponse {
    let raw_name = path.into_inner();
    let Some((safe_name, file_path)) = get_safe_filepath(&state.upload_dir, &raw_name) else {
        return HttpResponse::BadRequest().json(serde_json::json!({"detail": "非法文件名"}));
    };
    if !file_path.exists() {
        return HttpResponse::NotFound().json(serde_json::json!({"detail": "文件不存在"}));
    }
    if load_locked_files(&state.locked_file).contains(&safe_name) {
        return HttpResponse::Forbidden()
            .json(serde_json::json!({"detail": "文件已锁定，无法删除，请先解锁"}));
    }
    let _ = tokio_fs::remove_file(&file_path).await;

    state.broadcast(&WsMessageOut {
        msg_type: "file_removed".to_string(),
        data: serde_json::json!({ "name": safe_name }),
    });

    HttpResponse::Ok().json(FileDeleteResponse {
        ok: true,
        deleted: safe_name,
    })
}

// DELETE /api/files
async fn clear_files(state: web::Data<AppState>) -> HttpResponse {
    let locked = load_locked_files(&state.locked_file);
    let mut count = 0;
    let mut skipped = 0;
    if let Ok(entries) = std::fs::read_dir(&state.upload_dir) {
        for entry in entries.flatten() {
            if let Ok(metadata) = entry.metadata() {
                if metadata.is_file() {
                    let name = entry.file_name().to_string_lossy().to_string();
                    if locked.contains(&name) {
                        skipped += 1;
                        continue;
                    }
                    let _ = std::fs::remove_file(entry.path());
                    count += 1;
                }
            }
        }
    }

    state.broadcast(&WsMessageOut {
        msg_type: "files_cleared".to_string(),
        data: serde_json::json!({ "keptLocked": skipped > 0 }),
    });

    HttpResponse::Ok().json(serde_json::json!({
        "ok": true,
        "deletedCount": count,
        "skippedLockedCount": skipped
    }))
}

// POST /api/text (表单)
async fn add_text_form(
    form: web::Form<HashMap<String, String>>,
    state: web::Data<AppState>,
) -> HttpResponse {
    let text = form.get("text").cloned().unwrap_or_default();
    if text.trim().is_empty() {
        return HttpResponse::BadRequest().json(serde_json::json!({"error": "text 不能为空"}));
    }

    let mut history = load_history(&state.history_file);
    let entry = TextEntry {
        text: text.trim().to_string(),
        time: Utc::now().to_rfc3339(),
    };
    history.push(entry.clone());
    save_history(&state.history_file, &history);

    state.broadcast(&WsMessageOut {
        msg_type: "text_added".to_string(),
        data: serde_json::json!({
            "text": entry.text,
            "time": entry.time
        }),
    });

    HttpResponse::Ok().json(TextResponse {
        ok: true,
        text: entry.text,
        time: entry.time,
    })
}

// POST /api/text/json
async fn add_text_json(
    body: web::Json<TextJsonRequest>,
    state: web::Data<AppState>,
) -> HttpResponse {
    let text = body.text.trim().to_string();
    if text.is_empty() {
        return HttpResponse::BadRequest().json(serde_json::json!({"error": "text 不能为空"}));
    }

    let mut history = load_history(&state.history_file);
    let entry = TextEntry {
        text,
        time: Utc::now().to_rfc3339(),
    };
    history.push(entry.clone());
    save_history(&state.history_file, &history);

    state.broadcast(&WsMessageOut {
        msg_type: "text_added".to_string(),
        data: serde_json::json!({
            "text": entry.text,
            "time": entry.time
        }),
    });

    HttpResponse::Ok().json(TextResponse {
        ok: true,
        text: entry.text,
        time: entry.time,
    })
}

// GET /api/text/history
async fn get_text_history(
    query: web::Query<TextHistoryQuery>,
    state: web::Data<AppState>,
) -> HttpResponse {
    let mut history = load_history(&state.history_file);
    let limit = query.limit.unwrap_or(50).min(200).max(1);

    if let Some(ref q) = query.q {
        let q_lower = q.to_lowercase();
        history.retain(|entry| entry.text.to_lowercase().contains(&q_lower));
    }

    let total = history.len();
    let start = history.len().saturating_sub(limit);
    let result: Vec<_> = history[start..].to_vec();

    HttpResponse::Ok().json(TextHistoryResponse {
        history: result,
        total,
    })
}

// DELETE /api/text
async fn clear_text(state: web::Data<AppState>) -> HttpResponse {
    let history = load_history(&state.history_file);
    let count = history.len();
    save_history(&state.history_file, &[]);

    state.broadcast(&WsMessageOut {
        msg_type: "text_cleared".to_string(),
        data: serde_json::Value::Null,
    });

    HttpResponse::Ok().json(DeleteResponse {
        ok: true,
        deleted_count: count,
    })
}

// WebSocket 处理
async fn ws_handler(
    req: HttpRequest,
    stream: web::Payload,
    state: web::Data<AppState>,
) -> Result<HttpResponse, Error> {
    let (response, mut session, mut msg_stream) = actix_ws::handle(&req, stream)?;
    let mut rx = state.ws_tx.subscribe();

    // 转发 broadcast 消息到此 WebSocket 客户端
    actix_web::rt::spawn(async move {
        loop {
            tokio::select! {
                msg = rx.recv() => {
                    match msg {
                        Ok(text) => {
                            if session.text(text).await.is_err() {
                                break;
                            }
                        }
                        Err(broadcast::error::RecvError::Lagged(_)) => continue,
                        Err(_) => break,
                    }
                }
                client_msg = msg_stream.next() => {
                    match client_msg {
                        Some(Ok(actix_ws::Message::Ping(data))) => {
                            if session.pong(&data).await.is_err() {
                                break;
                            }
                        }
                        Some(Ok(actix_ws::Message::Text(text))) => {
                            let _ = session.text(text).await;
                        }
                        Some(Ok(actix_ws::Message::Close(_))) | None => break,
                        _ => {}
                    }
                }
            }
        }
        let _ = session.close(None).await;
    });

    Ok(response)
}

// ─── 主函数 ────────────────────────────────────────────────────────
#[actix_web::main]
async fn main() -> std::io::Result<()> {
    env_logger::init_from_env(env_logger::Env::default().default_filter_or("info"));

    // 解析端口参数
    let args: Vec<String> = std::env::args().collect();
    let port: u16 = args
        .iter()
        .position(|a| a == "--port")
        .and_then(|i| args.get(i + 1))
        .and_then(|s| s.parse().ok())
        .unwrap_or(DEFAULT_PORT);

    // 创建上传目录
    let upload_dir = PathBuf::from("./uploads");
    std::fs::create_dir_all(&upload_dir)?;

    let history_file = PathBuf::from("./history.json");
    let locked_file = PathBuf::from("./locked_files.json");
    let ip = get_local_ip();

    println!();
    println!("{}", "=".repeat(50));
    println!("  📁 文件中转站已启动");
    println!("  🌐 http://{}:{}", ip, port);
    println!("  🏠 http://localhost:{}", port);
    println!("  🤖 LLM 文档: http://{}:{}/api/llm", ip, port);
    println!("{}", "=".repeat(50));
    println!();

    let (ws_tx, _) = broadcast::channel::<String>(256);

    let state = web::Data::new(AppState {
        upload_dir,
        history_file,
        locked_file,
        port,
        ws_tx,
    });

    HttpServer::new(move || {
        App::new()
            .app_data(state.clone())
            .app_data(web::PayloadConfig::default().limit(usize::MAX))
            .route("/", web::get().to(index))
            .route("/api/info", web::get().to(server_info))
            .route("/api/status", web::get().to(health_check))
            .route("/api/qrcode", web::get().to(get_qrcode))
            .route("/api/llm", web::get().to(llm_docs))
            .route("/api/upload", web::post().to(upload_file))
            .route("/api/upload/check", web::get().to(check_upload))
            .route("/api/upload/chunk", web::post().to(upload_chunk))
            .route("/api/upload/merge", web::post().to(merge_chunks))
            .route("/download/{filename:.*}", web::get().to(download_file))
            .route("/api/thumbnail/{filename:.*}", web::get().to(thumbnail))
            .route("/api/preview/raw/{filename:.*}", web::get().to(preview_raw))
            .route("/api/preview/text/{filename:.*}", web::get().to(preview_text))
            .route("/api/preview/zip/{filename}/entry", web::get().to(preview_zip_entry))
            .route("/api/preview/zip/{filename:.*}", web::get().to(preview_zip))
            .route("/api/file/{filename}/lock", web::post().to(toggle_file_lock))
            .route("/api/file/{filename:.*}", web::delete().to(delete_file))
            .route("/api/files", web::delete().to(clear_files))
            .route("/api/text", web::post().to(add_text_form))
            .route("/api/text/json", web::post().to(add_text_json))
            .route("/api/text/history", web::get().to(get_text_history))
            .route("/api/text", web::delete().to(clear_text))
            .route("/ws", web::get().to(ws_handler))
    })
    .bind(format!("0.0.0.0:{}", port))?
    .run()
    .await
}
