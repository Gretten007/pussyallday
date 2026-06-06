"""
╔══════════════════════════════════════════════════════════════════════╗
║  BACKTEST.PY  —  Funding Fade Strategy                              ║
║  ──────────────────────────────────────────────────────────────     ║
║  Henter ekte Bybit-historikk og simulerer strategien lokalt.        ║
║  Ingen CORS-issues, full fart, komplette stats.                     ║
║                                                                      ║
║  Bruk:                                                               ║
║    python backtest.py                                                ║
║    python backtest.py --days 60 --symbols BTCUSDT,ETHUSDT           ║
║    python backtest.py --funding 0.05 --min-signal 40                ║
║                                                                      ║
║  Output:                                                             ║
║    - Stats i terminal (winrate, avg R, PF, drawdown)                ║
║    - logs/backtest_YYYYMMDD_HHMMSS.csv (alle trades)                ║
║    - logs/backtest_report.html (interaktiv rapport)                 ║
║    - logs/diagnostic_YYYYMMDD_HHMMSS.html (funding diagnose)        ║
║                                                                      ║
║  Kun avhengigheter: requests (ingen pandas/numpy — holder det light)║
╚══════════════════════════════════════════════════════════════════════╝
"""

from __future__ import annotations

import argparse
import csv
import math
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import requests


if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


DEFAULTS = {
    "symbols": ["BTCUSDT", "ETHUSDT", "SOLUSDT"],
    "days": 30,
    "interval": "5",
    "capital": 100.0,
    "risk": 5.0,
    "leverage": 10,
    "stop_pct": 0.004,
    "tp_mult": 2.5,
    "funding_extreme": 0.0008,
    "min_signal": 50,
    "fee": 0.00055,
    "cooldown_hours": 2,
}

DEFAULT_SYMBOL_FUNDING_THRESHOLDS = {
    "BTCUSDT": 0.000084,
    "ETHUSDT": 0.000100,
    "SOLUSDT": 0.000163,
}

DIAGNOSTIC_THRESHOLDS = [0.00005, 0.00010, 0.00020, 0.00040, 0.00080]

BYBIT = "https://api.bybit.com"

G, R, Y = "\033[92m", "\033[91m", "\033[93m"
C, _, W, B, D = "\033[96m", "\033[95m", "\033[0m", "\033[1m", "\033[2m"

import os as _os

if _os.name == "nt":
    _os.system("")


def log(msg: str, color: str = W) -> None:
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"{color}[{ts}] {msg}{W}")


def _get(path: str, params: dict, retries: int = 3) -> dict:
    for attempt in range(retries):
        try:
            response = requests.get(f"{BYBIT}{path}", params=params, timeout=15)
            response.raise_for_status()
            return response.json()
        except Exception:
            if attempt == retries - 1:
                raise
            time.sleep(1.5**attempt)
    return {}


def fetch_klines(symbol: str, interval: str, days: int) -> list[dict]:
    """Henter historiske klines. Paginerer bakover i tid."""
    minutes_per = {"1": 1, "5": 5, "15": 15, "60": 60, "D": 1440}.get(interval, 5)
    total_needed = math.ceil((days * 1440) / minutes_per)
    calls = math.ceil(total_needed / 1000)

    all_rows: list[dict] = []
    end_time = int(time.time() * 1000)

    for _ in range(calls):
        try:
            data = _get(
                "/v5/market/kline",
                {
                    "category": "linear",
                    "symbol": symbol,
                    "interval": interval,
                    "limit": 1000,
                    "end": end_time,
                },
            )
            rows = data.get("result", {}).get("list", [])
            if not rows:
                break
            parsed = [
                {
                    "t": int(row[0]),
                    "o": float(row[1]),
                    "h": float(row[2]),
                    "l": float(row[3]),
                    "c": float(row[4]),
                    "v": float(row[5]),
                }
                for row in rows
            ]
            all_rows = parsed + all_rows
            end_time = parsed[-1]["t"] - 1
            time.sleep(0.15)
        except Exception as error:
            log(f"    kline feil: {error}", Y)
            break

    seen = set()
    unique = []
    for kline in all_rows:
        if kline["t"] not in seen:
            seen.add(kline["t"])
            unique.append(kline)
    unique.sort(key=lambda kline: kline["t"])
    return unique


def fetch_funding(symbol: str, days: int) -> list[dict]:
    """Henter funding rate history."""
    needed = min(days * 3 + 20, 500)
    all_rows: list[dict] = []
    end_time = int(time.time() * 1000)

    while len(all_rows) < needed:
        try:
            data = _get(
                "/v5/market/funding/history",
                {
                    "category": "linear",
                    "symbol": symbol,
                    "limit": 200,
                    "endTime": end_time,
                },
            )
            rows = data.get("result", {}).get("list", [])
            if not rows:
                break
            all_rows.extend(
                {
                    "t": int(row["fundingRateTimestamp"]),
                    "rate": float(row["fundingRate"]),
                }
                for row in rows
            )
            end_time = min(int(row["fundingRateTimestamp"]) for row in rows) - 1
            if len(rows) < 200:
                break
            time.sleep(0.15)
        except Exception as error:
            log(f"    funding feil: {error}", Y)
            break

    all_rows.sort(key=lambda item: item["t"])
    return all_rows


def ema(values: list[float], period: int) -> list[float]:
    if not values:
        return []
    k = 2 / (period + 1)
    out = [values[0]]
    for value in values[1:]:
        out.append(value * k + out[-1] * (1 - k))
    return out


def rsi_at(closes: list[float], idx: int, period: int = 14) -> float:
    if idx < period + 1:
        return 50.0
    gains = losses = 0.0
    for i in range(idx - period + 1, idx + 1):
        delta = closes[i] - closes[i - 1]
        if delta > 0:
            gains += delta
        else:
            losses -= delta
    avg_gain = gains / period
    avg_loss = losses / period
    if avg_loss == 0:
        return 100.0
    return 100 - 100 / (1 + avg_gain / avg_loss)


def vwap_at(klines: list[dict], idx: int, lookback: int = 288) -> float:
    start = max(0, idx - lookback)
    pv = volume = 0.0
    for i in range(start, idx + 1):
        typical = (klines[i]["h"] + klines[i]["l"] + klines[i]["c"]) / 3
        pv += typical * klines[i]["v"]
        volume += klines[i]["v"]
    return pv / volume if volume > 0 else klines[idx]["c"]


def funding_at(funding: list[dict], timestamp: int) -> float:
    rate = 0.0
    for event in funding:
        if event["t"] <= timestamp:
            rate = event["rate"]
        else:
            break
    return rate


@dataclass
class Signal:
    side: str
    strength: int
    reasons: list[str]


