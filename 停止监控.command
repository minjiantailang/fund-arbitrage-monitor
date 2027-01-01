#!/bin/bash
# 基金套利监控 - 停止后台监控服务
pkill -f "uvicorn webapp.api:app" && echo "监控服务已停止" || echo "没有发现运行中的监控服务"
