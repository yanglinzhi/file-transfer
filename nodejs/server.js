#!/usr/bin/env node
/**
 * 局域网文件中转站 — Node.js 单文件版（前端内嵌）
 * 用法: node server.js [--port 9800]
 */

const express = require('express');
const http = require('http');
const os = require('os');
const { WebSocketServer } = require('ws');
const multer = require('multer');
const QRCode = require('qrcode');
const path = require('path');
const fs = require('fs');
const dgram = require('dgram');
const { URL } = require('url');

// ─── 配置 ──────────────────────────────────────────────────────────
const BASE_DIR = __dirname;
const UPLOAD_DIR = path.join(BASE_DIR, 'uploads');
const HISTORY_FILE = path.join(BASE_DIR, 'history.json');
const MAX_HISTORY = 50;
const FILE_EXPIRE_HOURS = 24;

// 确保 uploads 目录存在
if (!fs.existsSync(UPLOAD_DIR)) {
  fs.mkdirSync(UPLOAD_DIR, { recursive: true });
}

// 解析命令行参数
const args = process.argv.slice(2);
let port = parseInt(process.env.PORT, 10) || 9800;
for (let i = 0; i < args.length; i++) {
  if (args[i] === '--port' && args[i + 1]) {
    port = parseInt(args[i + 1], 10);
    break;
  }
}

// ─── 工具函数 ──────────────────────────────────────────────────────
function getLocalIP() {
  try {
    const interfaces = os.networkInterfaces();
    for (const name of Object.keys(interfaces)) {
      for (const iface of interfaces[name]) {
        if (iface.family === 'IPv4' && !iface.internal) return iface.address;
      }
    }
    return '127.0.0.1';
  } catch { return '127.0.0.1'; }
}

function loadHistory() {
  try {
    if (fs.existsSync(HISTORY_FILE)) {
      return JSON.parse(fs.readFileSync(HISTORY_FILE, 'utf-8'));
    }
  } catch {}
  return [];
}

function saveHistory(items) {
  const data = items.slice(-MAX_HISTORY);
  fs.writeFileSync(HISTORY_FILE, JSON.stringify(data, null, 2), 'utf-8');
}

function formatSize(size) {
  const units = ['B', 'KB', 'MB', 'GB'];
  for (const u of units) {
    if (size < 1024) return `${size.toFixed(1)} ${u}`;
    size /= 1024;
  }
  return `${size.toFixed(1)} TB`;
}

function fileIcon(name) {
  const ext = path.extname(name).toLowerCase();
  const map = {
    '.pdf': '📄', '.doc': '📝', '.docx': '📝', '.xls': '📊', '.xlsx': '📊',
    '.ppt': '📽️', '.pptx': '📽️', '.zip': '📦', '.rar': '📦', '.7z': '📦',
    '.tar': '📦', '.gz': '📦', '.mp3': '🎵', '.wav': '🎵', '.mp4': '🎬',
    '.avi': '🎬', '.mkv': '🎬', '.mov': '🎬', '.jpg': '🖼️', '.jpeg': '🖼️',
    '.png': '🖼️', '.gif': '🖼️', '.webp': '🖼️', '.txt': '📃', '.md': '📃',
    '.json': '📃', '.py': '🐍', '.js': '⚡', '.ts': '⚡', '.html': '🌐',
    '.css': '🎨', '.exe': '⚙️', '.apk': '📱'
  };
  return map[ext] || '📎';
}

function isImage(name) {
  const ext = path.extname(name).toLowerCase();
  return ['.jpg', '.jpeg', '.png', '.gif', '.webp', '.bmp'].includes(ext);
}

function cleanupExpired() {
  try {
    const now = Date.now();
    const entries = fs.readdirSync(UPLOAD_DIR);
    for (const name of entries) {
      if (name === 'chunks') continue;
      const fp = path.join(UPLOAD_DIR, name);
      const stat = fs.statSync(fp);
      if (stat.isFile() && now - stat.mtimeMs > FILE_EXPIRE_HOURS * 3600 * 1000) {
        fs.unlinkSync(fp);
      }
    }
    const CHUNK_DIR = path.join(UPLOAD_DIR, 'chunks');
    if (fs.existsSync(CHUNK_DIR)) {
      const chunks = fs.readdirSync(CHUNK_DIR);
      for (const name of chunks) {
        const cp = path.join(CHUNK_DIR, name);
        const stat = fs.statSync(cp);
        if (stat.isFile() && now - stat.mtimeMs > FILE_EXPIRE_HOURS * 3600 * 1000) {
          fs.unlinkSync(cp);
        }
      }
    }
  } catch {}
}

