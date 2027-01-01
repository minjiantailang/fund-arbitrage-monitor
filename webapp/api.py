"""
基金套利监控 Web 服务 (FastAPI)

复用 src/models 层引擎（取数 / 套利计算 / SQLite 缓存），
为浏览器前端提供 JSON 接口。不引入任何 Qt 依赖。
"""

import json
import logging
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

# 保证能导入项目根目录下的 src 包
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

import requests

from src.models.fund_manager import get_fund_manager
from src.models.data_cleaner import get_data_cleaner

logger = logging.getLogger("webapp")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")

# 自动刷新间隔（秒），可用环境变量 FAM_AUTO_INTERVAL 覆盖
AUTO_INTERVAL = int(os.environ.get("FAM_AUTO_INTERVAL", "300"))
# 休市保活间隔（秒）
IDLE_INTERVAL = int(os.environ.get("FAM_IDLE_INTERVAL", "3600"))
# 服务端口
PORT = int(os.environ.get("FAM_PORT", "8321"))


def _market_open() -> bool:
    """A股交易时段（含盘前 9:20 起的抓取窗口），周末休市。"""
    now = datetime.now()
    if now.weekday() >= 5:
        return False
    m = now.hour * 60 + now.minute
    return (9 * 60 + 20 <= m <= 11 * 60 + 35) or (12 * 60 + 55 <= m <= 15 * 60 + 10)

app = FastAPI(title="基金套利监控 API", version="1.0.0")

manager = get_fund_manager("eastmoney")
cleaner = get_data_cleaner()

# ----------------------------------------------------------------------
# 刷新状态管理（后台线程执行，接口线程只读写状态字典）
# ----------------------------------------------------------------------
_refresh_lock = threading.Lock()
_refresh_state: Dict[str, Any] = {
    "running": False,
    "progress": 0,
    "message": "尚未刷新",
    "started_at": None,
    "finished_at": None,
    "result": None,
    "next_refresh_at": None,
}


def _set_state(**kwargs) -> None:
    with _refresh_lock:
        _refresh_state.update(kwargs)


# ----------------------------------------------------------------------
# 净值补充：东财估值接口(fundgz)已死，场内基金（尤其 ETF）拿不到参考净值。
# 改用天天基金 F10 历史净值接口逐只补 T-1 单位净值，每日缓存一次。
# ----------------------------------------------------------------------
_nav_supplement_lock = threading.Lock()
_nav_supplement_date: Optional[str] = None


def _fetch_nav_one(code: str):
    """取一只基金的最新 T-1 单位净值。返回 (code, nav or None)。"""
    try:
        r = requests.get(
            "http://api.fund.eastmoney.com/f10/lsjz",
            params={"fundCode": code, "pageIndex": 1, "pageSize": 1},
            headers={"User-Agent": "Mozilla/5.0", "Referer": "http://fundf10.eastmoney.com/"},
            timeout=8,
        )
        rows = ((r.json().get("Data") or {}).get("LSJZList")) or []
        if rows and rows[0].get("DWJZ"):
            nav = float(rows[0]["DWJZ"])
            if nav > 0:
                return code, nav
    except Exception:  # noqa: BLE001
        pass
    return code, None


