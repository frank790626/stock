#!/usr/bin/env python3
"""Fetch Yahoo Finance 6mo daily bars, update data/snapshot.json, and notify on events."""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import random
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from trendline import compute_detail, parse_yahoo_chart

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config" / "stocks.json"
SNAPSHOT_PATH = ROOT / "data" / "snapshot.json"
EVENTS_PATH = ROOT / "data" / "events.json"
REPORT_PATH = ROOT / "data" / "latest_report.md"

NY_TZ = ZoneInfo("America/New_York")
TAIPEI_TZ = ZoneInfo("Asia/Taipei")

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

YAHOO_HOSTS = ("query1.finance.yahoo.com", "query2.finance.yahoo.com")

SLOT_LABELS = {
    "pre15": "盤前15分",
    "open3": "開盤後3分",
    "open15": "開盤後15分",
    "open60": "開盤後1小時",
    "close": "美股收盤",
    "manual": "手動更新",
}


# ------------------------------------------------------------------ US holidays
def _observed_fixed(year: int, month: int, day: int) -> date:
    d = date(year, month, day)
    if d.weekday() == 5:  # Saturday -> Friday
        return d - timedelta(days=1)
    if d.weekday() == 6:  # Sunday -> Monday
        return d + timedelta(days=1)
    return d


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    next_month = date(year + (month == 12), (month % 12) + 1, 1)
    last = next_month - timedelta(days=1)
    offset = (last.weekday() - weekday) % 7
    return last - timedelta(days=offset)


