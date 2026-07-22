use actix_multipart::Multipart;
use actix_web::{web, App, Error, HttpRequest, HttpResponse, HttpServer};
use chrono::Utc;
use futures_util::StreamExt;
use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use tokio::fs as tokio_fs;
use tokio::io::AsyncWriteExt;
use tokio::sync::broadcast;

// ─── 配置 ──────────────────────────────────────────────────────────
const MAX_HISTORY: usize = 50;
const FILE_EXPIRE_HOURS: u64 = 24;
const DEFAULT_PORT: u16 = 9800;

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
        "xls" | "xlsx" => "📊",
        "ppt" | "pptx" => "📽️",
        "zip" | "rar" | "7z" | "tar" | "gz" => "📦",
        "mp3" | "wav" => "🎵",
        "mp4" | "avi" | "mkv" | "mov" => "🎬",
        "jpg" | "jpeg" | "png" | "gif" | "webp" => "🖼️",
        "txt" | "md" | "json" => "📃",
        "py" => "🐍",
        "js" | "ts" => "⚡",
        "html" => "🌐",
        "css" => "🎨",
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
        "jpg" | "jpeg" | "png" | "gif" | "webp" | "bmp"
    )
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

fn cleanup_expired_sync(upload_dir: &Path) {
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_secs();
    let expire_secs = FILE_EXPIRE_HOURS * 3600;

    if let Ok(entries) = std::fs::read_dir(upload_dir) {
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
    cleanup_expired_sync(&state.upload_dir);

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
curl {b}/api/info                                    # 列出文件
curl -O {b}/download/filename                        # 下载
curl -X DELETE {b}/api/file/filename                 # 删除
curl -X DELETE {b}/api/files                         # 清空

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

// DELETE /api/file/{filename}
async fn delete_file(
    path: web::Path<String>,
    state: web::Data<AppState>,
) -> HttpResponse {
    let filename = path.into_inner();
    let file_path = state.upload_dir.join(&filename);

    if file_path.exists() {
        let _ = tokio_fs::remove_file(&file_path).await;
    }

    state.broadcast(&WsMessageOut {
        msg_type: "file_removed".to_string(),
        data: serde_json::json!({ "name": filename }),
    });

    HttpResponse::Ok().json(FileDeleteResponse {
        ok: true,
        deleted: filename,
    })
}

// DELETE /api/files
async fn clear_files(state: web::Data<AppState>) -> HttpResponse {
    let mut count = 0;
    if let Ok(entries) = std::fs::read_dir(&state.upload_dir) {
        for entry in entries.flatten() {
            if let Ok(metadata) = entry.metadata() {
                if metadata.is_file() {
                    let _ = std::fs::remove_file(entry.path());
                    count += 1;
                }
            }
        }
    }

    state.broadcast(&WsMessageOut {
        msg_type: "files_cleared".to_string(),
        data: serde_json::Value::Null,
    });

    HttpResponse::Ok().json(DeleteResponse {
        ok: true,
        deleted_count: count,
    })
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
