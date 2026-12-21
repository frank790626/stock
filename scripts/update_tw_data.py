#!/usr/bin/env python3
"""Fetch Taiwan stock 6mo daily bars (.TW / .TWO), update data/tw_snapshot.json, and evaluate events."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from trendline import compute_detail, dedupe_bars, js_round

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config" / "tw_stocks.json"
SNAPSHOT_PATH = ROOT / "data" / "tw_snapshot.json"
EVENTS_PATH = ROOT / "data" / "tw_events.json"
REPORT_PATH = ROOT / "data" / "tw_latest_report.md"

TAIPEI_TZ = ZoneInfo("Asia/Taipei")

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

SLOT_LABELS = {
    "open5": "開盤後5分",
    "mid1": "盤中10:30",
    "mid2": "盤中12:00",
    "close": "台股收盤",
    "manual": "手動更新",
}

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

# Fixed Gregorian public holidays in Taiwan (Lunar holidays can be added via config twHolidays)
FIXED_TW_HOLIDAYS = {(1, 1), (2, 28), (4, 4), (4, 5), (5, 1), (10, 10)}


def is_tw_trading_day(d: date, extra_holidays: set[str] | None = None) -> bool:
    if d.weekday() >= 5:
        return False
    if (d.month, d.day) in FIXED_TW_HOLIDAYS:
        return False
    if extra_holidays and d.strftime("%Y-%m-%d") in extra_holidays:
        return False
    return True


def evaluate_tw_schedule(
    now_utc: datetime | None = None,
    cron: str = "",
    extra_holidays: set[str] | None = None,
) -> tuple[bool, str, str]:
    now_utc = now_utc or datetime.now(timezone.utc)
    now_tpe = now_utc.astimezone(TAIPEI_TZ)
    cron = (cron or "").strip()

    if not is_tw_trading_day(now_tpe.date(), extra_holidays):
        return False, "skip", f"Taiwan market closed/holiday on {now_tpe.date()}"

    cron_map = {
        "5 1 * * 1-5": "open5",
        "30 2 * * 1-5": "mid1",
        "0 4 * * 1-5": "mid2",
        "45 5 * * 1-5": "close",
    }
    if cron in cron_map:
        slot = cron_map[cron]
        return True, slot, f"Matched TW slot {slot} ({cron}) at {now_tpe.strftime('%Y-%m-%d %H:%M %Z')}"

    mins = now_tpe.hour * 60 + now_tpe.minute
    if (9 * 60) <= mins < (13 * 60 + 35):
        return True, "mid1", f"Taiwan intraday session ({now_tpe.strftime('%Y-%m-%d %H:%M %Z')})"
    return True, "close", f"Taiwan post-close ({now_tpe.strftime('%Y-%m-%d %H:%M %Z')})"


def detect_tw_market_mode(slot: str, now_utc: datetime, extra_holidays: set[str] | None = None) -> tuple[str, str]:
    if slot in ("open5", "mid1", "mid2"):
        return "intraday", "盤中現價"
    if slot == "close":
        return "close", "台股收盤"
    now_tpe = now_utc.astimezone(TAIPEI_TZ)
    mins = now_tpe.hour * 60 + now_tpe.minute
    if is_tw_trading_day(now_tpe.date(), extra_holidays) and (9 * 60) <= mins < (13 * 60 + 35):
        return "intraday", "盤中現價"
    return "close", "台股收盤"


def _df_to_bars(df: Any) -> list[dict[str, Any]]:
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
        if any(x != x or x is None for x in (o, h, l, c)):
            continue
        vol = 0 if (v != v or v is None) else int(round(float(v)))
        if hasattr(idx, "tzinfo") and idx.tzinfo is not None:
            d_str = idx.astimezone(TAIPEI_TZ).strftime("%Y-%m-%d")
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


def _download_chunk(yf: Any, tickers: list[str]) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    if not tickers:
        return out
    try:
        data = yf.download(
            tickers=tickers,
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
        print(f"[WARN] yfinance chunk failed: {exc}", file=sys.stderr)
        return out

    if data is None or getattr(data, "empty", True):
        return out

    if len(tickers) == 1:
        bars = _df_to_bars(data)
        if len(bars) >= 6:
            out[tickers[0]] = bars
        return out

    top_cols = set(data.columns.get_level_values(0)) if hasattr(data.columns, "get_level_values") else set()
    for t in tickers:
        if t not in top_cols:
            continue
        try:
            sub = data[t]
        except Exception:
            continue
        bars = _df_to_bars(sub)
        if len(bars) >= 6:
            out[t] = bars
    return out


def fetch_cnyes_overlay(
    fetched: dict[str, list[dict[str, Any]]],
    today_str: str,
) -> tuple[int, set[str]]:
    """Overlay Anue (鉅亨網) real-time Taiwan quotes onto today's bar.

    Works reliably from overseas cloud IPs (e.g. GitHub Actions) where TWSE MIS
    frequently times out, and covers both TSE (.TW) and TPEx (.TWO) stocks.
    """
    codes = list(fetched.keys())
    if not codes:
        return 0, set()

    def _pos_num(val: Any) -> float | None:
        if val is None or val == "":
            return None
        try:
            v = float(val)
            return v if v > 0 else None
        except (TypeError, ValueError):
            return None

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, */*; q=0.01",
    }

    patched_syms: set[str] = set()
    chunk_size = 50
    for start in range(0, len(codes), chunk_size):
        chunk = codes[start : start + chunk_size]
        query = ",".join(f"TWS:{c}:STOCK" for c in chunk)
        url = f"https://ws.api.cnyes.com/ws/api/v1/quote/quotes/{urllib.parse.quote(query, safe=':,')}?_t={int(time.time())}"
        req = urllib.request.Request(url, headers=headers)
        payload = None
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            print(f"[INFO] Cnyes chunk {start} skipped: {exc}", file=sys.stderr)
        if not payload:
            continue

        for row in payload.get("data") or []:
            if not isinstance(row, dict):
                continue
            sym = str(row.get("200010") or "").strip()
            if not sym or sym not in fetched:
                continue
            ts = row.get("200007")
            if not ts:
                continue
            try:
                d_str = datetime.fromtimestamp(int(ts), tz=TAIPEI_TZ).strftime("%Y-%m-%d")
            except (TypeError, ValueError, OSError):
                continue
            if d_str != today_str:
                continue

            price = _pos_num(row.get("6"))
            o = _pos_num(row.get("19"))
            h = _pos_num(row.get("12"))
            l = _pos_num(row.get("13"))
            vol_lots = _pos_num(row.get("200013"))
            if price is None:
                continue
            # Require at least open price or volume > 0 so pre-open noise doesn't overwrite
            if o is None and vol_lots is None:
                continue

            o = o or price
            h = max(h or price, o, price)
            l = min(l or price, o, price)
            vol_shares = int(round(vol_lots * 1000)) if vol_lots is not None else 0

            bars = fetched[sym]
            new_bar = {
                "date": d_str,
                "o": js_round(o, 4),
                "h": js_round(h, 4),
                "l": js_round(l, 4),
                "c": js_round(price, 4),
                "v": vol_shares,
            }
            if bars and bars[-1]["date"] == d_str:
                if vol_shares == 0 and bars[-1]["v"] > 0:
                    new_bar["v"] = bars[-1]["v"]
                bars[-1] = new_bar
            else:
                bars.append(new_bar)
            patched_syms.add(sym)

    return len(patched_syms), patched_syms


def fetch_twse_mis_overlay(
    fetched: dict[str, list[dict[str, Any]]],
    suffixes: dict[str, str],
    today_str: str,
    skip_syms: set[str] | None = None,
) -> int:
    """Overlay official TWSE/TPEx MIS intraday real-time quotes onto today's bar."""
    import http.cookiejar

    skip_syms = skip_syms or set()
    codes = [sym for sym in fetched.keys() if sym in suffixes and sym not in skip_syms]
    if not codes:
        return 0

    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    base_headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
        "Referer": "https://mis.twse.com.tw/stock/fibest.jsp",
    }

    def _num(val: Any) -> float | None:
        if val is None or val in ("", "-", "--"):
            return None
        try:
            v = float(str(val).replace(",", ""))
            return v if v > 0 else None
        except ValueError:
            return None

    def _first_book_price(val: Any) -> float | None:
        if not val or val in ("-", "--"):
            return None
        for part in str(val).split("_"):
            v = _num(part)
            if v is not None:
                return v
        return None

    patched = 0
    # TWSE MIS enforces ~5s cooldown between requests; 75 tickers/chunk = 2 requests for 146 stocks.
    chunk_size = 75
    for start in range(0, len(codes), chunk_size):
        if start > 0:
            time.sleep(5.0)
        chunk = codes[start : start + chunk_size]
        ex_list = [
            f"{'tse' if suffixes[c] == '.TW' else 'otc'}_{c}.tw"
            for c in chunk
        ]
        url = (
            "https://mis.twse.com.tw/stock/api/getStockInfo.jsp?json=1&delay=0&ex_ch="
            + urllib.parse.quote("|".join(ex_list), safe="|")
        )
        req = urllib.request.Request(url, headers=base_headers)
        payload = None
        try:
            with opener.open(req, timeout=8) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            print(f"[INFO] TWSE MIS chunk {start} skipped: {exc}", file=sys.stderr)
        if not payload:
            continue

        for row in payload.get("msgArray") or []:
            sym = row.get("c")
            if not sym or sym not in fetched:
                continue
            raw_date = row.get("d") or ""
            if len(raw_date) == 8:
                d_str = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:8]}"
            else:
                d_str = today_str
            if d_str != today_str:
                continue

            o = _num(row.get("o"))
            h = _num(row.get("h"))
            l = _num(row.get("l"))
            vol_lots = _num(row.get("v"))
            # 'z' is last matched trade; if '-' between ticks, fall back to best bid/ask or open
            # only when trading has started today (open or volume present).
            price = _num(row.get("z"))
            if price is None and (o is not None or (vol_lots is not None and vol_lots > 0)):
                price = _first_book_price(row.get("b")) or _first_book_price(row.get("a")) or o
            if price is None:
                continue

            o = o or price
            h = max(h or price, o, price)
            l = min(l or price, o, price)
            vol_shares = int(round(vol_lots * 1000)) if vol_lots is not None else 0

            bars = fetched[sym]
            new_bar = {
                "date": d_str,
                "o": js_round(o, 4),
                "h": js_round(h, 4),
                "l": js_round(l, 4),
                "c": js_round(price, 4),
                "v": vol_shares,
            }
            if bars and bars[-1]["date"] == d_str:
                if vol_shares == 0 and bars[-1]["v"] > 0:
                    new_bar["v"] = bars[-1]["v"]
                bars[-1] = new_bar
            else:
                bars.append(new_bar)
            patched += 1
    return patched


