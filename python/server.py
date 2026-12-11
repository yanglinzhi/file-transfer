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
import zipfile
import mimetypes
from pathlib import Path
from datetime import datetime
from typing import Optional

from fastapi import FastAPI, UploadFile, File, Form, HTTPException, WebSocket, Query, Body, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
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
LOCKED_FILE = BASE_DIR / "locked_files.json"
MAX_FILE_SIZE = None  # 不限制文件大小
MAX_HISTORY = 50
FILE_EXPIRE_HOURS = 24
MAX_PREVIEW_BYTES = 2 * 1024 * 1024
MAX_ZIP_ENTRY_PREVIEW_BYTES = 10 * 1024 * 1024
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

def load_locked_files() -> set[str]:
    if LOCKED_FILE.exists():
        try:
            data = json.loads(LOCKED_FILE.read_text("utf-8"))
            if isinstance(data, list):
                return set(str(x) for x in data)
        except Exception:
            pass
    return set()

def save_locked_files(locked: set[str]):
    try:
        LOCKED_FILE.write_text(json.dumps(sorted(locked), ensure_ascii=False, indent=2), "utf-8")
    except Exception:
        pass

def file_icon(name: str) -> str:
    ext = Path(name).suffix.lower()
    m = {".pdf":"📄",".doc":"📝",".docx":"📝",".xls":"📊",".xlsx":"📊",".csv":"📊",".ppt":"📽️",".pptx":"📽️",
         ".zip":"📦",".rar":"📦",".7z":"📦",".tar":"📦",".gz":"📦",
         ".mp3":"🎵",".wav":"🎵",".ogg":"🎵",".flac":"🎵",".aac":"🎵",".m4a":"🎵",".opus":"🎵",".wma":"🎵",
         ".mp4":"🎬",".avi":"🎬",".mkv":"🎬",".mov":"🎬",".webm":"🎬",".m4v":"🎬",".ogv":"🎬",
         ".jpg":"🖼️",".jpeg":"🖼️",".png":"🖼️",".gif":"🖼️",".webp":"🖼️",".bmp":"🖼️",".svg":"🖼️",".ico":"🖼️",
         ".txt":"📃",".md":"📝",".markdown":"📝",".json":"📃",".yaml":"📃",".yml":"📃",".xml":"📃",".log":"📃",
         ".py":"🐍",".js":"⚡",".ts":"⚡",".jsx":"⚡",".tsx":"⚡",".html":"🌐",".htm":"🌐",".css":"🎨",".scss":"🎨",
         ".rs":"🦀",".go":"🐹",".sql":"🗄️",".sh":"🐚",".exe":"⚙️",".apk":"📱"}
    return m.get(ext, "📎")

def is_image(name: str) -> bool:
    return Path(name).suffix.lower() in {".jpg",".jpeg",".png",".gif",".webp",".bmp",".svg",".ico"}

def get_preview_type(name: str) -> Optional[str]:
    ext = Path(name).suffix.lower()
    if ext in {".jpg",".jpeg",".png",".gif",".webp",".bmp",".svg",".ico"}:
        return "image"
    if ext in {".mp4",".webm",".ogv",".mov",".m4v",".mkv",".avi"}:
        return "video"
    if ext in {".mp3",".wav",".ogg",".flac",".aac",".m4a",".opus",".wma"}:
        return "audio"
    if ext in {".md",".markdown"}:
        return "markdown"
    if ext == ".pdf":
        return "pdf"
    if ext == ".zip":
        return "zip"
    if ext == ".json":
        return "json"
    if ext == ".csv":
        return "csv"
    if ext in {
        ".txt",".log",".py",".js",".ts",".jsx",".tsx",".html",".htm",".css",".scss",
        ".xml",".yaml",".yml",".sh",".bash",".ini",".conf",".cfg",".toml",".sql",
        ".rs",".go",".java",".c",".cpp",".h",".hpp",".env",".gitignore",".properties"
    }:
        return "text"
    return None

