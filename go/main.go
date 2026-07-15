package main

import (
	"encoding/base64"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/gorilla/websocket"
	qrcode "github.com/skip2/go-qrcode"
)

// ─── 配置 ──────────────────────────────────────────────────────────
const (
	VERSION           = "1.0.0"
	MAX_FILE_SIZE     = 10 * 1024 * 1024 * 1024 // 10GB
	MAX_HISTORY       = 50
	FILE_EXPIRE_HOURS = 24
)

var (
	uploadDir   string
	historyFile string
	port        int
)

// ─── WebSocket ─────────────────────────────────────────────────────
var (
	wsClients   = make(map[*websocket.Conn]bool)
	wsClientsMu sync.RWMutex
	upgrader    = websocket.Upgrader{CheckOrigin: func(r *http.Request) bool { return true }}
)

// ─── 数据结构 ──────────────────────────────────────────────────────
type FileInfo struct {
	Name     string `json:"name"`
	Size     int64  `json:"size"`
	SizeText string `json:"sizeText"`
	Icon     string `json:"icon"`
	IsImage  bool   `json:"isImage"`
	Modified string `json:"modified"`
	URL      string `json:"url"`
}

type TextEntry struct {
	Text string `json:"text"`
	Time string `json:"time"`
}

type HistoryData struct {
	Items []TextEntry `json:"items"`
}

// ─── 工具函数 ──────────────────────────────────────────────────────
func getLocalIP() string {
	conn, err := net.Dial("udp", "8.8.8.8:80")
	if err != nil {
		return "127.0.0.1"
	}
	defer conn.Close()
	return conn.LocalAddr().(*net.UDPAddr).IP.String()
}

func loadHistory() []TextEntry {
	data, err := os.ReadFile(historyFile)
	if err != nil {
		return []TextEntry{}
	}
	var entries []TextEntry
	if err := json.Unmarshal(data, &entries); err != nil {
		return []TextEntry{}
	}
	return entries
}

func saveHistory(entries []TextEntry) {
	if len(entries) > MAX_HISTORY {
		entries = entries[len(entries)-MAX_HISTORY:]
	}
	data, _ := json.MarshalIndent(entries, "", "  ")
	os.WriteFile(historyFile, data, 0644)
}

func formatSize(size int64) string {
	units := []string{"B", "KB", "MB", "GB", "TB"}
	f := float64(size)
	for _, u := range units {
		if f < 1024 {
			return fmt.Sprintf("%.1f %s", f, u)
		}
		f /= 1024
	}
	return fmt.Sprintf("%.1f PB", f)
}

func fileIcon(name string) string {
	ext := strings.ToLower(filepath.Ext(name))
	icons := map[string]string{
		".pdf": "📄", ".doc": "📝", ".docx": "📝", ".xls": "📊", ".xlsx": "📊",
		".ppt": "📽️", ".pptx": "📽️", ".zip": "📦", ".rar": "📦", ".7z": "📦",
		".tar": "📦", ".gz": "📦", ".mp3": "🎵", ".wav": "🎵", ".mp4": "🎬",
		".avi": "🎬", ".mkv": "🎬", "mov": "🎬", ".jpg": "🖼️", ".jpeg": "🖼️",
		".png": "🖼️", ".gif": "🖼️", ".webp": "🖼️", ".txt": "📃", ".md": "📃",
		".json": "📃", ".py": "🐍", ".js": "⚡", ".ts": "⚡", ".html": "🌐",
		".css": "🎨", ".exe": "⚙️", ".apk": "📱",
	}
	if icon, ok := icons[ext]; ok {
		return icon
	}
	return "📎"
}

func isImage(name string) bool {
	ext := strings.ToLower(filepath.Ext(name))
	switch ext {
	case ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp":
		return true
	}
	return false
}

