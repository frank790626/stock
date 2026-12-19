#!/usr/bin/env python3
"""Verify 4 reference examples, Python/JS calculation parity, dedupe, and schedule logic."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path

from trendline import compute_detail, dedupe_bars, parse_yahoo_chart
from update_data import evaluate_schedule, is_us_trading_day

ROOT = Path(__file__).resolve().parent.parent


def load_data():
    with (ROOT / "config" / "stocks.json").open("r", encoding="utf-8") as f:
        cfg = json.load(f)
    with (ROOT / "data" / "snapshot.json").open("r", encoding="utf-8") as f:
        snap = json.load(f)
    return cfg, snap


def check_four_examples(snap: dict) -> None:
    bars_map = snap["bars"]

    def run(sym: str):
        bars = [{"date": r[0], "o": r[1], "h": r[2], "l": r[3], "c": r[4], "v": r[5]} for r in bars_map[sym]]
        return compute_detail(sym, sym, "main", bars)

    cohr = run("COHR")
    assert cohr["down"]["status"] == "已突破", cohr["down"]
    assert cohr["down"]["anchor1"]["date"] == "2026-12-01"
    assert abs(cohr["down"]["anchor1"]["price"] - 271.11) < 0.02
    assert cohr["down"]["anchor2"]["date"] == "2026-12-08"
    assert abs(cohr["down"]["anchor2"]["price"] - 241.65) < 0.02
    assert cohr["down"]["breakDate"] == "2026-12-09"
    assert cohr["down"]["frozen"] is True

    goog = run("GOOG")
    assert goog["down"]["status"] == "已突破", goog["down"]
    assert goog["down"]["anchor1"]["date"] == "2026-12-04"
    assert abs(goog["down"]["anchor1"]["price"] - 290.54) < 0.02
    assert goog["down"]["anchor2"]["date"] == "2026-12-16"
    assert abs(goog["down"]["anchor2"]["price"] - 262.82) < 0.02
    assert goog["down"]["breakDate"] == "2026-12-17"
    assert goog["down"]["frozen"] is True

    be = run("BE")
    assert be["up"]["status"] == "守住", be["up"]
    assert abs(be["up"]["anchor2"]["price"] - 208.44) < 0.02
    assert abs(be["close"] - 212.87) < 0.02
    assert be["up"]["frozen"] is False

    mp = run("MP")
    assert mp["up"]["status"] == "已跌破", mp["up"]
    assert mp["up"]["anchor1"]["date"] == "2026-11-25"
    assert abs(mp["up"]["anchor1"]["price"] - 33.03) < 0.02
    assert mp["up"]["anchor2"]["date"] == "2026-12-04"
    assert abs(mp["up"]["anchor2"]["price"] - 38.04) < 0.02
    assert mp["up"]["breakDate"] == "2026-12-07"
    assert mp["up"]["frozen"] is True

    print("[PASS] 4 verification examples (COHR, GOOG, BE, MP)")


def check_dedupe() -> None:
    raw = [
        {"date": "2026-12-18", "o": 100, "h": 102, "l": 99, "c": 101, "v": 10},
        {"date": "2026-12-17", "o": 98, "h": 100, "l": 97, "c": 99, "v": 8},
        {"date": "2026-12-18", "o": 100, "h": 105, "l": 99, "c": 104, "v": 15},
    ]
    out = dedupe_bars(raw)
    assert len(out) == 2
    assert [b["date"] for b in out] == ["2026-12-17", "2026-12-18"]
    assert out[-1]["c"] == 104 and out[-1]["v"] == 15

    # Also verify parse_yahoo_chart dedupes duplicate timestamps on same NY date
    ts_base = int(datetime(2026, 12, 1, 14, 30, tzinfo=timezone.utc).timestamp())
    ts_list = [ts_base + i * 86400 for i in range(10)] + [ts_base + 9 * 86400 + 3600]
    payload = {
        "chart": {
            "result": [
                {
                    "meta": {"marketState": "REGULAR", "regularMarketPrice": 120.5, "regularMarketTime": ts_list[-1]},
                    "timestamp": ts_list,
                    "indicators": {
                        "quote": [
                            {
                                "open": [100.0] * 11,
                                "high": [105.0] * 10 + [121.0],
                                "low": [95.0] * 11,
                                "close": [101.0] * 10 + [None],
                                "volume": [1000] * 10 + [2000],
                            }
                        ]
                    },
                }
            ]
        }
    }
    bars, meta = parse_yahoo_chart("TEST", payload)
    assert len(bars) == 10, f"expected 10 unique dates, got {len(bars)}"
    assert bars[-1]["c"] == 120.5 and bars[-1]["v"] == 2000
    assert meta["marketState"] == "REGULAR"
    print("[PASS] Bar date deduplication & intraday null-close fallback")


def check_schedule() -> None:
    # 2026-12-25 is Christmas (Friday) -> holiday
    assert is_us_trading_day(date(2026, 12, 25)) is False
    # 2026-11-26 is Thanksgiving (4th Thursday of Nov) -> holiday
    assert is_us_trading_day(date(2026, 11, 26)) is False
    # 2026-04-03 is Good Friday -> holiday
    assert is_us_trading_day(date(2026, 4, 3)) is False
    # 2026-12-18 is a regular Friday -> trading day
    assert is_us_trading_day(date(2026, 12, 18)) is True

    # EDT (July): 13:15 UTC = 09:15 EDT (run), 14:15 UTC = 10:15 EDT (skip)
    ok, slot, _ = evaluate_schedule(datetime(2026, 7, 15, 13, 15, tzinfo=timezone.utc), "15 13,14 * * 1-5")
    assert ok and slot == "pre15"
    ok, _, _ = evaluate_schedule(datetime(2026, 7, 15, 14, 15, tzinfo=timezone.utc), "15 13,14 * * 1-5")
    assert not ok

    # EST (Dec): 14:15 UTC = 09:15 EST (run), 13:15 UTC = 08:15 EST (skip)
    ok, slot, _ = evaluate_schedule(datetime(2026, 12, 18, 14, 15, tzinfo=timezone.utc), "15 13,14 * * 1-5")
    assert ok and slot == "pre15"
    ok, _, _ = evaluate_schedule(datetime(2026, 12, 18, 13, 15, tzinfo=timezone.utc), "15 13,14 * * 1-5")
    assert not ok

    # EST open60: 14:30 UTC = 09:30 EST (skip), 15:30 UTC = 10:30 EST (run)
    ok, _, _ = evaluate_schedule(datetime(2026, 12, 18, 14, 30, tzinfo=timezone.utc), "30 14,15 * * 1-5")
    assert not ok
    ok, slot, _ = evaluate_schedule(datetime(2026, 12, 18, 15, 30, tzinfo=timezone.utc), "30 14,15 * * 1-5")
    assert ok and slot == "open60"

    # Post-close Taipei Sat 08:05 = UTC Sat 00:05 = NY Fri 19:05 EST
    ok, slot, _ = evaluate_schedule(datetime(2026, 12, 19, 0, 5, tzinfo=timezone.utc), "5 0 * * 2-6")
    assert ok and slot == "close"
    # Post-close after Christmas Fri 2026-12-25 -> Sat 2026-12-26 00:05 UTC -> skip
    ok, _, _ = evaluate_schedule(datetime(2026, 12, 26, 0, 5, tzinfo=timezone.utc), "5 0 * * 2-6")
    assert not ok

    print("[PASS] NYSE holiday calendar & EDT/EST schedule gating")


def check_js_python_parity(cfg: dict, snap: dict) -> None:
    js_script = r"""