def cleanup_expired():
    now = time.time()
    locked = load_locked_files()
    for f in UPLOAD_DIR.iterdir():
        if f.is_file() and f.name not in locked and now - f.stat().st_mtime > FILE_EXPIRE_HOURS * 3600:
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
        "previewType": get_preview_type(dest.name),
        "locked": False,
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
.text-item-content{flex:1;font-size:14px;line-height:1.6;white-space:pre-wrap;word-break:break-all;max-height:100px;overflow:hidden;cursor:pointer}
.modal-box.text-modal{max-width:1000px;width:92%;text-align:left}
.text-modal-content{max-height:80vh;overflow-y:auto;white-space:pre-wrap;word-break:break-all;font-size:14px;line-height:1.7;padding:12px 16px;border:1px solid var(--border);border-radius:var(--radius-sm);background:var(--surface2);margin:12px 0 16px;user-select:text}
.text-modal-actions{display:flex;justify-content:flex-end;gap:8px}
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
.badge-lock{background:#fef3c7;color:#b45309;margin-left:6px}
.file-item.locked{border-color:#fcd34d;background:#fffdf5}
.file-item.locked:hover{border-color:#f59e0b;background:#fef9e7}
.btn-lock.active{background:#fef3c7;border-color:#f59e0b;color:#b45309}
.btn:disabled{opacity:.4;cursor:not-allowed;pointer-events:none}
.clickable-name{cursor:pointer}
.clickable-name:hover{color:var(--primary);text-decoration:underline}
.modal-box.preview-modal{max-width:980px;width:94%;max-height:90vh;padding:0;display:flex;flex-direction:column;text-align:left;overflow:hidden}
.preview-head{padding:14px 20px;border-bottom:1px solid var(--border);display:flex;align-items:center;justify-content:space-between;gap:12px;background:var(--surface2)}
.preview-title{font-size:15px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;display:flex;align-items:center;gap:8px;min-width:0}
.preview-body{padding:20px;overflow:auto;flex:1;min-height:180px}
.preview-toolbar{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:12px;flex-wrap:wrap}
.preview-code{background:#0f172a;color:#e2e8f0;padding:16px;border-radius:10px;font-family:"SFMono-Regular",Consolas,"Liberation Mono",Menlo,monospace;font-size:13px;line-height:1.6;overflow:auto;max-height:66vh;white-space:pre-wrap;word-break:break-word;margin:0;user-select:text}
.md-body{font-size:14px;line-height:1.75;color:var(--text);user-select:text}
.md-body h1,.md-body h2,.md-body h3,.md-body h4{margin:16px 0 8px;font-weight:700;line-height:1.35}
.md-body h1{font-size:22px;padding-bottom:6px;border-bottom:1px solid var(--border)}
.md-body h2{font-size:18px;padding-bottom:4px;border-bottom:1px solid var(--border)}
.md-body h3{font-size:16px}
.md-body p{margin:8px 0}
.md-body ul,.md-body ol{margin:8px 0;padding-left:24px}
.md-body li{margin:4px 0}
.md-body blockquote{margin:10px 0;padding:6px 14px;border-left:4px solid var(--primary);background:var(--surface2);color:var(--text2);border-radius:0 6px 6px 0}
.md-body code{background:var(--surface2);border:1px solid var(--border);padding:1px 5px;border-radius:4px;font-family:"SFMono-Regular",Consolas,monospace;font-size:12.5px}
.md-body pre{background:#0f172a;color:#e2e8f0;padding:14px;border-radius:8px;overflow:auto;margin:10px 0}
.md-body pre code{background:transparent;border:none;padding:0;color:inherit;font-size:13px}
.md-body table{width:100%;border-collapse:collapse;margin:10px 0;font-size:13px}
.md-body th,.md-body td{border:1px solid var(--border);padding:6px 10px;text-align:left}
.md-body th{background:var(--surface2);font-weight:600}
.md-body hr{border:none;border-top:1px solid var(--border);margin:14px 0}
.md-body a{color:var(--primary);text-decoration:underline}
.zip-summary{display:flex;gap:16px;flex-wrap:wrap;padding:10px 14px;background:var(--surface2);border:1px solid var(--border);border-radius:10px;font-size:13px;color:var(--text2);margin-bottom:12px}
.zip-filter{width:100%;padding:8px 12px;border:1px solid var(--border);border-radius:8px;font-size:13px;margin-bottom:10px;outline:none}
.zip-filter:focus{border-color:var(--primary)}
.zip-table{width:100%;border-collapse:collapse;font-size:13px}
.zip-table th,.zip-table td{padding:8px 10px;border-bottom:1px solid var(--border);text-align:left}
.zip-table th{background:var(--surface2);font-weight:600;position:sticky;top:0}
.zip-table tr:hover td{background:var(--surface2)}
.csv-wrap{overflow:auto;max-height:66vh;border:1px solid var(--border);border-radius:8px}
.csv-table{width:100%;border-collapse:collapse;font-size:12px}
.csv-table th,.csv-table td{padding:6px 10px;border-bottom:1px solid var(--border);border-right:1px solid var(--border);text-align:left;white-space:nowrap}
.csv-table th{background:var(--surface2);font-weight:600;position:sticky;top:0}
.audio-box{padding:28px 20px;background:var(--surface2);border:1px solid var(--border);border-radius:12px;text-align:center}
@media(max-width:600px){.main{padding:16px 12px 80px}.card-body{padding:16px}.header{padding:12px 16px}.drop-zone{padding:28px 16px}.file-item{padding:10px 12px}.file-actions{flex-wrap:wrap}}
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
<div class="modal-mask" id="textModal" onclick="if(event.target===this)closeTextDetail()">
  <div class="modal-box text-modal">
    <h3>📄 文字详情</h3>
    <div class="text-modal-content" id="textDetailContent"></div>
    <div class="text-modal-actions">
      <button class="btn" onclick="copyText(document.getElementById('textDetailContent').textContent)">📋 复制全文</button>
      <button class="btn btn-primary" onclick="closeTextDetail()">关闭</button>
    </div>
  </div>
</div>
<div class="modal-mask" id="previewModal" onclick="if(event.target===this)closePreview()">
  <div class="modal-box preview-modal">
    <div class="preview-head">
      <div class="preview-title" id="previewTitle">预览</div>
      <div style="display:flex;gap:8px;flex-shrink:0">
        <a class="btn btn-sm" id="previewDownloadBtn" href="#" download>⬇️ 下载</a>
        <button class="btn btn-sm btn-primary" onclick="closePreview()">关闭</button>
      </div>
    </div>
    <div class="preview-body" id="previewBody"></div>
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
function jsArg(s){return JSON.stringify(String(s)).replace(/</g,'\\u003c')}
async function deleteFile(n){
    const r=await fetch('/api/file/'+encodeURIComponent(n),{method:'DELETE'});
    if(!r.ok){
        const d=await r.json().catch(()=>({}));
        toast('❌ '+(d.detail||'删除失败'),'error');
        return;
    }
    toast('🗑️ 已删除 '+n);
    await refreshFiles();
}
async function toggleLock(n){
    const r=await fetch('/api/file/'+encodeURIComponent(n)+'/lock',{method:'POST'});
    if(!r.ok){
        const d=await r.json().catch(()=>({}));
        toast('❌ '+(d.detail||'操作失败'),'error');
        return;
    }
    const d=await r.json();
    const item=files.find(x=>x.name===n);
    if(item) item.locked=d.locked;
    renderFiles();
    toast(d.locked ? '🔒 已锁定 '+n+'（不会被自动清理或删除）' : '🔓 已解锁 '+n, 'success');
}
async function clearAll(){
    if(!confirm('确认清空所有未锁定的文件和文字历史？（已锁定的文件会保留）'))return;
    const r=await fetch('/api/files',{method:'DELETE'});
    await fetch('/api/text',{method:'DELETE'});
    const d=await r.json().catch(()=>({}));
    if(d.skippedLockedCount>0){
        toast(`🗑️ 已清空 ${d.deletedCount} 个文件，保留 ${d.skippedLockedCount} 个锁定文件`,'success');
    }else{
        toast('🗑️ 已清空');
    }
    await refreshFiles();
}
async function sendText(){const el=document.getElementById('textInput');const t=el.value.trim();if(!t)return;const f=new FormData();f.append('text',t);await fetch('/api/text',{method:'POST',body:f});el.value='';toast('✅ 文字已发送','success');await refreshFiles()}
async function clearText(){await fetch('/api/text',{method:'DELETE'});toast('🗑️ 历史已清空');await refreshFiles()}
async function showQrCode(){const r=await fetch('/api/qrcode');const d=await r.json();document.getElementById('qrImage').src=d.dataUrl;document.getElementById('qrUrl').textContent=d.url;document.getElementById('qrModal').classList.add('open')}
function closeQr(){document.getElementById('qrModal').classList.remove('open')}
function renderFiles(){
    const el=document.getElementById('fileList');
    document.getElementById('fileCount').textContent=files.length;
    if(!files.length){el.innerHTML='<div class="empty"><div class="empty-icon">📭</div><div>暂无文件</div></div>';return}
    el.innerHTML=files.map(f=>{
        const arg=jsArg(f.name).replace(/"/g,'&quot;');
        const canPreview=!!f.previewType;
        const lockBadge=f.locked?'<span class="badge badge-lock" title="已锁定，不会被自动删除">🔒 已锁定</span>':'';
        const thumb=f.isImage
            ?`<img class="file-thumb ${canPreview?'clickable-name':''}" src="/api/thumbnail/${encodeURIComponent(f.name)}" alt="" onclick="openPreview(${arg})" onerror="this.outerHTML='<span class=file-icon>${f.icon}</span>'">`
            :`<span class="file-icon">${f.icon}</span>`;
        const previewBtn=canPreview?`<button class="btn btn-sm" onclick="openPreview(${arg})">👁️ 预览</button>`:'';
        const lockBtn=`<button class="btn btn-sm btn-lock ${f.locked?'active':''}" onclick="toggleLock(${arg})" title="${f.locked?'点击解锁':'点击锁定，防止自动/误删除'}">${f.locked?'🔓 解锁':'🔒 锁定'}</button>`;
        const delBtn=`<button class="btn btn-sm btn-ghost btn-danger" ${f.locked?'disabled title="已锁定，请先解锁"':''} onclick="deleteFile(${arg})">✕</button>`;
        return `<div class="file-item ${f.locked?'locked':''}">${thumb}<div class="file-info"><div class="file-name ${canPreview?'clickable-name':''}" title="${esc(f.name)}" ${canPreview?`onclick="openPreview(${arg})"`:''}>${esc(f.name)}${lockBadge}</div><div class="file-meta">${f.sizeText} · ${timeAgo(f.modified)}</div></div><div class="file-actions">${previewBtn}${lockBtn}<a class="btn btn-sm" href="${f.url}" download>⬇️ 下载</a>${delBtn}</div></div>`;
    }).join('');
}

let currentZipState = null;
let currentPreviewText = '';
let currentPreviewMode = 'rendered';

function closePreview(){
    const m=document.getElementById('previewModal');
    const b=document.getElementById('previewBody');
    b.querySelectorAll('video,audio').forEach(el=>{try{el.pause();el.removeAttribute('src');el.load()}catch(e){}});
    b.innerHTML='';
    currentZipState=null;
    currentPreviewText='';
    m.classList.remove('open');
}

function renderMarkdown(md){
    let s = esc(String(md||'').replace(/\r\n/g,'\n'));
    const codeBlocks = [];
    s = s.replace(/```([a-zA-Z0-9_-]*)\n([\s\S]*?)```/g, (_, lang, code) => {
        const idx = codeBlocks.length;
        codeBlocks.push(`<pre><code>${code.replace(/\n$/,'')}</code></pre>`);
        return `\n@@CODEBLOCK_${idx}@@\n`;
    });
    const lines = s.split('\n');
    const out = [];
    let inUl = false, inOl = false, inTable = false;
    const closeLists = () => {
        if(inUl){out.push('</ul>');inUl=false;}
        if(inOl){out.push('</ol>');inOl=false;}
        if(inTable){out.push('</tbody></table>');inTable=false;}
    };
    const inline = (t) => t
        .replace(/`([^`\n]+)`/g, '<code>$1</code>')
        .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
        .replace(/\*([^*\n]+)\*/g, '<em>$1</em>')
        .replace(/~~([^~]+)~~/g, '<del>$1</del>')
        .replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');

    for(let i=0;i<lines.length;i++){
        const line = lines[i];
        const cbMatch = line.trim().match(/^@@CODEBLOCK_(\d+)@@$/);
        if(cbMatch){
            closeLists();
            out.push(codeBlocks[Number(cbMatch[1])]);
            continue;
        }
        if(/^\s*([-*_])\1{2,}\s*$/.test(line)){
            closeLists();out.push('<hr>');continue;
        }
        const hMatch = line.match(/^(#{1,4})\s+(.+)$/);
        if(hMatch){
            closeLists();
            const lvl = hMatch[1].length;
            out.push(`<h${lvl}>${inline(hMatch[2])}</h${lvl}>`);
            continue;
        }
        const bqMatch = line.match(/^&gt;\s?(.*)$/);
        if(bqMatch){
            closeLists();
            out.push(`<blockquote>${inline(bqMatch[1])}</blockquote>`);
            continue;
        }
        if(line.includes('|') && i+1<lines.length && /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$/.test(lines[i+1])){
            closeLists();
            const parseRow = r => r.trim().replace(/^\||\|$/g,'').split('|').map(c=>c.trim());
            const headers = parseRow(line);
            out.push('<table><thead><tr>'+headers.map(h=>`<th>${inline(h)}</th>`).join('')+'</tr></thead><tbody>');
            inTable = true;
            i++;
            continue;
        }
        if(inTable){
            if(line.includes('|') && line.trim()!==''){
                const cells = line.trim().replace(/^\||\|$/g,'').split('|').map(c=>c.trim());
                out.push('<tr>'+cells.map(c=>`<td>${inline(c)}</td>`).join('')+'</tr>');
                continue;
            }else{
                out.push('</tbody></table>');inTable=false;
            }
        }
        const ulMatch = line.match(/^\s*[-*+]\s+(.+)$/);
        if(ulMatch){
            if(inOl){out.push('</ol>');inOl=false;}
            if(!inUl){out.push('<ul>');inUl=true;}
            out.push(`<li>${inline(ulMatch[1])}</li>`);
            continue;
        }
        const olMatch = line.match(/^\s*\d+\.\s+(.+)$/);
        if(olMatch){
            if(inUl){out.push('</ul>');inUl=false;}
            if(!inOl){out.push('<ol>');inOl=true;}
            out.push(`<li>${inline(olMatch[1])}</li>`);
            continue;
        }
        closeLists();
        if(line.trim()===''){
            continue;
        }
        out.push(`<p>${inline(line)}</p>`);
    }
    closeLists();
    return out.join('\n');
}

function parseCsvRows(text){
    const rows = [];
    let row = [], cell = '', inQuotes = false;
    const s = String(text||'').replace(/\r\n/g,'\n');
    for(let i=0;i<s.length;i++){
        const ch = s[i];
        if(inQuotes){
            if(ch==='"' && s[i+1]==='"'){ cell+='"'; i++; }
            else if(ch==='"'){ inQuotes=false; }
            else { cell+=ch; }
        }else{
            if(ch==='"'){ inQuotes=true; }
            else if(ch===','){ row.push(cell); cell=''; }
            else if(ch==='\n'){ row.push(cell); rows.push(row); row=[]; cell=''; }
            else { cell+=ch; }
        }
    }
    if(cell.length>0 || row.length>0){ row.push(cell); rows.push(row); }
    return rows.filter(r=>r.some(c=>c.trim()!==''));
}

function renderTextPreviewBody(data, backBtnHtml=''){
    const body = document.getElementById('previewBody');
    currentPreviewText = data.content || '';
    const truncBanner = data.truncated ? `<span class="badge" style="background:#fef3c7;color:#92400e">⚠️ 文件较大，仅显示前 2MB</span>` : '';
    if(data.previewType === 'markdown'){
        currentPreviewMode = 'rendered';
        body.innerHTML = `
            <div class="preview-toolbar">
                <div style="display:flex;gap:6px;align-items:center">
                    ${backBtnHtml}
                    <button class="btn btn-sm btn-primary" id="mdTabRender" onclick="switchMdMode('rendered')">📖 渲染预览</button>
                    <button class="btn btn-sm" id="mdTabRaw" onclick="switchMdMode('raw')">📝 源码</button>
                    ${truncBanner}
                </div>
                <button class="btn btn-sm" onclick="copyText(currentPreviewText)">📋 复制内容</button>
            </div>
            <div id="mdPreviewContent" class="md-body">${renderMarkdown(currentPreviewText)}</div>`;
        return;
    }
    if(data.previewType === 'csv'){
        const rows = parseCsvRows(currentPreviewText);
        const maxRows = 500;
        const shown = rows.slice(0, maxRows);
        let tableHtml = '<div class="empty">空 CSV 文件</div>';
        if(shown.length > 0){
            const head = shown[0];
            const rest = shown.slice(1);
            tableHtml = `<div class="csv-wrap"><table class="csv-table"><thead><tr>${head.map(c=>`<th>${esc(c)}</th>`).join('')}</tr></thead><tbody>${rest.map(r=>`<tr>${r.map(c=>`<td>${esc(c)}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`;
        }
        body.innerHTML = `
            <div class="preview-toolbar">
                <div style="display:flex;gap:6px;align-items:center">
                    ${backBtnHtml}
                    <span class="badge">共 ${rows.length} 行${rows.length>maxRows?'（仅显示前 500 行）':''}</span>
                    ${truncBanner}
                </div>
                <button class="btn btn-sm" onclick="copyText(currentPreviewText)">📋 复制内容</button>
            </div>
            ${tableHtml}`;
        return;
    }
    let displayText = currentPreviewText;
    if(data.previewType === 'json'){
        try{ displayText = JSON.stringify(JSON.parse(currentPreviewText), null, 2); currentPreviewText = displayText; }catch(e){}
    }
    body.innerHTML = `
        <div class="preview-toolbar">
            <div style="display:flex;gap:6px;align-items:center">${backBtnHtml}${truncBanner}</div>
            <button class="btn btn-sm" onclick="copyText(currentPreviewText)">📋 复制内容</button>
        </div>
        <pre class="preview-code"><code>${esc(displayText)}</code></pre>`;
}

function switchMdMode(mode){
    const el = document.getElementById('mdPreviewContent');
    const b1 = document.getElementById('mdTabRender');
    const b2 = document.getElementById('mdTabRaw');
    if(!el) return;
    if(mode==='rendered'){
        el.className='md-body';
        el.innerHTML=renderMarkdown(currentPreviewText);
        b1.classList.add('btn-primary'); b2.classList.remove('btn-primary');
    }else{
        el.className='';
        el.innerHTML=`<pre class="preview-code"><code>${esc(currentPreviewText)}</code></pre>`;
        b2.classList.add('btn-primary'); b1.classList.remove('btn-primary');
    }
}

function renderZipView(filterText=''){
    if(!currentZipState) return;
    const body = document.getElementById('previewBody');
    const z = currentZipState;
    const q = filterText.trim().toLowerCase();
    const list = q ? z.entries.filter(e => e.name.toLowerCase().includes(q)) : z.entries;
    const rowsHtml = list.map(e => {
        const icon = e.isDir ? '📁' : fileIcon(e.name);
        const canSubPreview = !e.isDir && e.previewType && ['text','markdown','json','csv','image'].includes(e.previewType);
        const action = canSubPreview
            ? `<button class="btn btn-sm" onclick="openZipEntry(${jsArg(z.name).replace(/"/g,'&quot;')},${jsArg(e.rawName).replace(/"/g,'&quot;')},${jsArg(e.previewType).replace(/"/g,'&quot;')})">👁️ 查看</button>`
            : '';
        return `<tr>
            <td style="word-break:break-all">${icon} ${esc(e.name)}</td>
            <td style="white-space:nowrap;color:var(--text2)">${e.isDir?'-':e.sizeText}</td>
            <td style="white-space:nowrap;color:var(--text3)">${e.modified}</td>
            <td style="white-space:nowrap">${action}</td>
        </tr>`;
    }).join('');
    body.innerHTML = `
        <div class="zip-summary">
            <span>📦 文件: <strong>${z.totalFiles}</strong></span>
            <span>📁 目录: <strong>${z.totalDirs}</strong></span>
            <span>📏 解压后: <strong>${z.totalSizeText}</strong></span>
            <span>🗜️ 压缩后: <strong>${z.totalCompressText}</strong></span>
            ${z.truncated?'<span class="badge" style="background:#fef3c7;color:#92400e">仅显示前 2000 项</span>':''}
        </div>
        <input class="zip-filter" id="zipFilterInput" type="text" value="${esc(filterText)}" placeholder="🔍 搜索压缩包内的文件名..." oninput="filterZipEntries(this.value)">
        <div style="overflow:auto;max-height:56vh;border:1px solid var(--border);border-radius:8px">
            <table class="zip-table">
                <thead><tr><th>路径</th><th>大小</th><th>修改时间</th><th>操作</th></tr></thead>
                <tbody id="zipTableBody">${rowsHtml || '<tr><td colspan="4" style="text-align:center;color:var(--text3);padding:20px">无匹配项</td></tr>'}</tbody>
            </table>
        </div>`;
}

function filterZipEntries(val){
    if(!currentZipState) return;
    const z = currentZipState;
    const q = val.trim().toLowerCase();
    const list = q ? z.entries.filter(e => e.name.toLowerCase().includes(q)) : z.entries;
    const tbody = document.getElementById('zipTableBody');
    if(!tbody) return;
    tbody.innerHTML = list.map(e => {
        const icon = e.isDir ? '📁' : fileIcon(e.name);
        const canSubPreview = !e.isDir && e.previewType && ['text','markdown','json','csv','image'].includes(e.previewType);
        const action = canSubPreview
            ? `<button class="btn btn-sm" onclick="openZipEntry(${jsArg(z.name).replace(/"/g,'&quot;')},${jsArg(e.rawName).replace(/"/g,'&quot;')},${jsArg(e.previewType).replace(/"/g,'&quot;')})">👁️ 查看</button>`
            : '';
        return `<tr>
            <td style="word-break:break-all">${icon} ${esc(e.name)}</td>
            <td style="white-space:nowrap;color:var(--text2)">${e.isDir?'-':e.sizeText}</td>
            <td style="white-space:nowrap;color:var(--text3)">${e.modified}</td>
            <td style="white-space:nowrap">${action}</td>
        </tr>`;
    }).join('') || '<tr><td colspan="4" style="text-align:center;color:var(--text3);padding:20px">无匹配项</td></tr>';
}

async function openZipEntry(zipName, rawPath, previewType){
    const body = document.getElementById('previewBody');
    const backBtn = `<button class="btn btn-sm" onclick="renderZipView()">← 返回压缩包列表</button>`;
    if(previewType === 'image'){
        const imgUrl = `/api/preview/zip/${encodeURIComponent(zipName)}/entry?path=${encodeURIComponent(rawPath)}&raw=1`;
        body.innerHTML = `<div class="preview-toolbar">${backBtn}<span style="font-size:13px;color:var(--text2)">${esc(rawPath)}</span></div><div style="text-align:center"><img src="${imgUrl}" style="max-width:100%;max-height:66vh;object-fit:contain;border-radius:8px"></div>`;
        return;
    }
    body.innerHTML = '<div class="empty">⏳ 正在读取压缩包内文件...</div>';
    try{
        const r = await fetch(`/api/preview/zip/${encodeURIComponent(zipName)}/entry?path=${encodeURIComponent(rawPath)}`);
        if(!r.ok){
            const d = await r.json().catch(()=>({}));
            throw new Error(d.detail || '读取失败');
        }
        const data = await r.json();
        renderTextPreviewBody(data, backBtn);
    }catch(err){
        body.innerHTML = `<div class="preview-toolbar">${backBtn}</div><div class="empty">❌ ${esc(err.message)}</div>`;
    }
}

async function openPreview(name){
    const f = files.find(x => x.name === name);
    if(!f || !f.previewType){ toast('该文件类型暂不支持在线预览','error'); return; }
    const modal = document.getElementById('previewModal');
    const title = document.getElementById('previewTitle');
    const body = document.getElementById('previewBody');
    const dl = document.getElementById('previewDownloadBtn');
    title.innerHTML = `<span>${f.icon}</span><span style="overflow:hidden;text-overflow:ellipsis">${esc(f.name)}</span><span class="badge">${f.sizeText}</span>`;
    dl.href = f.url;
    dl.setAttribute('download', f.name);
    body.innerHTML = '<div class="empty">⏳ 正在加载预览...</div>';
    modal.classList.add('open');

    const rawUrl = `/api/preview/raw/${encodeURIComponent(f.name)}`;
    try{
        if(f.previewType === 'image'){
            body.innerHTML = `<div style="text-align:center"><img src="${rawUrl}" alt="${esc(f.name)}" style="max-width:100%;max-height:72vh;object-fit:contain;border-radius:8px"></div>`;
        }else if(f.previewType === 'video'){
            body.innerHTML = `<video controls autoplay playsinline style="width:100%;max-height:72vh;border-radius:8px;background:#000" src="${rawUrl}">您的浏览器不支持该视频格式，请点击右上角下载查看</video>`;
        }else if(f.previewType === 'audio'){
            body.innerHTML = `<div class="audio-box"><div style="font-size:48px;margin-bottom:10px">🎵</div><div style="font-weight:600;margin-bottom:16px;word-break:break-all">${esc(f.name)}</div><audio controls autoplay style="width:100%" src="${rawUrl}"></audio></div>`;
        }else if(f.previewType === 'pdf'){
            body.innerHTML = `<iframe src="${rawUrl}" style="width:100%;height:72vh;border:1px solid var(--border);border-radius:8px"></iframe>`;
        }else if(f.previewType === 'zip'){
            const r = await fetch(`/api/preview/zip/${encodeURIComponent(f.name)}`);
            if(!r.ok){ const d=await r.json().catch(()=>({})); throw new Error(d.detail||'读取压缩包失败'); }
            currentZipState = await r.json();
            renderZipView();
        }else{
            const r = await fetch(`/api/preview/text/${encodeURIComponent(f.name)}`);
            if(!r.ok){ const d=await r.json().catch(()=>({})); throw new Error(d.detail||'读取文件失败'); }
            const data = await r.json();
            renderTextPreviewBody(data);
        }
    }catch(err){
        body.innerHTML = `<div class="empty">❌ ${esc(err.message || '预览加载失败')}</div>`;
    }
}
document.addEventListener('keydown', e => {
    if(e.key === 'Escape'){
        closePreview(); closeTextDetail(); closeQr();
    }
});
function renderTextHistory(){const el=document.getElementById('textHistory');document.getElementById('textCount').textContent=textHistory.length;if(!textHistory.length){el.innerHTML='<div class="empty"><div class="empty-icon">📝</div><div>暂无记录</div></div>';return}el.innerHTML=[...textHistory].reverse().map((t,i)=>`<div class="text-item" onclick="showTextDetail(${i})"><div class="text-item-content">${esc(t.text)}</div><div class="text-item-time">${timeAgo(t.time)}</div><div class="text-item-copy">查看</div></div>`).join('')}
function showTextDetail(i){const t=[...textHistory].reverse()[i];if(!t)return;document.getElementById('textDetailContent').textContent=t.text;document.getElementById('textModal').classList.add('open')}
function closeTextDetail(){document.getElementById('textModal').classList.remove('open')}
function setupDragDrop(){const z=document.getElementById('dropZone'),b=document.body;let dragCounter=0;b.addEventListener('dragover',ev=>ev.preventDefault());b.addEventListener('dragenter',ev=>ev.preventDefault());z.addEventListener('dragenter',e=>{e.preventDefault();e.stopPropagation();dragCounter++;z.classList.add('drag-over')});z.addEventListener('dragover',e=>{e.preventDefault();e.stopPropagation()});z.addEventListener('dragleave',e=>{e.stopPropagation();dragCounter--;if(dragCounter<=0){dragCounter=0;z.classList.remove('drag-over')}});z.addEventListener('drop',e=>{e.preventDefault();e.stopPropagation();dragCounter=0;z.classList.remove('drag-over');handleFiles(e.dataTransfer.files)})}
function connectWs(){const p=location.protocol==='https:'?'wss':'ws';const ws=new WebSocket(`${p}://${location.host}/ws`);ws.onmessage=e=>{const m=JSON.parse(e.data);if(m.type==='file_added'){files.unshift(m.file);renderFiles()}else if(m.type==='file_removed'){files=files.filter(f=>f.name!==m.name);renderFiles()}else if(m.type==='file_lock_changed'){const item=files.find(f=>f.name===m.name);if(item){item.locked=m.locked;renderFiles()}}else if(m.type==='files_cleared'){if(m.keptLocked){refreshFiles()}else{files=[];renderFiles()}}else if(m.type==='text_added'){textHistory.push({text:m.text,time:m.time});renderTextHistory()}else if(m.type==='text_cleared'){textHistory=[];renderTextHistory()}};ws.onclose=()=>setTimeout(connectWs,2000);ws.onerror=()=>ws.close()}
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
    cleanup_expired()
    locked = load_locked_files()
    files, total = [], 0
    for f in sorted(UPLOAD_DIR.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
        if f.is_file() and not f.name.startswith("part_"):
            s = f.stat()
            files.append({
                "name": f.name,
                "size": s.st_size,
                "sizeText": format_size(s.st_size),
                "icon": file_icon(f.name),
                "isImage": is_image(f.name),
                "previewType": get_preview_type(f.name),
                "locked": f.name in locked,
                "modified": datetime.fromtimestamp(s.st_mtime).isoformat(),
                "url": f"/download/{f.name}",
            })
            total += s.st_size
    return {"ip":get_local_ip(),"files":files,"fileCount":len(files),"totalSize":format_size(total),"expireHours":FILE_EXPIRE_HOURS,"textHistory":load_history()}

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
        "previewType": get_preview_type(dest.name),
        "locked": False,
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

@app.get("/api/preview/raw/{filename}", tags=["文件"], summary="在线预览原始文件流(支持Range)")
async def preview_raw(filename: str):
    fp = get_safe_filepath(filename)
    if not fp or not fp.exists():
        raise HTTPException(404, "文件不存在")
    ext = fp.suffix.lower()
    headers = {"X-Content-Type-Options": "nosniff"}
    if ext in {".html", ".htm"}:
        return FileResponse(fp, media_type="text/plain; charset=utf-8", content_disposition_type="inline", headers=headers)
    return FileResponse(fp, content_disposition_type="inline", headers=headers)

def _decode_text_bytes(raw: bytes) -> str:
    for enc in ("utf-8", "gb18030", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")

def _decode_zip_filename(info: zipfile.ZipInfo) -> str:
    if info.flag_bits & 0x800:
        return info.filename
    try:
        return info.filename.encode("cp437").decode("gbk")
    except Exception:
        return info.filename

@app.get("/api/preview/text/{filename}", tags=["文件"], summary="在线预览文本/Markdown/JSON/CSV")
async def preview_text(filename: str):
    fp = get_safe_filepath(filename)
    if not fp or not fp.exists():
        raise HTTPException(404, "文件不存在")
    total_size = fp.stat().st_size
    async with aiofiles.open(fp, "rb") as f:
        raw = await f.read(MAX_PREVIEW_BYTES)
    return {
        "name": fp.name,
        "size": total_size,
        "truncated": total_size > MAX_PREVIEW_BYTES,
        "previewType": get_preview_type(fp.name) or "text",
        "content": _decode_text_bytes(raw),
    }

@app.get("/api/preview/zip/{filename}", tags=["文件"], summary="在线查看ZIP压缩包目录")
async def preview_zip(filename: str):
    fp = get_safe_filepath(filename)
    if not fp or not fp.exists():
        raise HTTPException(404, "文件不存在")
    if fp.suffix.lower() != ".zip" or not zipfile.is_zipfile(fp):
        raise HTTPException(400, "不是有效的 ZIP 压缩包")
    def read_zip():
        entries = []
        total_files = 0
        total_dirs = 0
        total_size = 0
        total_compress = 0
        max_entries = 2000
        with zipfile.ZipFile(fp, "r") as zf:
            infos = zf.infolist()
            for idx, info in enumerate(infos):
                is_dir = info.is_dir()
                if is_dir:
                    total_dirs += 1
                else:
                    total_files += 1
                    total_size += info.file_size
                    total_compress += info.compress_size
                if idx < max_entries:
                    dt = info.date_time
                    mod_str = f"{dt[0]:04d}-{dt[1]:02d}-{dt[2]:02d} {dt[3]:02d}:{dt[4]:02d}"
                    name = _decode_zip_filename(info)
                    entries.append({
                        "name": name,
                        "rawName": info.filename,
                        "isDir": is_dir,
                        "size": info.file_size,
                        "sizeText": format_size(info.file_size),
                        "compressSize": info.compress_size,
                        "modified": mod_str,
                        "previewType": None if is_dir else get_preview_type(name),
                    })
            return {
                "name": fp.name,
                "entries": entries,
                "totalFiles": total_files,
                "totalDirs": total_dirs,
                "totalSize": total_size,
                "totalSizeText": format_size(total_size),
                "totalCompressSize": total_compress,
                "totalCompressText": format_size(total_compress),
                "truncated": len(infos) > max_entries,
            }
    try:
        return await asyncio.to_thread(read_zip)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, f"读取 ZIP 失败: {str(e)}")

@app.get("/api/preview/zip/{filename}/entry", tags=["文件"], summary="在线预览ZIP压缩包内单个文件")
async def preview_zip_entry(filename: str, path: str = Query(...), raw: int = Query(0)):
    fp = get_safe_filepath(filename)
    if not fp or not fp.exists():
        raise HTTPException(404, "文件不存在")
    if fp.suffix.lower() != ".zip" or not zipfile.is_zipfile(fp):
        raise HTTPException(400, "不是有效的 ZIP 压缩包")
    def read_entry():
        with zipfile.ZipFile(fp, "r") as zf:
            target_info = None
            for info in zf.infolist():
                if info.filename == path or _decode_zip_filename(info) == path:
                    target_info = info
                    break
            if not target_info:
                raise HTTPException(404, "压缩包内未找到该文件")
            if target_info.is_dir():
                raise HTTPException(400, "不支持预览文件夹")
            if target_info.file_size > MAX_ZIP_ENTRY_PREVIEW_BYTES:
                raise HTTPException(413, "压缩包内单文件超过 10MB，请下载后查看")
            data = zf.read(target_info.filename)
            decoded_name = _decode_zip_filename(target_info)
            return decoded_name, data
    decoded_name, data = await asyncio.to_thread(read_entry)
    if raw:
        mime, _ = mimetypes.guess_type(decoded_name)
        if not mime or mime == "text/html":
            mime = "application/octet-stream"
        return Response(content=data, media_type=mime, headers={"X-Content-Type-Options": "nosniff"})
    truncated = len(data) > MAX_PREVIEW_BYTES
    return {
        "name": decoded_name,
        "size": len(data),
        "truncated": truncated,
        "previewType": get_preview_type(decoded_name) or "text",
        "content": _decode_text_bytes(data[:MAX_PREVIEW_BYTES]),
    }

@app.post("/api/file/{filename}/lock", tags=["文件"], summary="锁定或解锁文件（防止自动/误删除）")
async def toggle_file_lock(filename: str, body: Optional[dict] = Body(None)):
    fp = get_safe_filepath(filename)
    if not fp or not fp.exists():
        raise HTTPException(404, "文件不存在")
    locked = load_locked_files()
    if body is not None and "locked" in body and body["locked"] is not None:
        new_state = bool(body["locked"])
    else:
        new_state = fp.name not in locked
    if new_state:
        locked.add(fp.name)
    else:
        locked.discard(fp.name)
    save_locked_files(locked)
    await broadcast_ws({"type": "file_lock_changed", "name": fp.name, "locked": new_state})
    return {"ok": True, "name": fp.name, "locked": new_state}

@app.delete("/api/file/{filename}", tags=["文件"], summary="删除指定文件")
async def delete_file(filename: str):
    fp = get_safe_filepath(filename)
    if fp and fp.exists():
        if fp.name in load_locked_files():
            raise HTTPException(403, "文件已锁定，无法删除，请先解锁")
        fp.unlink()
        await broadcast_ws({"type": "file_removed", "name": fp.name})
        return {"ok": True, "deleted": fp.name}
    raise HTTPException(404, "文件不存在")

@app.delete("/api/files", tags=["文件"], summary="清空未锁定的文件")
async def clear_files():
    locked = load_locked_files()
    n = 0
    skipped = 0
    for f in UPLOAD_DIR.iterdir():
        if f.is_file():
            if f.name in locked:
                skipped += 1
                continue
            f.unlink()
            n += 1
    await broadcast_ws({"type": "files_cleared", "keptLocked": skipped > 0})
    return {"ok": True, "deletedCount": n, "skippedLockedCount": skipped}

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