def _supplement_navs() -> int:
    """给缺净值的场内基金补充 T-1 单位净值（每日一次，结果持久化）。"""
    global _nav_supplement_date
    today = datetime.now().strftime("%Y-%m-%d")
    with _nav_supplement_lock:
        if _nav_supplement_date == today:
            return 0
        _nav_supplement_date = today
    try:
        fetcher = manager.fetcher
        known = set(fetcher._nav_cache)  # noqa: SLF001 引擎内部缓存， purposely 复用
        all_codes = []
        for t in ("ETF", "LOF"):
            for f in fetcher.fetch_fund_list(t):
                if f["code"] not in known:
                    all_codes.append(f["code"])
        if not all_codes:
            logger.info("净值补充: 无缺失")
            return 0

        logger.info("净值补充: 缺失 %s 只，开始抓取 F10 净值...", len(all_codes))
        got: Dict[str, float] = {}
        with ThreadPoolExecutor(max_workers=12) as ex:
            for code, nav in ex.map(_fetch_nav_one, all_codes):
                if nav:
                    got[code] = nav
        if not got:
            logger.warning("净值补充: 本次未获取到任何净值")
            return 0

        # 注入引擎缓存并持久化（引擎重启后可从 blob 恢复）
        fetcher._nav_cache.update(got)  # noqa: SLF001
        blob = fetcher.db.get_setting("nav_cache_blob")
        try:
            merged = json.loads(blob) if blob else {}
        except Exception:  # noqa: BLE001
            merged = {}
        merged.update(got)
        fetcher.db.set_setting("nav_cache_blob", json.dumps(merged))
        fetcher.db.set_setting("nav_cache_updated_at", str(datetime.now()))
        logger.info("净值补充完成: 新增 %s / 缺失 %s", len(got), len(all_codes))
        return len(got)
    except Exception:  # noqa: BLE001
        logger.exception("净值补充失败")
        return 0


def _run_refresh() -> Dict[str, Any]:
    """
    执行一轮完整刷新（净值补充 → ETF → LOF → 申购状态核查）。
    分阶段更新进度；每轮结束时做可执行检测，新增即通知。
    """
    started = datetime.now()
    _set_state(running=True, progress=5, message="开始刷新...", started_at=started.isoformat(),
               finished_at=None, result=None)

    total_opportunities = 0
    counts = {}
    executable: List[Dict[str, Any]] = []

    try:
        # 先补净值（每日一次，缺多少抓多少；覆盖 ETF/LOF 场内基金）
        _set_state(progress=8, message="检查/补充参考净值（每日一次）...")
        _supplement_navs()

        steps = [
            ("ETF", 10, "正在获取 ETF 行情..."),
            ("LOF", 50, "正在获取 LOF 行情..."),
        ]
        for fund_type, progress, message in steps:
            _set_state(progress=progress, message=message)
            data = manager.fetcher.fetch_etf_data([]) if fund_type == "ETF" else manager.fetcher.fetch_lof_data([])
            counts[fund_type] = len(data)
            _set_state(progress=progress + 20,
                       message=f"{fund_type} 行情已获取（{len(data)} 只），计算套利中...")
            result = manager._process_fund_data(data, fund_type)
            total_opportunities += result.get("opportunities", 0)

        # 申购状态轮询 + 可执行检测（通道开放与否随时变化，每轮实查）
        _set_state(progress=95, message="检查申购状态...")
        latest = _clean_funds()
        _poll_subscription_status([f for f in latest if f.get("is_opportunity")][:400])
        _attach_status(latest)
        executable = [f for f in latest if _is_executable(f)]
        exec_codes = {f["code"] for f in executable}
        if exec_codes != _last_executable_codes:
            new_ones = [f for f in executable if f["code"] not in _last_executable_codes]
            if new_ones:
                _handle_new_executable(new_ones)
            _last_executable_codes.clear()
            _last_executable_codes.update(exec_codes)
            logger.info("可执行机会集合更新: %s 个", len(exec_codes))

        elapsed = (datetime.now() - started).total_seconds()
        final = {
            "success": True,
            "elapsed_seconds": round(elapsed, 2),
            "total_funds": sum(counts.values()),
            "etf_funds": counts.get("ETF", 0),
            "lof_funds": counts.get("LOF", 0),
            "total_opportunities": total_opportunities,
            "executable_count": len(executable),
            "timestamp": started.isoformat(),
        }
        _set_state(running=False, progress=100, message="刷新完成", finished_at=datetime.now().isoformat(),
                   result=final, next_refresh_at=(datetime.now().timestamp() + AUTO_INTERVAL))
        logger.info("刷新完成: %s", final)
        return final
    except Exception as e:  # noqa: BLE001
        logger.exception("刷新失败")
        final = {"success": False, "error": str(e), "timestamp": started.isoformat()}
        _set_state(running=False, progress=100, message=f"刷新失败: {e}",
                   finished_at=datetime.now().isoformat(), result=final,
                   next_refresh_at=(datetime.now().timestamp() + AUTO_INTERVAL))
        return final