function getFileInfo(name) {
  if (name === 'chunks' || name.startsWith('part_')) return null;
  const fp = path.join(UPLOAD_DIR, name);
  try {
    const stat = fs.statSync(fp);
    if (!stat.isFile()) return null;
    return {
      name,
      size: stat.size,
      sizeText: formatSize(stat.size),
      icon: fileIcon(name),
      isImage: isImage(name),
      modified: new Date(stat.mtimeMs).toISOString(),
      url: `/download/${encodeURIComponent(name)}`
    };
  } catch {
    return null;
  }
}

// 处理重复文件名
function getUniquePath(filePath) {
  if (!fs.existsSync(filePath)) return filePath;
  const dir = path.dirname(filePath);
  const ext = path.extname(filePath);
  const stem = path.basename(filePath, ext);
  let i = 1;
  let newPath;
  do {
    newPath = path.join(dir, `${stem}(${i})${ext}`);
    i++;
  } while (fs.existsSync(newPath));
  return newPath;
}

// ─── WebSocket 广播 ────────────────────────────────────────────────
const wsClients = new Set();

function broadcast(msg) {
  const data = JSON.stringify(msg);
  for (const ws of wsClients) {
    try {
      ws.send(data);
    } catch {
      wsClients.delete(ws);
    }
  }
}

// ─── Express + HTTP Server ─────────────────────────────────────────
const app = express();
app.use(express.json());
app.use(express.urlencoded({ extended: true }));

// multer 配置（存到 uploads/）
const storage = multer.diskStorage({
  destination: (req, file, cb) => cb(null, UPLOAD_DIR),
  filename: (req, file, cb) => {
    const originalName = Buffer.from(file.originalname, 'latin1').toString('utf8');
    const uniquePath = getUniquePath(path.join(UPLOAD_DIR, originalName));
    cb(null, path.basename(uniquePath));
  }
});
const upload = multer({
  storage
});

// ─── 内嵌前端 HTML ────────────────────────────────────────────────
const HTML_CONTENT = fs.readFileSync(path.join(__dirname, 'index.html'), 'utf-8');

// ─── API 路由 ──────────────────────────────────────────────────────

// GET / → 前端页面
app.get('/', (req, res) => {
  res.type('html').send(HTML_CONTENT);
});

// GET /api/info → 服务器状态 + 文件列表 + 文字历史
app.get('/api/info', (req, res) => {
  cleanupExpired();
  try {
    const entries = fs.readdirSync(UPLOAD_DIR);
    const files = [];
    let totalSize = 0;
    for (const name of entries) {
      const info = getFileInfo(name);
      if (info) {
        files.push(info);
        totalSize += info.size;
      }
    }
    // 按修改时间倒序
    files.sort((a, b) => new Date(b.modified) - new Date(a.modified));
    res.json({
      ip: getLocalIP(),
      files,
      fileCount: files.length,
      totalSize: formatSize(totalSize),
      textHistory: loadHistory()
    });
  } catch (e) {
    res.status(500).json({ error: e.message });
  }
});

// GET /api/status → 健康检查
app.get('/api/status', (req, res) => {
  try {
    const entries = fs.readdirSync(UPLOAD_DIR).filter(f => {
      try { return fs.statSync(path.join(UPLOAD_DIR, f)).isFile(); } catch { return false; }
    });
    let totalSize = 0;
    for (const name of entries) {
      try { totalSize += fs.statSync(path.join(UPLOAD_DIR, name)).size; } catch {}
    }
    res.json({
      status: 'ok',
      timestamp: new Date().toISOString(),
      fileCount: entries.length,
      totalSize,
      historyCount: loadHistory().length
    });
  } catch (e) {
    res.status(500).json({ error: e.message });
  }
});

// GET /api/qrcode → 二维码
app.get('/api/qrcode', async (req, res) => {
  try {
    const ip = getLocalIP();
    const url = `http://${ip}:${port}`;
    const dataUrl = await QRCode.toDataURL(url, { width: 200, margin: 2 });
    res.json({ url, dataUrl });
  } catch (e) {
    res.status(500).json({ error: e.message });
  }
});