def _easter_sunday(year: int) -> date:
    """Anonymous Gregorian algorithm for Easter Sunday."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def nyse_holidays(year: int) -> set[date]:
    holidays = {
        _observed_fixed(year, 1, 1),          # New Year's Day
        _nth_weekday(year, 1, 0, 3),          # Martin Luther King Jr. Day
        _nth_weekday(year, 2, 0, 3),          # Presidents' Day
        _easter_sunday(year) - timedelta(days=2),  # Good Friday
        _last_weekday(year, 5, 0),            # Memorial Day
        _observed_fixed(year, 6, 19),         # Juneteenth
        _observed_fixed(year, 7, 4),          # Independence Day
        _nth_weekday(year, 9, 0, 1),          # Labor Day
        _nth_weekday(year, 11, 3, 4),         # Thanksgiving Day
        _observed_fixed(year, 12, 25),        # Christmas Day
    }
    # If Jan 1 of next year is Saturday, observed Friday is Dec 31 of this year.
    if date(year + 1, 1, 1).weekday() == 5:
        holidays.add(date(year, 12, 31))
    return holidays


def is_us_trading_day(d: date) -> bool:
    return d.weekday() < 5 and d not in nyse_holidays(d.year)


def evaluate_schedule(now_utc: datetime | None = None, cron: str = "") -> tuple[bool, str, str]:
    """Return (should_run, slot, reason) for GitHub Actions cron triggers.

    Covers both EDT (UTC-4) and EST (UTC-5) by checking America/New_York wall
    clock time and skipping US market holidays cleanly.
    """
    now_utc = now_utc or datetime.now(timezone.utc)
    now_ny = now_utc.astimezone(NY_TZ)
    now_tpe = now_utc.astimezone(TAIPEI_TZ)
    cron = (cron or "").strip()

    if cron == "5 0 * * 2-6":
        us_session_day = now_ny.date()
        if is_us_trading_day(us_session_day):
            return True, "close", f"Taipei 08:05 post-close run for US {us_session_day}"
        return False, "close", f"US holiday/non-trading day ({us_session_day}), skipping post-close run"

    cron_map = {
        "15 13,14 * * 1-5": ("pre15", 9),
        "33 13,14 * * 1-5": ("open3", 9),
        "45 13,14 * * 1-5": ("open15", 9),
        "30 14,15 * * 1-5": ("open60", 10),
    }
    if cron in cron_map:
        slot, target_hour = cron_map[cron]
        if not is_us_trading_day(now_ny.date()):
            return False, "skip", f"US market closed/holiday on {now_ny.date()}"
        # Match target NY hour (or allow up to +15m rollover into next hour for 09:45 cron jitter)
        ny_mins = now_ny.hour * 60 + now_ny.minute
        if now_ny.hour == target_hour or (slot == "open15" and (10 * 60) <= ny_mins <= (10 * 60 + 15)):
            return True, slot, f"Matched {slot} ({cron}) at {now_ny.strftime('%Y-%m-%d %H:%M %Z')}"
        return False, "skip", f"DST offset firing for {slot} ({now_ny.strftime('%Y-%m-%d %H:%M %Z')})"

    # Fallback when no cron string is passed: check Taipei 08:05 then NY slots.
    tpe_mins = now_tpe.hour * 60 + now_tpe.minute
    if now_tpe.weekday() in (1, 2, 3, 4, 5) and (8 * 60 - 5) <= tpe_mins <= (8 * 60 + 35):
        us_session_day = now_ny.date()
        if is_us_trading_day(us_session_day):
            return True, "close", f"Taipei morning post-close run for US {us_session_day}"
        return False, "close", f"US holiday/non-trading day ({us_session_day}), skipping post-close run"

    if not is_us_trading_day(now_ny.date()):
        return False, "skip", f"US market closed/holiday on {now_ny.date()}"

    ny_mins = now_ny.hour * 60 + now_ny.minute
    windows = [
        ("pre15", 9 * 60 + 5, 9 * 60 + 27),
        ("open3", 9 * 60 + 32, 9 * 60 + 42),
        ("open15", 9 * 60 + 43, 10 * 60 + 10),
        ("open60", 10 * 60 + 20, 10 * 60 + 55),
    ]
    for slot, lo, hi in windows:
        if lo <= ny_mins <= hi:
            return True, slot, f"Matched NY window {slot} at {now_ny.strftime('%Y-%m-%d %H:%M %Z')}"

    return False, "skip", f"Outside scheduled NY slots ({now_ny.strftime('%Y-%m-%d %H:%M %Z')})"


# ------------------------------------------------------------------ Yahoo fetch
def fetch_symbol(symbol: str, yahoo_map: dict[str, str], retries: int = 3) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    yahoo_sym = yahoo_map.get(symbol, symbol)
    encoded = urllib.parse.quote(yahoo_sym, safe="")
    last_err: Exception | None = None

    for attempt in range(retries):
        host = YAHOO_HOSTS[attempt % len(YAHOO_HOSTS)]
        url = f"https://{host}/v8/finance/chart/{encoded}?range=6mo&interval=1d"
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/json,text/plain,*/*",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"HTTP {resp.status}")
                payload = json.loads(resp.read().decode("utf-8"))
            return parse_yahoo_chart(symbol, payload)
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, ValueError, RuntimeError) as exc:
            last_err = exc
            if attempt + 1 < retries:
                time.sleep((0.8 * (2**attempt)) + random.uniform(0.05, 0.35))

    raise RuntimeError(f"{symbol} ({yahoo_sym}) fetch failed: {last_err}")


def detect_market_mode(slot: str, metas: list[dict[str, Any]], now_utc: datetime) -> tuple[str, str]:
    states = [m.get("marketState") for m in metas if m.get("marketState")]
    if slot in ("open3", "open15", "open60") or states.count("REGULAR") >= max(3, len(states) // 4):
        return "intraday", "盤中現價"
    if slot == "pre15" or states.count("PRE") >= max(3, len(states) // 4):
        return "pre", "盤前參考"
    if slot == "close":
        return "close", "美股收盤"
    # Manual run fallback: infer from NY session hours
    now_ny = now_utc.astimezone(NY_TZ)
    mins = now_ny.hour * 60 + now_ny.minute
    if is_us_trading_day(now_ny.date()) and (9 * 60 + 30) <= mins < (16 * 60):
        return "intraday", "盤中現價"
    return "close", "美股收盤"


def _df_to_bars(df: Any) -> list[dict[str, Any]]:
    """Convert a yfinance OHLCV DataFrame for one symbol into deduplicated bars."""
    from trendline import dedupe_bars, js_round

    if df is None or getattr(df, "empty", True):
        return []

    raw_bars: list[dict[str, Any]] = []
    for idx, row in df.iterrows():
        try:
            o = row["Open"]
            h = row["High"]
            l = row["Low"]
            c = row["Close"]
            v = row["Volume"]
        except Exception:
            continue
        # Skip NaN rows
        if any(x != x or x is None for x in (o, h, l, c)):
            continue
        vol = 0 if (v != v or v is None) else int(round(float(v)))

        if hasattr(idx, "tzinfo") and idx.tzinfo is not None:
            d_str = idx.astimezone(NY_TZ).strftime("%Y-%m-%d")
        else:
            d_str = str(idx)[:10]

        raw_bars.append(
            {
                "date": d_str,
                "o": js_round(float(o), 4),
                "h": js_round(float(h), 4),
                "l": js_round(float(l), 4),
                "c": js_round(float(c), 4),
                "v": vol,
            }
        )
    return dedupe_bars(raw_bars)


def fetch_all_yfinance(items: list[dict[str, str]], yahoo_map: dict[str, str]) -> tuple[dict[str, list[dict[str, Any]]], list[str]]:
    """Batch-fetch 6mo daily bars via yfinance (uses curl_cffi browser impersonation)."""
    import yfinance as yf  # type: ignore

    sym_to_yahoo = {item["symbol"]: yahoo_map.get(item["symbol"], item["symbol"]) for item in items}
    yahoo_to_syms: dict[str, list[str]] = {}
    for sym, ysym in sym_to_yahoo.items():
        yahoo_to_syms.setdefault(ysym, []).append(sym)

    unique_yahoo = list(yahoo_to_syms.keys())
    fetched: dict[str, list[dict[str, Any]]] = {}
    chunk_size = 25

    for start in range(0, len(unique_yahoo), chunk_size):
        chunk = unique_yahoo[start : start + chunk_size]
        if start > 0:
            time.sleep(1.2)
        try:
            data = yf.download(
                tickers=chunk,
                period="6mo",
                interval="1d",
                group_by="ticker",
                auto_adjust=False,
                actions=False,
                progress=False,
                threads=4,
                timeout=20,
            )
        except Exception as exc:
            print(f"[WARN] yfinance chunk {start}:{start+len(chunk)} failed: {exc}", file=sys.stderr)
            continue

        if data is None or getattr(data, "empty", True):
            continue

        if len(chunk) == 1:
            ysym = chunk[0]
            bars = _df_to_bars(data)
            if len(bars) >= 10:
                for sym in yahoo_to_syms[ysym]:
                    fetched[sym] = bars
        else:
            top_cols = set(data.columns.get_level_values(0)) if hasattr(data.columns, "get_level_values") else set()
            for ysym in chunk:
                if ysym not in top_cols:
                    continue
                try:
                    sub = data[ysym]
                except Exception:
                    continue
                bars = _df_to_bars(sub)
                if len(bars) >= 10:
                    for sym in yahoo_to_syms[ysym]:
                        fetched[sym] = bars

    # Retry missing symbols individually once with gentle pacing
    missing: list[str] = []
    for item in items:
        sym = item["symbol"]
        if sym in fetched:
            continue
        ysym = sym_to_yahoo[sym]
        time.sleep(0.4)
        try:
            hist = yf.Ticker(ysym).history(period="6mo", interval="1d", auto_adjust=False, actions=False)
            bars = _df_to_bars(hist)
            if len(bars) >= 10:
                fetched[sym] = bars
                continue
        except Exception as exc:
            print(f"[WARN] yfinance retry {sym} ({ysym}) failed: {exc}", file=sys.stderr)
        missing.append(sym)

    return fetched, missing


def fetch_all_bars(config: dict[str, Any], slot: str, max_workers: int = 6) -> dict[str, Any]:
    existing: dict[str, Any] = {}
    if SNAPSHOT_PATH.exists():
        with SNAPSHOT_PATH.open("r", encoding="utf-8") as f:
            existing = json.load(f)
    existing_bars: dict[str, list[list[Any]]] = existing.get("bars") or {}

    items = config["main"] + config["watch"]
    yahoo_map = config.get("yahooSymbolMap") or {}

    bars_out: dict[str, list[list[Any]]] = {}
    metas: list[dict[str, Any]] = []
    missing: list[str] = []
    live_count = 0

    used_yfinance = False
    try:
        import yfinance  # noqa: F401
        used_yfinance = True
    except ImportError:
        used_yfinance = False

    if used_yfinance:
        print("Using yfinance batch fetcher...")
        fetched_map, missing = fetch_all_yfinance(items, yahoo_map)
        for item in items:
            sym = item["symbol"]
            bars = fetched_map.get(sym)
            if bars is not None:
                bars_out[sym] = [[b["date"], b["o"], b["h"], b["l"], b["c"], b["v"]] for b in bars]
                live_count += 1
            elif sym in existing_bars:
                bars_out[sym] = existing_bars[sym]
    else:
        print("yfinance not installed; falling back to urllib fetcher...")

        def _job(item: dict[str, str]) -> tuple[str, list[dict[str, Any]] | None, dict[str, Any] | None, str | None]:
            sym = item["symbol"]
            try:
                bars, meta = fetch_symbol(sym, yahoo_map)
                return sym, bars, meta, None
            except Exception as exc:
                return sym, None, None, str(exc)

        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            for sym, bars, meta, err in pool.map(_job, items):
                if bars is not None:
                    bars_out[sym] = [[b["date"], b["o"], b["h"], b["l"], b["c"], b["v"]] for b in bars]
                    if meta:
                        metas.append(meta)
                    live_count += 1
                else:
                    print(f"[WARN] {err}", file=sys.stderr)
                    missing.append(sym)
                    if sym in existing_bars:
                        bars_out[sym] = existing_bars[sym]

    total = len(items)
    if live_count < total * 0.5:
        raise RuntimeError(
            f"Aborting snapshot overwrite: only {live_count}/{total} symbols succeeded from Yahoo Finance."
        )

    now_utc = datetime.now(timezone.utc)
    now_tpe = now_utc.astimezone(TAIPEI_TZ)
    market_mode, market_label = detect_market_mode(slot, metas, now_utc)

    latest_data_date = ""
    for rows in bars_out.values():
        if rows and rows[-1][0] > latest_data_date:
            latest_data_date = rows[-1][0]

    snapshot = {
        "asOf": now_tpe.strftime("%Y-%m-%d"),
        "dataDate": latest_data_date or now_tpe.strftime("%Y-%m-%d"),
        "updatedAtUtc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "updatedAtTaipei": now_tpe.strftime("%Y-%m-%d %H:%M"),
        "slot": slot,
        "slotLabel": SLOT_LABELS.get(slot, slot),
        "marketMode": market_mode,
        "marketLabel": market_label,
        "source": "Yahoo Finance",
        "liveCount": live_count,
        "totalCount": total,
        "missing": missing,
        "bars": bars_out,
    }
    SNAPSHOT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with SNAPSHOT_PATH.open("w", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False, separators=(",", ":"))

    print(
        f"Updated {SNAPSHOT_PATH}: {live_count}/{total} live, {len(missing)} missing, "
        f"dataDate={snapshot['dataDate']}, mode={market_label}"
    )
    return snapshot


# ----------------------------------------------------------- event evaluation
def _fmt_vol(ratio: float | None) -> str:
    return f"{ratio:.2f}x 5日均量" if ratio is not None else "量比無資料"


def _fmt_line_event(detail: dict[str, Any], kind: str) -> dict[str, Any]:
    trend = detail["down"] if kind in ("justBreakout", "confirmBreakout", "nearDown") else detail["up"]
    return {
        "symbol": detail["symbol"],
        "name": detail["name"],
        "list": detail["list"],
        "event": kind,
        "close": detail["close"],
        "changePct": detail["changePct"],
        "lineValue": trend["lineValue"] if trend else None,
        "distPct": trend["distPct"] if trend else None,
        "volRatio": detail["volRatio"],
        "dataDate": detail["dataDate"],
    }


def _fmt_ma60_event(detail: dict[str, Any], kind: str) -> dict[str, Any]:
    return {
        "symbol": detail["symbol"],
        "name": detail["name"],
        "list": detail["list"],
        "event": kind,
        "close": detail["close"],
        "changePct": detail["changePct"],
        "lineValue": detail["ma60"]["value"],
        "distPct": detail["ma60"]["distPct"],
        "volRatio": detail["volRatio"],
        "dataDate": detail["dataDate"],
    }


def evaluate_events(config: dict[str, Any], snapshot: dict[str, Any]) -> dict[str, Any]:
    cat_map: dict[str, str] = {}
    for list_name in ("main", "watch"):
        for cat in config["categories"][list_name]:
            for sym in cat["symbols"]:
                cat_map[sym] = cat["label"]

    bars_map: dict[str, list[list[Any]]] = snapshot.get("bars") or {}
    chart_bars = int(config.get("chartBars", 44))

    main_important: list[dict[str, Any]] = []
    main_confirm: list[dict[str, Any]] = []
    main_near: list[dict[str, Any]] = []
    watch_important: list[dict[str, Any]] = []

    for list_name in ("main", "watch"):
        for item in config[list_name]:
            sym = item["symbol"]
            raw = bars_map.get(sym)
            if not raw or len(raw) < 10:
                continue
            bars = [
                {"date": r[0], "o": r[1], "h": r[2], "l": r[3], "c": r[4], "v": r[5]}
                for r in raw
            ]
            d = compute_detail(sym, item["name"], list_name, bars, cat_map.get(sym, ""), chart_bars)

            target_imp = main_important if list_name == "main" else watch_important
            if d["justBreakout"]:
                target_imp.append(_fmt_line_event(d, "justBreakout"))
            if d["justBreakdown"]:
                target_imp.append(_fmt_line_event(d, "justBreakdown"))
            if d["justAboveMa60"]:
                target_imp.append(_fmt_ma60_event(d, "justAboveMa60"))
            if d["justBelowMa60"]:
                target_imp.append(_fmt_ma60_event(d, "justBelowMa60"))

            # Next-day confirmation and 2% proximity alerts apply to main holdings only;
            # watch list stays quiet unless an important event occurs.
            if list_name == "main":
                if d["confirmBreakout"]:
                    main_confirm.append(_fmt_line_event(d, "confirmBreakout"))
                if d["confirmBreakdown"]:
                    main_confirm.append(_fmt_line_event(d, "confirmBreakdown"))
                if d["nearDown"]:
                    main_near.append(_fmt_line_event(d, "nearDown"))
                if d["nearUp"]:
                    main_near.append(_fmt_line_event(d, "nearUp"))

    has_events = bool(main_important or main_confirm or main_near or watch_important)
    events = {
        "dataDate": snapshot.get("dataDate") or snapshot.get("asOf"),
        "updatedAtTaipei": snapshot.get("updatedAtTaipei"),
        "marketLabel": snapshot.get("marketLabel", "美股收盤"),
        "slotLabel": snapshot.get("slotLabel", ""),
        "hasEvents": has_events,
        "missing": snapshot.get("missing") or [],
        "mainImportant": main_important,
        "mainConfirm": main_confirm,
        "mainNear": main_near,
        "watchImportant": watch_important,
    }
    EVENTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    with EVENTS_PATH.open("w", encoding="utf-8") as f:
        json.dump(events, f, ensure_ascii=False, indent=2)
        f.write("\n")

    report = build_report_text(events)
    with REPORT_PATH.open("w", encoding="utf-8") as f:
        f.write(report)
        f.write("\n")

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")

    return events


EVENT_TITLES = {
    "justBreakout": "剛突破下降線",
    "justBreakdown": "剛跌破上升線",
    "justAboveMa60": "剛站上季線",
    "justBelowMa60": "剛跌破季線",
    "confirmBreakout": "突破隔日確認",
    "confirmBreakdown": "跌破隔日確認",
    "nearDown": "接近下降線(2%內)",
    "nearUp": "接近上升線(2%內)",
}


def _line_bullet(ev: dict[str, Any]) -> str:
    label = EVENT_TITLES.get(ev["event"], ev["event"])
    lv = f"{ev['lineValue']:.2f}" if ev.get("lineValue") is not None else "-"
    pct = f"{ev['distPct']:+.1f}%" if ev.get("distPct") is not None else "-"
    return (
        f"- {ev['symbol']}（{ev['name']}）[{label}] "
        f"價 {ev['close']:.2f} ({ev['changePct']:+.2f}%)｜線位 {lv} ({pct})｜{_fmt_vol(ev.get('volRatio'))}"
    )


def build_report_text(events: dict[str, Any]) -> str:
    slot_suffix = (
        f" {events['slotLabel']}"
        if events.get("slotLabel") and events["slotLabel"] != events.get("marketLabel")
        else ""
    )
    header = f"【美股趨勢線監控】{events['dataDate']}（{events['marketLabel']}）{slot_suffix}"
    lines = [header, f"更新時間：{events.get('updatedAtTaipei', '')} (台北時間)"]

    if events["mainImportant"]:
        lines.append("\n■ 主要持股｜重要事件")
        lines.extend(_line_bullet(e) for e in events["mainImportant"])
    if events["mainConfirm"]:
        lines.append("\n■ 主要持股｜隔日確認")
        lines.extend(_line_bullet(e) for e in events["mainConfirm"])
    if events["mainNear"]:
        lines.append("\n■ 主要持股｜接近趨勢線 2% 內預警")
        lines.extend(_line_bullet(e) for e in events["mainNear"])
    if events["watchImportant"]:
        lines.append("\n■ 觀察清單｜重要事件")
        lines.extend(_line_bullet(e) for e in events["watchImportant"])
    if events["missing"]:
        lines.append("\n⚠ 本次抓不到資料：" + "、".join(events["missing"]))
    if not events["hasEvents"]:
        lines.append("\n無重要事件或預警。")

    site_url = os.environ.get("SITE_URL", "").strip()
    if site_url:
        lines.append(f"\n網頁：{site_url}")
    lines.append("（本訊息僅為趨勢線規則判讀，非投資建議）")
    return "\n".join(lines)


# --------------------------------------------------------------- notifications
def _post_json(url: str, body: dict[str, Any], headers: dict[str, str] | None = None) -> None:
    req_headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=req_headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        if resp.status >= 300:
            raise RuntimeError(f"Webhook HTTP {resp.status}")


def send_notifications(events: dict[str, Any]) -> None:
    if not events.get("hasEvents"):
        print("No events detected; staying quiet (no notification sent).")
        return

    text = build_report_text(events)
    sent = 0

    tg_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if tg_token and tg_chat:
        # Telegram limit is 4096 chars per message
        for i in range(0, len(text), 3800):
            _post_json(
                f"https://api.telegram.org/bot{tg_token}/sendMessage",
                {"chat_id": tg_chat, "text": text[i : i + 3800], "disable_web_page_preview": True},
            )
        print("Sent Telegram notification.")
        sent += 1

    discord_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if discord_url:
        for i in range(0, len(text), 1900):
            _post_json(discord_url, {"content": text[i : i + 1900]})
        print("Sent Discord notification.")
        sent += 1

    line_token = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN", "").strip()
    line_user = os.environ.get("LINE_USER_ID", "").strip()
    if line_token and line_user:
        _post_json(
            "https://api.line.me/v2/bot/message/push",
            {"to": line_user, "messages": [{"type": "text", "text": text[:4900]}]},
            headers={"Authorization": f"Bearer {line_token}"},
        )
        print("Sent LINE notification.")
        sent += 1

    webhook_url = os.environ.get("NOTIFY_WEBHOOK_URL", "").strip()
    if webhook_url:
        _post_json(webhook_url, {"text": text, "events": events})
        print("Sent custom webhook notification.")
        sent += 1

    if sent == 0:
        print("Events found, but no notification secrets configured (skipping push).")


def main() -> int:
    parser = argparse.ArgumentParser(description="Update US stock trendline snapshot and send event notifications.")
    parser.add_argument("--check-schedule", action="store_true", help="Check if current time matches a trading-day slot.")
    parser.add_argument("--cron", default="", help="GitHub Actions cron expression that triggered this run.")
    parser.add_argument("--fetch", action="store_true", help="Fetch latest 6mo daily bars from Yahoo Finance.")
    parser.add_argument("--notify", action="store_true", help="Evaluate events and send notifications if any.")
    parser.add_argument("--slot", default="manual", choices=["auto", "pre15", "open3", "open15", "open60", "close", "manual"])
    parser.add_argument("--workers", type=int, default=6)
    args = parser.parse_args()

    if args.check_schedule:
        should_run, slot, reason = evaluate_schedule(cron=args.cron)
        print(f"Schedule check: should_run={should_run}, slot={slot}, reason={reason}")
        gh_out = os.environ.get("GITHUB_OUTPUT")
        if gh_out:
            with open(gh_out, "a", encoding="utf-8") as f:
                f.write(f"should_run={'true' if should_run else 'false'}\n")
                f.write(f"slot={slot}\n")
        return 0

    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        config = json.load(f)

    slot = args.slot
    if slot == "auto":
        _, detected_slot, _ = evaluate_schedule(cron=args.cron)
        slot = detected_slot if detected_slot in SLOT_LABELS else "manual"

    if args.fetch:
        snapshot = fetch_all_bars(config, slot=slot, max_workers=args.workers)
    else:
        with SNAPSHOT_PATH.open("r", encoding="utf-8") as f:
            snapshot = json.load(f)

    events = evaluate_events(config, snapshot)
    print(
        f"Events: mainImportant={len(events['mainImportant'])}, "
        f"mainConfirm={len(events['mainConfirm'])}, "
        f"mainNear={len(events['mainNear'])}, "
        f"watchImportant={len(events['watchImportant'])}"
    )

    if args.notify:
        send_notifications(events)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