func cleanupExpired() {
	now := time.Now()
	entries, _ := os.ReadDir(uploadDir)
	for _, entry := range entries {
		if entry.IsDir() {
			continue
		}
		info, err := entry.Info()
		if err != nil {
			continue
		}
		if now.Sub(info.ModTime()) > FILE_EXPIRE_HOURS*time.Hour {
			os.Remove(filepath.Join(uploadDir, entry.Name()))
		}
	}
}

func broadcastWS(msg map[string]interface{}) {
	data, _ := json.Marshal(msg)
	wsClientsMu.RLock()
	defer wsClientsMu.RUnlock()
	for client := range wsClients {
		if err := client.WriteMessage(websocket.TextMessage, data); err != nil {
			client.Close()
			delete(wsClients, client)
		}
	}
}

func getFiles() []FileInfo {
	entries, _ := os.ReadDir(uploadDir)
	var files []FileInfo
	for _, entry := range entries {
		if entry.IsDir() {
			continue
		}
		info, err := entry.Info()
		if err != nil {
			continue
		}
		files = append(files, FileInfo{
			Name:     entry.Name(),
			Size:     info.Size(),
			SizeText: formatSize(info.Size()),
			Icon:     fileIcon(entry.Name()),
			IsImage:  isImage(entry.Name()),
			Modified: info.ModTime().Format(time.RFC3339),
			URL:      "/download/" + entry.Name(),
		})
	}
	sort.Slice(files, func(i, j int) bool {
		return files[i].Modified > files[j].Modified
	})
	return files
}

