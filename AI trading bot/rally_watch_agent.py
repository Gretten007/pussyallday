"""
rally_watch_agent.py - Noktern rally-overvakning for bredt univers,
med ekstra fokus pa ZECUSDT og HYPEUSDT.
"""
from __future__ import annotations

import math
import os
import time
from statistics import median

import requests

from state import SharedState

TICKERS_URL = "https://api.bybit.com/v5/market/tickers"
FOCUS_SYMBOLS = {"ZECUSDT", "HYPEUSDT"}


def _safe_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except Exception:
        return default


def _fetch_linear_usdt_tickers() -> list[dict]:
    response = requests.get(
        TICKERS_URL,
        params={"category": "linear"},
        timeout=12,
    )
    response.raise_for_status()
    rows = response.json().get("result", {}).get("list", [])
    out = []
    for row in rows:
        symbol = str(row.get("symbol") or "").upper()
        if not symbol.endswith("USDT"):
            continue
        change24 = _safe_float(row.get("price24hPcnt"), 0.0) * 100.0
        turnover24 = _safe_float(row.get("turnover24h"), 0.0)
        last_price = _safe_float(row.get("lastPrice"), 0.0)
        if turnover24 <= 0 or last_price <= 0:
            continue
        out.append(
            {
                "symbol": symbol,
                "change24_pct": change24,
                "turnover24h": turnover24,
                "last_price": last_price,
            }
        )
    return out


def _score_row(row: dict, turnover_median: float) -> float:
    change = _safe_float(row.get("change24_pct"), 0.0)
    turnover = _safe_float(row.get("turnover24h"), 0.0)
    accel = max(change, 0.0)
    turn_ratio = turnover / max(turnover_median, 1.0)
    turn_component = min(2.5, math.log10(max(turn_ratio, 1e-9) + 1.0) * 2.0)
    liq_component = min(12.0, max(0.0, math.log10(max(turnover, 1.0)) - 5.0) * 2.4)
    score = accel * 3.2 + turn_component * 7.0 + liq_component
    return round(max(0.0, score), 2)


def _build_candidates(rows: list[dict]) -> tuple[list[dict], list[dict]]:
    if not rows:
        return [], []

    ranked_by_turnover = sorted(rows, key=lambda r: r["turnover24h"], reverse=True)
    universe = ranked_by_turnover[:50]
    turnover_median = median([r["turnover24h"] for r in universe]) if universe else 1.0

    enriched = []
    for row in universe:
        score = _score_row(row, turnover_median)
        change = _safe_float(row.get("change24_pct"), 0.0)
        enriched.append(
            {
                "symbol": row["symbol"],
                "change24_pct": round(change, 2),
                "turnover24h": round(_safe_float(row.get("turnover24h"), 0.0), 2),
                "last_price": _safe_float(row.get("last_price"), 0.0),
                "score": score,
                "bias": "LONG" if change >= 0 else "SHORT",
            }
        )

    focus_rows = [r for r in enriched if r["symbol"] in FOCUS_SYMBOLS]
    broad_rows = [r for r in enriched if r["symbol"] not in FOCUS_SYMBOLS]

    # Fokus: raskere trigger (tett oppfolging)
    focus_candidates = [
        r for r in sorted(focus_rows, key=lambda x: x["score"], reverse=True)
        if r["change24_pct"] >= 2.0 and r["score"] >= 24.0
    ][:6]

    # Bredt univers: mer noktern trigger
    broad_candidates = [
        r for r in sorted(broad_rows, key=lambda x: x["score"], reverse=True)
        if r["change24_pct"] >= 4.0 and r["score"] >= 34.0
    ][:12]

    return focus_candidates, broad_candidates


def _queue_focus_sniper_hint(state: SharedState, focus_candidates: list[dict]) -> None:
    if not focus_candidates:
        return
    best = focus_candidates[0]
    if best.get("bias") != "LONG":
        return
    score = _safe_float(best.get("score"), 0.0)
    change = _safe_float(best.get("change24_pct"), 0.0)
    if score < 40.0 or change < 5.0:
        return

    with state._lock:
        if state.performance.active_position_side not in ("NONE", ""):
            return
        if getattr(state, "next_symbol", ""):
            return
        state.next_symbol = str(best["symbol"])
        state.next_symbol_action = "LONG"
        state.next_symbol_score = 7


def run(state: SharedState) -> None:
    interval_sec = int(os.getenv("RALLY_WATCH_INTERVAL_SECONDS", "60"))

    while state.is_running:
        now = time.time()
        status = "OK"
        summary = "RallyWatch aktiv"
        focus_candidates: list[dict] = []
        broad_candidates: list[dict] = []
        scanned_count = 0

        try:
            rows = _fetch_linear_usdt_tickers()
            scanned_count = len(rows)
            focus_candidates, broad_candidates = _build_candidates(rows)

            if focus_candidates:
                top_focus = focus_candidates[0]
                summary = (
                    f"Focus {top_focus['symbol']} {top_focus['change24_pct']:+.2f}% "
                    f"(score {top_focus['score']:.1f}) | broad={len(broad_candidates)}"
                )
            elif broad_candidates:
                top_broad = broad_candidates[0]
                summary = (
                    f"Broad {top_broad['symbol']} {top_broad['change24_pct']:+.2f}% "
                    f"(score {top_broad['score']:.1f}) | focus=0"
                )
            else:
                summary = "Ingen klare rally-kandidater akkurat na"

            _queue_focus_sniper_hint(state, focus_candidates)

        except Exception as error:
            status = "ERROR"
            summary = f"RallyWatch-feil: {error}"

        state.set_rally_watch(
            status=status,
            summary=summary,
            focus_candidates=focus_candidates,
            broad_candidates=broad_candidates,
            scanned_count=scanned_count,
            last_run=now,
            next_run=now + interval_sec,
            updated=now,
        )

        time.sleep(interval_sec)
