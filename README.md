# 📁 File Transfer Station — 局域网文件中转站

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.10+-3776AB?logo=python&logoColor=white)](python/)
[![Go](https://img.shields.io/badge/Go-1.21+-00ADD8?logo=go&logoColor=white)](go/)
[![Rust](https://img.shields.io/badge/Rust-1.70+-CE422B?logo=rust&logoColor=white)](rust/)
[![Node.js](https://img.shields.io/badge/Node.js-18+-339933?logo=node.js&logoColor=white)](nodejs/)

一行命令启动的局域网文件/文字中转服务。支持拖拽上传、文字共享、二维码扫码、实时推送、AI 友好 API。

**四种语言实现，同一套 API，同一个功能集。**

## ✨ 特性

- 📤 文件拖拽上传 + 进度条
- 💬 文字中转 + 历史记录 + 一键复制
- 📱 手机扫码访问（同一局域网）
- 🔄 WebSocket 多设备实时同步
- 🤖 AI 友好 API（`/api/llm` 纯文档、`/api/text/json` JSON 接口）
- 📖 自动生成 Swagger 文档（`/docs`）
- ⏱️ 文件 24h 自动过期
- 🎨 现代 UI，手机端自适应

## 🚀 快速开始

### 选择一个版本

| 语言 | 启动方式 | 特点 |
|------|---------|------|
| 🐍 **Python** | `python server.py` | 零编译，改了就跑 |
| 💚 **Node.js** | `npm i && node server.js` | 前端开发者友好 |
| 🐹 **Go** | `make go && ./go/file-transfer` | 单二进制，零依赖 |
| 🦀 **Rust** | `make rust && ./rust/target/release/file-transfer-station` | 最快，8.7MB 单文件 |

### Python

```bash
cd python
pip install fastapi uvicorn python-multipart qrcode pillow websockets
python server.py --port 9800
```

### Go

```bash
make go
./go/file-transfer --port 9800
```

### Rust

```bash
make rust
./rust/target/release/file-transfer-station --port 9800
```

### Node.js

```bash
cd nodejs
npm install
node server.js --port 9800
```

启动后浏览器打开终端显示的地址，手机扫码即可访问。

## 📊 性能对比

70MB 文件上传耗时：

| 语言 | 耗时 | 说明 |
|------|------|------|
| 🦀 Rust | **0.075s** | ⚡ 最快 |
| 💚 Node.js | 0.15s | 快 |
| 🐹 Go | 0.18s | 快 |
| 🐍 Python | 1.34s | 受限于 python-multipart 解析器 |

## 📖 API 文档

所有版本共享同一套 API：

| 端点 | 方法 | 说明 |
|------|------|------|
| `/api/upload` | POST | 上传文件（`-F "file=@x.txt"`） |
| `/download/{name}` | GET | 下载文件 |
| `/api/file/{name}` | DELETE | 删除文件 |
| `/api/files` | DELETE | 清空所有文件 |
| `/api/text/json` | POST | 发文字（JSON，AI 推荐） |
| `/api/text` | POST | 发文字（表单） |
| `/api/text/history` | GET | 文字历史（`?q=&limit=`） |
| `/api/text` | DELETE | 清空文字历史 |
| `/api/info` | GET | 服务器信息 + 文件列表 |
| `/api/status` | GET | 健康检查 |
| `/api/llm` | GET | 纯文本 API 文档（喂给 LLM） |
| `/api/qrcode` | GET | 访问二维码 |
| `/docs` | GET | Swagger 交互文档 |
| `/ws` | WS | WebSocket 实时推送 |

### curl 示例

```bash
BASE=http://192.168.1.100:9800

# 上传文件
curl -X POST $BASE/api/upload -F "file=@report.pdf"

# 发文字（AI 推荐）
curl -X POST $BASE/api/text/json -H "Content-Type: application/json" \
  -d '{"text": "Hello from CLI"}'

# 列出文件
curl $BASE/api/info

# 下载
curl -O $BASE/download/file.txt

# 健康检查
curl $BASE/api/status
```

## 🤖 AI Agent 集成

本项目专为 AI Agent 设计了友好接口：

```bash
# AI 读取 API 文档
curl http://192.168.1.100:9800/api/llm

# AI 发送文字
curl -X POST http://192.168.1.100:9800/api/text/json \
  -H "Content-Type: application/json" \
  -d '{"text": "任务完成，结果如下..."}'

# AI 上传文件
curl -X POST http://192.168.1.100:9800/api/upload \
  -F "file=@analysis_result.csv"
```

## 🏗️ 项目结构

```
file-transfer/
├── python/          # Python 版（FastAPI + 单文件）
│   └── server.py
├── go/              # Go 版（标准库 + gorilla/websocket）
│   ├── main.go
│   ├── go.mod
│   └── go.sum
├── rust/            # Rust 版（actix-web + tokio）
│   ├── src/
│   │   ├── main.rs
│   │   └── index.html
│   └── Cargo.toml
├── nodejs/          # Node.js 版（Express + ws）
│   ├── server.js
│   ├── index.html
│   └── package.json
├── Makefile         # 构建脚本
├── LICENSE
├── README.md
├── CONTRIBUTING.md
└── .gitignore
```

## 🔧 配置

所有版本的配置项（在各入口文件顶部修改）：

| 配置 | 默认值 | 说明 |
|------|--------|------|
| 端口 | 9800 | `--port` 参数 |
| 最大文件 | 不限 | 上传限制 |
| 文件过期 | 24h | 自动清理 |
| 历史条数 | 50 | 文字历史保留数 |

## 🐧 systemd 部署（Linux）

```bash
sudo tee /etc/systemd/system/file-transfer.service << 'EOF'
[Unit]
Description=File Transfer Station
After=network.target

[Service]
Type=simple
User=your-user
WorkingDirectory=/path/to/file-transfer/python
ExecStart=/usr/bin/python3 server.py --port 9800
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl enable --now file-transfer
```

Python 版本亦提供便捷管理控制脚本 `python/ctl`：
```bash
cd python
./ctl status    # 查看状态
./ctl restart   # 重启服务
./ctl stop      # 停止服务
./ctl logs      # 实时日志查看
```

## 🤝 贡献

欢迎 PR！请阅读 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 📄 License

[MIT](LICENSE) © yanglinzhi