const fs = require("fs");
const vm = require("vm");
const html = fs.readFileSync(process.argv[1], "utf8");
const cfg = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const snap = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));

const scriptBody = html.match(/<script>([\s\S]*?)<\/script>/)[1];
// Extract pure compute functions without executing DOM init
const cutoff = scriptBody.indexOf("// ------------------------------------------------------------ render");
const pureCode = scriptBody.slice(0, cutoff) + "\nmodule.exports = { computeDetail, dedupeBars, rebuildCategoryIndex, setGlobals: (m,w,c,cb) => { MAIN=m; WATCH=w; CATS=c; CHART_BARS=cb; rebuildCategoryIndex(); } };";

const sandbox = { module: { exports: {} }, Math, Number, String, Array, Object, Date, Promise, fetch: () => {} };
vm.runInNewContext(pureCode, sandbox);
const api = sandbox.module.exports;
api.setGlobals(cfg.main, cfg.watch, cfg.categories, cfg.chartBars);

const out = {};
for (const [listName, items] of [["main", cfg.main], ["watch", cfg.watch]]) {
  for (const t of items) {
    const raw = snap.bars[t.symbol];
    if (!raw || raw.length < 10) continue;
    const bars = raw.map(a => ({ date: a[0], o: a[1], h: a[2], l: a[3], c: a[4], v: a[5] }));
    const d = api.computeDetail(t.symbol, t.name, listName, bars);
    delete d.bars;
    out[t.symbol] = d;
  }
}
process.stdout.write(JSON.stringify(out));
"""
    proc = subprocess.run(
        [
            "node",
            "-e",
            js_script,
            str(ROOT / "index.html"),
            str(ROOT / "config" / "stocks.json"),
            str(ROOT / "data" / "snapshot.json"),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    js_results = json.loads(proc.stdout)

    cat_map = {}
    for list_name in ("main", "watch"):
        for cat in cfg["categories"][list_name]:
            for sym in cat["symbols"]:
                cat_map[sym] = cat["label"]

    checked = 0
    for list_name in ("main", "watch"):
        for item in cfg[list_name]:
            sym = item["symbol"]
            raw = snap["bars"].get(sym)
            if not raw or len(raw) < 10:
                continue
            bars = [{"date": r[0], "o": r[1], "h": r[2], "l": r[3], "c": r[4], "v": r[5]} for r in raw]
            py = compute_detail(sym, item["name"], list_name, bars, cat_map.get(sym, ""), cfg["chartBars"])
            js = js_results[sym]

            for field in (
                "symbol", "name", "category", "list", "dataDate", "close", "changePct",
                "down", "up", "ma60", "ma5", "ma10", "ma20", "macd", "volume", "volRatio",
                "justBreakout", "justBreakdown", "justAboveMa60", "justBelowMa60",
            ):
                if py[field] != js[field]:
                    raise AssertionError(f"Parity mismatch on {sym}.{field}: py={py[field]} vs js={js[field]}")
            checked += 1

    print(f"[PASS] Python <-> index.html JS 100% parity across all {checked} stocks")


def main() -> int:
    cfg, snap = load_data()
    check_four_examples(snap)
    check_dedupe()
    check_schedule()
    check_js_python_parity(cfg, snap)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