// GET /api/llm → API 文档
app.get('/api/llm', (req, res) => {
  const ip = getLocalIP();
  const b = `http://${ip}:${port}`;
  res.type('text').send(`# 文件中转站 API
Base: ${b} | Health: ${b}/api/status

## 文件
curl -X POST ${b}/api/upload -F "file=@x.txt"     # 上传
curl ${b}/api/info                                    # 列出文件
curl -O ${b}/download/filename                        # 下载
curl -X DELETE ${b}/api/file/filename                 # 删除
curl -X DELETE ${b}/api/files                         # 清空

## 文字
curl -X POST ${b}/api/text/json -H "Content-Type: application/json" -d '{"text":"hello"}'  # 发文字(AI推荐)
curl -X POST ${b}/api/text -d "text=hello"           # 发文字(表单)
curl "${b}/api/text/history?limit=10&q=keyword"       # 历史搜索
curl -X DELETE ${b}/api/text                          # 清空历史

## 系统
curl ${b}/api/status                                  # 健康检查
curl ${b}/api/qrcode                                  # 二维码

## WebSocket
ws://${ip}:${port}/ws
`);
});

// POST /api/upload → 上传文件
app.post('/api/upload', upload.single('file'), (req, res) => {
  if (!req.file) {
    return res.status(400).json({ error: '没有文件' });
  }
  const name = req.file.filename;
  const size = req.file.size;
  const info = getFileInfo(name);
  broadcast({ type: 'file_added', file: info });
  res.json({ ok: true, name, size });
});

const CHUNK_DIR = path.join(UPLOAD_DIR, 'chunks');
if (!fs.existsSync(CHUNK_DIR)) fs.mkdirSync(CHUNK_DIR, { recursive: true });

// GET /api/upload/check → 检查已上传切片
app.get('/api/upload/check', (req, res) => {
  const uploadId = path.basename(req.query.upload_id || '');
  const totalChunks = parseInt(req.query.total_chunks || '0', 10);
  const uploadedChunks = [];
  for (let i = 0; i < totalChunks; i++) {
    const cp = path.join(CHUNK_DIR, `${uploadId}_${i}.done`);
    if (fs.existsSync(cp)) uploadedChunks.push(i);
  }
  res.json({ upload_id: uploadId, total_chunks: totalChunks, uploaded_chunks: uploadedChunks });
});

// POST /api/upload/chunk → 直写偏移量分片(0秒合并)
app.post('/api/upload/chunk', (req, res) => {
  const uploadId = path.basename(req.query.upload_id || '');
  const chunkIndex = parseInt(req.query.chunk_index || '0', 10);
  const chunkSize = parseInt(req.query.chunk_size || String(32 * 1024 * 1024), 10);
  const partPath = path.join(CHUNK_DIR, `part_${uploadId}`);
  const offset = chunkIndex * chunkSize;

  const buffers = [];
  req.on('data', chunk => buffers.push(chunk));
  req.on('end', () => {
    try {
      const data = Buffer.concat(buffers);
      const fd = fs.openSync(partPath, fs.constants.O_CREAT | fs.constants.O_WRONLY);
      fs.writeSync(fd, data, 0, data.length, offset);
      fs.closeSync(fd);

      const doneFlag = path.join(CHUNK_DIR, `${uploadId}_${chunkIndex}.done`);
      fs.writeFileSync(doneFlag, '');
      res.json({ ok: true, chunk_index: chunkIndex });
    } catch (err) {
      res.status(500).json({ error: err.message });
    }
  });
});