def _start_refresh_thread() -> bool:
    """启动刷新线程；已在刷新中则返回 False。"""
    with _refresh_lock:
        if _refresh_state["running"]:
            return False
    t = threading.Thread(target=_run_refresh, name="fam-refresh", daemon=True)
    t.start()
    return True


@app.on_event("startup")
def _startup() -> None:
    # 启动时立即刷新一轮，保证打开页面就有当天数据
    threading.Thread(target=_run_refresh, name="fam-first", daemon=True).start()
    threading.Thread(target=_auto_refresh_loop, name="fam-auto", daemon=True).start()
    logger.info("Web 服务已启动，自动刷新间隔 %s 秒", AUTO_INTERVAL)


def _auto_refresh_loop() -> None:
    """交易时段每 AUTO_INTERVAL 秒刷新；休市时每小时低频保活一次。"""
    while True:
        if _market_open():
            time.sleep(AUTO_INTERVAL)
            _run_refresh()
        else:
            time.sleep(IDLE_INTERVAL)
            logger.info("休市时段保活刷新")
            _run_refresh()


# ----------------------------------------------------------------------
# API 接口
# ----------------------------------------------------------------------

# ----------------------------------------------------------------------
# 数据合理性过滤
# 现实中 ETF/LOF 场内外价差极少超过 ±15%，超过 ±50% 基本是坏数据
# （场外净值误入场内价、货币基金份额价、抓取失败占位值等）
# ----------------------------------------------------------------------
MAX_PLAUSIBLE_SPREAD = 50.0
# 只展示最近 N 分钟内有行情的基金：停牌/无行情的基金留下的是旧价差，会误导
FRESH_WINDOW_MINUTES = float(os.environ.get("FAM_FRESH_WINDOW", "30"))


def _fresh(f: Dict[str, Any]) -> bool:
    """行情时间戳落在新鲜窗口内。"""
    ts = f.get("timestamp")
    if not ts:
        return False
    try:
        dt = datetime.fromisoformat(str(ts))
        return (datetime.now() - dt).total_seconds() <= FRESH_WINDOW_MINUTES * 60
    except ValueError:
        return False


def _plausible(f: Dict[str, Any]) -> bool:
    nav, price, spread = f.get("nav"), f.get("price"), f.get("spread_pct")
    if nav is None or price is None or spread is None:
        return False
    if nav <= 0 or price <= 0:
        return False
    if abs(spread) > MAX_PLAUSIBLE_SPREAD:
        return False
    # 净值与价格相差 3 倍以上视为异类数据
    ratio = price / nav
    return 1 / 3 <= ratio <= 3


# ----------------------------------------------------------------------
# 可操作性判据：价差大只是必要条件，通道开放才可执行
# ----------------------------------------------------------------------
QDII_KW = ("QDII", "纳斯达克", "纳指", "标普", "道琼斯", "恒生", "H股", "国企指数", "原油", "油气",
           "石油", "海外", "美国", "日本", "德国", "法国", "英国", "印度", "越南", "全球", "世界",
           "亚洲", "亚太", "新兴市场", "美元", "黄金主题", "互联网")
LOCK_KW = ("定开", "定期开放", "封闭", "持有")  # 封闭期无申赎 / 份额带锁定期
EXEC_MIN_YIELD = 1.5      # 扣费净收益下限 %：覆盖 T+2 到账期间波动
EXEC_MIN_AMOUNT = 100.0   # 当日成交额下限（万元）


def _is_reit(f: Dict[str, Any]) -> bool:
    return str(f.get("code", "")).startswith(("508", "1801")) or "REIT" in str(f.get("name", "")).upper()