// ─── HTML 前端 ─────────────────────────────────────────────────────
const htmlContent = `<!DOCTYPE html>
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
<main class="main">
  <div class="card"><div class="card-head"><h2>📤 上传文件</h2></div><div class="card-body">
    <div class="drop-zone" id="dropZone" onclick="fileInput.click()">
      <div class="drop-zone-icon">📎</div>
      <div class="drop-zone-text">拖拽文件到这里，或点击选择</div>
      <div class="drop-zone-hint">支持任意文件，最大 10GB</div>
    </div>
    <input type="file" id="fileInput" multiple style="display:none" onchange="handleFiles(this.files)">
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
async function init(){await refreshFiles();connectWs();setupDragDrop()}
async function refreshFiles(){try{const r=await fetch('/api/info');const d=await r.json();files=d.files||[];textHistory=d.textHistory||[];document.getElementById('serverInfo').textContent=d.ip+' · '+d.fileCount+' 个文件 · '+d.totalSize;renderFiles();renderTextHistory()}catch(e){console.error(e)}}
async function handleFiles(fl){for(const f of fl)await uploadFile(f);document.getElementById('fileInput').value=''}
async function uploadFile(file){const form=new FormData();form.append('file',file);const pg=document.getElementById('uploadProgress');const bar=document.getElementById('progressBar');pg.style.display='block';bar.style.width='0%';try{const xhr=new XMLHttpRequest();xhr.upload.onprogress=e=>{if(e.lengthComputable)bar.style.width=Math.round(e.loaded/e.total*100)+'%'};await new Promise((ok,no)=>{xhr.onload=()=>xhr.status===200?ok():no(new Error('上传失败'));xhr.onerror=()=>no(new Error('网络错误'));xhr.open('POST','/api/upload');xhr.send(form)});toast('✅ '+file.name+' 上传成功','success');await refreshFiles()}catch(e){toast('❌ '+e.message,'error')}finally{pg.style.display='none'}}
async function deleteFile(n){await fetch('/api/file/'+encodeURIComponent(n),{method:'DELETE'});toast('🗑️ 已删除 '+n);await refreshFiles()}
async function clearAll(){if(!confirm('确认清空所有文件和文字历史？'))return;await fetch('/api/files',{method:'DELETE'});await fetch('/api/text',{method:'DELETE'});toast('🗑️ 已清空');await refreshFiles()}
async function sendText(){const el=document.getElementById('textInput');const t=el.value.trim();if(!t)return;const f=new URLSearchParams();f.append('text',t);await fetch('/api/text',{method:'POST',body:f});el.value='';toast('✅ 文字已发送','success');await refreshFiles()}
async function clearText(){await fetch('/api/text',{method:'DELETE'});toast('🗑️ 历史已清空');await refreshFiles()}
async function showQrCode(){const r=await fetch('/api/qrcode');const d=await r.json();document.getElementById('qrImage').src=d.dataUrl;document.getElementById('qrUrl').textContent=d.url;document.getElementById('qrModal').classList.add('open')}
function closeQr(){document.getElementById('qrModal').classList.remove('open')}
function renderFiles(){const el=document.getElementById('fileList');document.getElementById('fileCount').textContent=files.length;if(!files.length){el.innerHTML='<div class="empty"><div class="empty-icon">📭</div><div>暂无文件</div></div>';return}el.innerHTML=files.map(f=>'<div class="file-item">'+(f.isImage?'<img class="file-thumb" src="/api/thumbnail/'+encodeURIComponent(f.name)+'" alt="" onerror="this.outerHTML=\'<span class=file-icon>'+f.icon+'</span>\'">':'<span class="file-icon">'+f.icon+'</span>')+'<div class="file-info"><div class="file-name" title="'+f.name+'">'+f.name+'</div><div class="file-meta">'+f.sizeText+' · '+timeAgo(f.modified)+'</div></div><div class="file-actions"><a class="btn btn-sm" href="'+f.url+'" download>⬇️ 下载</a><button class="btn btn-sm btn-ghost btn-danger" onclick="deleteFile(\''+f.name.replace(/'/g,"\\\\'")+'\')">✕</button></div></div>').join('')}
function renderTextHistory(){const el=document.getElementById('textHistory');document.getElementById('textCount').textContent=textHistory.length;if(!textHistory.length){el.innerHTML='<div class="empty"><div class="empty-icon">📝</div><div>暂无记录</div></div>';return}el.innerHTML=[...textHistory].reverse().map(t=>'<div class="text-item" onclick="copyText(\''+t.text.replace(/\\/g,'\\\\').replace(/'/g,"\\'")+'\')"><div class="text-item-content">'+esc(t.text)+'</div><div class="text-item-time">'+timeAgo(t.time)+'</div><span class="text-item-copy">📋</span></div>').join('')}
function setupDragDrop(){const z=document.getElementById('dropZone'),b=document.body;let dragCounter=0;b.addEventListener('dragover',ev=>ev.preventDefault());b.addEventListener('dragenter',ev=>ev.preventDefault());z.addEventListener('dragenter',e=>{e.preventDefault();e.stopPropagation();dragCounter++;z.classList.add('drag-over')});z.addEventListener('dragover',e=>{e.preventDefault();e.stopPropagation()});z.addEventListener('dragleave',e=>{e.stopPropagation();dragCounter--;if(dragCounter<=0){dragCounter=0;z.classList.remove('drag-over')}});z.addEventListener('drop',e=>{e.preventDefault();e.stopPropagation();dragCounter=0;z.classList.remove('drag-over');handleFiles(e.dataTransfer.files)})}
function connectWs(){const p=location.protocol==='https:'?'wss':'ws';const ws=new WebSocket(p+'://'+location.host+'/ws');ws.onmessage=e=>{const m=JSON.parse(e.data);if(m.type==='file_added'){files.unshift(m.file);renderFiles()}else if(m.type==='file_removed'){files=files.filter(f=>f.name!==m.name);renderFiles()}else if(m.type==='files_cleared'){files=[];renderFiles()}else if(m.type==='text_added'){textHistory.push({text:m.text,time:m.time});renderTextHistory()}else if(m.type==='text_cleared'){textHistory=[];renderTextHistory()}};ws.onclose=()=>setTimeout(connectWs,2000);ws.onerror=()=>ws.close()}
function copyText(t){if(navigator.clipboard&&window.isSecureContext){navigator.clipboard.writeText(t).then(()=>toast('📋 已复制','success')).catch(()=>fallbackCopy(t))}else{fallbackCopy(t)}}function fallbackCopy(t){const a=document.createElement('textarea');a.value=t;a.style.cssText='position:fixed;top:0;left:0;opacity:0';document.body.appendChild(a);a.focus();a.select();try{document.execCommand('copy');toast('📋 已复制','success')}catch(e){prompt('复制失败，请手动复制：',t)}document.body.removeChild(a)}
function toast(m,t=''){const c=document.getElementById('toastContainer'),e=document.createElement('div');e.className='toast '+t;e.textContent=m;c.appendChild(e);setTimeout(()=>e.remove(),3000)}
function timeAgo(d){const s=Math.floor((new Date()-new Date(d))/1000);if(s<60)return'刚刚';if(s<3600)return Math.floor(s/60)+' 分钟前';if(s<86400)return Math.floor(s/3600)+' 小时前';return new Date(d).toLocaleDateString('zh-CN')}
function esc(s){return s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')}
init()
</script>
</body>
</html>`