@dataclass
class SymbolDiagnostics:
    symbol: str
    candles: int = 0
    days_covered: float = 0.0
    funding_events: int = 0
    funding_extreme_events: int = 0
    funding_min: float = 0.0
    funding_max: float = 0.0
    funding_avg_abs: float = 0.0
    cooldown_skips: int = 0
    funding_hits: int = 0
    rejected_candidates: int = 0
    best_short_score: int = 0
    best_long_score: int = 0
    long_signals: int = 0
    short_signals: int = 0
    trades: int = 0
    low_data: bool = False
    evaluated_candles: int = 0
    abs_funding_median: float = 0.0
    abs_funding_p90: float = 0.0
    abs_funding_p99: float = 0.0
    active_threshold: float = 0.0
    threshold_counts: dict[float, int] = field(default_factory=dict)
    abs_funding_rates: list[float] = field(default_factory=list)
    rule_pass_counts: dict[str, int] = field(default_factory=dict)
    rule_fail_counts: dict[str, int] = field(default_factory=dict)


@dataclass
class ScoreBreakdown:
    short_score: int
    long_score: int
    reasons: list[str]
    rule_flags: dict[str, bool]
    dominant_side: str
    pre_bias_short: int
    pre_bias_long: int
    bias_side: str


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pct = min(max(pct, 0.0), 1.0)
    index = (len(ordered) - 1) * pct
    lower = int(math.floor(index))
    upper = int(math.ceil(index))
    if lower == upper:
        return ordered[lower]
    weight = index - lower
    return ordered[lower] * (1 - weight) + ordered[upper] * weight


def build_threshold_counts(abs_rates: list[float]) -> dict[float, int]:
    return {
        threshold: sum(1 for rate in abs_rates if rate >= threshold)
        for threshold in DIAGNOSTIC_THRESHOLDS
    }


def format_pct(value: float) -> str:
    return f"{value * 100:.4f}%"


def bump_counter(counter: dict[str, int], key: str, amount: int = 1) -> None:
    counter[key] = counter.get(key, 0) + amount


def serialize_counts(counter: dict[str, int]) -> str:
    if not counter:
        return ""
    return "; ".join(f"{key}={value}" for key, value in sorted(counter.items()))


def parse_funding_map(raw: str) -> dict[str, float]:
    if not raw.strip():
        return {}
    mapping: dict[str, float] = {}
    for item in raw.split(","):
        chunk = item.strip()
        if not chunk:
            continue
        if ":" not in chunk:
            raise ValueError(
                "--funding-map må bruke format SYMBOL:percent,SYMBOL:percent"
            )
        symbol, value = chunk.split(":", 1)
        mapping[symbol.strip().upper()] = float(value.strip()) / 100
    return mapping


def resolve_funding_threshold(symbol: str, cfg: dict) -> float:
    return cfg.get("funding_by_symbol", {}).get(symbol, cfg["funding_extreme"])


def format_funding_map(mapping: dict[str, float]) -> str:
    return ",".join(
        f"{symbol}:{value * 100:.4f}" for symbol, value in sorted(mapping.items())
    )


def suggested_funding_threshold(diagnostics: list[SymbolDiagnostics]) -> float:
    pooled = [rate for item in diagnostics for rate in item.abs_funding_rates]
    return percentile(pooled, 0.90)


def suggested_symbol_thresholds(diagnostics: list[SymbolDiagnostics]) -> dict[str, float]:
    return {
        item.symbol: item.abs_funding_p90
        for item in diagnostics
        if item.abs_funding_p90 > 0
    }


def apply_rule_diagnostics(
    diagnostics: SymbolDiagnostics,
    breakdown: ScoreBreakdown,
    min_signal: int,
) -> None:
    if breakdown.dominant_side == "short":
        for rule_name, passed in (
            ("funding_short", breakdown.rule_flags.get("funding_short", False)),
            ("ema_short", breakdown.rule_flags.get("ema_short", False)),
            ("rsi_short", breakdown.rule_flags.get("rsi_short", False)),
            ("vwap_short", breakdown.rule_flags.get("vwap_short", False)),
        ):
            bump_counter(
                diagnostics.rule_pass_counts if passed else diagnostics.rule_fail_counts,
                rule_name,
            )
        if breakdown.bias_side == "short":
            bump_counter(diagnostics.rule_pass_counts, "bias_short_penalty")
            if breakdown.pre_bias_short >= min_signal and breakdown.short_score < min_signal:
                bump_counter(diagnostics.rule_fail_counts, "bias_short_killed_signal")
        if breakdown.short_score < min_signal:
            bump_counter(diagnostics.rule_fail_counts, "short_below_min_signal")
        elif breakdown.short_score <= breakdown.long_score:
            bump_counter(diagnostics.rule_fail_counts, "short_not_dominant")
    elif breakdown.dominant_side == "long":
        for rule_name, passed in (
            ("funding_long", breakdown.rule_flags.get("funding_long", False)),
            ("ema_long", breakdown.rule_flags.get("ema_long", False)),
            ("rsi_long", breakdown.rule_flags.get("rsi_long", False)),
            ("vwap_long", breakdown.rule_flags.get("vwap_long", False)),
        ):
            bump_counter(
                diagnostics.rule_pass_counts if passed else diagnostics.rule_fail_counts,
                rule_name,
            )
        if breakdown.bias_side == "long":
            bump_counter(diagnostics.rule_pass_counts, "bias_long_penalty")
            if breakdown.pre_bias_long >= min_signal and breakdown.long_score < min_signal:
                bump_counter(diagnostics.rule_fail_counts, "bias_long_killed_signal")
        if breakdown.long_score < min_signal:
            bump_counter(diagnostics.rule_fail_counts, "long_below_min_signal")
        elif breakdown.long_score <= breakdown.short_score:
            bump_counter(diagnostics.rule_fail_counts, "long_not_dominant")


