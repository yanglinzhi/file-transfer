#!/usr/bin/env python3
"""
局域网文件中转站 — 单文件版（前端内嵌）
用法: python server.py [--port 9800] [--host 0.0.0.0]
"""
import os
import json
import time
import socket
import argparse
import asyncio
from pathlib import Path
from datetime import datetime
from typing import Optional

from fastapi import FastAPI, UploadFile, File, Form, HTTPException, WebSocket, Query, Body, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
import uvicorn
import qrcode
import io
import base64
import aiofiles

# ─── 配置 ──────────────────────────────────────────────────────────
BASE_DIR = Path(__file__).parent
UPLOAD_DIR = BASE_DIR / "uploads"
CHUNK_DIR = BASE_DIR / "chunks"
HISTORY_FILE = BASE_DIR / "history.json"
MAX_FILE_SIZE = None  # 不限制文件大小
MAX_HISTORY = 50
FILE_EXPIRE_HOURS = 24
UPLOAD_DIR.mkdir(exist_ok=True)
CHUNK_DIR.mkdir(exist_ok=True)

# ─── FastAPI ───────────────────────────────────────────────────────
app = FastAPI(
    title="文件中转站",
    description="局域网文件与文字中转服务",
    version="1.0.0",
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_tags=[
        {"name": "文件", "description": "文件上传、下载、删除"},
        {"name": "文字", "description": "文字中转与历史记录"},
        {"name": "系统", "description": "服务器信息、二维码、LLM 接口说明"},
    ],
)
ws_clients: list[WebSocket] = []

# ─── 工具函数 ──────────────────────────────────────────────────────
def get_local_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"

def sanitize_filename(filename: str) -> str:
    """提取安全的纯文件名，防止路径穿越攻击"""
    name = Path(filename).name.strip()
    return name if name and name not in (".", "..") else "unnamed_file"

def get_safe_filepath(filename: str) -> Optional[Path]:
    """验证文件路径是否存在且包含在 UPLOAD_DIR 目录内"""
    safe_name = sanitize_filename(filename)
    target = (UPLOAD_DIR / safe_name).resolve()
    try:
        if target.is_relative_to(UPLOAD_DIR.resolve()):
            return target
    except ValueError:
        pass
    return None

def load_history() -> list[dict]:
    if HISTORY_FILE.exists():
        try: return json.loads(HISTORY_FILE.read_text("utf-8"))
        except Exception: pass
    return []

def save_history(items: list[dict]):
    try:
        HISTORY_FILE.write_text(json.dumps(items[-MAX_HISTORY:], ensure_ascii=False, indent=2), "utf-8")
    except Exception:
        pass

def format_size(size: int) -> str:
    for u in ("B","KB","MB","GB"):
        if size < 1024: return f"{size:.1f} {u}"
        size /= 1024
    return f"{size:.1f} TB"

def file_icon(name: str) -> str:
    ext = Path(name).suffix.lower()
    m = {".pdf":"📄",".doc":"📝",".docx":"📝",".xls":"📊",".xlsx":"📊",".ppt":"📽️",".pptx":"📽️",
         ".zip":"📦",".rar":"📦",".7z":"📦",".tar":"📦",".gz":"📦",".mp3":"🎵",".wav":"🎵",
         ".mp4":"🎬",".avi":"🎬",".mkv":"🎬",".mov":"🎬",".jpg":"🖼️",".jpeg":"🖼️",".png":"🖼️",
         ".gif":"🖼️",".webp":"🖼️",".txt":"📃",".md":"📃",".json":"📃",".py":"🐍",".js":"⚡",
         ".ts":"⚡",".html":"🌐",".css":"🎨",".exe":"⚙️",".apk":"📱"}
    return m.get(ext, "📎")

def is_image(name: str) -> bool:
    return Path(name).suffix.lower() in {".jpg",".jpeg",".png",".gif",".webp",".bmp"}

def cleanup_expired():
    now = time.time()
    for f in UPLOAD_DIR.iterdir():
        if f.is_file() and now - f.stat().st_mtime > FILE_EXPIRE_HOURS * 3600:
            try: f.unlink()
            except Exception: pass
    for f in CHUNK_DIR.iterdir():
        if f.is_file() and now - f.stat().st_mtime > FILE_EXPIRE_HOURS * 3600:
            try: f.unlink()
            except Exception: pass

@app.get("/api/upload/check", tags=["文件"], summary="检查断点与已上传分片")
async def check_upload(
    upload_id: str = Query(...),
    filename: str = Query(...),
    total_chunks: int = Query(...)
):
    safe_id = sanitize_filename(upload_id)
    existing_chunks = []
    for i in range(total_chunks):
        cp = CHUNK_DIR / f"{safe_id}_{i}.done"
        if cp.exists():
            existing_chunks.append(i)
            
    return {
        "upload_id": safe_id,
        "total_chunks": total_chunks,
        "uploaded_chunks": existing_chunks
    }

@app.post("/api/upload/chunk", tags=["文件"], summary="直写偏移量分片(0秒合并)")
async def upload_chunk(
    request: Request,
    upload_id: str = Query(...),
    chunk_index: int = Query(...),
    chunk_size: int = Query(32 * 1024 * 1024)
):
    safe_id = sanitize_filename(upload_id)
    part_path = CHUNK_DIR / f"part_{safe_id}"
    offset = chunk_index * chunk_size
    
    data = await request.body()
    
    def write_at_offset():
        fd = os.open(part_path, os.O_CREAT | os.O_WRONLY, 0o644)
        try:
            os.pwrite(fd, data, offset)
        finally:
            os.close(fd)
            
    await asyncio.to_thread(write_at_offset)
    
    done_flag = CHUNK_DIR / f"{safe_id}_{chunk_index}.done"
    try:
        done_flag.touch(exist_ok=True)
    except Exception:
        pass
        
    return {"ok": True, "chunk_index": chunk_index}