// ─── API 处理器 ─────────────────────────────────────────────────────

// GET / → 返回内嵌 HTML 前端
func handleIndex(w http.ResponseWriter, r *http.Request) {
	if r.URL.Path != "/" {
		http.NotFound(w, r)
		return
	}
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	fmt.Fprint(w, htmlContent)
}

// GET /api/info → 服务器状态+文件列表+文字历史
func handleInfo(w http.ResponseWriter, r *http.Request) {
	cleanupExpired()
	files := getFiles()
	var totalSize int64
	for _, f := range files {
		totalSize += f.Size
	}
	history := loadHistory()
	json.NewEncoder(w).Encode(map[string]interface{}{
		"ip":          getLocalIP(),
		"files":       files,
		"fileCount":   len(files),
		"totalSize":   formatSize(totalSize),
		"textHistory": history,
	})
}

// GET /api/status → 健康检查
func handleStatus(w http.ResponseWriter, r *http.Request) {
	files := getFiles()
	var totalSize int64
	for _, f := range files {
		totalSize += f.Size
	}
	json.NewEncoder(w).Encode(map[string]interface{}{
		"status":       "ok",
		"timestamp":    time.Now().Format(time.RFC3339),
		"fileCount":    len(files),
		"totalSize":    totalSize,
		"historyCount": len(loadHistory()),
	})
}

// GET /api/qrcode → 生成二维码 Base64
func handleQRCode(w http.ResponseWriter, r *http.Request) {
	ip := getLocalIP()
	url := fmt.Sprintf("http://%s:%d", ip, port)
	png, err := qrcode.Encode(url, qrcode.Medium, 256)
	if err != nil {
		http.Error(w, `{"error":"生成二维码失败"}`, 500)
		return
	}
	dataUrl := "data:image/png;base64," + base64.StdEncoding.EncodeToString(png)
	json.NewEncoder(w).Encode(map[string]interface{}{
		"url":     url,
		"dataUrl": dataUrl,
	})
}

// GET /api/llm → 纯文本 API 文档
func handleLLM(w http.ResponseWriter, r *http.Request) {
	ip := getLocalIP()
	b := fmt.Sprintf("http://%s:%d", ip, port)
	w.Header().Set("Content-Type", "text/plain; charset=utf-8")
	fmt.Fprintf(w, `# 文件中转站 API
Base: %s | Health: %s/api/status

## 文件
curl -X POST %s/api/upload -F "file=@x.txt"     # 上传
curl %s/api/info                                    # 列出文件
curl -O %s/download/filename                        # 下载
curl -X DELETE %s/api/file/filename                 # 删除
curl -X DELETE %s/api/files                         # 清空

## 文字
curl -X POST %s/api/text/json -H "Content-Type: application/json" -d '{"text":"hello"}'  # 发文字(AI推荐)
curl -X POST %s/api/text -d "text=hello"           # 发文字(表单)
curl %s/api/text/history?limit=10&q=keyword         # 历史搜索
curl -X DELETE %s/api/text                          # 清空历史

## 系统
curl %s/api/status                                  # 健康检查
curl %s/api/qrcode                                  # 二维码

## WebSocket
ws://%s:%d/ws
`, b, b, b, b, b, b, b, b, b, b, b, b, b, ip, port)
}