def score_signal(
    klines: list[dict],
    closes: list[float],
    ema9: list[float],
    ema21: list[float],
    idx: int,
    funding: float,
    threshold: float,
    cfg: dict,
) -> ScoreBreakdown:
    reasons: list[str] = []
    score_short = score_long = 0
    rule_flags: dict[str, bool] = {}

    ext = threshold
    very_ext = ext * 1.875
    if funding >= very_ext:
        score_short += 40
        reasons.append(f"ext_fund +{funding * 100:.3f}%")
        rule_flags["funding_short"] = True
    elif funding >= ext:
        score_short += 25
        reasons.append(f"high_fund +{funding * 100:.3f}%")
        rule_flags["funding_short"] = True
    elif funding <= -very_ext:
        score_long += 40
        reasons.append(f"ext_fund {funding * 100:.3f}%")
        rule_flags["funding_long"] = True
    elif funding <= -ext:
        score_long += 25
        reasons.append(f"neg_fund {funding * 100:.3f}%")
        rule_flags["funding_long"] = True

    if score_short == 0 and score_long == 0:
        return ScoreBreakdown(
            short_score=score_short,
            long_score=score_long,
            reasons=reasons,
            rule_flags=rule_flags,
            dominant_side="none",
            pre_bias_short=score_short,
            pre_bias_long=score_long,
            bias_side="none",
        )

    price = closes[idx]
    dominant_side = "short" if funding > 0 else "long"

    if cfg.get("require_price_conf", False) and idx >= 1:
        has_short_conf = price < ema9[idx] and closes[idx - 1] >= ema9[idx - 1]
        has_long_conf = price > ema9[idx] and closes[idx - 1] <= ema9[idx - 1]
        
        if dominant_side == "short" and not has_short_conf:
            return ScoreBreakdown(
                short_score=0,
                long_score=0,
                reasons=["await_short_conf"],
                rule_flags={},
                dominant_side="none",
                pre_bias_short=0,
                pre_bias_long=0,
                bias_side="none",
            )
        elif dominant_side == "long" and not has_long_conf:
            return ScoreBreakdown(
                short_score=0,
                long_score=0,
                reasons=["await_long_conf"],
                rule_flags={},
                dominant_side="none",
                pre_bias_short=0,
                pre_bias_long=0,
                bias_side="none",
            )

    if idx >= 1:
        ema_bear = ema9[idx] < ema9[idx - 1] and price < ema9[idx]
        ema_bull = ema9[idx] > ema9[idx - 1] and price > ema9[idx]
        rule_flags["ema_short"] = ema_bear
        rule_flags["ema_long"] = ema_bull
        if funding > 0 and ema_bear:
            score_short += 15
            reasons.append("ema_down")
        elif funding < 0 and ema_bull:
            score_long += 15
            reasons.append("ema_up")

    rsi = rsi_at(closes, idx)
    rsi_ob = cfg.get("rsi_ob", 70)
    rsi_os = cfg.get("rsi_os", 30)
    rule_flags["rsi_short"] = rsi > rsi_ob
    rule_flags["rsi_long"] = rsi < rsi_os
    
    if not cfg.get("disable_rsi", False):
        if rsi > rsi_ob and funding > 0:
            score_short += 15
            reasons.append(f"rsi_ob {rsi:.0f}")
        elif rsi < rsi_os and funding < 0:
            score_long += 15
            reasons.append(f"rsi_os {rsi:.0f}")

    vwap = vwap_at(klines, idx)
    rule_flags["vwap_short"] = price < vwap
    rule_flags["vwap_long"] = price > vwap
    
    if not cfg.get("disable_vwap", False):
        if funding > 0 and price < vwap:
            score_short += 10
            reasons.append("below_vwap")
        elif funding < 0 and price > vwap:
            score_long += 10
            reasons.append("above_vwap")

    pre_bias_short = score_short
    pre_bias_long = score_long
    bias_up = ema9[idx] > ema21[idx]
    bias_side = "short" if bias_up else "long"
    
    if not cfg.get("disable_bias", False):
        if bias_up:
            score_short = int(score_short * 0.7)
        else:
            score_long = int(score_long * 0.7)

    return ScoreBreakdown(
        short_score=score_short,
        long_score=score_long,
        reasons=reasons,
        rule_flags=rule_flags,
        dominant_side=dominant_side,
        pre_bias_short=pre_bias_short,
        pre_bias_long=pre_bias_long,
        bias_side=bias_side,
    )


def analyze(
    klines: list[dict],
    closes: list[float],
    ema9: list[float],
    ema21: list[float],
    idx: int,
    funding: float,
    threshold: float,
    cfg: dict,
) -> Signal | None:
    min_signal = cfg["min_signal"]
    breakdown = score_signal(klines, closes, ema9, ema21, idx, funding, threshold, cfg)
    score_short = breakdown.short_score
    score_long = breakdown.long_score
    reasons = breakdown.reasons

    if score_short >= min_signal and score_short > score_long:
        return Signal("Sell", min(score_short, 100), reasons)
    if score_long >= min_signal and score_long > score_short:
        return Signal("Buy", min(score_long, 100), reasons)
    return None


@dataclass
class Trade:
    symbol: str
    side: str
    entry_time: int
    entry: float
    exit: float
    bars: int
    reason: str
    r_mult: float
    pnl_usd: float
    strength: int
    signals: str


def simulate_trade(
    klines: list[dict],
    entry_idx: int,
    signal: Signal,
    symbol: str,
    cfg: dict,
) -> Trade:
    entry = klines[entry_idx]["c"]
    stop_pct = cfg["stop_pct"]
    side = signal.side

    if side == "Buy":
        stop_price = entry * (1 - stop_pct)
        tp_price = entry * (1 + stop_pct * cfg["tp_mult"])
    else:
        stop_price = entry * (1 + stop_pct)
        tp_price = entry * (1 - stop_pct * cfg["tp_mult"])

    r_dist = abs(entry - stop_price)
    max_bars = 288

    for i in range(entry_idx + 1, min(len(klines), entry_idx + max_bars)):
        high = klines[i]["h"]
        low = klines[i]["l"]
        close = klines[i]["c"]

        if side == "Buy":
            if low <= stop_price:
                return _close(entry, stop_price, side, r_dist, i - entry_idx, "STOP", cfg, signal, symbol, klines[entry_idx]["t"])
            if high >= tp_price:
                return _close(entry, tp_price, side, r_dist, i - entry_idx, "TP", cfg, signal, symbol, klines[entry_idx]["t"])

            profit_r = (close - entry) / r_dist
            if profit_r >= 2.0:
                stop_price = max(stop_price, entry + r_dist * 1.0)
            elif profit_r >= 1.5:
                stop_price = max(stop_price, entry + r_dist * 0.5)
            elif profit_r >= 1.0:
                stop_price = max(stop_price, entry + r_dist * 0.05)
        else:
            if high >= stop_price:
                return _close(entry, stop_price, side, r_dist, i - entry_idx, "STOP", cfg, signal, symbol, klines[entry_idx]["t"])
            if low <= tp_price:
                return _close(entry, tp_price, side, r_dist, i - entry_idx, "TP", cfg, signal, symbol, klines[entry_idx]["t"])

            profit_r = (entry - close) / r_dist
            if profit_r >= 2.0:
                stop_price = min(stop_price, entry - r_dist * 1.0)
            elif profit_r >= 1.5:
                stop_price = min(stop_price, entry - r_dist * 0.5)
            elif profit_r >= 1.0:
                stop_price = min(stop_price, entry - r_dist * 0.05)

    last = min(len(klines) - 1, entry_idx + max_bars)
    return _close(entry, klines[last]["c"], side, r_dist, last - entry_idx, "TIMEOUT", cfg, signal, symbol, klines[entry_idx]["t"])


def _close(
    entry: float,
    exit_price: float,
    side: str,
    r_dist: float,
    bars: int,
    reason: str,
    cfg: dict,
    sig: Signal,
    symbol: str,
    entry_time: int,
) -> Trade:
    if side == "Buy":
        r_mult = (exit_price - entry) / r_dist
    else:
        r_mult = (entry - exit_price) / r_dist

    fee_r = (cfg["fee"] * 2) / cfg["stop_pct"]
    r_mult -= fee_r

    pnl = r_mult * cfg["risk"]
    return Trade(
        symbol=symbol,
        side=side,
        entry_time=entry_time,
        entry=entry,
        exit=exit_price,
        bars=bars,
        reason=reason,
        r_mult=r_mult,
        pnl_usd=pnl,
        strength=sig.strength,
        signals=" | ".join(sig.reasons),
    )