def fetch_yfinance_intraday_overlay(
    yf: Any,
    fetched: dict[str, list[dict[str, Any]]],
    suffixes: dict[str, str],
    today_str: str,
) -> int:
    """Fallback: fetch today's live regularMarketPrice/High/Low/Volume via Yahoo chart metadata."""
    import concurrent.futures

    need = [
        sym for sym, bars in fetched.items()
        if sym in suffixes and (not bars or bars[-1]["date"] < today_str)
    ]
    if not need:
        return 0

    def _fetch_one(sym: str) -> tuple[str, dict[str, Any] | None]:
        t = f"{sym}{suffixes[sym]}"
        try:
            tk = yf.Ticker(t)
            # Trigger lightweight 5d chart fetch so get_history_metadata() is populated
            hist = tk.history(period="5d", interval="1d", auto_adjust=False, actions=False)
            meta = tk.get_history_metadata() or {}
            reg_time = meta.get("regularMarketTime")
            reg_price = meta.get("regularMarketPrice")
            if not reg_time or reg_price is None or reg_price <= 0:
                return sym, None
            d_str = datetime.fromtimestamp(int(reg_time), tz=TAIPEI_TZ).strftime("%Y-%m-%d")
            if d_str != today_str:
                return sym, None

            day_high = meta.get("regularMarketDayHigh") or reg_price
            day_low = meta.get("regularMarketDayLow") or reg_price
            day_vol = meta.get("regularMarketVolume") or 0
            day_open = None
            if hist is not None and not getattr(hist, "empty", True):
                last_bars = _df_to_bars(hist)
                if last_bars and last_bars[-1]["date"] == today_str:
                    day_open = last_bars[-1]["o"]
                    day_high = max(day_high, last_bars[-1]["h"])
                    day_low = min(day_low, last_bars[-1]["l"])
                    day_vol = max(day_vol, last_bars[-1]["v"])
            o = float(day_open) if day_open else float(reg_price)
            h = max(float(day_high), o, float(reg_price))
            l = min(float(day_low), o, float(reg_price))
            return sym, {
                "date": today_str,
                "o": js_round(o, 4),
                "h": js_round(h, 4),
                "l": js_round(l, 4),
                "c": js_round(float(reg_price), 4),
                "v": int(round(float(day_vol))),
            }
        except Exception:
            return sym, None

    patched = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        for sym, new_bar in pool.map(_fetch_one, need):
            if not new_bar:
                continue
            bars = fetched[sym]
            if bars and bars[-1]["date"] == today_str:
                bars[-1] = new_bar
            else:
                bars.append(new_bar)
            patched += 1
    return patched


