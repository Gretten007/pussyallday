from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass
from pathlib import Path

import requests

from policy_v3 import TIER1_UNIVERSE

BYBIT_KLINES_URL = "https://api.bybit.com/v5/market/kline"


@dataclass
class SymbolReport:
    symbol: str
    signals: int
    long_signals: int
    short_signals: int
    winrate_4h: float
    avg_ret_4h: float
    winrate_24h: float
    avg_ret_24h: float


def fetch_klines(symbol: str, interval: str, limit: int = 1000) -> list[dict]:
    resp = requests.get(
        BYBIT_KLINES_URL,
        params={"category": "linear", "symbol": symbol, "interval": interval, "limit": limit},
        timeout=15,
    )
    resp.raise_for_status()
    rows = resp.json().get("result", {}).get("list", [])
    out = [
        {
            "time": int(r[0]) // 1000,
            "open": float(r[1]),
            "high": float(r[2]),
            "low": float(r[3]),
            "close": float(r[4]),
            "volume": float(r[5]),
        }
        for r in rows
    ]
    out.reverse()
    return out


def ema(values: list[float], period: int) -> list[float]:
    if not values:
        return []
    k = 2.0 / (period + 1)
    out: list[float] = []
    prev = values[0]
    for v in values:
        prev = v * k + prev * (1.0 - k)
        out.append(prev)
    return out


def rsi(values: list[float], period: int = 14) -> list[float]:
    if len(values) < period + 1:
        return [50.0] * len(values)
    out = [50.0] * len(values)
    gain = 0.0
    loss = 0.0
    for i in range(1, period + 1):
        d = values[i] - values[i - 1]
        gain += max(d, 0.0)
        loss += max(-d, 0.0)
    avg_gain = gain / period
    avg_loss = loss / period
    rs = math.inf if avg_loss == 0 else avg_gain / avg_loss
    out[period] = 100.0 - 100.0 / (1.0 + rs)
    for i in range(period + 1, len(values)):
        d = values[i] - values[i - 1]
        avg_gain = (avg_gain * (period - 1) + max(d, 0.0)) / period
        avg_loss = (avg_loss * (period - 1) + max(-d, 0.0)) / period
        rs = math.inf if avg_loss == 0 else avg_gain / avg_loss
        out[i] = 100.0 - 100.0 / (1.0 + rs)
    return out


def macd_hist(values: list[float]) -> list[float]:
    ef = ema(values, 12)
    es = ema(values, 26)
    line = [a - b for a, b in zip(ef, es)]
    sig = ema(line, 9)
    return [a - b for a, b in zip(line, sig)]


def rolling_avg(values: list[float], window: int) -> list[float]:
    out = [0.0] * len(values)
    if window <= 0:
        return out
    s = 0.0
    for i, v in enumerate(values):
        s += v
        if i >= window:
            s -= values[i - window]
        out[i] = s / min(i + 1, window)
    return out


def build_4h_cross_map(candles_4h: list[dict]) -> list[tuple[int, bool, bool]]:
    closes = [c["close"] for c in candles_4h]
    e50 = ema(closes, 50)
    e200 = ema(closes, 200)
    out: list[tuple[int, bool, bool]] = []
    for i, c in enumerate(candles_4h):
        bull = e50[i] > e200[i]
        bear = e50[i] < e200[i]
        out.append((c["time"], bull, bear))
    return out


def cross_state_at(ts: int, cross_map: list[tuple[int, bool, bool]]) -> tuple[bool, bool]:
    bull = False
    bear = False
    for t, b1, b2 in cross_map:
        if t <= ts:
            bull, bear = b1, b2
        else:
            break
    return bull, bear