def _is_qdii(f: Dict[str, Any]) -> bool:
    return any(k in str(f.get("name", "")) for k in QDII_KW)


def _is_locked(f: Dict[str, Any]) -> bool:
    return any(k in str(f.get("name", "")) for k in LOCK_KW)


def _infeasibility_reason(f: Dict[str, Any]) -> Optional[str]:
    """返回不可执行的原因；None 表示通过了结构性判据（申购状态另查）。"""
    code, name = str(f.get("code", "")), str(f.get("name", ""))
    if _is_reit(f):
        return "REIT 无常规申购通道"
    if f.get("type") == "ETF":
        return "ETF 需实物股票篮子申购，个人不可操作"
    if _is_qdii(f):
        return "QDII/跨境：净值滞后伪溢价且申购普遍受限"
    if _is_locked(f):
        return "定开/封闭/持有期：封闭期内无申赎"
    return None


def _is_executable(f: Dict[str, Any]) -> bool:
    """六条判据全过才算真机会（申购状态要求'开放申购'）。"""
    if _infeasibility_reason(f):
        return False
    if (f.get("yield_pct") or 0) < EXEC_MIN_YIELD:
        return False
    if ((f.get("amount") or 0) / 10000.0) < EXEC_MIN_AMOUNT:
        return False
    if str(f.get("sgzt") or "") != "开放申购":
        return False
    return True


# ----------------------------------------------------------------------
# 申购状态轮询：通道开放与否随时变化，每轮刷新后对候选基金并发实查
# ----------------------------------------------------------------------
_status_cache: Dict[str, Dict[str, Any]] = {}  # code -> {sgzt, shzt, checked_at}
_status_lock = threading.Lock()
_last_executable_codes: set = set()  # 上一轮可执行集合，用于"新增即通知"


def _fetch_subscription_status(code: str):
    try:
        r = requests.get(
            "https://fundmobapi.eastmoney.com/FundMNewApi/FundMNBasicInformation",
            params={"FCODE": code, "deviceid": "Wap", "plat": "Wap", "product": "EFund", "version": "6.2.8"},
            headers={"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X)"},
            timeout=8,
        )
        d = (r.json() or {}).get("Datas") or {}
        sgzt, shzt = d.get("SGZT"), d.get("SHZT")
        if sgzt:
            return code, {"sgzt": sgzt, "shzt": shzt, "checked_at": datetime.now().isoformat(timespec="seconds")}
    except Exception:  # noqa: BLE001
        pass
    return code, None


def _poll_subscription_status(funds: List[Dict[str, Any]]) -> None:
    """对候选机会基金并发查申购状态，更新缓存（失败保留旧值）。"""
    codes = []
    seen = set()
    for f in funds:
        code = str(f.get("code", ""))
        if code and code not in seen:
            seen.add(code)
            codes.append(code)
    if not codes:
        return
    logger.info("申购状态轮询: %s 只候选", len(codes))
    with ThreadPoolExecutor(max_workers=12) as ex:
        results = list(ex.map(_fetch_subscription_status, codes))
    with _status_lock:
        for code, st in results:
            if st:
                _status_cache[code] = st
    with _status_lock:
        logger.info("申购状态缓存: %s 只", len(_status_cache))


def _attach_status(funds: List[Dict[str, Any]]) -> None:
    with _status_lock:
        for f in funds:
            st = _status_cache.get(str(f.get("code", "")))
            if st:
                f["sgzt"] = st["sgzt"]
                f["shzt"] = st["shzt"]
                f["status_checked_at"] = st["checked_at"]


