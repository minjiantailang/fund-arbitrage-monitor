#!/bin/bash
# 基金套利监控 - 启动看板（双击运行）
cd "$(dirname "$0")"
if [ ! -d venv ]; then
  echo "首次运行：正在创建运行环境（约 1 分钟）..."
  python3 -m venv venv
  ./venv/bin/pip install -q pandas requests fastapi "uvicorn[standard]" openpyxl
fi
echo "启动服务：http://127.0.0.1:8321 （浏览器将自动打开，关闭本窗口即退出服务）"
open "http://127.0.0.1:8321"
exec ./venv/bin/python -m uvicorn webapp.api:app --host 0.0.0.0 --port 8321