// POST /api/upload → multipart 文件上传（最大10GB）
func handleUpload(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		http.Error(w, `{"error":"Method not allowed"}`, 405)
		return
	}
	r.Body = http.MaxBytesReader(w, r.Body, MAX_FILE_SIZE+1<<20)
	if err := r.ParseMultipartForm(4 << 20); err != nil {
		http.Error(w, `{"error":"解析表单失败"}`, 400)
		return
	}
	file, header, err := r.FormFile("file")
	if err != nil {
		http.Error(w, `{"error":"未找到文件字段"}`, 400)
		return
	}
	defer file.Close()

	filename := header.Filename
	destPath := filepath.Join(uploadDir, filename)
	// 处理重名
	if _, err := os.Stat(destPath); err == nil {
		ext := filepath.Ext(filename)
		stem := strings.TrimSuffix(filename, ext)
		for i := 1; ; i++ {
			newName := fmt.Sprintf("%s(%d)%s", stem, i, ext)
			destPath = filepath.Join(uploadDir, newName)
			if _, err := os.Stat(destPath); os.IsNotExist(err) {
				filename = newName
				break
			}
		}
	}

	dst, err := os.Create(destPath)
	if err != nil {
		http.Error(w, `{"error":"创建文件失败"}`, 500)
		return
	}
	defer dst.Close()

	size, err := io.Copy(dst, io.LimitReader(file, MAX_FILE_SIZE+1))
	if err != nil || size > MAX_FILE_SIZE {
		os.Remove(destPath)
		http.Error(w, `{"error":"文件太大"}`, 413)
		return
	}

	info, _ := os.Stat(destPath)
	modified := info.ModTime().Format(time.RFC3339)

	broadcastWS(map[string]interface{}{
		"type": "file_added",
		"file": FileInfo{
			Name:     filename,
			Size:     size,
			SizeText: formatSize(size),
			Icon:     fileIcon(filename),
			IsImage:  isImage(filename),
			Modified: modified,
			URL:      "/download/" + filename,
		},
	})

	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(map[string]interface{}{
		"ok":   true,
		"name": filename,
		"size": size,
	})
}

// GET /download/{filename} → 下载文件
func handleDownload(w http.ResponseWriter, r *http.Request) {
	filename := strings.TrimPrefix(r.URL.Path, "/download/")
	if filename == "" {
		http.NotFound(w, r)
		return
	}
	// 防止路径遍历
	filename = filepath.Base(filename)
	fp := filepath.Join(uploadDir, filename)
	if _, err := os.Stat(fp); os.IsNotExist(err) {
		http.Error(w, `{"error":"文件不存在"}`, 404)
		return
	}
	w.Header().Set("Content-Disposition", fmt.Sprintf(`attachment; filename="%s"`, filename))
	http.ServeFile(w, r, fp)
}

// GET /api/thumbnail/{filename} → 图片缩略图
func handleThumbnail(w http.ResponseWriter, r *http.Request) {
	filename := strings.TrimPrefix(r.URL.Path, "/api/thumbnail/")
	if filename == "" {
		http.NotFound(w, r)
		return
	}
	filename = filepath.Base(filename)
	if !isImage(filename) {
		http.NotFound(w, r)
		return
	}
	fp := filepath.Join(uploadDir, filename)
	if _, err := os.Stat(fp); os.IsNotExist(err) {
		http.NotFound(w, r)
		return
	}
	http.ServeFile(w, r, fp)
}

