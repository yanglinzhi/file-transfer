# 贡献指南

感谢你对本项目的兴趣！

## 如何贡献

### 报告 Bug

1. 在 Issues 中搜索是否已有相同问题
2. 创建新 Issue，包含：
   - 你使用的版本（Python/Go/Rust/Node.js）
   - 操作系统和浏览器
   - 复现步骤
   - 期望行为 vs 实际行为
   - 控制台报错信息（如有）

### 提交代码

1. Fork 本仓库
2. 创建分支：`git checkout -b feature/your-feature`
3. 提交更改：`git commit -m "feat: 描述你的改动"`
4. 推送：`git push origin feature/your-feature`
5. 创建 Pull Request

### Commit 规范

使用 [Conventional Commits](https://www.conventionalcommits.org/) 格式：

- `feat:` 新功能
- `fix:` 修复 Bug
- `docs:` 文档更新
- `style:` 代码格式（不影响功能）
- `refactor:` 重构
- `perf:` 性能优化
- `test:` 测试
- `chore:` 构建/工具链

### 代码风格

- **Python**: PEP 8
- **Go**: `gofmt` 格式化
- **Rust**: `cargo fmt` 格式化
- **Node.js**: 标准风格

### 多语言版本同步

本项目有 Python/Go/Rust/Node.js 四个版本，功能应保持一致。如果你改动了 API 或前端，请确保所有版本同步更新。

## 开发环境

```bash
# 克隆
git clone https://github.com/your-username/file-transfer.git
cd file-transfer

# Python
pip install fastapi uvicorn python-multipart qrcode pillow
python python/server.py

# Go
cd go && go build -o file-transfer . && ./file-transfer

# Rust
cd rust && cargo build --release && ./target/release/file-transfer-station

# Node.js
cd nodejs && npm install && node server.js
```

## License

提交代码即表示你同意将代码以 [MIT License](LICENSE) 发布。