def backtest_symbol(symbol: str, cfg: dict) -> tuple[list[Trade], SymbolDiagnostics]:
    log(f"  → {symbol}: henter klines…", C)
    klines = fetch_klines(symbol, cfg["interval"], cfg["days"])
    interval_minutes = {"1": 1, "5": 5, "15": 15, "60": 60, "D": 1440}.get(cfg["interval"], 5)
    log(f"  ← {len(klines)} candles ({len(klines) * interval_minutes / 1440:.1f} dager)")

    log(f"  → {symbol}: henter funding…", C)
    funding = fetch_funding(symbol, cfg["days"])
    log(f"  ← {len(funding)} funding events")

    diagnostics = SymbolDiagnostics(
        symbol=symbol,
        candles=len(klines),
        days_covered=((klines[-1]["t"] - klines[0]["t"]) / 1000 / 3600 / 24) if len(klines) > 1 else 0.0,
        funding_events=len(funding),
        active_threshold=resolve_funding_threshold(symbol, cfg),
    )
    if funding:
        rates = [event["rate"] for event in funding]
        abs_rates = [abs(rate) for rate in rates]
        diagnostics.funding_min = min(rates)
        diagnostics.funding_max = max(rates)
        diagnostics.funding_avg_abs = sum(abs(rate) for rate in rates) / len(rates)
        diagnostics.abs_funding_rates = abs_rates
        diagnostics.abs_funding_median = percentile(abs_rates, 0.50)
        diagnostics.abs_funding_p90 = percentile(abs_rates, 0.90)
        diagnostics.abs_funding_p99 = percentile(abs_rates, 0.99)
        diagnostics.threshold_counts = build_threshold_counts(abs_rates)
        diagnostics.funding_extreme_events = sum(
            1 for rate in rates if abs(rate) >= diagnostics.active_threshold
        )
        log(
            "  📊 Funding-profil: "
            f"max={format_pct(diagnostics.funding_max)} min={format_pct(diagnostics.funding_min)}",
            C,
        )
        log(
            "     "
            f"|median|={format_pct(diagnostics.abs_funding_median)} "
            f"|p90|={format_pct(diagnostics.abs_funding_p90)} "
            f"|p99|={format_pct(diagnostics.abs_funding_p99)} "
            f" (aktiv terskel: {format_pct(diagnostics.active_threshold)})",
            C,
        )
        for threshold in DIAGNOSTIC_THRESHOLDS:
            log(
                f"     |funding| >= {format_pct(threshold)}:  {diagnostics.threshold_counts.get(threshold, 0)} events",
                C,
            )

    if len(klines) < 100 or len(funding) < 5:
        diagnostics.low_data = True
        log(f"  ⚠  {symbol}: for lite data", Y)
        return [], diagnostics

    closes = [kline["c"] for kline in klines]
    ema9 = ema(closes, 9)
    ema21 = ema(closes, 21)

    trades: list[Trade] = []
    cooldown_until = 0
    cooldown_ms = cfg["cooldown_hours"] * 3600 * 1000
    diagnostics.evaluated_candles = max(0, len(klines) - 70)

    for i in range(60, len(klines) - 10):
        if klines[i]["t"] < cooldown_until:
            diagnostics.cooldown_skips += 1
            continue
        funding_rate = funding_at(funding, klines[i]["t"])
        if abs(funding_rate) < diagnostics.active_threshold:
            continue
        diagnostics.funding_hits += 1

        breakdown = score_signal(
            klines,
            closes,
            ema9,
            ema21,
            i,
            funding_rate,
            diagnostics.active_threshold,
            cfg,
        )
        short_score = breakdown.short_score
        long_score = breakdown.long_score
        diagnostics.best_short_score = max(diagnostics.best_short_score, short_score)
        diagnostics.best_long_score = max(diagnostics.best_long_score, long_score)
        apply_rule_diagnostics(diagnostics, breakdown, cfg["min_signal"])

        signal = analyze(
            klines,
            closes,
            ema9,
            ema21,
            i,
            funding_rate,
            diagnostics.active_threshold,
            cfg,
        )
        if not signal:
            diagnostics.rejected_candidates += 1
            continue
        if signal.side == "Buy":
            diagnostics.long_signals += 1
        else:
            diagnostics.short_signals += 1

        trade = simulate_trade(klines, i, signal, symbol, cfg)
        trades.append(trade)
        cooldown_until = klines[i]["t"] + cooldown_ms

    diagnostics.trades = len(trades)
    log(
        f"  ✓ {symbol}: {len(trades)} trades"
        f"  |  Funnel: {diagnostics.evaluated_candles} candles"
        f" -> {diagnostics.funding_hits} fund-pass"
        f" -> {diagnostics.long_signals + diagnostics.short_signals} signals"
        f" -> {diagnostics.trades} trades",
        G,
    )
    return trades, diagnostics


def compute_stats(trades: list[Trade], cfg: dict) -> dict:
    if not trades:
        return {
            "trades": 0,
            "wins": 0,
            "losses": 0,
            "winrate": 0.0,
            "avg_r": 0.0,
            "avg_win": 0.0,
            "avg_loss": 0.0,
            "expectancy": 0.0,
            "profit_factor": 0.0,
            "total_pnl": 0.0,
            "max_dd": 0.0,
            "final_equity": cfg["capital"],
            "return_pct": 0.0,
            "eq_curve": [cfg["capital"]],
        }
    wins = [trade for trade in trades if trade.r_mult > 0]
    losses = [trade for trade in trades if trade.r_mult <= 0]
    winrate = len(wins) / len(trades) * 100
    avg_r = sum(trade.r_mult for trade in trades) / len(trades)
    avg_win = sum(trade.r_mult for trade in wins) / len(wins) if wins else 0
    avg_loss = sum(trade.r_mult for trade in losses) / len(losses) if losses else 0
    total_pnl = sum(trade.pnl_usd for trade in trades)
    expectancy = (winrate / 100) * avg_win + ((100 - winrate) / 100) * avg_loss

    if losses and avg_loss != 0:
        profit_factor = abs((len(wins) * avg_win) / (len(losses) * avg_loss))
    else:
        profit_factor = 99

    equity = cfg["capital"]
    peak = cfg["capital"]
    max_dd = 0.0
    eq_curve = [equity]
    for trade in sorted(trades, key=lambda item: item.entry_time):
        equity += trade.pnl_usd
        peak = max(peak, equity)
        drawdown = (peak - equity) / peak if peak > 0 else 0
        max_dd = max(max_dd, drawdown)
        eq_curve.append(equity)

    return {
        "trades": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "winrate": winrate,
        "avg_r": avg_r,
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "expectancy": expectancy,
        "profit_factor": profit_factor,
        "total_pnl": total_pnl,
        "max_dd": max_dd * 100,
        "final_equity": equity,
        "return_pct": (equity - cfg["capital"]) / cfg["capital"] * 100,
        "eq_curve": eq_curve,
    }


def color_for(val: float, good: float, neutral: float) -> str:
    if val >= good:
        return G
    if val >= neutral:
        return Y
    return R


