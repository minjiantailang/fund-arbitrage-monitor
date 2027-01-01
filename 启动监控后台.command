#!/bin/bash
# 基金套利监控 - 后台常驻启动（用于登录项，不弹浏览器）
# 若已在运行则直接退出，避免重复实例
if pgrep -f "uvicorn webapp.api:app" > /dev/null 2>&1; then
  exit 0
fi
cd "$(dirname "$0")"
if [ ! -d venv ]; then
  python3 -m venv venv
  ./venv/bin/pip install -q pandas requests fastapi "uvicorn[standard]" openpyxl
fi
exec ./venv/bin/python -m uvicorn webapp.api:app --host 0.0.0.0 --port 8321