def _handle_new_executable(current_codes: List[Dict[str, Any]]) -> None:
    """可执行集合出现新成员：落盘事件 + 弹 macOS 系统通知（仅本地运行时有效）。"""
    import subprocess

    events_path = Path.home() / ".fund_arbitrage_monitor" / "executable_events.jsonl"
    try:
        events_path.parent.mkdir(exist_ok=True)
    except Exception:  # noqa: BLE001
        pass

    for f in current_codes:
        # 1. 事件落盘（供日报统计）
        try:
            event = {
                "time": datetime.now().isoformat(timespec="seconds"),
                "code": f.get("code"),
                "name": f.get("name"),
                "type": f.get("type"),
                "nav": f.get("nav"),
                "price": f.get("price"),
                "spread_pct": f.get("spread_pct"),
                "yield_pct": f.get("yield_pct"),
                "amount": f.get("amount"),
                "sgzt": f.get("sgzt"),
            }
            with open(events_path, "a", encoding="utf-8") as fp:
                fp.write(json.dumps(event, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001
            pass
        # 2. 系统通知
        try:
            msg = f"{f.get('name')} 净收益{(f.get('yield_pct') or 0):.2f}% 申购开放，当前可执行"
            subprocess.run(
                ["osascript", "-e", f'display notification "{msg}" with title "基金套利监控" sound name "Glass"'],
                timeout=5, capture_output=True,
            )
        except Exception:  # noqa: BLE001
            pass
        break  # 一次最多弹一条，避免轰炸


def _compute_stats(funds: List[Dict[str, Any]]) -> Dict[str, Any]:
    """基于清洗+合理性过滤后的数据计算统计（替代引擎对原始数据的统计）。"""
    etf = sum(1 for f in funds if f.get("type") == "ETF")
    lof = sum(1 for f in funds if f.get("type") == "LOF")
    opp = sum(1 for f in funds if f.get("is_opportunity", False))
    spreads = [f.get("spread_pct") for f in funds if f.get("spread_pct") is not None]
    return {
        "total_funds": len(funds),
        "etf_count": etf,
        "lof_count": lof,
        "opportunity_count": opp,
        "avg_spread": round(sum(spreads) / len(spreads), 2) if spreads else 0.0,
        "max_spread": round(max(spreads), 2) if spreads else 0.0,
        "min_spread": round(min(spreads), 2) if spreads else 0.0,
        "last_update": funds[0].get("timestamp") if funds else None,
    }


def _clean_funds(fresh_only: bool = True) -> List[Dict[str, Any]]:
    """取数 → 清洗 → 合理性过滤 → 新鲜度过滤，Web 层统一入口。"""
    out = [f for f in cleaner.clean(manager.get_latest_prices()) if _plausible(f)]
    if fresh_only:
        out = [f for f in out if _fresh(f)]
    return out


@app.get("/api/stats")
def api_stats() -> Dict[str, Any]:
    """统计概览 + 刷新状态。"""
    all_funds = _clean_funds()
    stats = _compute_stats(all_funds)
    _attach_status(all_funds)
    stats["executable_count"] = sum(1 for f in all_funds if _is_executable(f))
    with _refresh_lock:
        state = dict(_refresh_state)
    return {"stats": stats, "refresh": state}


@app.get("/api/funds")
def api_funds(
    fund_type: str = Query("all", pattern="^(all|ETF|LOF)$"),
    min_yield: Optional[float] = Query(None, description="净收益率下限 %"),
    max_yield: Optional[float] = Query(None, description="净收益率上限 %"),
    min_spread: Optional[float] = Query(None, description="价差下限 %"),
    max_spread: Optional[float] = Query(None, description="价差上限 %"),
    only_opportunities: bool = Query(False),
    executable_only: bool = Query(False, description="仅看真实可执行（六条判据全过）"),
    search: str = Query("", max_length=50),
    sort: str = Query("yield_desc", pattern="^(yield_desc|yield_asc|spread_desc|spread_asc|code_asc|name_asc)$"),
    limit: int = Query(0, ge=0, le=10000, description="0 表示不限制"),
) -> Dict[str, Any]:
    """筛选并排序基金列表（数据经清洗规则 + 合理性过滤）。"""
    funds = _clean_funds()

    keyword = search.strip().lower()
    out: List[Dict[str, Any]] = []
    for f in funds:
        if fund_type != "all" and f.get("type") != fund_type:
            continue
        spread = f.get("spread_pct")
        if spread is None:
            continue
        if min_spread is not None and spread < min_spread:
            continue
        if max_spread is not None and spread > max_spread:
            continue
        y = f.get("yield_pct")
        if y is None:
            y = 0.0
        if min_yield is not None and y < min_yield:
            continue
        if max_yield is not None and y > max_yield:
            continue
        if only_opportunities and not f.get("is_opportunity", False):
            continue
        if keyword and keyword not in str(f.get("code", "")).lower() and keyword not in str(f.get("name", "")).lower():
            continue
        out.append(f)

    _attach_status(out)
    if executable_only:
        out = [f for f in out if _is_executable(f)]

    sort_keys = {
        "yield_desc": lambda x: (-(x.get("yield_pct") or 0), x.get("code", "")),
        "yield_asc": lambda x: ((x.get("yield_pct") or 0), x.get("code", "")),
        "spread_desc": lambda x: (-(x.get("spread_pct") or 0), x.get("code", "")),
        "spread_asc": lambda x: ((x.get("spread_pct") or 0), x.get("code", "")),
        "code_asc": lambda x: x.get("code", ""),
        "name_asc": lambda x: x.get("name", ""),
    }
    out.sort(key=sort_keys.get(sort, sort_keys["yield_desc"]))

    total = len(out)
    if limit > 0:
        out = out[:limit]
    return {"total": total, "funds": out}


@app.post("/api/refresh")
def api_refresh() -> Dict[str, Any]:
    """手动触发一次刷新。"""
    started = _start_refresh_thread()
    if not started:
        return {"started": False, "message": "刷新已在进行中"}
    return {"started": True, "message": "刷新已启动"}


@app.get("/api/refresh/status")
def api_refresh_status() -> Dict[str, Any]:
    """当前刷新进度。"""
    with _refresh_lock:
        return dict(_refresh_state)


@app.get("/api/history/{fund_code}")
def api_history(fund_code: str, days: int = Query(30, ge=1, le=180)) -> Dict[str, Any]:
    """基金溢价率历史（来自本地缓存库）。"""
    if not fund_code.isdigit() or len(fund_code) != 6:
        raise HTTPException(status_code=400, detail="基金代码必须是 6 位数字")
    history = manager.get_price_history(fund_code, days)
    # 按时间正序返回，方便绘图
    history.sort(key=lambda x: x.get("timestamp") or "")
    return {"fund_code": fund_code, "days": days, "count": len(history), "history": history}


@app.get("/api/export")
def api_export(
    fmt: str = Query("csv", pattern="^(csv|json)$"),
    fund_type: str = Query("all", pattern="^(all|ETF|LOF)$"),
    only_opportunities: bool = Query(False),
):
    """导出当前列表数据（所见即所得）。"""
    funds = _clean_funds()
    if fund_type != "all":
        funds = [f for f in funds if f.get("type") == fund_type]
    if only_opportunities:
        funds = [f for f in funds if f.get("is_opportunity", False)]

    import csv
    import io

    if fmt == "json":
        return JSONResponse(content=funds, headers={
            "Content-Disposition": f"attachment; filename=funds_{datetime.now():%Y%m%d_%H%M%S}.json"
        })

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(funds[0].keys()) if funds else ["code"], extrasaction="ignore")
    writer.writeheader()
    writer.writerows(funds)
    content = "\ufeff" + buf.getvalue()  # BOM 便于 Excel 打开
    return JSONResponse(content=content, media_type="text/csv; charset=utf-8", headers={
        "Content-Disposition": f"attachment; filename=funds_{datetime.now():%Y%m%d_%H%M%S}.csv"
    })


# 静态资源与首页
app.mount("/static", StaticFiles(directory=ROOT / "webapp" / "static"), name="static")


@app.get("/")
def index():
    return FileResponse(ROOT / "webapp" / "static" / "index.html")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=PORT)