def print_stats(stats: dict, cfg: dict, trades: list[Trade]) -> None:
    print()
    print(f"{C}{B}{'═' * 62}")
    print("  BACKTEST RESULTAT")
    print(f"{'═' * 62}{W}")
    print()

    def row(label: str, value: str, color: str = W) -> None:
        print(f"  {B}{label:<26}{W} {color}{B}{value}{W}")

    row("Totalt trades", f"{stats['trades']}")
    row("Vinst / Tap", f"{stats['wins']} / {stats['losses']}")
    row("Winrate", f"{stats['winrate']:.1f}%", color_for(stats["winrate"], 45, 35))
    row("Avg R-multiple", f"{stats['avg_r']:+.3f}R", color_for(stats["avg_r"], 0.15, 0))
    row("Avg vinst / tap", f"{stats['avg_win']:+.2f}R  /  {stats['avg_loss']:+.2f}R")
    row(
        "Expectancy",
        f"{stats['expectancy']:+.3f}R / trade",
        color_for(stats["expectancy"], 0.15, 0),
    )
    row(
        "Profit Factor",
        f"{stats['profit_factor']:.2f}",
        color_for(stats["profit_factor"], 1.5, 1.0),
    )
    row(
        "Max Drawdown",
        f"{stats['max_dd']:.1f}%",
        G if stats["max_dd"] <= 10 else Y if stats["max_dd"] <= 20 else R,
    )
    print()
    row("Startkapital", f"${cfg['capital']:.2f}")
    row(
        "Sluttkapital",
        f"${stats['final_equity']:.2f}",
        G if stats["final_equity"] >= cfg["capital"] else R,
    )
    row("Total PnL", f"${stats['total_pnl']:+.2f}", G if stats["total_pnl"] >= 0 else R)
    row("Return", f"{stats['return_pct']:+.1f}%", G if stats["return_pct"] >= 0 else R)
    print()

    print(f"  {C}{B}PER SYMBOL{W}")
    print(f"  {D}{'─' * 58}{W}")
    by_symbol: dict[str, list[Trade]] = {}
    for trade in trades:
        by_symbol.setdefault(trade.symbol, []).append(trade)
    print(f"  {D}{'Symbol':<10}{'Trades':>8}{'Winrate':>10}{'Avg R':>10}{'PnL':>12}{W}")
    if not by_symbol:
        print("  Ingen trades i valgt periode.")
    for symbol, symbol_trades in by_symbol.items():
        wins = sum(1 for trade in symbol_trades if trade.r_mult > 0)
        winrate = wins / len(symbol_trades) * 100
        avg_r = sum(trade.r_mult for trade in symbol_trades) / len(symbol_trades)
        pnl = sum(trade.pnl_usd for trade in symbol_trades)
        color = G if avg_r > 0 else R
        print(
            f"  {symbol:<10}{len(symbol_trades):>8}{winrate:>9.1f}%"
            f"{color}{avg_r:>+9.2f}R{W}{color}{pnl:>+11.2f}${W}"
        )
    print()

    print(f"  {C}{B}EQUITY CURVE{W}")
    print(f"  {D}{'─' * 58}{W}")
    print_ascii_curve(stats["eq_curve"], cfg["capital"])
    print()


def print_diagnostics(diagnostics: list[SymbolDiagnostics], cfg: dict) -> None:
    print(f"  {C}{B}SIGNAL-DIAGNOSE{W}")
    print(f"  {D}{'─' * 102}{W}")
    print(
        f"  {D}{'Symbol':<10}{'Candles':>9}{'Funding':>9}{'ExtEvt':>8}{'Hits':>7}{'Reject':>9}"
        f"{'BestS':>8}{'BestL':>8}{'Sig':>8}{'Trades':>8}{'p90':>10}{W}"
    )
    for item in diagnostics:
        print(
            f"  {item.symbol:<10}{item.candles:>9}{item.funding_events:>9}{item.funding_extreme_events:>8}"
            f"{item.funding_hits:>7}{item.rejected_candidates:>9}{item.best_short_score:>8}"
            f"{item.best_long_score:>8}{item.long_signals + item.short_signals:>8}{item.trades:>8}"
            f"{format_pct(item.abs_funding_p90):>10}"
        )
        print(
            f"    dekning {item.days_covered:.1f}d | funding min/max {item.funding_min * 100:+.3f}% / "
            f"{item.funding_max * 100:+.3f}% | avg abs {item.funding_avg_abs * 100:.3f}% | "
            f"|median| {format_pct(item.abs_funding_median)} | |p99| {format_pct(item.abs_funding_p99)} | "
            f"cooldown-skip {item.cooldown_skips} | terskel {item.active_threshold * 100:.3f}% | "
            f"min-signal {cfg['min_signal']}"
        )
        if item.rule_fail_counts:
            print(f"    regel-fail: {serialize_counts(item.rule_fail_counts)}")
        if item.rule_pass_counts:
            print(f"    regel-pass: {serialize_counts(item.rule_pass_counts)}")
        if item.low_data:
            print("    lav datadekning: hoppet over tradinglogikk for dette symbolet")
    print()


def print_no_trades_diagnosis(diagnostics: list[SymbolDiagnostics], cfg: dict) -> None:
    suggestion = suggested_funding_threshold(diagnostics)
    symbol_suggestions = suggested_symbol_thresholds(diagnostics)
    if not diagnostics:
        return
    print(f"  {C}{B}DIAGNOSTISK RAPPORT{W}")
    print(f"  {D}{'─' * 102}{W}")
    for item in diagnostics:
        print(
            f"  {item.symbol}: {item.evaluated_candles} candles -> {item.funding_hits} fund-pass -> "
            f"{item.long_signals + item.short_signals} signals -> {item.trades} trades"
        )
        for threshold in DIAGNOSTIC_THRESHOLDS:
            print(
                f"    terskel {format_pct(threshold):>9}: {item.threshold_counts.get(threshold, 0):>4} events"
            )
    print()
    print(f"  {Y}Foreslått terskel: --funding {suggestion * 100:.4f}{W}")
    if symbol_suggestions:
        print(
            f"  {Y}Foreslått funding-map: --funding-map {format_funding_map(symbol_suggestions)}{W}"
        )
    print(
        f"  {G}HOVEDANBEFALING: python backtest.py --funding {suggestion * 100:.4f} --min-signal 40{W}"
    )
    if symbol_suggestions:
        print(
            f"  {G}ALT 2: python backtest.py --funding-map {format_funding_map(symbol_suggestions)} --min-signal 40{W}"
        )
    print()


def print_ascii_curve(values: list[float], start: float, width: int = 56, height: int = 10) -> None:
    if len(values) < 2:
        return
    minimum, maximum = min(values), max(values)
    if maximum == minimum:
        maximum = minimum + 1
    if len(values) > width:
        step = len(values) / width
        samples = [values[int(i * step)] for i in range(width)]
    else:
        samples = values + [values[-1]] * (width - len(values))

    value_range = maximum - minimum
    lines = []
    start_y = int((maximum - start) / value_range * (height - 1))
    for row in range(height):
        line = "  "
        for value in samples:
            y = int((maximum - value) / value_range * (height - 1))
            if y == row:
                color = G if value >= start else R
                line += f"{color}●{W}"
            elif row == start_y:
                line += f"{D}·{W}"
            else:
                line += " "
        axis_value = maximum - (value_range * row / (height - 1))
        line += f"  {D}${axis_value:.0f}{W}"
        lines.append(line)
    for line in lines:
        print(line)