@app.post("/api/upload/merge", tags=["文件"], summary="0秒合并分片")
async def merge_chunks(body: dict = Body(...)):
    upload_id = body.get("upload_id")
    filename = body.get("filename")
    total_chunks = body.get("total_chunks")
    
    if not upload_id or not filename or total_chunks is None:
        raise HTTPException(400, "缺少合并所需参数")
        
    safe_id = sanitize_filename(upload_id)
    safe_name = sanitize_filename(filename)
    if not safe_name or safe_name in (".", ".."):
        raise HTTPException(400, "非法文件名")

    part_path = CHUNK_DIR / f"part_{safe_id}"
    if not part_path.exists():
        raise HTTPException(400, "上传文件流丢失")

    dest = UPLOAD_DIR / safe_name
    if dest.exists():
        stem, suffix = dest.stem, dest.suffix
        i = 1
        while dest.exists():
            dest = UPLOAD_DIR / f"{stem}({i}){suffix}"
            i += 1

    total_size = body.get("total_size")
    if total_size is not None and part_path.exists():
        fd = os.open(part_path, os.O_RDWR)
        try:
            os.ftruncate(fd, int(total_size))
        finally:
            os.close(fd)

    part_path.rename(dest)
    size = dest.stat().st_size

    for idx in range(total_chunks):
        done_flag = CHUNK_DIR / f"{safe_id}_{idx}.done"
        try: done_flag.unlink(missing_ok=True)
        except Exception: pass

    file_meta = {
        "name": dest.name,
        "size": size,
        "sizeText": format_size(size),
        "icon": file_icon(dest.name),
        "isImage": is_image(dest.name),
        "modified": datetime.now().isoformat(),
        "url": f"/download/{dest.name}"
    }
    await broadcast_ws({"type": "file_added", "file": file_meta})
    return {"ok": True, "name": dest.name, "size": size}

async def broadcast_ws(msg: dict):
    dead = []
    for ws in ws_clients:
        try: await ws.send_json(msg)
        except Exception: dead.append(ws)
    for ws in dead: 
        if ws in ws_clients: ws_clients.remove(ws)

