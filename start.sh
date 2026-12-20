#!/bin/bash
# K线分析大师 · 实时行情版 一键启动
set -e
cd "$(dirname "$0")"
PORT="${PORT:-8001}"
echo "==> 安装依赖（首次较慢，约1-2分钟）"
pip install -r requirements.txt -q || pip3 install -r requirements.txt -q
echo "==> 启动服务 (0.0.0.0:${PORT})"
exec uvicorn server:app --host 0.0.0.0 --port "${PORT}"