def save_csv(trades: list[Trade], path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "entry_time",
                "symbol",
                "side",
                "strength",
                "entry",
                "exit",
                "bars",
                "reason",
                "r_mult",
                "pnl_usd",
                "signals",
            ]
        )
        for trade in sorted(trades, key=lambda item: item.entry_time):
            writer.writerow(
                [
                    datetime.fromtimestamp(trade.entry_time / 1000).isoformat(timespec="seconds"),
                    trade.symbol,
                    trade.side,
                    trade.strength,
                    f"{trade.entry:.4f}",
                    f"{trade.exit:.4f}",
                    trade.bars,
                    trade.reason,
                    f"{trade.r_mult:.4f}",
                    f"{trade.pnl_usd:.4f}",
                    trade.signals,
                ]
            )


def save_diagnostics_csv(diagnostics: list[SymbolDiagnostics], path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "symbol",
                "candles",
                "days_covered",
                "funding_events",
                "funding_extreme_events",
                "funding_min_pct",
                "funding_max_pct",
                "funding_avg_abs_pct",
                "funding_abs_median_pct",
                "funding_abs_p90_pct",
                "funding_abs_p99_pct",
                "cooldown_skips",
                "evaluated_candles",
                "funding_hits",
                "rejected_candidates",
                "best_short_score",
                "best_long_score",
                "long_signals",
                "short_signals",
                "trades",
                "low_data",
                "rule_pass_counts",
                "rule_fail_counts",
                "events_ge_0_005_pct",
                "events_ge_0_010_pct",
                "events_ge_0_020_pct",
                "events_ge_0_040_pct",
                "events_ge_0_080_pct",
            ]
        )
        for item in diagnostics:
            writer.writerow(
                [
                    item.symbol,
                    item.candles,
                    f"{item.days_covered:.3f}",
                    item.funding_events,
                    item.funding_extreme_events,
                    f"{item.funding_min * 100:.6f}",
                    f"{item.funding_max * 100:.6f}",
                    f"{item.funding_avg_abs * 100:.6f}",
                    f"{item.abs_funding_median * 100:.6f}",
                    f"{item.abs_funding_p90 * 100:.6f}",
                    f"{item.abs_funding_p99 * 100:.6f}",
                    item.cooldown_skips,
                    item.evaluated_candles,
                    item.funding_hits,
                    item.rejected_candidates,
                    item.best_short_score,
                    item.best_long_score,
                    item.long_signals,
                    item.short_signals,
                    item.trades,
                    int(item.low_data),
                    serialize_counts(item.rule_pass_counts),
                    serialize_counts(item.rule_fail_counts),
                    item.threshold_counts.get(0.00005, 0),
                    item.threshold_counts.get(0.00010, 0),
                    item.threshold_counts.get(0.00020, 0),
                    item.threshold_counts.get(0.00040, 0),
                    item.threshold_counts.get(0.00080, 0),
                ]
            )


def save_diagnostic_report(diagnostics: list[SymbolDiagnostics], cfg: dict, path: Path) -> None:
    suggestion = suggested_funding_threshold(diagnostics)
    symbol_suggestions = suggested_symbol_thresholds(diagnostics)
    diag_rows = "".join(
        f"<tr><td>{item.symbol}</td><td>{item.candles}</td><td>{item.days_covered:.1f}</td>"
        f"<td>{format_pct(item.funding_max)}</td><td>{format_pct(item.funding_min)}</td>"
        f"<td>{format_pct(item.abs_funding_median)}</td><td>{format_pct(item.abs_funding_p90)}</td>"
        f"<td>{format_pct(item.abs_funding_p99)}</td><td>{format_pct(item.active_threshold)}</td><td>{item.funding_hits}</td>"
        f"<td>{item.long_signals + item.short_signals}</td><td>{item.trades}</td></tr>"
        for item in diagnostics
    )
    threshold_rows = "".join(
        "".join(
            [
                f"<tr><td>{item.symbol}</td><td>{format_pct(threshold)}</td>"
                f"<td>{item.threshold_counts.get(threshold, 0)}</td></tr>"
                for threshold in DIAGNOSTIC_THRESHOLDS
            ]
        )
        for item in diagnostics
    )
    rule_rows = "".join(
        f"<tr><td>{item.symbol}</td><td>{serialize_counts(item.rule_pass_counts) or '-'}</td>"
        f"<td>{serialize_counts(item.rule_fail_counts) or '-'}</td></tr>"
        for item in diagnostics
    )
    html = f"""<!DOCTYPE html><html><head><meta charset='utf-8'>
<title>Funding Fade Diagnostikk</title>
<style>
body{{background:#061018;color:#dbe9f6;font-family:'JetBrains Mono',monospace;padding:24px;font-size:12px;}}
h1,h2{{color:#6ce0ff;}}
.panel{{background:#0c1824;border:1px solid #183041;padding:16px;margin:16px 0;}}
.accent{{color:#a7ff83;}}
.warn{{color:#ffd166;}}
table{{width:100%;border-collapse:collapse;margin-top:12px;font-size:11px;}}
th,td{{padding:8px 10px;border-bottom:1px solid #183041;text-align:left;}}
th{{color:#7ea2bf;font-weight:400;background:#0a141f;}}
code{{color:#a7ff83;}}
</style></head><body>
<h1>Funding Fade diagnostikk</h1>
<div class='panel'>
  <p>Kjort {datetime.now():%Y-%m-%d %H:%M} for {', '.join(cfg['symbols'])} over {cfg['days']} dager.</p>
  <p class='warn'>Aktiv terskel: {format_pct(cfg['funding_extreme'])} | Min signal: {cfg['min_signal']}</p>
  <p class='accent'>Auto-forslag: <code>python backtest.py --funding {suggestion * 100:.4f} --min-signal 40</code></p>
    <p class='accent'>Symbolforslag: <code>python backtest.py --funding-map {format_funding_map(symbol_suggestions)} --min-signal 40</code></p>
</div>
<h2>Funding-profil per symbol</h2>
<table><thead><tr>
<th>Symbol</th><th>Candles</th><th>Dager</th><th>Max</th><th>Min</th><th>|Median|</th><th>|P90|</th><th>|P99|</th><th>Aktiv terskel</th><th>Fund-pass</th><th>Signals</th><th>Trades</th>
</tr></thead><tbody>{diag_rows}</tbody></table>
<h2>Threshold-tabell</h2>
<table><thead><tr><th>Symbol</th><th>Terskel</th><th>Events</th></tr></thead><tbody>{threshold_rows}</tbody></table>
<h2>Regeldiagnostikk</h2>
<table><thead><tr><th>Symbol</th><th>Regler som passerte</th><th>Regler som stoppet kandidater</th></tr></thead><tbody>{rule_rows}</tbody></table>
<div class='panel'>
  <h2>Tolkningsguide</h2>
  <p>Hvis fund-pass er 0, er funding-terskelen for streng for perioden.</p>
  <p>Hvis fund-pass er høy men signals er 0, er signalmotoren for streng etter funding-filteret.</p>
  <p>Hvis signals er høy men trades er lav, er cooldown eller trade-simulatoren neste sted å se.</p>
</div>
</body></html>"""
    path.write_text(html, encoding="utf-8")