def evaluate_symbol(symbol: str) -> SymbolReport:
    c1h = fetch_klines(symbol, "60", limit=1000)
    c4h = fetch_klines(symbol, "240", limit=600)
    if len(c1h) < 200 or len(c4h) < 220:
        return SymbolReport(symbol, 0, 0, 0, 0.0, 0.0, 0.0, 0.0)

    closes = [c["close"] for c in c1h]
    vols = [c["volume"] for c in c1h]
    e9 = ema(closes, 9)
    e21 = ema(closes, 21)
    rrsi = rsi(closes, 14)
    mh = macd_hist(closes)
    vavg = rolling_avg(vols, 20)
    cross_map = build_4h_cross_map(c4h)

    wins_4h = 0
    wins_24h = 0
    ret_4h_sum = 0.0
    ret_24h_sum = 0.0
    sig_count = 0
    long_count = 0
    short_count = 0

    # Siste ca 30 dager (720 1h-bars)
    start = max(220, len(c1h) - 720)
    end = len(c1h) - 24
    for i in range(start, end):
        ts = c1h[i]["time"]
        bull4h, bear4h = cross_state_at(ts, cross_map)

        close_now = closes[i]
        ret1h = (closes[i] - closes[i - 1]) / closes[i - 1] * 100 if i > 0 else 0.0
        impulse = abs(ret1h) > 0.8 and vols[i] > (vavg[i] * 1.3 if vavg[i] > 0 else vols[i])

        long_votes = 0
        short_votes = 0

        if e9[i] > e21[i]:
            long_votes += 1
        if e9[i] < e21[i]:
            short_votes += 1
        if mh[i] > 0:
            long_votes += 1
        if mh[i] < 0:
            short_votes += 1
        if 45 <= rrsi[i] <= 72:
            long_votes += 1
        if 28 <= rrsi[i] <= 55:
            short_votes += 1
        if close_now > e21[i]:
            long_votes += 1
        if close_now < e21[i]:
            short_votes += 1
        if bull4h:
            long_votes += 1
        if bear4h:
            short_votes += 1
        if impulse and ret1h > 0:
            long_votes += 1
        if impulse and ret1h < 0:
            short_votes += 1

        side = "NONE"
        if long_votes >= 5 and long_votes >= short_votes + 1:
            side = "LONG"
        elif short_votes >= 5 and short_votes >= long_votes + 1:
            side = "SHORT"

        if side == "NONE":
            continue

        sig_count += 1
        if side == "LONG":
            long_count += 1
        else:
            short_count += 1

        ret4 = (closes[i + 4] - close_now) / close_now * 100
        ret24 = (closes[i + 24] - close_now) / close_now * 100
        signed_ret4 = ret4 if side == "LONG" else -ret4
        signed_ret24 = ret24 if side == "LONG" else -ret24

        ret_4h_sum += signed_ret4
        ret_24h_sum += signed_ret24
        if signed_ret4 > 0:
            wins_4h += 1
        if signed_ret24 > 0:
            wins_24h += 1

    if sig_count == 0:
        return SymbolReport(symbol, 0, long_count, short_count, 0.0, 0.0, 0.0, 0.0)

    return SymbolReport(
        symbol=symbol,
        signals=sig_count,
        long_signals=long_count,
        short_signals=short_count,
        winrate_4h=round((wins_4h / sig_count) * 100, 2),
        avg_ret_4h=round(ret_4h_sum / sig_count, 4),
        winrate_24h=round((wins_24h / sig_count) * 100, 2),
        avg_ret_24h=round(ret_24h_sum / sig_count, 4),
    )


def main() -> None:
    reports = [evaluate_symbol(s) for s in TIER1_UNIVERSE]
    reports.sort(key=lambda r: (r.avg_ret_24h, r.winrate_24h, r.signals), reverse=True)

    summary = {
        "generated_at": int(time.time()),
        "window": "~30 dager (1h bars)",
        "notes": [
            "Backtracking bruker tekniske multi-signaler + 4H cross + impuls-proxy.",
            "Historiske nyhetsfeeds er ikke fullt rekonstruert; nyhetsproxy er derfor pris/volum-impuls.",
        ],
        "symbols": [r.__dict__ for r in reports],
    }

    out_dir = Path(__file__).parent / "logs" / "backtests"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / "multisignal_backtrack_30d.json"
    out_file.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    print("30d backtracking ferdig. Lagret:", out_file)
    for r in reports:
        print(
            f"{r.symbol:8} | n={r.signals:3d} | 4h WR={r.winrate_4h:5.1f}% avg={r.avg_ret_4h:6.3f}%"
            f" | 24h WR={r.winrate_24h:5.1f}% avg={r.avg_ret_24h:6.3f}%"
        )


if __name__ == "__main__":
    main()
