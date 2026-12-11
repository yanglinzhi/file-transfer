package main

import (
	"archive/zip"
	_ "embed"
	"encoding/base64"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"log"
	"mime"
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

//go:embed index.html
var htmlContent string

// ─── 配置 ──────────────────────────────────────────────────────────
const (
	VERSION                     = "1.0.0"
	MAX_HISTORY                 = 50
	FILE_EXPIRE_HOURS           = 24
	MAX_PREVIEW_BYTES           = 2 * 1024 * 1024
	MAX_ZIP_ENTRY_PREVIEW_BYTES = 10 * 1024 * 1024
)

var (
	uploadDir   string
	historyFile string
	lockedFile  string
	chunkDir    string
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
	Name        string `json:"name"`
	Size        int64  `json:"size"`
	SizeText    string `json:"sizeText"`
	Icon        string `json:"icon"`
	IsImage     bool   `json:"isImage"`
	PreviewType string `json:"previewType"`
	Locked      bool   `json:"locked"`
	Modified    string `json:"modified"`
	URL         string `json:"url"`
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

func loadLockedFiles() map[string]bool {
	res := make(map[string]bool)
	data, err := os.ReadFile(lockedFile)
	if err != nil {
		return res
	}
	var list []string
	if err := json.Unmarshal(data, &list); err == nil {
		for _, name := range list {
			res[name] = true
		}
	}
	return res
}

func saveLockedFiles(locked map[string]bool) {
	list := make([]string, 0, len(locked))
	for k, v := range locked {
		if v {
			list = append(list, k)
		}
	}
	sort.Strings(list)
	if data, err := json.MarshalIndent(list, "", "  "); err == nil {
		_ = os.WriteFile(lockedFile, data, 0644)
	}
}

func getSafeFilePath(filename string) (string, string, bool) {
	safeName := strings.TrimSpace(filepath.Base(filename))
	if safeName == "" || safeName == "." || safeName == ".." {
		return "", "", false
	}
	absDir, err := filepath.Abs(uploadDir)
	if err != nil {
		return "", "", false
	}
	target := filepath.Join(absDir, safeName)
	if !strings.HasPrefix(target, absDir+string(filepath.Separator)) {
		return "", "", false
	}
	return safeName, target, true
}

func fileIcon(name string) string {
	ext := strings.ToLower(filepath.Ext(name))
	icons := map[string]string{
		".pdf": "📄", ".doc": "📝", ".docx": "📝", ".xls": "📊", ".xlsx": "📊", ".csv": "📊",
		".ppt": "📽️", ".pptx": "📽️", ".zip": "📦", ".rar": "📦", ".7z": "📦",
		".tar": "📦", ".gz": "📦",
		".mp3": "🎵", ".wav": "🎵", ".ogg": "🎵", ".flac": "🎵", ".aac": "🎵", ".m4a": "🎵", ".opus": "🎵", ".wma": "🎵",
		".mp4": "🎬", ".avi": "🎬", ".mkv": "🎬", ".mov": "🎬", ".webm": "🎬", ".m4v": "🎬", ".ogv": "🎬",
		".jpg": "🖼️", ".jpeg": "🖼️", ".png": "🖼️", ".gif": "🖼️", ".webp": "🖼️", ".bmp": "🖼️", ".svg": "🖼️", ".ico": "🖼️",
		".txt": "📃", ".md": "📝", ".markdown": "📝", ".json": "📃", ".yaml": "📃", ".yml": "📃", ".xml": "📃", ".log": "📃",
		".py": "🐍", ".js": "⚡", ".ts": "⚡", ".jsx": "⚡", ".tsx": "⚡", ".html": "🌐", ".htm": "🌐",
		".css": "🎨", ".scss": "🎨", ".rs": "🦀", ".go": "🐹", ".sql": "🗄️", ".sh": "🐚", ".exe": "⚙️", ".apk": "📱",
	}
	if icon, ok := icons[ext]; ok {
		return icon
	}
	return "📎"
}

func isImage(name string) bool {
	ext := strings.ToLower(filepath.Ext(name))
	switch ext {
	case ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg", ".ico":
		return true
	}
	return false
}

func getPreviewType(name string) string {
	ext := strings.ToLower(filepath.Ext(name))
	switch ext {
	case ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg", ".ico":
		return "image"
	case ".mp4", ".webm", ".ogv", ".mov", ".m4v", ".mkv", ".avi":
		return "video"
	case ".mp3", ".wav", ".ogg", ".flac", ".aac", ".m4a", ".opus", ".wma":
		return "audio"
	case ".md", ".markdown":
		return "markdown"
	case ".pdf":
		return "pdf"
	case ".zip":
		return "zip"
	case ".json":
		return "json"
	case ".csv":
		return "csv"
	case ".txt", ".log", ".py", ".js", ".ts", ".jsx", ".tsx", ".html", ".htm", ".css", ".scss",
		".xml", ".yaml", ".yml", ".sh", ".bash", ".ini", ".conf", ".cfg", ".toml", ".sql",
		".rs", ".go", ".java", ".c", ".cpp", ".h", ".hpp", ".env", ".gitignore", ".properties":
		return "text"
	}
	return ""
}

func cleanupExpired() {
	now := time.Now()
	locked := loadLockedFiles()
	entries, _ := os.ReadDir(uploadDir)
	for _, entry := range entries {
		if entry.IsDir() || locked[entry.Name()] {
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
	locked := loadLockedFiles()
	var files []FileInfo
	for _, entry := range entries {
		if entry.IsDir() || strings.HasPrefix(entry.Name(), "part_") || entry.Name() == "chunks" {
			continue
		}
		info, err := entry.Info()
		if err != nil {
			continue
		}
		files = append(files, FileInfo{
			Name:        entry.Name(),
			Size:        info.Size(),
			SizeText:    formatSize(info.Size()),
			Icon:        fileIcon(entry.Name()),
			IsImage:     isImage(entry.Name()),
			PreviewType: getPreviewType(entry.Name()),
			Locked:      locked[entry.Name()],
			Modified:    info.ModTime().Format(time.RFC3339),
			URL:         "/download/" + entry.Name(),
		})
	}
	sort.Slice(files, func(i, j int) bool {
		return files[i].Modified > files[j].Modified
	})
	return files
}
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
curl %s/api/info                                    # 列出文件 (含 locked/previewType)
curl -O %s/download/filename                        # 下载
curl %s/api/preview/raw/filename                    # 在线预览原始流(支持Range)
curl %s/api/preview/text/filename                   # 在线预览文本/MD/JSON/CSV
curl %s/api/preview/zip/filename                    # 查看ZIP压缩包目录
curl "%s/api/preview/zip/filename/entry?path=a.txt" # 预览ZIP内单个文件
curl -X POST %s/api/file/filename/lock -H "Content-Type: application/json" -d '{"locked":true}'  # 锁定/解锁文件(防自动/误删)
curl -X DELETE %s/api/file/filename                 # 删除(已锁定返回403)
curl -X DELETE %s/api/files                         # 清空未锁定文件(保留锁定文件)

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
`, b, b, b, b, b, b, b, b, b, b, b, b, b, b, b, b, b, b, ip, port)
}

// POST /api/upload → multipart 文件上传
func handleUpload(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		http.Error(w, `{"error":"Method not allowed"}`, 405)
		return
	}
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

	size, err := io.Copy(dst, file)
	if err != nil {
		os.Remove(destPath)
		http.Error(w, `{"error":"文件太大"}`, 413)
		return
	}

	info, _ := os.Stat(destPath)
	modified := info.ModTime().Format(time.RFC3339)

	broadcastWS(map[string]interface{}{
		"type": "file_added",
		"file": FileInfo{
			Name:        filename,
			Size:        size,
			SizeText:    formatSize(size),
			Icon:        fileIcon(filename),
			IsImage:     isImage(filename),
			PreviewType: getPreviewType(filename),
			Locked:      false,
			Modified:    modified,
			URL:         "/download/" + filename,
		},
	})

	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(map[string]interface{}{
		"ok":   true,
		"name": filename,
		"size": size,
	})
}

// GET /api/upload/check → 检查已上传切片
func handleUploadCheck(w http.ResponseWriter, r *http.Request) {
	uploadID := filepath.Base(r.URL.Query().Get("upload_id"))
	totalChunksStr := r.URL.Query().Get("total_chunks")
	var totalChunks int
	fmt.Sscanf(totalChunksStr, "%d", &totalChunks)

	uploadedChunks := make([]int, 0)
	for i := 0; i < totalChunks; i++ {
		cp := filepath.Join(chunkDir, fmt.Sprintf("%s_%d.done", uploadID, i))
		if _, err := os.Stat(cp); err == nil {
			uploadedChunks = append(uploadedChunks, i)
		}
	}
	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(map[string]interface{}{
		"upload_id":       uploadID,
		"total_chunks":    totalChunks,
		"uploaded_chunks": uploadedChunks,
	})
}

// POST /api/upload/chunk → 直写偏移量分片(0秒合并)
func handleUploadChunk(w http.ResponseWriter, r *http.Request) {
	uploadID := filepath.Base(r.URL.Query().Get("upload_id"))
	var chunkIndex int
	fmt.Sscanf(r.URL.Query().Get("chunk_index"), "%d", &chunkIndex)

	chunkSize := 32 * 1024 * 1024
	if cs := r.URL.Query().Get("chunk_size"); cs != "" {
		fmt.Sscanf(cs, "%d", &chunkSize)
	}

	partPath := filepath.Join(chunkDir, fmt.Sprintf("part_%s", uploadID))
	offset := int64(chunkIndex * chunkSize)

	dst, err := os.OpenFile(partPath, os.O_CREATE|os.O_WRONLY, 0644)
	if err != nil {
		http.Error(w, `{"error":"创建临时文件失败"}`, 500)
		return
	}
	defer dst.Close()

	data, err := io.ReadAll(r.Body)
	if err != nil {
		http.Error(w, `{"error":"读取分片数据失败"}`, 500)
		return
	}

	if _, err := dst.WriteAt(data, offset); err != nil {
		http.Error(w, `{"error":"写入分片数据失败"}`, 500)
		return
	}

	doneFlag := filepath.Join(chunkDir, fmt.Sprintf("%s_%d.done", uploadID, chunkIndex))
	os.WriteFile(doneFlag, []byte{}, 0644)

	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(map[string]interface{}{
		"ok":          true,
		"chunk_index": chunkIndex,
	})
}

// POST /api/upload/merge → 0秒合并分片
func handleUploadMerge(w http.ResponseWriter, r *http.Request) {
	var body struct {
		UploadID    string `json:"upload_id"`
		Filename    string `json:"filename"`
		TotalChunks int    `json:"total_chunks"`
		TotalSize   int64  `json:"total_size"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
		http.Error(w, `{"error":"参数解析错误"}`, 400)
		return
	}

	uploadID := filepath.Base(body.UploadID)
	filename := filepath.Base(body.Filename)
	partPath := filepath.Join(chunkDir, fmt.Sprintf("part_%s", uploadID))

	if _, err := os.Stat(partPath); os.IsNotExist(err) {
		http.Error(w, `{"error":"上传文件流丢失"}`, 400)
		return
	}

	if body.TotalSize > 0 {
		if f, err := os.OpenFile(partPath, os.O_RDWR, 0644); err == nil {
			f.Truncate(body.TotalSize)
			f.Close()
		}
	}

	destPath := filepath.Join(uploadDir, filename)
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

	if err := os.Rename(partPath, destPath); err != nil {
		http.Error(w, `{"error":"合并重命名失败"}`, 500)
		return
	}

	for i := 0; i < body.TotalChunks; i++ {
		doneFlag := filepath.Join(chunkDir, fmt.Sprintf("%s_%d.done", uploadID, i))
		os.Remove(doneFlag)
	}

	info, _ := os.Stat(destPath)
	modified := info.ModTime().Format(time.RFC3339)

	broadcastWS(map[string]interface{}{
		"type": "file_added",
		"file": FileInfo{
			Name:        filename,
			Size:        info.Size(),
			SizeText:    formatSize(info.Size()),
			Icon:        fileIcon(filename),
			IsImage:     isImage(filename),
			PreviewType: getPreviewType(filename),
			Locked:      false,
			Modified:    modified,
			URL:         "/download/" + filename,
		},
	})

	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(map[string]interface{}{
		"ok":   true,
		"name": filename,
		"size": info.Size(),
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

func writeJSONError(w http.ResponseWriter, status int, msg string) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(map[string]string{"detail": msg, "error": msg})
}

// GET /api/preview/raw/{filename} → 在线预览原始文件流 (支持 Range)
func handlePreviewRaw(w http.ResponseWriter, r *http.Request) {
	rawName := strings.TrimPrefix(r.URL.Path, "/api/preview/raw/")
	safeName, fp, ok := getSafeFilePath(rawName)
	if !ok {
		writeJSONError(w, 400, "非法文件名")
		return
	}
	if _, err := os.Stat(fp); os.IsNotExist(err) {
		writeJSONError(w, 404, "文件不存在")
		return
	}
	w.Header().Set("X-Content-Type-Options", "nosniff")
	ext := strings.ToLower(filepath.Ext(safeName))
	if ext == ".html" || ext == ".htm" {
		w.Header().Set("Content-Type", "text/plain; charset=utf-8")
	}
	http.ServeFile(w, r, fp)
}

// GET /api/preview/text/{filename} → 在线预览文本/MD/JSON/CSV
func handlePreviewText(w http.ResponseWriter, r *http.Request) {
	rawName := strings.TrimPrefix(r.URL.Path, "/api/preview/text/")
	safeName, fp, ok := getSafeFilePath(rawName)
	if !ok {
		writeJSONError(w, 400, "非法文件名")
		return
	}
	info, err := os.Stat(fp)
	if err != nil {
		writeJSONError(w, 404, "文件不存在")
		return
	}
	f, err := os.Open(fp)
	if err != nil {
		writeJSONError(w, 500, "读取文件失败")
		return
	}
	defer f.Close()
	buf := make([]byte, MAX_PREVIEW_BYTES)
	n, _ := io.ReadFull(f, buf)
	pt := getPreviewType(safeName)
	if pt == "" {
		pt = "text"
	}
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(map[string]interface{}{
		"name":        safeName,
		"size":        info.Size(),
		"truncated":   info.Size() > MAX_PREVIEW_BYTES,
		"previewType": pt,
		"content":     string(buf[:n]),
	})
}

// GET /api/preview/zip/{filename} 和 /api/preview/zip/{filename}/entry
func handlePreviewZip(w http.ResponseWriter, r *http.Request) {
	rest := strings.TrimPrefix(r.URL.Path, "/api/preview/zip/")
	if strings.HasSuffix(rest, "/entry") {
		rawName := strings.TrimSuffix(rest, "/entry")
		handlePreviewZipEntry(w, r, rawName)
		return
	}
	safeName, fp, ok := getSafeFilePath(rest)
	if !ok {
		writeJSONError(w, 400, "非法文件名")
		return
	}
	if _, err := os.Stat(fp); os.IsNotExist(err) {
		writeJSONError(w, 404, "文件不存在")
		return
	}
	zr, err := zip.OpenReader(fp)
	if err != nil {
		writeJSONError(w, 400, "读取 ZIP 失败: "+err.Error())
		return
	}
	defer zr.Close()

	entries := make([]map[string]interface{}, 0)
	var totalFiles, totalDirs int
	var totalSize, totalCompress uint64
	const maxEntries = 2000
	for idx, f := range zr.File {
		isDir := f.FileInfo().IsDir() || strings.HasSuffix(f.Name, "/")
		if isDir {
			totalDirs++
		} else {
			totalFiles++
			totalSize += f.UncompressedSize64
			totalCompress += f.CompressedSize64
		}
		if idx < maxEntries {
			pt := ""
			if !isDir {
				pt = getPreviewType(f.Name)
			}
			var ptVal interface{} = nil
			if pt != "" {
				ptVal = pt
			}
			entries = append(entries, map[string]interface{}{
				"name":         f.Name,
				"rawName":      f.Name,
				"isDir":        isDir,
				"size":         f.UncompressedSize64,
				"sizeText":     formatSize(int64(f.UncompressedSize64)),
				"compressSize": f.CompressedSize64,
				"modified":     f.Modified.Format("2006-01-02 15:04"),
				"previewType":  ptVal,
			})
		}
	}
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(map[string]interface{}{
		"name":              safeName,
		"entries":           entries,
		"totalFiles":        totalFiles,
		"totalDirs":         totalDirs,
		"totalSize":         totalSize,
		"totalSizeText":     formatSize(int64(totalSize)),
		"totalCompressSize": totalCompress,
		"totalCompressText": formatSize(int64(totalCompress)),
		"truncated":         len(zr.File) > maxEntries,
	})
}

func handlePreviewZipEntry(w http.ResponseWriter, r *http.Request, rawName string) {
	_, fp, ok := getSafeFilePath(rawName)
	if !ok {
		writeJSONError(w, 400, "非法文件名")
		return
	}
	entryPath := r.URL.Query().Get("path")
	rawMode := r.URL.Query().Get("raw") == "1"
	zr, err := zip.OpenReader(fp)
	if err != nil {
		writeJSONError(w, 400, "读取 ZIP 失败: "+err.Error())
		return
	}
	defer zr.Close()

	var target *zip.File
	for _, f := range zr.File {
		if f.Name == entryPath {
			target = f
			break
		}
	}
	if target == nil {
		writeJSONError(w, 404, "压缩包内未找到该文件")
		return
	}
	if target.FileInfo().IsDir() || strings.HasSuffix(target.Name, "/") {
		writeJSONError(w, 400, "不支持预览文件夹")
		return
	}
	if target.UncompressedSize64 > MAX_ZIP_ENTRY_PREVIEW_BYTES {
		writeJSONError(w, 413, "压缩包内单文件超过 10MB，请下载后查看")
		return
	}
	rc, err := target.Open()
	if err != nil {
		writeJSONError(w, 500, "打开压缩包条目失败")
		return
	}
	defer rc.Close()
	data, err := io.ReadAll(io.LimitReader(rc, MAX_ZIP_ENTRY_PREVIEW_BYTES+1))
	if err != nil {
		writeJSONError(w, 500, "读取压缩包条目失败")
		return
	}
	if rawMode {
		ct := mime.TypeByExtension(filepath.Ext(target.Name))
		if ct == "" || strings.HasPrefix(ct, "text/html") {
			ct = "application/octet-stream"
		}
		w.Header().Set("X-Content-Type-Options", "nosniff")
		w.Header().Set("Content-Type", ct)
		_, _ = w.Write(data)
		return
	}
	truncated := len(data) > MAX_PREVIEW_BYTES
	if truncated {
		data = data[:MAX_PREVIEW_BYTES]
	}
	pt := getPreviewType(target.Name)
	if pt == "" {
		pt = "text"
	}
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(map[string]interface{}{
		"name":        target.Name,
		"size":        target.UncompressedSize64,
		"truncated":   truncated,
		"previewType": pt,
		"content":     string(data),
	})
}

// POST /api/file/{filename}/lock → 锁定或解锁文件
func handleToggleLock(w http.ResponseWriter, r *http.Request, rawName string) {
	safeName, fp, ok := getSafeFilePath(rawName)
	if !ok {
		writeJSONError(w, 400, "非法文件名")
		return
	}
	if _, err := os.Stat(fp); os.IsNotExist(err) {
		writeJSONError(w, 404, "文件不存在")
		return
	}
	locked := loadLockedFiles()
	var body struct {
		Locked *bool `json:"locked"`
	}
	_ = json.NewDecoder(r.Body).Decode(&body)
	var newState bool
	if body.Locked != nil {
		newState = *body.Locked
	} else {
		newState = !locked[safeName]
	}
	if newState {
		locked[safeName] = true
	} else {
		delete(locked, safeName)
	}
	saveLockedFiles(locked)
	broadcastWS(map[string]interface{}{
		"type":   "file_lock_changed",
		"name":   safeName,
		"locked": newState,
	})
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(map[string]interface{}{
		"ok":     true,
		"name":   safeName,
		"locked": newState,
	})
}

// DELETE /api/file/{filename} → 删除指定文件
func handleDeleteFile(w http.ResponseWriter, r *http.Request) {
	rawName := strings.TrimPrefix(r.URL.Path, "/api/file/")
	safeName, fp, ok := getSafeFilePath(rawName)
	if !ok {
		writeJSONError(w, 400, "缺少或非法文件名")
		return
	}
	if _, err := os.Stat(fp); os.IsNotExist(err) {
		writeJSONError(w, 404, "文件不存在")
		return
	}
	if loadLockedFiles()[safeName] {
		writeJSONError(w, 403, "文件已锁定，无法删除，请先解锁")
		return
	}
	_ = os.Remove(fp)
	broadcastWS(map[string]interface{}{
		"type": "file_removed",
		"name": safeName,
	})
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(map[string]interface{}{
		"ok":      true,
		"deleted": safeName,
	})
}

// DELETE /api/files → 清空未锁定文件
func handleClearFiles(w http.ResponseWriter, r *http.Request) {
	locked := loadLockedFiles()
	entries, _ := os.ReadDir(uploadDir)
	n := 0
	skipped := 0
	for _, entry := range entries {
		if !entry.IsDir() {
			if locked[entry.Name()] {
				skipped++
				continue
			}
			_ = os.Remove(filepath.Join(uploadDir, entry.Name()))
			n++
		}
	}
	broadcastWS(map[string]interface{}{
		"type":       "files_cleared",
		"keptLocked": skipped > 0,
	})
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(map[string]interface{}{
		"ok":                 true,
		"deletedCount":       n,
		"skippedLockedCount": skipped,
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
	mux.HandleFunc("/api/upload/check", handleUploadCheck)
	mux.HandleFunc("/api/upload/chunk", handleUploadChunk)
	mux.HandleFunc("/api/upload/merge", handleUploadMerge)
	mux.HandleFunc("/download/", handleDownload)
	mux.HandleFunc("/api/thumbnail/", handleThumbnail)
	mux.HandleFunc("/api/preview/raw/", handlePreviewRaw)
	mux.HandleFunc("/api/preview/text/", handlePreviewText)
	mux.HandleFunc("/api/preview/zip/", handlePreviewZip)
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
		rest := strings.TrimPrefix(r.URL.Path, "/api/file/")
		if r.Method == http.MethodPost && strings.HasSuffix(rest, "/lock") {
			handleToggleLock(w, r, strings.TrimSuffix(rest, "/lock"))
		} else if r.Method == http.MethodDelete {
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
	chunkDir = filepath.Join(uploadDir, "chunks")
	historyFile = "history.json"
	lockedFile = "locked_files.json"

	os.MkdirAll(uploadDir, 0755)
	os.MkdirAll(chunkDir, 0755)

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