# ─── 内嵌前端 HTML ────────────────────────────────────────────────
HTML_CONTENT = r'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>文件中转站</title>
<style>
:root{--bg:#f5f7fa;--surface:#fff;--surface2:#f8f9fb;--border:#e8eaed;--text:#1a1a2e;--text2:#6b7280;--text3:#9ca3af;--primary:#4f46e5;--primary-light:#eef2ff;--primary-hover:#4338ca;--success:#10b981;--danger:#ef4444;--shadow-sm:0 1px 3px rgba(0,0,0,.06);--shadow-md:0 4px 16px rgba(0,0,0,.08);--shadow-lg:0 8px 32px rgba(0,0,0,.1);--radius:16px;--radius-sm:10px}
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text","Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;background:var(--bg);color:var(--text);min-height:100vh;-webkit-font-smoothing:antialiased}
.header{background:var(--surface);border-bottom:1px solid var(--border);padding:16px 24px;display:flex;align-items:center;justify-content:space-between;position:sticky;top:0;z-index:100;backdrop-filter:blur(12px)}
.header-left{display:flex;align-items:center;gap:12px}
.header-icon{font-size:28px}
.header-title{font-size:18px;font-weight:700}
.header-sub{font-size:12px;color:var(--text2)}
.header-right{display:flex;gap:8px;align-items:center}
.main{max-width:960px;margin:0 auto;padding:24px 20px 80px;display:grid;gap:20px}
.card{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);box-shadow:var(--shadow-sm);overflow:hidden;transition:box-shadow .2s}
.card:hover{box-shadow:var(--shadow-md)}
.card-head{padding:16px 20px;border-bottom:1px solid var(--border);display:flex;align-items:center;justify-content:space-between;background:var(--surface2)}
.card-head h2{font-size:15px;font-weight:600;display:flex;align-items:center;gap:8px}
.card-body{padding:20px}
.drop-zone{border:2px dashed var(--border);border-radius:var(--radius-sm);padding:40px 20px;text-align:center;cursor:pointer;transition:all .2s;background:var(--surface2)}
.drop-zone:hover,.drop-zone.drag-over{border-color:var(--primary);background:var(--primary-light)}
.drop-zone-icon{font-size:48px;margin-bottom:12px;opacity:.7}
.drop-zone-text{font-size:15px;color:var(--text2)}
.drop-zone-hint{font-size:12px;color:var(--text3);margin-top:6px}
.file-list{display:flex;flex-direction:column;gap:8px}
.file-item{display:flex;align-items:center;gap:12px;padding:12px 16px;border:1px solid var(--border);border-radius:var(--radius-sm);transition:all .15s;background:var(--surface)}
.file-item:hover{border-color:var(--primary);background:var(--primary-light)}
.file-icon{font-size:28px;flex-shrink:0}
.file-thumb{width:44px;height:44px;border-radius:8px;object-fit:cover;flex-shrink:0;border:1px solid var(--border)}
.file-info{flex:1;min-width:0}
.file-name{font-size:14px;font-weight:500;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.file-meta{font-size:12px;color:var(--text3);margin-top:2px}
.file-actions{display:flex;gap:6px;flex-shrink:0}
.btn{display:inline-flex;align-items:center;gap:6px;padding:8px 16px;border:1px solid var(--border);border-radius:8px;background:var(--surface);color:var(--text);font-size:13px;font-weight:500;cursor:pointer;transition:all .15s;text-decoration:none;white-space:nowrap}
.btn:hover{background:var(--surface2);border-color:var(--primary);color:var(--primary)}
.btn-sm{padding:5px 10px;font-size:12px}
.btn-primary{background:var(--primary);color:#fff;border-color:var(--primary)}
.btn-primary:hover{background:var(--primary-hover);border-color:var(--primary-hover);color:#fff}
.btn-danger{color:var(--danger)}
.btn-danger:hover{background:#fef2f2;border-color:var(--danger)}
.btn-ghost{border:none;background:transparent;padding:6px 10px}
.btn-ghost:hover{background:var(--surface2)}
.text-input-area textarea{width:100%;border:1px solid var(--border);border-radius:var(--radius-sm);padding:12px 14px;font-size:14px;font-family:inherit;resize:vertical;min-height:80px;outline:none;transition:border-color .2s;background:var(--surface2)}
.text-input-area textarea:focus{border-color:var(--primary);background:#fff}
.text-history{display:flex;flex-direction:column;gap:6px;max-height:400px;overflow-y:auto}
.text-item{display:flex;align-items:flex-start;gap:10px;padding:10px 14px;border:1px solid var(--border);border-radius:var(--radius-sm);cursor:pointer;transition:all .15s}
.text-item:hover{border-color:var(--primary);background:var(--primary-light)}
.text-item-content{flex:1;font-size:14px;line-height:1.6;white-space:pre-wrap;word-break:break-all;max-height:100px;overflow:hidden}
.text-item-time{font-size:11px;color:var(--text3);white-space:nowrap;padding-top:2px}
.text-item-copy{opacity:0;transition:opacity .15s;flex-shrink:0}
.text-item:hover .text-item-copy{opacity:1}
.modal-mask{position:fixed;inset:0;background:rgba(0,0,0,.4);display:none;place-items:center;z-index:1000;backdrop-filter:blur(4px)}
.modal-mask.open{display:grid}
.modal-box{background:var(--surface);border-radius:var(--radius);padding:32px;text-align:center;box-shadow:var(--shadow-lg);max-width:340px;width:90%}
.modal-box h3{font-size:18px;margin-bottom:8px}
.modal-box p{font-size:13px;color:var(--text2);margin-bottom:20px}
.modal-box img{border-radius:8px;margin-bottom:16px}
.modal-box .url-text{font-size:14px;font-weight:600;color:var(--primary);background:var(--primary-light);padding:10px 16px;border-radius:8px;margin-bottom:16px;user-select:all;cursor:pointer}
.progress-bar{height:3px;background:var(--border);border-radius:2px;overflow:hidden}
.progress-bar-inner{height:100%;background:var(--primary);border-radius:2px;transition:width .3s;width:0}
.progress-info{display:none;justify-content:space-between;align-items:center;font-size:12px;color:var(--primary);font-weight:600;padding:8px 24px;background:var(--primary-light);border-bottom:1px solid var(--border)}
.toast-container{position:fixed;top:20px;right:20px;z-index:9999;display:flex;flex-direction:column;gap:8px}
.toast{padding:12px 20px;background:var(--surface);border:1px solid var(--border);border-radius:var(--radius-sm);box-shadow:var(--shadow-md);font-size:13px;animation:toastIn .3s ease;display:flex;align-items:center;gap:8px}
.toast.success{border-left:3px solid var(--success)}
.toast.error{border-left:3px solid var(--danger)}
@keyframes toastIn{from{opacity:0;transform:translateX(20px)}to{opacity:1;transform:translateX(0)}}
.empty{text-align:center;padding:32px 20px;color:var(--text3);font-size:14px}
.empty-icon{font-size:40px;margin-bottom:8px;opacity:.5}
.badge{display:inline-flex;align-items:center;padding:2px 8px;border-radius:20px;font-size:11px;font-weight:600;background:var(--primary-light);color:var(--primary)}
@media(max-width:600px){.main{padding:16px 12px 80px}.card-body{padding:16px}.header{padding:12px 16px}.drop-zone{padding:28px 16px}.file-item{padding:10px 12px}}
</style>
</head>
<body>
<header class="header">
  <div class="header-left">
    <span class="header-icon">📁</span>
    <div><div class="header-title">文件中转站</div><div class="header-sub" id="serverInfo">加载中...</div></div>
  </div>
  <div class="header-right">
    <button class="btn btn-sm" onclick="showQrCode()">📱 二维码</button>
    <button class="btn btn-sm btn-danger" onclick="clearAll()">🗑️ 清空</button>
  </div>
</header>
<div class="progress-bar" id="uploadProgress" style="display:none"><div class="progress-bar-inner" id="progressBar"></div></div>
<div class="progress-info" id="uploadInfo"><span id="uploadStatusText">准备上传...</span><span id="uploadSpeedText">⚡ 0 MB/s</span></div>
<main class="main">
  <div class="card"><div class="card-head"><h2>📤 上传文件</h2></div><div class="card-body">
    <div class="drop-zone" id="dropZone" onclick="fileInput.click()">
      <div class="drop-zone-icon">📎</div>
      <div class="drop-zone-text">拖拽文件到这里，或点击选择</div>
      <div class="drop-zone-hint">支持任意文件</div>
    </div>
    <input type="file" id="fileInput" multiple style="display:none" onchange="handleFiles(this.files)">
    <div id="uploadQueueContainer" style="margin-top:16px;display:none">
      <div style="font-size:13px;font-weight:600;margin-bottom:8px;color:var(--text2);display:flex;justify-content:space-between;align-items:center">
        <span>传输任务队列</span>
        <button class="btn btn-sm btn-ghost btn-danger" onclick="clearCompletedQueue()">清空已完成</button>
      </div>
      <div id="uploadQueueList" class="file-list"></div>
    </div>
  </div></div>
  <div class="card"><div class="card-head"><h2>📂 文件列表 <span class="badge" id="fileCount">0</span></h2>
    <button class="btn btn-sm btn-ghost" onclick="refreshFiles()">🔄 刷新</button></div>
    <div class="card-body"><div id="fileList" class="file-list"><div class="empty"><div class="empty-icon">📭</div><div>暂无文件</div></div></div></div>
  </div>
  <div class="card"><div class="card-head"><h2>💬 文字中转</h2></div><div class="card-body">
    <div class="text-input-area"><textarea id="textInput" placeholder="输入文字，回车或点击发送..." onkeydown="if(event.key==='Enter'&&!event.shiftKey){event.preventDefault();sendText()}"></textarea></div>
    <div style="display:flex;justify-content:flex-end;margin-top:8px"><button class="btn btn-primary" onclick="sendText()">发送</button></div>
  </div></div>
  <div class="card"><div class="card-head"><h2>📋 历史记录 <span class="badge" id="textCount">0</span></h2>
    <button class="btn btn-sm btn-ghost btn-danger" onclick="clearText()">清空历史</button></div>
    <div class="card-body"><div id="textHistory" class="text-history"><div class="empty"><div class="empty-icon">📝</div><div>暂无记录</div></div></div></div>
  </div>
</main>
<div class="modal-mask" id="qrModal" onclick="if(event.target===this)closeQr()">
  <div class="modal-box">
    <h3>📱 手机扫码访问</h3><p>在同一局域网下扫描二维码</p>
    <img id="qrImage" width="200" height="200" alt="QR">
    <div class="url-text" id="qrUrl" onclick="copyText(this.textContent)"></div>
    <button class="btn" onclick="closeQr()">关闭</button>
  </div>
</div>
<div class="toast-container" id="toastContainer"></div>
<script>
let files=[],textHistory=[];
async function init(){loadQueueStorage();await refreshFiles();connectWs();setupDragDrop()}
async function refreshFiles(){try{const r=await fetch('/api/info');const d=await r.json();files=d.files||[];textHistory=d.textHistory||[];document.getElementById('serverInfo').textContent=`${d.ip} · ${d.fileCount} 个文件 · ${d.totalSize}`;renderFiles();renderTextHistory()}catch(e){console.error(e)}}

let uploadQueue = [];
let isQueueProcessing = false;
let pendingResumeTaskId = null;

function saveQueueStorage() {
    try {
        const clean = uploadQueue
            .filter(t => t.status !== 'completed')
            .map(t => ({
                id: t.id,
                name: t.name,
                size: t.size,
                sizeText: t.sizeText,
                icon: t.icon,
                status: t.status === 'uploading' || t.status === 'merging' ? 'paused' : t.status,
                progress: t.progress,
                loaded: t.loaded,
                uploadId: t.uploadId,
                errorMsg: t.errorMsg
            }));
        localStorage.setItem('ft_upload_queue_v2', JSON.stringify(clean));
    } catch(e) {}
}

function loadQueueStorage() {
    try {
        const raw = localStorage.getItem('ft_upload_queue_v2');
        if (!raw) return;
        const saved = JSON.parse(raw);
        if (Array.isArray(saved) && saved.length > 0) {
            uploadQueue = saved.map(t => ({
                ...t,
                status: 'paused',
                file: null,
                activeXhrs: [],
                timer: null,
                speedText: '0 B/s',
                lastLoaded: t.loaded || 0,
                lastTime: 0
            }));
            renderUploadQueue();
        }
    } catch(e) {}
}

function getUploadId(file){
    if(!file) return '';
    const s=`${file.name}_${file.size}_${file.lastModified}`;
    let h=0;for(let i=0;i<s.length;i++){h=((h<<5)-h)+s.charCodeAt(i);h|=0}
    return 'up_'+Math.abs(h).toString(36)+'_'+file.size.toString(36);
}

function formatSize(bytes){
    if(!bytes||bytes===0)return '0 B';
    const k=1024;const sizes=['B','KB','MB','GB','TB'];
    const i=Math.floor(Math.log(bytes)/Math.log(k));
    return (bytes/Math.pow(k,i)).toFixed(i===0?0:1)+' '+sizes[i];
}
function fileIcon(name){
    const ext=(name||'').split('.').pop().toLowerCase();
    const map={pdf:'📄',doc:'📝',docx:'📝',xls:'📊',xlsx:'📊',ppt:'📽️',pptx:'📽️',zip:'📦',rar:'📦','7z':'📦',tar:'📦',gz:'📦',mp3:'🎵',wav:'🎵',mp4:'🎬',avi:'🎬',mkv:'🎬',mov:'🎬',jpg:'🖼️',jpeg:'🖼️',png:'🖼️',gif:'🖼️',webp:'🖼️',txt:'📃',md:'📃',json:'📃',py:'🐍',js:'⚡',ts:'⚡',html:'🌐',css:'🎨',exe:'⚙️',apk:'📱'};
    return map[ext]||'📎';
}
function formatSpeed(bytesPerSec){
    if(bytesPerSec<1024)return bytesPerSec.toFixed(1)+' B/s';
    if(bytesPerSec<1024*1024)return (bytesPerSec/1024).toFixed(1)+' KB/s';
    return (bytesPerSec/(1024*1024)).toFixed(1)+' MB/s';
}

async function handleFiles(fl) {
    for (const f of fl) {
        const uid = getUploadId(f);
        let targetTask = null;
        if (pendingResumeTaskId) {
            targetTask = uploadQueue.find(t => t.id === pendingResumeTaskId);
            pendingResumeTaskId = null;
        }
        if (!targetTask) {
            targetTask = uploadQueue.find(t => (!t.file && (t.uploadId === uid || t.name === f.name)));
        }

        if (targetTask) {
            targetTask.file = f;
            targetTask.uploadId = uid;
            targetTask.status = 'waiting';
            toast(`⚡ 已唤醒断点文件: ${f.name}，正在无缝续传...`, 'success');
        } else {
            const taskId = 'task_' + Date.now() + '_' + Math.random().toString(36).substring(2, 7);
            uploadQueue.push({
                id: taskId,
                file: f,
                name: f.name,
                size: f.size,
                sizeText: formatSize(f.size),
                icon: fileIcon(f.name),
                status: 'waiting',
                progress: 0,
                speedText: '0 B/s',
                loaded: 0,
                uploadId: uid,
                activeXhrs: [],
                errorMsg: '',
                timer: null,
                lastLoaded: 0,
                lastTime: 0
            });
        }
    }
    document.getElementById('fileInput').value = '';
    saveQueueStorage();
    renderUploadQueue();
    processQueue();
}

function renderUploadQueue() {
    const container = document.getElementById('uploadQueueList');
    const queueCard = document.getElementById('uploadQueueContainer');
    if (!container || !queueCard) return;
    
    if (uploadQueue.length === 0) {
        queueCard.style.display = 'none';
        return;
    }
    queueCard.style.display = 'block';

    container.innerHTML = uploadQueue.map(task => {
        let statusBadge = '';
        let actions = '';
        
        if (task.status === 'uploading') {
            statusBadge = `<span class="badge" id="task_badge_${task.id}" style="background:var(--primary-light);color:var(--primary)">⚡ ${task.progress}% (${task.speedText})</span>`;
            actions = `<button class="btn btn-sm" onclick="pauseTask('${task.id}')">⏸️ 暂停</button>`;
        } else if (task.status === 'paused') {
            if (!task.file) {
                statusBadge = `<span class="badge" id="task_badge_${task.id}" style="background:#fef3c7;color:#92400e">⚠️ 刷新中断 (${task.progress}%)</span>`;
                actions = `<button class="btn btn-sm btn-primary" onclick="resumeTask('${task.id}')">📁 选择文件以续传</button>
                           <button class="btn btn-sm btn-ghost btn-danger" onclick="cancelTask('${task.id}')">✕</button>`;
            } else {
                statusBadge = `<span class="badge" id="task_badge_${task.id}" style="background:#fef3c7;color:#d97706">⏸️ 已暂停 ${task.progress}%</span>`;
                actions = `<button class="btn btn-sm btn-primary" onclick="resumeTask('${task.id}')">▶️ 继续</button>
                           <button class="btn btn-sm" onclick="prioritizeTask('${task.id}')">⚡ 插队</button>
                           <button class="btn btn-sm btn-ghost btn-danger" onclick="cancelTask('${task.id}')">✕</button>`;
            }
        } else if (task.status === 'waiting') {
            statusBadge = `<span class="badge" id="task_badge_${task.id}" style="background:#f3f4f6;color:#6b7280">⏳ 排队中...</span>`;
            actions = `<button class="btn btn-sm" onclick="prioritizeTask('${task.id}')">⚡ 插队</button>
                       <button class="btn btn-sm btn-ghost btn-danger" onclick="cancelTask('${task.id}')">✕</button>`;
        } else if (task.status === 'merging') {
            statusBadge = `<span class="badge" id="task_badge_${task.id}" style="background:#e0e7ff;color:#3730a3">🔄 正在合并文件...</span>`;
        } else if (task.status === 'completed') {
            statusBadge = `<span class="badge" id="task_badge_${task.id}" style="background:#d1fae5;color:#059669">✅ 已完成</span>`;
            actions = `<button class="btn btn-sm btn-ghost btn-danger" onclick="cancelTask('${task.id}')">✕</button>`;
        } else if (task.status === 'error') {
            statusBadge = `<span class="badge" id="task_badge_${task.id}" style="background:#fef2f2;color:#ef4444">❌ ${esc(task.errorMsg || '失败')}</span>`;
            actions = `<button class="btn btn-sm btn-primary" onclick="resumeTask('${task.id}')">🔄 重试</button>
                       <button class="btn btn-sm btn-ghost btn-danger" onclick="cancelTask('${task.id}')">✕</button>`;
        }

        return `
        <div class="file-item" id="task_item_${task.id}" style="flex-direction:column;align-items:stretch;gap:8px;padding:10px 14px">
            <div style="display:flex;align-items:center;gap:12px">
                <span class="file-icon" style="font-size:22px">${task.icon}</span>
                <div class="file-info">
                    <div class="file-name" title="${esc(task.name)}">${esc(task.name)}</div>
                    <div class="file-meta">${task.sizeText} · ${statusBadge}</div>
                </div>
                <div class="file-actions">${actions}</div>
            </div>
            <div class="progress-bar"><div class="progress-bar-inner" id="task_bar_${task.id}" style="width:${task.progress}%"></div></div>
        </div>`;
    }).join('');
}

// 零开销精准局部 DOM 更新，消除网页闪烁与鼠标悬停失联问题
function updateTaskDOM(task) {
    const bar = document.getElementById('task_bar_' + task.id);
    const badge = document.getElementById('task_badge_' + task.id);
    if (bar) bar.style.width = task.progress + '%';
    if (badge && task.status === 'uploading') {
        badge.textContent = `⚡ ${task.progress}% (${task.speedText})`;
    }
}

function clearCompletedQueue() {
    uploadQueue = uploadQueue.filter(t => t.status !== 'completed');
    renderUploadQueue();
}

async function processQueue() {
    if (isQueueProcessing) return;
    
    const running = uploadQueue.find(t => t.status === 'uploading' || t.status === 'merging');
    if (running) return;

    const nextTask = uploadQueue.find(t => t.status === 'waiting' && t.file);
    if (!nextTask) return;

    isQueueProcessing = true;
    await executeTask(nextTask);
    isQueueProcessing = false;
    
    processQueue();
}

async function executeTask(task) {
    task.status = 'uploading';
    task.activeXhrs = [];
    task.lastLoaded = task.loaded || 0;
    task.lastTime = Date.now();
    renderUploadQueue();

    task.timer = setInterval(() => {
        const now = Date.now();
        const dt = (now - task.lastTime) / 1000;
        if (dt > 0) {
            const speed = (task.loaded - task.lastLoaded) / dt;
            task.speedText = formatSpeed(speed);
            task.lastLoaded = task.loaded;
            task.lastTime = now;
            updateTaskDOM(task);
        }
    }, 400);

    const CHUNK_SIZE = 32 * 1024 * 1024;
    const CONCURRENCY = 4;

    try {
        if (task.file.size <= CHUNK_SIZE) {
            await executeSingleStream(task);
        } else {
            await executeChunkedConcurrent(task, CHUNK_SIZE, CONCURRENCY);
        }
        toast('✅ ' + task.name + ' 上传成功', 'success');
        uploadQueue = uploadQueue.filter(t => t.id !== task.id);
        saveQueueStorage();
        await refreshFiles();
    } catch (err) {
        if (task.status !== 'paused') {
            task.status = 'error';
            task.errorMsg = err.message || '上传中断';
            toast('❌ ' + task.name + ' ' + task.errorMsg, 'error');
        }
    } finally {
        if (task.timer) { clearInterval(task.timer); task.timer = null; }
        renderUploadQueue();
    }
}

async function executeSingleStream(task) {
    return new Promise((ok, no) => {
        const xhr = new XMLHttpRequest();
        task.activeXhrs.push(xhr);
        xhr.upload.onprogress = e => {
            if (e.lengthComputable && task.status === 'uploading') {
                task.loaded = e.loaded;
                task.progress = Math.round((e.loaded / e.total) * 100);
                updateTaskDOM(task);
            }
        };
        xhr.onload = () => {
            if (xhr.status === 200) { ok(); }
            else {
                try { const res = JSON.parse(xhr.responseText); no(new Error(res.detail || res.error || '上传失败')); }
                catch (err) { no(new Error('上传失败 (' + xhr.status + ')')); }
            }
        };
        xhr.onerror = () => no(new Error('网络错误'));
        xhr.onabort = () => no(new Error('手动暂停'));
        xhr.open('POST', '/api/upload?filename=' + encodeURIComponent(task.file.name));
        xhr.setRequestHeader('Content-Type', task.file.type || 'application/octet-stream');
        xhr.send(task.file);
    });
}

async function executeChunkedConcurrent(task, chunkSize, concurrency) {
    const totalChunks = Math.ceil(task.file.size / chunkSize);
    let loadedBytes = new Array(totalChunks).fill(0);
    
    let uploadedSet = new Set();
    try {
        const checkRes = await fetch(`/api/upload/check?upload_id=${encodeURIComponent(task.uploadId)}&filename=${encodeURIComponent(task.file.name)}&total_chunks=${totalChunks}`);
        if (checkRes.ok) {
            const checkData = await checkRes.json();
            (checkData.uploaded_chunks || []).forEach(idx => {
                uploadedSet.add(idx);
                loadedBytes[idx] = Math.min(chunkSize, task.file.size - idx * chunkSize);
            });
            if (uploadedSet.size > 0) {
                toast(`⚡ [${task.name}] 自动续传，跳过已上传的 ${uploadedSet.size}/${totalChunks} 分片`, 'success');
            }
        }
    } catch (err) { console.warn('检查断点失败', err); }

    const updateProgress = () => {
        task.loaded = loadedBytes.reduce((a, b) => a + b, 0);
        task.progress = Math.min(100, Math.round((task.loaded / task.file.size) * 100));
        updateTaskDOM(task);
    };
    updateProgress();

    const chunks = [];
    for (let i = 0; i < totalChunks; i++) {
        if (!uploadedSet.has(i)) {
            chunks.push({
                index: i,
                blob: task.file.slice(i * chunkSize, Math.min(task.file.size, (i + 1) * chunkSize))
            });
        }
    }

    if (chunks.length > 0) {
        let current = 0;
        const worker = async () => {
            while (current < chunks.length && task.status === 'uploading') {
                const item = chunks[current++];
                await new Promise((ok, no) => {
                    const xhr = new XMLHttpRequest();
                    task.activeXhrs.push(xhr);
                    xhr.upload.onprogress = e => {
                        if (e.lengthComputable && task.status === 'uploading') {
                            loadedBytes[item.index] = e.loaded;
                            updateProgress();
                        }
                    };
                    xhr.onload = () => {
                        if (xhr.status === 200) {
                            loadedBytes[item.index] = item.blob.size;
                            updateProgress();
                            ok();
                        } else { no(new Error(`分片 ${item.index + 1} 上传失败`)); }
                    };
                    xhr.onerror = () => no(new Error(`分片 ${item.index + 1} 网络错误`));
                    xhr.onabort = () => no(new Error('手动暂停'));
                    xhr.open('POST', `/api/upload/chunk?upload_id=${encodeURIComponent(task.uploadId)}&chunk_index=${item.index}`);
                    xhr.send(item.blob);
                });
            }
        };

        const workers = [];
        for (let i = 0; i < Math.min(concurrency, chunks.length); i++) {
            workers.push(worker());
        }
        await Promise.all(workers);
    }

    if (task.status !== 'uploading') {
        throw new Error('上传已暂停');
    }

    task.status = 'merging';
    renderUploadQueue();

    const mergeRes = await fetch('/api/upload/merge', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ upload_id: task.uploadId, filename: task.file.name, total_chunks: totalChunks, total_size: task.file.size })
    });

    if (!mergeRes.ok) {
        const res = await mergeRes.json().catch(() => ({}));
        throw new Error(res.detail || '分片合并失败');
    }
}

function pauseTask(taskId) {
    const task = uploadQueue.find(t => t.id === taskId);
    if (!task) return;
    task.status = 'paused';
    if (task.timer) { clearInterval(task.timer); task.timer = null; }
    if (task.activeXhrs && task.activeXhrs.length > 0) {
        task.activeXhrs.forEach(x => { try { x.abort(); } catch(e){} });
        task.activeXhrs = [];
    }
    renderUploadQueue();
    isQueueProcessing = false;
    setTimeout(processQueue, 50);
}

function resumeTask(taskId) {
    const task = uploadQueue.find(t => t.id === taskId);
    if (!task) return;
    if (!task.file) {
        toast(`📁 页面已刷新，请重新拖入 [${task.name}] 即可秒级断点续传！`, 'error');
        document.getElementById('fileInput').click();
        return;
    }
    task.status = 'waiting';
    saveQueueStorage();
    renderUploadQueue();
    processQueue();
}

function prioritizeTask(taskId) {
    const taskIdx = uploadQueue.findIndex(t => t.id === taskId);
    if (taskIdx === -1) return;

    const task = uploadQueue[taskIdx];
    uploadQueue.splice(taskIdx, 1);
    uploadQueue.unshift(task);

    const runningTask = uploadQueue.find(t => t.id !== taskId && (t.status === 'uploading' || t.status === 'merging'));
    if (runningTask) {
        runningTask.status = 'paused';
        if (runningTask.timer) { clearInterval(runningTask.timer); runningTask.timer = null; }
        if (runningTask.activeXhrs && runningTask.activeXhrs.length > 0) {
            runningTask.activeXhrs.forEach(x => { try { x.abort(); } catch(e){} });
            runningTask.activeXhrs = [];
        }
    }

    task.status = 'waiting';
    isQueueProcessing = false;
    saveQueueStorage();
    renderUploadQueue();
    toast(`⚡ 已插队: ${task.name}，优先上传！`, 'success');
    processQueue();
}

function cancelTask(taskId) {
    const task = uploadQueue.find(t => t.id === taskId);
    if (task) {
        if (task.status === 'uploading' || task.status === 'merging') {
            task.status = 'paused';
            if (task.activeXhrs) {
                task.activeXhrs.forEach(x => { try { x.abort(); } catch(e){} });
            }
            if (task.timer) { clearInterval(task.timer); task.timer = null; }
        }
    }
    uploadQueue = uploadQueue.filter(t => t.id !== taskId);
    saveQueueStorage();
    renderUploadQueue();
    isQueueProcessing = false;
    processQueue();
}
async function deleteFile(n){await fetch('/api/file/'+encodeURIComponent(n),{method:'DELETE'});toast('🗑️ 已删除 '+n);await refreshFiles()}
async function clearAll(){if(!confirm('确认清空所有文件和文字历史？'))return;await fetch('/api/files',{method:'DELETE'});await fetch('/api/text',{method:'DELETE'});toast('🗑️ 已清空');await refreshFiles()}
async function sendText(){const el=document.getElementById('textInput');const t=el.value.trim();if(!t)return;const f=new FormData();f.append('text',t);await fetch('/api/text',{method:'POST',body:f});el.value='';toast('✅ 文字已发送','success');await refreshFiles()}
async function clearText(){await fetch('/api/text',{method:'DELETE'});toast('🗑️ 历史已清空');await refreshFiles()}
async function showQrCode(){const r=await fetch('/api/qrcode');const d=await r.json();document.getElementById('qrImage').src=d.dataUrl;document.getElementById('qrUrl').textContent=d.url;document.getElementById('qrModal').classList.add('open')}
function closeQr(){document.getElementById('qrModal').classList.remove('open')}
function renderFiles(){const el=document.getElementById('fileList');document.getElementById('fileCount').textContent=files.length;if(!files.length){el.innerHTML='<div class="empty"><div class="empty-icon">📭</div><div>暂无文件</div></div>';return}el.innerHTML=files.map(f=>`<div class="file-item">${f.isImage?`<img class="file-thumb" src="/api/thumbnail/${encodeURIComponent(f.name)}" alt="" onerror="this.outerHTML='<span class=file-icon>${f.icon}</span>'">`:`<span class="file-icon">${f.icon}</span>`}<div class="file-info"><div class="file-name" title="${f.name}">${f.name}</div><div class="file-meta">${f.sizeText} · ${timeAgo(f.modified)}</div></div><div class="file-actions"><a class="btn btn-sm" href="${f.url}" download>⬇️ 下载</a><button class="btn btn-sm btn-ghost btn-danger" onclick="deleteFile('${f.name.replace(/'/g,"\\'")}')">✕</button></div></div>`).join('')}
function renderTextHistory(){const el=document.getElementById('textHistory');document.getElementById('textCount').textContent=textHistory.length;if(!textHistory.length){el.innerHTML='<div class="empty"><div class="empty-icon">📝</div><div>暂无记录</div></div>';return}el.innerHTML=[...textHistory].reverse().map(t=>`<div class="text-item" onclick="copyText(\`${t.text.replace(/`/g,'\\`').replace(/\\/g,'\\\\')}\`)"><div class="text-item-content">${esc(t.text)}</div><div class="text-item-time">${timeAgo(t.time)}</div><span class="text-item-copy">📋</span></div>`).join('')}
function setupDragDrop(){const z=document.getElementById('dropZone'),b=document.body;let dragCounter=0;b.addEventListener('dragover',ev=>ev.preventDefault());b.addEventListener('dragenter',ev=>ev.preventDefault());z.addEventListener('dragenter',e=>{e.preventDefault();e.stopPropagation();dragCounter++;z.classList.add('drag-over')});z.addEventListener('dragover',e=>{e.preventDefault();e.stopPropagation()});z.addEventListener('dragleave',e=>{e.stopPropagation();dragCounter--;if(dragCounter<=0){dragCounter=0;z.classList.remove('drag-over')}});z.addEventListener('drop',e=>{e.preventDefault();e.stopPropagation();dragCounter=0;z.classList.remove('drag-over');handleFiles(e.dataTransfer.files)})}
function connectWs(){const p=location.protocol==='https:'?'wss':'ws';const ws=new WebSocket(`${p}://${location.host}/ws`);ws.onmessage=e=>{const m=JSON.parse(e.data);if(m.type==='file_added'){files.unshift(m.file);renderFiles()}else if(m.type==='file_removed'){files=files.filter(f=>f.name!==m.name);renderFiles()}else if(m.type==='files_cleared'){files=[];renderFiles()}else if(m.type==='text_added'){textHistory.push({text:m.text,time:m.time});renderTextHistory()}else if(m.type==='text_cleared'){textHistory=[];renderTextHistory()}};ws.onclose=()=>setTimeout(connectWs,2000);ws.onerror=()=>ws.close()}
function copyText(t){if(navigator.clipboard&&window.isSecureContext){navigator.clipboard.writeText(t).then(()=>toast('📋 已复制','success')).catch(()=>fallbackCopy(t))}else{fallbackCopy(t)}}function fallbackCopy(t){const a=document.createElement('textarea');a.value=t;a.style.cssText='position:fixed;top:0;left:0;opacity:0';document.body.appendChild(a);a.focus();a.select();try{document.execCommand('copy');toast('📋 已复制','success')}catch(e){prompt('复制失败，请手动复制：',t)}document.body.removeChild(a)}
function toast(m,t=''){const c=document.getElementById('toastContainer'),e=document.createElement('div');e.className='toast '+t;e.textContent=m;c.appendChild(e);setTimeout(()=>e.remove(),3000)}
function timeAgo(d){const s=Math.floor((new Date()-new Date(d))/1000);if(s<60)return'刚刚';if(s<3600)return Math.floor(s/60)+' 分钟前';if(s<86400)return Math.floor(s/3600)+' 小时前';return new Date(d).toLocaleDateString('zh-CN')}
function esc(s){return s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')}
init()
</script>
</body>
</html>'''

# ─── API 路由 ──────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def index():
    return HTML_CONTENT

@app.get("/api/info", tags=["系统"], summary="服务器状态与完整信息")
async def server_info():
    files, total = [], 0
    for f in sorted(UPLOAD_DIR.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
        if f.is_file() and not f.name.startswith("part_"):
            s = f.stat()
            files.append({"name":f.name,"size":s.st_size,"sizeText":format_size(s.st_size),"icon":file_icon(f.name),"isImage":is_image(f.name),"modified":datetime.fromtimestamp(s.st_mtime).isoformat(),"url":f"/download/{f.name}"})
            total += s.st_size
    cleanup_expired()
    return {"ip":get_local_ip(),"files":files,"fileCount":len(files),"totalSize":format_size(total),"textHistory":load_history()}

@app.get("/api/status", tags=["系统"], summary="健康检查")
async def health_check():
    files = [f for f in UPLOAD_DIR.iterdir() if f.is_file() and not f.name.startswith("part_")]
    return {"status":"ok","timestamp":datetime.now().isoformat(),"fileCount":len(files),"totalSize":sum(f.stat().st_size for f in files),"historyCount":len(load_history())}

@app.get("/api/qrcode", tags=["系统"], summary="生成访问二维码")
async def get_qrcode():
    ip, port = get_local_ip(), int(os.environ.get("FT_PORT","9800"))
    url = f"http://{ip}:{port}"
    buf = io.BytesIO()
    qrcode.make(url, box_size=8, border=2).save(buf, format="PNG")
    return {"url":url, "dataUrl":f"data:image/png;base64,{base64.b64encode(buf.getvalue()).decode()}"}

@app.get("/api/llm", tags=["系统"], summary="LLM/API 接口说明", response_class=HTMLResponse)
async def llm_api_docs():
    ip, port = get_local_ip(), os.environ.get("FT_PORT","9800")
    b = f"http://{ip}:{port}"
    return f"""# 文件中转站 API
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
"""

@app.post("/api/upload", tags=["文件"], summary="上传文件")
async def upload_file(
    request: Request,
    filename: Optional[str] = Query(None),
    file: Optional[UploadFile] = File(None)
):
    raw_name = filename or (file.filename if file else "")
    if not raw_name:
        raise HTTPException(400, "未提供文件名")

    safe_name = sanitize_filename(raw_name)
    if not safe_name or safe_name in (".", ".."):
        raise HTTPException(400, "非法文件名")

    dest = UPLOAD_DIR / safe_name
    if dest.exists():
        stem, suffix = dest.stem, dest.suffix
        i = 1
        while dest.exists():
            dest = UPLOAD_DIR / f"{stem}({i}){suffix}"
            i += 1

    size = 0
    buffer = bytearray()
    BUFFER_LIMIT = 4 * 1024 * 1024
    try:
        async with aiofiles.open(dest, "wb") as f:
            if file is not None:
                while chunk := await file.read(1024 * 1024):
                    size += len(chunk)
                    if MAX_FILE_SIZE and size > MAX_FILE_SIZE:
                        raise HTTPException(413, "文件超出大小限制")
                    await f.write(chunk)
            else:
                async for chunk in request.stream():
                    buffer.extend(chunk)
                    if len(buffer) >= BUFFER_LIMIT:
                        size += len(buffer)
                        if MAX_FILE_SIZE and size > MAX_FILE_SIZE:
                            raise HTTPException(413, "文件超出大小限制")
                        await f.write(buffer)
                        buffer.clear()
                if buffer:
                    size += len(buffer)
                    if MAX_FILE_SIZE and size > MAX_FILE_SIZE:
                        raise HTTPException(413, "文件超出大小限制")
                    await f.write(buffer)
                    buffer.clear()
    except HTTPException:
        if dest.exists():
            dest.unlink()
        raise
    except Exception as e:
        if dest.exists():
            dest.unlink()
        raise HTTPException(500, f"保存文件失败: {str(e)}")
    finally:
        if file is not None:
            await file.close()

    file_meta = {
        "name": dest.name,
        "size": size,
        "sizeText": format_size(size),
        "icon": file_icon(dest.name),
        "isImage": is_image(dest.name),
        "modified": datetime.now().isoformat(),
        "url": f"/download/{dest.name}"
    }
    await broadcast_ws({"type": "file_added", "file": file_meta})
    return {"ok": True, "name": dest.name, "size": size}

@app.get("/download/{filename}", tags=["文件"], summary="下载文件")
async def download_file(filename: str):
    fp = get_safe_filepath(filename)
    if not fp or not fp.exists():
        raise HTTPException(404, "文件不存在")
    return FileResponse(fp, filename=fp.name, headers={"X-Content-Type-Options": "nosniff"})

@app.get("/api/thumbnail/{filename}", tags=["文件"], include_in_schema=False)
async def thumbnail(filename: str):
    fp = get_safe_filepath(filename)
    if not fp or not fp.exists() or not is_image(fp.name):
        raise HTTPException(404, "缩略图不存在")
    return FileResponse(fp, headers={"X-Content-Type-Options": "nosniff"})

@app.delete("/api/file/{filename}", tags=["文件"], summary="删除指定文件")
async def delete_file(filename: str):
    fp = get_safe_filepath(filename)
    if fp and fp.exists():
        fp.unlink()
        await broadcast_ws({"type": "file_removed", "name": fp.name})
        return {"ok": True, "deleted": fp.name}
    raise HTTPException(404, "文件不存在")

@app.delete("/api/files", tags=["文件"], summary="清空所有文件")
async def clear_files():
    n = 0
    for f in UPLOAD_DIR.iterdir():
        if f.is_file(): f.unlink(); n += 1
    await broadcast_ws({"type":"files_cleared"})
    return {"ok":True,"deletedCount":n}

@app.post("/api/text", tags=["文字"], summary="发送文字（表单）")
async def add_text(text: str = Form(...)):
    h = load_history()
    e = {"text":text,"time":datetime.now().isoformat()}
    h.append(e); save_history(h)
    await broadcast_ws({"type":"text_added",**e})
    return {"ok":True,**e}

@app.post("/api/text/json", tags=["文字"], summary="发送文字（JSON，推荐AI使用）")
async def add_text_json(body: dict = Body(..., examples=[{"text":"Hello"}])):
    text = body.get("text","").strip()
    if not text: raise HTTPException(400, "text 不能为空")
    h = load_history()
    e = {"text":text,"time":datetime.now().isoformat()}
    h.append(e); save_history(h)
    await broadcast_ws({"type":"text_added",**e})
    return {"ok":True,**e}

@app.get("/api/text/history", tags=["文字"], summary="获取文字历史")
async def get_text_history(limit: int = Query(50, ge=1, le=200), q: Optional[str] = Query(None)):
    h = load_history()
    if q: h = [x for x in h if q.lower() in x.get("text","").lower()]
    return {"history":h[-limit:],"total":len(h)}

@app.delete("/api/text", tags=["文字"], summary="清空文字历史")
async def clear_text():
    n = len(load_history()); save_history([])
    await broadcast_ws({"type":"text_cleared"})
    return {"ok":True,"deletedCount":n}

@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws.accept(); ws_clients.append(ws)
    try:
        while True: await ws.receive_text()
    except:
        if ws in ws_clients: ws_clients.remove(ws)

# ─── 启动 ──────────────────────────────────────────────────────────
if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="局域网文件中转站")
    parser.add_argument("--port", type=int, default=9800)
    parser.add_argument("--host", default="0.0.0.0")
    args = parser.parse_args()
    os.environ["FT_PORT"] = str(args.port)
    ip = get_local_ip()
    print(f"\n{'='*50}")
    print(f"  📁 文件中转站已启动")
    print(f"  🌐 http://{ip}:{args.port}")
    print(f"  🏠 http://localhost:{args.port}")
    print(f"  📖 API 文档: http://{ip}:{args.port}/docs")
    print(f"  🤖 LLM 文档: http://{ip}:{args.port}/api/llm")
    print(f"{'='*50}\n")
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