// DELETE /api/file/{filename} → 删除指定文件
func handleDeleteFile(w http.ResponseWriter, r *http.Request) {
	filename := strings.TrimPrefix(r.URL.Path, "/api/file/")
	if filename == "" {
		http.Error(w, `{"error":"缺少文件名"}`, 400)
		return
	}
	filename = filepath.Base(filename)
	fp := filepath.Join(uploadDir, filename)
	exists := false
	if _, err := os.Stat(fp); err == nil {
		os.Remove(fp)
		exists = true
	}
	broadcastWS(map[string]interface{}{
		"type": "file_removed",
		"name": filename,
	})
	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(map[string]interface{}{
		"ok":      true,
		"deleted": filename,
		"existed": exists,
	})
}

// DELETE /api/files → 清空所有文件
func handleClearFiles(w http.ResponseWriter, r *http.Request) {
	entries, _ := os.ReadDir(uploadDir)
	n := 0
	for _, entry := range entries {
		if !entry.IsDir() {
			os.Remove(filepath.Join(uploadDir, entry.Name()))
			n++
		}
	}
	broadcastWS(map[string]interface{}{
		"type": "files_cleared",
	})
	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(map[string]interface{}{
		"ok":          true,
		"deletedCount": n,
	})
}

// POST /api/text → 表单发文字
func handleAddText(w http.ResponseWriter, r *http.Request) {
	if err := r.ParseForm(); err != nil {
		http.Error(w, `{"error":"解析表单失败"}`, 400)
		return
	}
	text := r.FormValue("text")
	if text == "" {
		http.Error(w, `{"error":"text 不能为空"}`, 400)
		return
	}
	entry := TextEntry{
		Text: text,
		Time: time.Now().Format(time.RFC3339),
	}
	history := loadHistory()
	history = append(history, entry)
	saveHistory(history)

	broadcastWS(map[string]interface{}{
		"type": "text_added",
		"text": entry.Text,
		"time": entry.Time,
	})

	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(map[string]interface{}{
		"ok":   true,
		"text": entry.Text,
		"time": entry.Time,
	})
}

