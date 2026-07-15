.PHONY: all python go rust nodejs clean help

VERSION := 1.0.0

help: ## 显示帮助
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-10s\033[0m %s\n", $$1, $$2}'

all: go rust ## 编译所有编译型语言版本

python: ## 启动 Python 版
	cd python && python3 server.py --port 9800

go: ## 编译 Go 版
	cd go && go build -ldflags "-s -w" -o file-transfer .
	@echo "✅ Go binary: go/file-transfer ($$(du -h go/file-transfer | cut -f1))"

rust: ## 编译 Rust 版
	cd rust && cargo build --release
	@echo "✅ Rust binary: rust/target/release/file-transfer-station ($$(du -h rust/target/release/file-transfer-station | cut -f1))"

nodejs: ## 启动 Node.js 版
	cd nodejs && npm install && node server.js --port 9801

run-all: ## 同时启动所有版本 (9800-9803)
	@echo "启动所有版本..."
	@cd python && python3 server.py --port 9800 &
	@cd nodejs && node server.js --port 9801 &
	@cd go && ./file-transfer --port 9802 &
	@cd rust && ./target/release/file-transfer-station --port 9803 &
	@echo "✅ 全部启动: 9800(Python) 9801(Node.js) 9802(Go) 9803(Rust)"

clean: ## 清理构建产物
	rm -f go/file-transfer
	rm -rf rust/target
	rm -rf nodejs/node_modules
	rm -rf */uploads/*
	rm -f */history.json