// POST /api/upload/merge → 0秒合并分片
app.post('/api/upload/merge', (req, res) => {
  const { upload_id, filename, total_chunks } = req.body || {};
  if (!upload_id || !filename || total_chunks === undefined) {
    return res.status(400).json({ error: '缺少合并所需参数' });
  }

  const uploadId = path.basename(upload_id);
  const safeName = path.basename(filename);
  const partPath = path.join(CHUNK_DIR, `part_${uploadId}`);

  if (!fs.existsSync(partPath)) {
    return res.status(400).json({ error: '上传文件流丢失' });
  }

  const destPath = getUniquePath(path.join(UPLOAD_DIR, safeName));

  try {
    if (req.body.total_size !== undefined && fs.existsSync(partPath)) {
      const fd = fs.openSync(partPath, 'r+');
      fs.ftruncateSync(fd, parseInt(req.body.total_size, 10));
      fs.closeSync(fd);
    }
    fs.renameSync(partPath, destPath);
    const stat = fs.statSync(destPath);

    for (let i = 0; i < total_chunks; i++) {
      const cp = path.join(CHUNK_DIR, `${uploadId}_${i}.done`);
      if (fs.existsSync(cp)) try { fs.unlinkSync(cp); } catch {}
    }

    const info = getFileInfo(path.basename(destPath));
    broadcast({ type: 'file_added', file: info });
    res.json({ ok: true, name: path.basename(destPath), size: stat.size });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

// multer 错误处理
app.use((err, req, res, next) => {
  if (err instanceof multer.MulterError) {
    if (err.code === 'LIMIT_FILE_SIZE') {
      return res.status(413).json({ error: '文件太大' });
    }
    return res.status(400).json({ error: err.message });
  }
  next(err);
});

// GET /download/:filename → 下载文件
app.get('/download/:filename', (req, res) => {
  const fp = path.join(UPLOAD_DIR, req.params.filename);
  if (!fs.existsSync(fp)) {
    return res.status(404).json({ error: '文件不存在' });
  }
  res.download(fp, req.params.filename);
});

// GET /api/thumbnail/:filename → 图片缩略图
app.get('/api/thumbnail/:filename', (req, res) => {
  const fp = path.join(UPLOAD_DIR, req.params.filename);
  if (!fs.existsSync(fp) || !isImage(req.params.filename)) {
    return res.status(404).json({ error: 'not found' });
  }
  res.sendFile(fp);
});

// DELETE /api/file/:filename → 删除文件
app.delete('/api/file/:filename', (req, res) => {
  const fp = path.join(UPLOAD_DIR, req.params.filename);
  if (fs.existsSync(fp)) {
    fs.unlinkSync(fp);
  }
  broadcast({ type: 'file_removed', name: req.params.filename });
  res.json({ ok: true, deleted: req.params.filename });
});

// DELETE /api/files → 清空所有文件
app.delete('/api/files', (req, res) => {
  let n = 0;
  try {
    for (const f of fs.readdirSync(UPLOAD_DIR)) {
      const fp = path.join(UPLOAD_DIR, f);
      if (fs.statSync(fp).isFile()) {
        fs.unlinkSync(fp);
        n++;
      }
    }
  } catch {}
  broadcast({ type: 'files_cleared' });
  res.json({ ok: true, deletedCount: n });
});

// POST /api/text → 表单发文字
app.post('/api/text', (req, res) => {
  const text = (req.body.text || '').trim();
  if (!text) {
    return res.status(400).json({ error: 'text 不能为空' });
  }
  const h = loadHistory();
  const entry = { text, time: new Date().toISOString() };
  h.push(entry);
  saveHistory(h);
  broadcast({ type: 'text_added', ...entry });
  res.json({ ok: true, ...entry });
});

// POST /api/text/json → JSON 发文字（AI 推荐）
app.post('/api/text/json', (req, res) => {
  const text = (req.body.text || '').trim();
  if (!text) {
    return res.status(400).json({ error: 'text 不能为空' });
  }
  const h = loadHistory();
  const entry = { text, time: new Date().toISOString() };
  h.push(entry);
  saveHistory(h);
  broadcast({ type: 'text_added', ...entry });
  res.json({ ok: true, ...entry });
});

// GET /api/text/history → 文字历史搜索
app.get('/api/text/history', (req, res) => {
  let h = loadHistory();
  const q = req.query.q;
  const limit = Math.min(Math.max(parseInt(req.query.limit) || 50, 1), 200);
  if (q) {
    const ql = q.toLowerCase();
    h = h.filter(x => (x.text || '').toLowerCase().includes(ql));
  }
  res.json({ history: h.slice(-limit), total: h.length });
});

// DELETE /api/text → 清空文字历史
app.delete('/api/text', (req, res) => {
  const n = loadHistory().length;
  saveHistory([]);
  broadcast({ type: 'text_cleared' });
  res.json({ ok: true, deletedCount: n });
});

// ─── HTTP + WebSocket 服务器 ───────────────────────────────────────
const server = http.createServer(app);
const wss = new WebSocketServer({ server, path: '/ws' });

wss.on('connection', (ws) => {
  wsClients.add(ws);
  ws.on('close', () => wsClients.delete(ws));
  ws.on('error', () => wsClients.delete(ws));
});

server.listen(port, '0.0.0.0', () => {
  const ip = getLocalIP();
  console.log(`\n${'='.repeat(50)}`);
  console.log(`  📁 文件中转站已启动`);
  console.log(`  🌐 http://${ip}:${port}`);
  console.log(`  🏠 http://localhost:${port}`);
  console.log(`  🤖 LLM 文档: http://${ip}:${port}/api/llm`);
  console.log(`${'='.repeat(50)}\n`);
});