def save_html_report(
    trades: list[Trade],
    stats: dict,
    diagnostics: list[SymbolDiagnostics],
    cfg: dict,
    path: Path,
) -> None:
    eq_curve = stats.get("eq_curve", [])
    points = ",".join(f"[{i},{value:.2f}]" for i, value in enumerate(eq_curve))
    rows = "".join(
        f"<tr><td>{datetime.fromtimestamp(trade.entry_time / 1000):%Y-%m-%d %H:%M}</td>"
        f"<td>{trade.symbol}</td><td>{trade.side}</td><td>{trade.strength}</td>"
        f"<td>{trade.entry:.2f}</td><td>{trade.exit:.2f}</td>"
        f"<td class='{'up' if trade.r_mult >= 0 else 'dn'}'>{trade.r_mult:+.2f}R</td>"
        f"<td class='{'up' if trade.pnl_usd >= 0 else 'dn'}'>${trade.pnl_usd:+.2f}</td>"
        f"<td>{trade.reason}</td></tr>"
        for trade in sorted(trades, key=lambda item: item.entry_time, reverse=True)[:100]
    )
    if not rows:
        rows = "<tr><td colspan='9' style='color:#4a6080;'>Ingen trades i valgt periode.</td></tr>"
    diag_rows = "".join(
        f"<tr><td>{item.symbol}</td><td>{item.candles}</td><td>{item.days_covered:.1f}</td>"
        f"<td>{item.funding_events}</td><td>{item.funding_extreme_events}</td>"
        f"<td>{item.funding_hits}</td><td>{item.rejected_candidates}</td>"
        f"<td>{item.best_short_score}</td><td>{item.best_long_score}</td><td>{item.trades}</td></tr>"
        for item in diagnostics
    )
    html = f"""<!DOCTYPE html><html><head><meta charset='utf-8'>
<title>Backtest Rapport</title>
<style>
body{{background:#05070d;color:#b8d0f0;font-family:'JetBrains Mono',monospace;padding:20px;font-size:12px;}}
h1{{color:#00ccff;border-bottom:1px solid #1e2e48;padding-bottom:8px;}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:10px;margin:20px 0;}}
.card{{background:#0c1220;border:1px solid #162030;padding:14px;}}
.label{{color:#4a6080;font-size:9px;letter-spacing:0.15em;margin-bottom:6px;}}
.val{{font-size:22px;font-weight:700;color:#e0eeff;}}
.up{{color:#00ff88;}}.dn{{color:#ff2244;}}
table{{width:100%;border-collapse:collapse;margin-top:20px;font-size:11px;}}
th,td{{padding:6px 10px;border-bottom:1px solid #162030;text-align:left;}}
th{{background:#0c1220;color:#4a6080;font-weight:normal;letter-spacing:0.1em;}}
#chart{{background:#0c1220;border:1px solid #162030;padding:10px;margin:10px 0;}}
.note{{color:#4a6080;margin:12px 0 24px;}}
</style></head><body>
<h1>Funding Fade - Backtest Rapport</h1>
<p style='color:#4a6080;'>Kjørt {datetime.now():%Y-%m-%d %H:%M} | {cfg['days']} dager | {', '.join(cfg['symbols'])}</p>
<div class='grid'>
  <div class='card'><div class='label'>TRADES</div><div class='val'>{stats['trades']}</div></div>
  <div class='card'><div class='label'>WINRATE</div><div class='val'>{stats['winrate']:.1f}%</div></div>
  <div class='card'><div class='label'>AVG R</div><div class='val {'up' if stats['avg_r'] >= 0 else 'dn'}'>{stats['avg_r']:+.2f}R</div></div>
  <div class='card'><div class='label'>EXPECTANCY</div><div class='val {'up' if stats['expectancy'] >= 0 else 'dn'}'>{stats['expectancy']:+.2f}R</div></div>
  <div class='card'><div class='label'>PROFIT FACTOR</div><div class='val'>{stats['profit_factor']:.2f}</div></div>
  <div class='card'><div class='label'>MAX DRAWDOWN</div><div class='val'>{stats['max_dd']:.1f}%</div></div>
  <div class='card'><div class='label'>TOTAL PNL</div><div class='val {'up' if stats['total_pnl'] >= 0 else 'dn'}'>${stats['total_pnl']:+.2f}</div></div>
  <div class='card'><div class='label'>RETURN</div><div class='val {'up' if stats['return_pct'] >= 0 else 'dn'}'>{stats['return_pct']:+.1f}%</div></div>
</div>
<p class='note'>Terskel funding: {cfg['funding_extreme'] * 100:.3f}% | Min signal: {cfg['min_signal']} | Cooldown: {cfg['cooldown_hours']}t</p>
<canvas id='chart' width='1200' height='300'></canvas>
<h2 style='color:#00ccff;margin-top:30px;'>Diagnose per symbol</h2>
<table><thead><tr>
<th>Symbol</th><th>Candles</th><th>Dager</th><th>Funding</th><th>Ext evt</th>
<th>Hits</th><th>Reject</th><th>Best short</th><th>Best long</th><th>Trades</th>
</tr></thead><tbody>{diag_rows}</tbody></table>
<h2 style='color:#00ccff;margin-top:30px;'>Siste 100 trades</h2>
<table><thead><tr>
<th>Tid</th><th>Symbol</th><th>Side</th><th>Styrke</th>
<th>Entry</th><th>Exit</th><th>R</th><th>PnL</th><th>Exit-arsak</th>
</tr></thead><tbody>{rows}</tbody></table>
<script>
const pts = [{points}];
const c = document.getElementById('chart');
const ctx = c.getContext('2d');
const W = c.width, H = c.height, pad = 40;
const vs = pts.map(p => p[1]);
const mn = Math.min(...vs), mx = Math.max(...vs), rng = mx - mn || 1;
ctx.strokeStyle = '#162030';
for (let i = 0; i <= 4; i++) {{
  const y = pad + (H - pad * 2) * i / 4;
  ctx.beginPath();
  ctx.moveTo(pad, y);
  ctx.lineTo(W - 10, y);
  ctx.stroke();
  ctx.fillStyle = '#4a6080';
  ctx.font = '10px monospace';
  ctx.fillText('$' + (mx - rng * i / 4).toFixed(0), 4, y + 3);
}}
const startV = {cfg['capital']};
const refY = pad + (H - pad * 2) * ((mx - startV) / rng);
ctx.setLineDash([4, 4]);
ctx.strokeStyle = 'rgba(255,214,0,0.3)';
ctx.beginPath();
ctx.moveTo(pad, refY);
ctx.lineTo(W - 10, refY);
ctx.stroke();
ctx.setLineDash([]);
const col = pts[pts.length - 1][1] >= startV ? '#00ff88' : '#ff2244';
ctx.strokeStyle = col;
ctx.lineWidth = 2;
ctx.beginPath();
pts.forEach((p, i) => {{
  const x = pad + (W - pad - 10 - pad) * i / (pts.length - 1);
  const y = pad + (H - pad * 2) * ((mx - p[1]) / rng);
  if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
}});
ctx.stroke();
ctx.lineTo(W - 10, H - pad);
ctx.lineTo(pad, H - pad);
ctx.closePath();
const gradient = ctx.createLinearGradient(0, pad, 0, H - pad);
gradient.addColorStop(0, col + '33');
gradient.addColorStop(1, col + '00');
ctx.fillStyle = gradient;
ctx.fill();
</script>
</body></html>"""
    path.write_text(html, encoding="utf-8")