def fetch_all_tw_bars(config: dict[str, Any], slot: str) -> dict[str, Any]:
    import yfinance as yf  # type: ignore

    existing: dict[str, Any] = {}
    if SNAPSHOT_PATH.exists():
        with SNAPSHOT_PATH.open("r", encoding="utf-8") as f:
            existing = json.load(f)
    existing_bars: dict[str, list[list[Any]]] = existing.get("bars") or {}
    cached_suffixes: dict[str, str] = dict(existing.get("suffixes") or {})
    overrides: dict[str, str] = dict(config.get("suffixOverrides") or {})

    stocks = config["stocks"]
    known_suffix: dict[str, str] = {}
    for s in stocks:
        sym = s["symbol"]
        if sym in overrides:
            known_suffix[sym] = overrides[sym]
        elif sym in cached_suffixes:
            known_suffix[sym] = cached_suffixes[sym]

    # Pass 1: fetch using cached/override suffix or default ".TW"
    first_pass_tickers: list[str] = []
    ticker_to_sym: dict[str, str] = {}
    for s in stocks:
        sym = s["symbol"]
        suf = known_suffix.get(sym, ".TW")
        t = f"{sym}{suf}"
        first_pass_tickers.append(t)
        ticker_to_sym[t] = sym

    fetched: dict[str, list[dict[str, Any]]] = {}
    resolved_suffixes: dict[str, str] = {}
    chunk_size = 25

    for start in range(0, len(first_pass_tickers), chunk_size):
        chunk = first_pass_tickers[start : start + chunk_size]
        if start > 0:
            time.sleep(1.0)
        res = _download_chunk(yf, chunk)
        for t, bars in res.items():
            sym = ticker_to_sym[t]
            fetched[sym] = bars
            resolved_suffixes[sym] = ".TWO" if t.endswith(".TWO") else ".TW"

    # Pass 2: for symbols missing after pass 1, try the alternate suffix (.TWO <-> .TW)
    alt_tickers: list[str] = []
    alt_map: dict[str, str] = {}
    for s in stocks:
        sym = s["symbol"]
        if sym in fetched:
            continue
        tried = known_suffix.get(sym, ".TW")
        alt = ".TW" if tried == ".TWO" else ".TWO"
        t = f"{sym}{alt}"
        alt_tickers.append(t)
        alt_map[t] = sym

    for start in range(0, len(alt_tickers), chunk_size):
        chunk = alt_tickers[start : start + chunk_size]
        time.sleep(1.0)
        res = _download_chunk(yf, chunk)
        for t, bars in res.items():
            sym = alt_map[t]
            fetched[sym] = bars
            resolved_suffixes[sym] = ".TWO" if t.endswith(".TWO") else ".TW"

    # Pass 3: individual retry on remaining missing symbols (tries both .TW and .TWO)
    missing: list[str] = []
    for s in stocks:
        sym = s["symbol"]
        if sym in fetched:
            continue
        ok = False
        for suf in (".TW", ".TWO"):
            time.sleep(0.35)
            try:
                hist = yf.Ticker(f"{sym}{suf}").history(
                    period="6mo", interval="1d", auto_adjust=False, actions=False
                )
                bars = _df_to_bars(hist)
                if len(bars) >= 6:
                    fetched[sym] = bars
                    resolved_suffixes[sym] = suf
                    ok = True
                    break
            except Exception as exc:
                print(f"[WARN] retry {sym}{suf} failed: {exc}", file=sys.stderr)
        if not ok:
            missing.append(sym)

    now_utc = datetime.now(timezone.utc)
    now_tpe = now_utc.astimezone(TAIPEI_TZ)
    extra_holidays = set(config.get("twHolidays") or [])
    market_mode, market_label = detect_tw_market_mode(slot, now_utc, extra_holidays)

    cnyes_patched = 0
    mis_patched = 0
    yf_intraday_patched = 0
    today_tpe = now_tpe.strftime("%Y-%m-%d")
    if is_tw_trading_day(now_tpe.date(), extra_holidays) and now_tpe.hour >= 9:
        cnyes_patched, cnyes_syms = fetch_cnyes_overlay(fetched, today_tpe)
        if cnyes_patched > 0:
            print(f"Cnyes real-time intraday overlay applied to {cnyes_patched} symbols.")
        if len(cnyes_syms) < len(fetched):
            mis_patched = fetch_twse_mis_overlay(fetched, resolved_suffixes, today_tpe, skip_syms=cnyes_syms)
            if mis_patched > 0:
                print(f"TWSE/TPEx MIS intraday overlay applied to {mis_patched} symbols.")
        yf_intraday_patched = fetch_yfinance_intraday_overlay(yf, fetched, resolved_suffixes, today_tpe)
        if yf_intraday_patched > 0:
            print(f"yfinance intraday fallback applied to {yf_intraday_patched} symbols.")

    total = len(stocks)
    live_count = len(fetched)
    if live_count < total * 0.5:
        raise RuntimeError(
            f"Aborting TW snapshot overwrite: only {live_count}/{total} symbols succeeded."
        )

    bars_out: dict[str, list[list[Any]]] = {}
    for s in stocks:
        sym = s["symbol"]
        if sym in fetched:
            bars_out[sym] = [[b["date"], b["o"], b["h"], b["l"], b["c"], b["v"]] for b in fetched[sym]]
        elif sym in existing_bars:
            bars_out[sym] = existing_bars[sym]

    # Merge resolved suffixes with previous cache so nothing is lost
    merged_suffixes = dict(cached_suffixes)
    merged_suffixes.update(resolved_suffixes)

    latest_data_date = ""
    for rows in bars_out.values():
        if rows and rows[-1][0] > latest_data_date:
            latest_data_date = rows[-1][0]

    source_parts = ["Yahoo Finance"]
    if cnyes_patched > 0:
        source_parts.append("鉅亨網即時")
    if mis_patched > 0:
        source_parts.append("TWSE MIS")

    snapshot = {
        "market": "TW",
        "asOf": now_tpe.strftime("%Y-%m-%d"),
        "dataDate": latest_data_date or now_tpe.strftime("%Y-%m-%d"),
        "updatedAtUtc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "updatedAtTaipei": now_tpe.strftime("%Y-%m-%d %H:%M"),
        "slot": slot,
        "slotLabel": SLOT_LABELS.get(slot, slot),
        "marketMode": market_mode,
        "marketLabel": market_label,
        "source": " + ".join(source_parts),
        "liveCount": live_count,
        "totalCount": total,
        "cnyesOverlayCount": cnyes_patched,
        "misOverlayCount": mis_patched,
        "missing": missing,
        "suffixes": merged_suffixes,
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


def evaluate_tw_events(config: dict[str, Any], snapshot: dict[str, Any]) -> dict[str, Any]:
    bars_map: dict[str, list[list[Any]]] = snapshot.get("bars") or {}
    chart_bars = int(config.get("chartBars", 44))

    important: list[dict[str, Any]] = []
    confirm: list[dict[str, Any]] = []
    near: list[dict[str, Any]] = []

    for item in config["stocks"]:
        sym = item["symbol"]
        raw = bars_map.get(sym)
        if not raw or len(raw) < 6:
            continue
        bars = [{"date": r[0], "o": r[1], "h": r[2], "l": r[3], "c": r[4], "v": r[5]} for r in raw]
        d = compute_detail(sym, item["name"], "tw", bars, item.get("primaryTab", ""), chart_bars)

        def _ev(kind: str, trend: dict[str, Any] | None) -> dict[str, Any]:
            return {
                "symbol": d["symbol"],
                "name": d["name"],
                "category": d["category"],
                "event": kind,
                "close": d["close"],
                "changePct": d["changePct"],
                "lineValue": trend["lineValue"] if trend else None,
                "distPct": trend["distPct"] if trend else None,
                "volRatio": d["volRatio"],
                "dataDate": d["dataDate"],
            }

        def _ma(kind: str) -> dict[str, Any]:
            return {
                "symbol": d["symbol"],
                "name": d["name"],
                "category": d["category"],
                "event": kind,
                "close": d["close"],
                "changePct": d["changePct"],
                "lineValue": d["ma60"]["value"],
                "distPct": d["ma60"]["distPct"],
                "volRatio": d["volRatio"],
                "dataDate": d["dataDate"],
            }

        if d["justBreakout"]:
            important.append(_ev("justBreakout", d["down"]))
        if d["justBreakdown"]:
            important.append(_ev("justBreakdown", d["up"]))
        if d["justAboveMa60"]:
            important.append(_ma("justAboveMa60"))
        if d["justBelowMa60"]:
            important.append(_ma("justBelowMa60"))
        if d["confirmBreakout"]:
            confirm.append(_ev("confirmBreakout", d["down"]))
        if d["confirmBreakdown"]:
            confirm.append(_ev("confirmBreakdown", d["up"]))
        if d["nearDown"]:
            near.append(_ev("nearDown", d["down"]))
        if d["nearUp"]:
            near.append(_ev("nearUp", d["up"]))

    events = {
        "market": "TW",
        "dataDate": snapshot.get("dataDate") or snapshot.get("asOf"),
        "updatedAtTaipei": snapshot.get("updatedAtTaipei"),
        "marketLabel": snapshot.get("marketLabel", "台股收盤"),
        "slotLabel": snapshot.get("slotLabel", ""),
        "hasEvents": bool(important or confirm),
        "missing": snapshot.get("missing") or [],
        "important": important,
        "confirm": confirm,
        "near": near,
    }
    EVENTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    with EVENTS_PATH.open("w", encoding="utf-8") as f:
        json.dump(events, f, ensure_ascii=False, indent=2)
        f.write("\n")

    lines = [
        f"【台股趨勢線監控】{events['dataDate']}（{events['marketLabel']}）",
        f"更新時間：{events.get('updatedAtTaipei', '')} (台北時間)",
    ]
    for title, bucket in (("■ 重要事件", important), ("■ 隔日確認", confirm)):
        if bucket:
            lines.append("\n" + title)
            for ev in bucket:
                lv = f"{ev['lineValue']:.2f}" if ev.get("lineValue") is not None else "-"
                pct = f"{ev['distPct']:+.1f}%" if ev.get("distPct") is not None else "-"
                vr = f"{ev['volRatio']:.2f}x 5日均量" if ev.get("volRatio") is not None else "量比無資料"
                lines.append(
                    f"- {ev['symbol']} {ev['name']}（{ev['category']}）[{EVENT_TITLES.get(ev['event'], ev['event'])}] "
                    f"價 {ev['close']:.2f} ({ev['changePct']:+.2f}%)｜線位 {lv} ({pct})｜{vr}"
                )
    if events["missing"]:
        lines.append("\n⚠ 本次抓不到資料：" + "、".join(events["missing"]))
    if not events["hasEvents"]:
        lines.append("\n無重要事件。")
    lines.append("（本訊息僅為趨勢線規則判讀，非投資建議）")
    report = "\n".join(lines)

    with REPORT_PATH.open("w", encoding="utf-8") as f:
        f.write(report + "\n")

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")

    return events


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


def send_tw_notifications(events: dict[str, Any]) -> None:
    if not events.get("hasEvents"):
        print("No TW important events; staying quiet.")
        return
    text = REPORT_PATH.read_text(encoding="utf-8").strip()
    site_url = os.environ.get("SITE_URL", "").strip()
    if site_url:
        tw_url = site_url.rstrip("/") + "/tw.html"
        text += f"\n網頁：{tw_url}"

    tg_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if tg_token and tg_chat:
        for i in range(0, len(text), 3800):
            _post_json(
                f"https://api.telegram.org/bot{tg_token}/sendMessage",
                {"chat_id": tg_chat, "text": text[i : i + 3800], "disable_web_page_preview": True},
            )
        print("Sent Telegram TW notification.")

    discord_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if discord_url:
        for i in range(0, len(text), 1900):
            _post_json(discord_url, {"content": text[i : i + 1900]})
        print("Sent Discord TW notification.")

    line_token = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN", "").strip()
    line_user = os.environ.get("LINE_USER_ID", "").strip()
    if line_token and line_user:
        _post_json(
            "https://api.line.me/v2/bot/message/push",
            {"to": line_user, "messages": [{"type": "text", "text": text[:4900]}]},
            headers={"Authorization": f"Bearer {line_token}"},
        )
        print("Sent LINE TW notification.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Update Taiwan stock trendline snapshot.")
    parser.add_argument("--check-schedule", action="store_true")
    parser.add_argument("--cron", default="")
    parser.add_argument("--fetch", action="store_true")
    parser.add_argument("--notify", action="store_true")
    parser.add_argument("--slot", default="manual", choices=["auto", "open5", "mid1", "mid2", "close", "manual"])
    args = parser.parse_args()

    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        config = json.load(f)
    extra_holidays = set(config.get("twHolidays") or [])

    if args.check_schedule:
        should_run, slot, reason = evaluate_tw_schedule(cron=args.cron, extra_holidays=extra_holidays)
        print(f"TW schedule check: should_run={should_run}, slot={slot}, reason={reason}")
        gh_out = os.environ.get("GITHUB_OUTPUT")
        if gh_out:
            with open(gh_out, "a", encoding="utf-8") as f:
                f.write(f"should_run={'true' if should_run else 'false'}\n")
                f.write(f"slot={slot}\n")
        return 0

    slot = args.slot
    if slot == "auto":
        _, detected_slot, _ = evaluate_tw_schedule(cron=args.cron, extra_holidays=extra_holidays)
        slot = detected_slot if detected_slot in SLOT_LABELS else "manual"

    if args.fetch:
        snapshot = fetch_all_tw_bars(config, slot=slot)
    else:
        with SNAPSHOT_PATH.open("r", encoding="utf-8") as f:
            snapshot = json.load(f)

    events = evaluate_tw_events(config, snapshot)
    print(
        f"TW Events: important={len(events['important'])}, "
        f"confirm={len(events['confirm'])}, near={len(events['near'])}"
    )
    if args.notify:
        send_tw_notifications(events)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