// POST /api/text/json → JSON 发文字（AI推荐）
func handleAddTextJSON(w http.ResponseWriter, r *http.Request) {
	var body struct {
		Text string `json:"text"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
		http.Error(w, `{"error":"解析 JSON 失败"}`, 400)
		return
	}
	body.Text = strings.TrimSpace(body.Text)
	if body.Text == "" {
		http.Error(w, `{"error":"text 不能为空"}`, 400)
		return
	}
	entry := TextEntry{
		Text: body.Text,
		Time: time.Now().Format(time.RFC3339),
	}
	history := loadHistory()
	history = append(history, entry)
	saveHistory(history)

	broadcastWS(map[string]interface{}{
		"type": "text_added",
		"text": entry.Text,
		"time": entry.Time,
	})

	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(map[string]interface{}{
		"ok":   true,
		"text": entry.Text,
		"time": entry.Time,
	})
}

// GET /api/text/history?q=&limit= → 文字历史搜索
func handleTextHistory(w http.ResponseWriter, r *http.Request) {
	q := r.URL.Query().Get("q")
	limit := 50
	if l := r.URL.Query().Get("limit"); l != "" {
		fmt.Sscanf(l, "%d", &limit)
	}
	if limit < 1 {
		limit = 1
	}
	if limit > 200 {
		limit = 200
	}

	history := loadHistory()
	if q != "" {
		qLower := strings.ToLower(q)
		var filtered []TextEntry
		for _, e := range history {
			if strings.Contains(strings.ToLower(e.Text), qLower) {
				filtered = append(filtered, e)
			}
		}
		history = filtered
	}

	if len(history) > limit {
		history = history[len(history)-limit:]
	}

	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(map[string]interface{}{
		"history": history,
		"total":   len(history),
	})
}

// DELETE /api/text → 清空文字历史
func handleClearText(w http.ResponseWriter, r *http.Request) {
	n := len(loadHistory())
	saveHistory([]TextEntry{})
	broadcastWS(map[string]interface{}{
		"type": "text_cleared",
	})
	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(map[string]interface{}{
		"ok":          true,
		"deletedCount": n,
	})
}

// GET /ws → WebSocket 实时推送
func handleWebSocket(w http.ResponseWriter, r *http.Request) {
	conn, err := upgrader.Upgrade(w, r, nil)
	if err != nil {
		log.Println("WebSocket upgrade error:", err)
		return
	}
	defer func() {
		wsClientsMu.Lock()
		delete(wsClients, conn)
		wsClientsMu.Unlock()
		conn.Close()
	}()

	wsClientsMu.Lock()
	wsClients[conn] = true
	wsClientsMu.Unlock()

	// 保持连接，读取消息（忽略内容）
	for {
		if _, _, err := conn.ReadMessage(); err != nil {
			break
		}
	}
}

// GET /docs → 重定向到 /api/llm
func handleDocs(w http.ResponseWriter, r *http.Request) {
	http.Redirect(w, r, "/api/llm", http.StatusFound)
}

// ─── 路由注册 ──────────────────────────────────────────────────────
func setupRoutes() http.Handler {
	mux := http.NewServeMux()

	mux.HandleFunc("/", handleIndex)
	mux.HandleFunc("/api/info", handleInfo)
	mux.HandleFunc("/api/status", handleStatus)
	mux.HandleFunc("/api/qrcode", handleQRCode)
	mux.HandleFunc("/api/llm", handleLLM)
	mux.HandleFunc("/api/upload", handleUpload)
	mux.HandleFunc("/download/", handleDownload)
	mux.HandleFunc("/api/thumbnail/", handleThumbnail)
	mux.HandleFunc("/api/text/history", handleTextHistory)
	mux.HandleFunc("/api/text/json", handleAddTextJSON)

	// 多方法路由
	mux.HandleFunc("/api/text", func(w http.ResponseWriter, r *http.Request) {
		switch r.Method {
		case http.MethodPost:
			handleAddText(w, r)
		case http.MethodDelete:
			handleClearText(w, r)
		default:
			http.Error(w, `{"error":"Method not allowed"}`, 405)
		}
	})

	mux.HandleFunc("/api/file/", func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodDelete {
			handleDeleteFile(w, r)
		} else {
			http.Error(w, `{"error":"Method not allowed"}`, 405)
		}
	})

	mux.HandleFunc("/api/files", func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodDelete {
			handleClearFiles(w, r)
		} else {
			http.Error(w, `{"error":"Method not allowed"}`, 405)
		}
	})

	mux.HandleFunc("/ws", handleWebSocket)
	mux.HandleFunc("/docs", handleDocs)

	return mux
}

// ─── 启动 ──────────────────────────────────────────────────────────
func main() {
	flag.IntVar(&port, "port", 9800, "监听端口")
	flag.Parse()

	uploadDir = "uploads"
	historyFile = "history.json"

	os.MkdirAll(uploadDir, 0755)

	ip := getLocalIP()
	addr := fmt.Sprintf(":%d", port)

	fmt.Printf("\n%s\n", strings.Repeat("=", 50))
	fmt.Printf("  📁 文件中转站已启动\n")
	fmt.Printf("  🌐 http://%s:%d\n", ip, port)
	fmt.Printf("  🏠 http://localhost:%d\n", port)
	fmt.Printf("  📖 API 文档: http://%s:%d/api/llm\n", ip, port)
	fmt.Printf("  🤖 LLM 文档: http://%s:%d/api/llm\n", ip, port)
	fmt.Printf("%s\n\n", strings.Repeat("=", 50))

	handler := setupRoutes()
	log.Printf("Server listening on %s", addr)
	log.Fatal(http.ListenAndServe(addr, handler))
}
