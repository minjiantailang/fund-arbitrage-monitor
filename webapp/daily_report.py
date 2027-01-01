"""
基金套利监控 - 每日日报（独立脚本，供定时任务调用）

用法: ./venv/bin/python webapp/daily_report.py
输出: Markdown 日报文本（服务健康 / 今日可执行事件 / 今日价差榜）
"""
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

DB_PATH = Path.home() / ".fund_arbitrage_monitor" / "fund_data.db"
EVENTS_PATH = Path.home() / ".fund_arbitrage_monitor" / "executable_events.jsonl"
SERVER_URL = "http://127.0.0.1:8321/api/stats"


def server_section(lines):
    import requests
    try:
        r = requests.get(SERVER_URL, timeout=3)
        s = r.json()["stats"]
        lines.append(f"- **监控服务**: 运行中（最后更新 {s.get('last_update', '?')}）")
        lines.append(f"- 监控基金 {s.get('total_funds', 0)} 只 | 价差机会 {s.get('opportunity_count', 0)} 个 | **可执行 {s.get('executable_count', 0)} 个**")
        if s.get("executable_count"):
            lines.append("- ⚠️ **当前存在可执行机会**，打开看板查看: http://127.0.0.1:8321")
    except Exception:
        lines.append("- **监控服务**: 未运行")
        lines.append("- 如需盘中实时提醒（发现可执行标的弹系统通知），请双击项目里的 `启动看板.command`，或把它加入系统登录项")


def events_section(lines, today):
    count = 0
    rows = []
    if EVENTS_PATH.exists():
        for line in EVENTS_PATH.read_text(encoding="utf-8").splitlines():
            try:
                e = json.loads(line)
            except Exception:
                continue
            if str(e.get("time", "")).startswith(today):
                count += 1
                rows.append(e)
    lines.append(f"## 今日可执行事件: {count} 次")
    if rows:
        for e in rows[:20]:
            lines.append(f"- {str(e.get('time'))[11:16]} {e.get('code')} {e.get('name')} "
                         f"净收益 {e.get('yield_pct')}% (申购: {e.get('sgzt')})")
    else:
        lines.append("- 无（可执行机会本来就是稀缺事件，通道关闭时的高溢价无法兑现，属正常现象）")
    lines.append("")


def spread_section(lines, today):
    lines.append("## 今日价差榜 TOP5（按扣费净收益排序，供参考）")
    if not DB_PATH.exists():
        lines.append("- 数据库不存在")
        return
    try:
        conn = sqlite3.connect(str(DB_PATH))
        rows = conn.execute(
            """
            SELECT f.code, f.name, p.nav, p.price, p.spread_pct, p.yield_pct, p.amount
            FROM fund_prices p JOIN funds f ON p.fund_code = f.code
            WHERE p.timestamp >= ?
              AND ABS(p.spread_pct) <= 50 AND p.nav > 0 AND p.price > 0
              AND p.timestamp = (SELECT MAX(p2.timestamp) FROM fund_prices p2
                                 WHERE p2.fund_code = p.fund_code)
            ORDER BY p.yield_pct DESC LIMIT 5
            """,
            (today,),
        ).fetchall()
        if not rows:
            lines.append("- 今日暂无行情数据")
        for code, name, nav, price, spread, yld, amount in rows:
            amt = f"{round((amount or 0) / 10000)}万" if amount else "--"
            lines.append(f"- {code} {name} | 价差 {spread:.2f}% | 净收益 {yld:.2f}% | 成交额 {amt}")
        conn.close()
    except Exception as e:
        lines.append(f"- 读取数据库失败: {e}")


def main():
    today = datetime.now().strftime("%Y-%m-%d")
    lines = [f"# 基金套利监控日报（{today}）", ""]
    server_section(lines)
    lines.append("")
    events_section(lines, today)
    spread_section(lines, today)
    print("\n".join(lines))


if __name__ == "__main__":
    sys.exit(main())
