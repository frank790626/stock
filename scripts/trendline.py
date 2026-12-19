"""Trendline, moving-average, and MACD calculation mirroring index.html."""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

NY_TZ = ZoneInfo("America/New_York")


def js_round(x: float, dp: int = 4) -> float:
    """Match JavaScript Math.round(x * 10**dp) / 10**dp."""
    factor = 10**dp
    return math.floor(x * factor + 0.5) / factor


def dedupe_bars(bars: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep the latest bar for each NY trading date, sorted chronologically."""
    by_date: dict[str, dict[str, Any]] = {}
    for bar in bars:
        date = bar.get("date")
        if not date:
            continue
        by_date[date] = bar
    return [by_date[d] for d in sorted(by_date.keys())]


def parse_yahoo_chart(symbol: str, payload: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Parse Yahoo Finance v8 chart JSON into deduplicated daily OHLCV bars."""
    chart = payload.get("chart") or {}
    results = chart.get("result") or []
    if not results:
        err = (chart.get("error") or {}).get("description") or "no result"
        raise ValueError(f"Yahoo Finance 沒有 {symbol} 的日K資料 ({err})")

    result = results[0] or {}
    meta = result.get("meta") or {}
    indicators = result.get("indicators") or {}
    quotes = indicators.get("quote") or []
    quote = quotes[0] if quotes else None
    timestamps = result.get("timestamp") or []

    if not quote or not timestamps:
        raise ValueError(f"Yahoo Finance 沒有 {symbol} 的日K資料")

    opens = quote.get("open") or []
    highs = quote.get("high") or []
    lows = quote.get("low") or []
    closes = quote.get("close") or []
    volumes = quote.get("volume") or []

    raw_bars: list[dict[str, Any]] = []
    last_idx = len(timestamps) - 1
    reg_price = meta.get("regularMarketPrice")
    reg_time = meta.get("regularMarketTime")

    for i, ts in enumerate(timestamps):
        o = opens[i] if i < len(opens) else None
        h = highs[i] if i < len(highs) else None
        l = lows[i] if i < len(lows) else None
        c = closes[i] if i < len(closes) else None
        v = volumes[i] if i < len(volumes) else 0

        # Yahoo sometimes leaves the latest bar's close null while meta
        # carries regularMarketPrice for that same bar.
        if (
            c is None
            and i == last_idx
            and ts is not None
            and reg_price is not None
            and reg_time is not None
            and abs(reg_time - ts) < 24 * 60 * 60
        ):
            c = reg_price

        if ts is None or o is None or h is None or l is None or c is None:
            continue

        date_str = datetime.fromtimestamp(ts, tz=NY_TZ).strftime("%Y-%m-%d")
        raw_bars.append(
            {
                "date": date_str,
                "o": float(o),
                "h": float(h),
                "l": float(l),
                "c": float(c),
                "v": int(round(v or 0)),
            }
        )

    bars = dedupe_bars(raw_bars)
    if len(bars) < 10:
        raise ValueError(f"{symbol} 日K資料不足（{len(bars)} 根）")

    quote_meta = {
        "marketState": meta.get("marketState"),
        "regularMarketTime": reg_time,
        "regularMarketPrice": reg_price,
    }
    return bars, quote_meta


def sma_series(values: list[float], period: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    total = 0.0
    for i, v in enumerate(values):
        total += v or 0.0
        if i >= period:
            total -= values[i - period] or 0.0
        if i >= period - 1:
            out[i] = total / period
    return out


def ema_series(values: list[float], period: int) -> list[float]:
    k = 2.0 / (period + 1)
    out: list[float] = []
    prev = values[0] if values and values[0] is not None else 0.0
    for i, v in enumerate(values):
        cur = v if v is not None else prev
        prev = cur if i == 0 else cur * k + prev * (1.0 - k)
        out.append(prev)
    return out


def trend_candidate(bars: list[dict[str, Any]], end_idx: int, direction: str) -> dict[str, Any] | None:
    if end_idx - 5 < 0:
        return None
    end_bar = bars[end_idx] if 0 <= end_idx < len(bars) else None
    if not end_bar:
        return None
    key = "h" if direction == "down" else "l"
    start_idx = -1
    start_val = -math.inf if direction == "down" else math.inf
    for i in range(max(0, end_idx - 9), end_idx - 4):
        b = bars[i]
        if not b:
            continue
        v = b[key]
        if (v > start_val) if direction == "down" else (v < start_val):
            start_val = v
            start_idx = i
    if start_idx < 0:
        return None
    end_val = end_bar[key]
    slope = (end_val - start_val) / (end_idx - start_idx)
    if (slope >= 0) if direction == "down" else (slope <= 0):
        return None
    return {
        "startIdx": start_idx,
        "startVal": start_val,
        "endIdx": end_idx,
        "endVal": end_val,
    }


def find_trendline(bars: list[dict[str, Any]], direction: str, chart_start: int = 0) -> dict[str, Any] | None:
    n = len(bars)
    if n == 0:
        return None
    last = n - 1
    last_bar = bars[last]
    close = last_bar["c"]
    key = "h" if direction == "down" else "l"

    def beyond(line_val: float, c: float) -> bool:
        return (c > line_val) if direction == "down" else (c < line_val)

    def line_at(cand: dict[str, Any], idx: int) -> float:
        slope = (cand["endVal"] - cand["startVal"]) / (cand["endIdx"] - cand["startIdx"])
        return cand["endVal"] + slope * (idx - cand["endIdx"])

    def to_trend(cand: dict[str, Any], status: str, break_date: str | None) -> dict[str, Any]:
        return {
            "status": status,
            "distPct": js_round(((close - cand["endVal"]) / cand["endVal"]) * 100.0, 2),
            "lineValue": js_round(cand["endVal"]),
            "anchor1": {
                "date": bars[cand["startIdx"]]["date"],
                "price": js_round(cand["startVal"]),
                "chartIdx": cand["startIdx"] - chart_start,
            },
            "anchor2": {
                "date": bars[cand["endIdx"]]["date"],
                "price": js_round(cand["endVal"]),
                "chartIdx": cand["endIdx"] - chart_start,
            },
            "frozen": break_date is not None,
            "breakDate": break_date,
        }

    frozen: dict[str, Any] | None = None
    for e in range(5, last):
        cand = trend_candidate(bars, e, direction)
        if not cand:
            continue
        if direction == "up" and cand["endIdx"] - cand["startIdx"] < 6:
            continue
        extreme = cand["endVal"]
        for i in range(e, last + 1):
            v = bars[i][key]
            extreme = min(extreme, v) if direction == "down" else max(extreme, v)
        if extreme != cand["endVal"]:
            continue
        next_bar = bars[e + 1]
        if (
            beyond(line_at(cand, e + 1), next_bar["c"])
            and beyond(line_at(cand, last), close)
            and (frozen is None or cand["startIdx"] > frozen["breakIdx"])
        ):
            frozen = {"cand": cand, "breakIdx": e + 1}

    active = trend_candidate(bars, last, direction)
    if frozen is not None and (active is None or active["startIdx"] <= frozen["breakIdx"]):
        return to_trend(
            frozen["cand"],
            "已突破" if direction == "down" else "已跌破",
            bars[frozen["breakIdx"]]["date"],
        )
    if active is None:
        return None
    return to_trend(active, "壓回" if direction == "down" else "守住", None)


def ma_cell(series: list[float | None], close: float) -> dict[str, float | None]:
    val = series[-1]
    if val is None:
        return {"value": None, "distPct": None}
    return {
        "value": js_round(val),
        "distPct": js_round(((close - val) / val) * 100.0, 2),
    }


def compute_detail(
    symbol: str,
    name: str,
    list_name: str,
    bars: list[dict[str, Any]],
    category: str = "",
    chart_bars: int = 44,
) -> dict[str, Any]:
    bars = dedupe_bars(bars)
    n = len(bars)
    last = bars[n - 1]
    prev = bars[n - 2]
    closes = [b["c"] for b in bars]
    volumes = [b["v"] for b in bars]

    ma5 = sma_series(closes, 5)
    ma10 = sma_series(closes, 10)
    ma20 = sma_series(closes, 20)
    ma60 = sma_series(closes, 60)
    vol_ma5 = sma_series(volumes, 5)

    ema12 = ema_series(closes, 12)
    ema26 = ema_series(closes, 26)
    macd_line = [ema12[i] - ema26[i] for i in range(n)]
    signal_line = ema_series(macd_line, 9)
    hist_line = [macd_line[i] - signal_line[i] for i in range(n)]

    chart_start = max(0, n - chart_bars)
    vol_avg5 = vol_ma5[n - 1]
    down = find_trendline(bars, "down", chart_start)
    up = find_trendline(bars, "up", chart_start)
    cur_ma60 = ma60[n - 1]
    prev_ma60 = ma60[n - 2]

    near_down = bool(down and down["status"] == "壓回" and abs(down["distPct"]) <= 2.0)
    near_up = bool(up and up["status"] == "守住" and abs(up["distPct"]) <= 2.0)

    return {
        "symbol": symbol,
        "name": name,
        "category": category,
        "list": list_name,
        "dataDate": last["date"],
        "close": js_round(last["c"]),
        "changePct": js_round(((last["c"] - prev["c"]) / prev["c"]) * 100.0, 2),
        "down": down,
        "up": up,
        "ma60": ma_cell(ma60, last["c"]),
        "ma5": ma_cell(ma5, last["c"]),
        "ma10": ma_cell(ma10, last["c"]),
        "ma20": ma_cell(ma20, last["c"]),
        "macd": {
            "value": js_round(macd_line[n - 1]),
            "signal": js_round(signal_line[n - 1]),
            "hist": js_round(hist_line[n - 1]),
        },
        "volume": int(round(last["v"])),
        "volRatio": js_round(last["v"] / vol_avg5, 2) if vol_avg5 and vol_avg5 > 0 else None,
        "justBreakout": bool(down and down["breakDate"] == last["date"]),
        "justBreakdown": bool(up and up["breakDate"] == last["date"]),
        "confirmBreakout": bool(down and down["breakDate"] == prev["date"]),
        "confirmBreakdown": bool(up and up["breakDate"] == prev["date"]),
        "justAboveMa60": bool(
            cur_ma60 is not None and prev_ma60 is not None and prev["c"] < prev_ma60 and last["c"] >= cur_ma60
        ),
        "justBelowMa60": bool(
            cur_ma60 is not None and prev_ma60 is not None and prev["c"] >= prev_ma60 and last["c"] < cur_ma60
        ),
        "nearDown": near_down,
        "nearUp": near_up,
    }