def parse_args() -> dict:
    parser = argparse.ArgumentParser(description="Funding Fade Strategy Backtester")
    parser.add_argument("--symbols", default=",".join(DEFAULTS["symbols"]), help="Komma-separert liste")
    parser.add_argument("--days", type=int, default=DEFAULTS["days"])
    parser.add_argument("--capital", type=float, default=DEFAULTS["capital"])
    parser.add_argument("--risk", type=float, default=DEFAULTS["risk"])
    parser.add_argument("--leverage", type=int, default=DEFAULTS["leverage"])
    parser.add_argument(
        "--stop-pct",
        type=float,
        default=DEFAULTS["stop_pct"] * 100,
        help="I prosent (f.eks. 0.4)",
    )
    parser.add_argument("--tp-mult", type=float, default=DEFAULTS["tp_mult"])
    parser.add_argument(
        "--funding",
        type=float,
        default=DEFAULTS["funding_extreme"] * 100,
        help="Global funding threshold i prosent (fallback hvis symbol ikke finnes i funding-map)",
    )
    parser.add_argument(
        "--funding-map",
        default=format_funding_map(DEFAULT_SYMBOL_FUNDING_THRESHOLDS),
        help="Komma-separert SYMBOL:percent-liste, f.eks. BTCUSDT:0.0084,ETHUSDT:0.0100",
    )
    parser.add_argument("--min-signal", type=int, default=DEFAULTS["min_signal"])
    parser.add_argument(
        "--fee",
        type=float,
        default=DEFAULTS["fee"] * 100,
        help="Fee per side i prosent",
    )
    parser.add_argument("--cooldown-hours", type=float, default=DEFAULTS["cooldown_hours"])
    
    parser.add_argument("--disable-rsi", action="store_true", help="Slå av RSI-filteret under backtest")
    parser.add_argument("--disable-vwap", action="store_true", help="Slå av VWAP-filteret under backtest")
    parser.add_argument("--disable-bias", action="store_true", help="Slå av trend-bias (EMA-demping)")
    parser.add_argument("--require-price-conf", action="store_true", help="Krev at prisen krysser EMA9 for bekreftet reversering")
    parser.add_argument("--rsi-ob", type=int, default=70, help="RSI Overbought grense (standard 70)")
    parser.add_argument("--rsi-os", type=int, default=30, help="RSI Oversold grense (standard 30)")
    
    args = parser.parse_args()

    return {
        "symbols": [symbol.strip() for symbol in args.symbols.split(",") if symbol.strip()],
        "days": args.days,
        "interval": "5",
        "capital": args.capital,
        "risk": args.risk,
        "leverage": args.leverage,
        "stop_pct": args.stop_pct / 100,
        "tp_mult": args.tp_mult,
        "funding_extreme": args.funding / 100,
        "funding_by_symbol": parse_funding_map(args.funding_map),
        "min_signal": args.min_signal,
        "fee": args.fee / 100,
        "cooldown_hours": args.cooldown_hours,
        "disable_rsi": args.disable_rsi,
        "disable_vwap": args.disable_vwap,
        "disable_bias": args.disable_bias,
        "require_price_conf": args.require_price_conf,
        "rsi_ob": args.rsi_ob,
        "rsi_os": args.rsi_os,
    }


def main() -> None:
    cfg = parse_args()

    print(f"\n{C}{B}╔══════════════════════════════════════════════════════╗")
    print("║  FUNDING FADE BACKTESTER                            ║")
    print(f"║  {', '.join(cfg['symbols']):<52} ║")
    header = (
        f"║  {cfg['days']} dager | risk ${cfg['risk']} | lev {cfg['leverage']}x | "
        f"stop {cfg['stop_pct'] * 100:.2f}% | TP {cfg['tp_mult']}R"
    )
    print(f"{header:<55}║")
    funding_map_label = format_funding_map(
        {symbol: value for symbol, value in cfg['funding_by_symbol'].items() if symbol in cfg['symbols']}
    )
    if funding_map_label:
        print(f"║  funding-map: {funding_map_label:<38}║")
    print(f"╚══════════════════════════════════════════════════════╝{W}\n")

    all_trades: list[Trade] = []
    diagnostics: list[SymbolDiagnostics] = []
    for symbol in cfg["symbols"]:
        try:
            symbol_trades, symbol_diagnostics = backtest_symbol(symbol, cfg)
            all_trades.extend(symbol_trades)
            diagnostics.append(symbol_diagnostics)
        except Exception as error:
            log(f"❌ {symbol}: {error}", R)

    all_trades.sort(key=lambda trade: trade.entry_time)
    stats = compute_stats(all_trades, cfg)
    print_stats(stats, cfg, all_trades)
    print_diagnostics(diagnostics, cfg)
    if not all_trades:
        print_no_trades_diagnosis(diagnostics, cfg)

    log_dir = Path("logs")
    log_dir.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    csv_path = log_dir / f"backtest_{stamp}.csv"
    diagnostics_csv_path = log_dir / f"backtest_{stamp}_diagnostics.csv"
    html_path = log_dir / f"backtest_{stamp}.html"
    diagnostic_html_path = log_dir / f"diagnostic_{stamp}.html"

    save_csv(all_trades, csv_path)
    save_diagnostics_csv(diagnostics, diagnostics_csv_path)
    save_html_report(all_trades, stats, diagnostics, cfg, html_path)
    save_diagnostic_report(diagnostics, cfg, diagnostic_html_path)

    log(f"CSV lagret  : {csv_path}", C)
    log(f"Diagnose CSV : {diagnostics_csv_path}", C)
    log(f"HTML rapport: {html_path}", C)
    log(f"Diagnose HTML: {diagnostic_html_path}", C)
    if not all_trades:
        log("Ingen trades funnet. Diagnosefilene er skrevet og kan brukes til å tune signalmotoren.", Y)
    log("Apne HTML-rapporten i nettleseren for interaktiv visning.", G)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print(f"\n{Y}Avbrutt.{W}")
        sys.exit(0)
