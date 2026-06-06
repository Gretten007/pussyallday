from __future__ import annotations

import argparse
import json
import math
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd
import requests

from policy_v3 import TIER1_UNIVERSE

BYBIT_KLINES_URL = "https://api.bybit.com/v5/market/kline"
PREFERRED_SYMBOLS = {"ZECUSDT", "HYPEUSDT", "SUIUSDT"}
FOCUS_GROUPS = {
    "all": list(TIER1_UNIVERSE),
    "zec_hype": ["ZECUSDT", "HYPEUSDT"],
}


@dataclass
class SymbolReport:
    symbol: str
    signals: int
    long_signals: int
    short_signals: int
    a_plus_signals: int
    avg_ret_4h: float
    avg_ret_24h: float
    weighted_edge_24h: float
    winrate_24h: float


def fetch_klines(symbol: str, interval: str, limit: int = 1000) -> pd.DataFrame:
    resp = requests.get(
        BYBIT_KLINES_URL,
        params={"category": "linear", "symbol": symbol, "interval": interval, "limit": limit},
        timeout=15,
    )
    resp.raise_for_status()
    rows = resp.json().get("result", {}).get("list", [])
    out = pd.DataFrame(
        [
            {
                "dt": pd.to_datetime(int(r[0]), unit="ms", utc=True),
                "open": float(r[1]),
                "high": float(r[2]),
                "low": float(r[3]),
                "close": float(r[4]),
                "volume": float(r[5]),
            }
            for r in rows
        ]
    )
    if out.empty:
        return out
    return out.sort_values("dt").reset_index(drop=True)


def ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(span=period, adjust=False).mean()


def rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    avg_loss = loss.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    out = 100.0 - (100.0 / (1.0 + rs))
    return out.fillna(50.0)


def atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    tr = pd.concat(
        [
            df["high"] - df["low"],
            (df["high"] - df["close"].shift(1)).abs(),
            (df["low"] - df["close"].shift(1)).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return tr.ewm(alpha=1 / period, adjust=False, min_periods=period).mean().bfill()


def adx(df: pd.DataFrame, period: int = 14) -> pd.Series:
    up = df["high"].diff()
    down = -df["low"].diff()
    plus_dm = up.where((up > down) & (up > 0), 0.0)
    minus_dm = down.where((down > up) & (down > 0), 0.0)

    tr = pd.concat(
        [
            df["high"] - df["low"],
            (df["high"] - df["close"].shift(1)).abs(),
            (df["low"] - df["close"].shift(1)).abs(),
        ],
        axis=1,
    ).max(axis=1)

    atr_series = tr.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    plus_di = 100.0 * plus_dm.ewm(alpha=1 / period, adjust=False, min_periods=period).mean() / atr_series.replace(0.0, np.nan)
    minus_di = 100.0 * minus_dm.ewm(alpha=1 / period, adjust=False, min_periods=period).mean() / atr_series.replace(0.0, np.nan)
    dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0.0, np.nan)
    return dx.ewm(alpha=1 / period, adjust=False, min_periods=period).mean().fillna(0.0)


def atr_percentile(atr_series: pd.Series, lookback: int = 180) -> pd.Series:
    out = pd.Series(index=atr_series.index, dtype=float)
    values = atr_series.values
    for i in range(len(values)):
        lo = max(0, i - lookback + 1)
        window = values[lo : i + 1]
        out.iloc[i] = 0.0 if len(window) == 0 else 100.0 * float(np.sum(window <= values[i])) / float(len(window))
    return out.fillna(0.0)


def bollinger(close: pd.Series, period: int = 20, dev: float = 2.0) -> tuple[pd.Series, pd.Series, pd.Series]:
    mid = close.rolling(period, min_periods=period).mean()
    std = close.rolling(period, min_periods=period).std(ddof=0)
    upper = mid + dev * std
    lower = mid - dev * std
    return lower, mid, upper


def classify_4h(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    out["ema50"] = ema(out["close"], 50)
    out["ema200"] = ema(out["close"], 200)
    out["adx"] = adx(out, 14)
    out["atr"] = atr(out, 14)
    out["atr_pct"] = atr_percentile(out["atr"], 180)
    out["rsi"] = rsi(out["close"], 14)
    out["ret_30d"] = out["close"].pct_change(180).fillna(0.0)

    raw = []
    for _, row in out.iterrows():
        if row["ret_30d"] > 0.60 and row["rsi"] > 78.0:
            raw.append("PARABOLIC")
        elif row["atr_pct"] < 10.0:
            raw.append("DEAD")
        elif row["adx"] >= 25.0 and row["ema50"] >= row["ema200"]:
            raw.append("TREND_UP")
        elif row["adx"] >= 25.0 and row["ema50"] < row["ema200"]:
            raw.append("TREND_DOWN")
        elif row["adx"] < 20.0:
            raw.append("RANGE_QUIET" if row["atr_pct"] < 75.0 else "RANGE_VOLATILE")
        else:
            raw.append("UNKNOWN")
    out["raw_regime"] = raw

    confirmed: list[str] = []
    active = "UNKNOWN"
    buf: list[str] = []
    for regime in raw:
        buf.append(regime)
        if len(buf) > 8:
            buf.pop(0)
        needed = 2 if regime == "PARABOLIC" else 3
        if len(buf) >= needed and all(v == regime for v in buf[-needed:]):
            active = regime
        confirmed.append(active)
    out["regime_4h"] = confirmed

    streaks: list[int] = []
    last = None
    streak = 0
    for regime in confirmed:
        if regime == last:
            streak += 1
        else:
            last = regime
            streak = 1
        streaks.append(streak)
    out["streak_4h"] = streaks

    out["setup_quality_4h"] = "B"
    out.loc[out["regime_4h"].isin(["UNKNOWN", "DEAD"]), "setup_quality_4h"] = "SKIP"
    out.loc[
        (out["regime_4h"] == "SQUEEZE_RISK")
        | ((out["streak_4h"] >= 6) & (out["adx"] > 30) & (out["atr_pct"] > 50)),
        "setup_quality_4h",
    ] = "A+"
    out.loc[(out["setup_quality_4h"] == "B") & (out["streak_4h"] >= 3), "setup_quality_4h"] = "A"
    out["risk_mult_4h"] = out["setup_quality_4h"].map({"A+": 2.5, "A": 1.5, "B": 1.0, "SKIP": 0.0}).fillna(0.0)

    out["trade_bias_4h"] = np.select(
        [
            out["regime_4h"] == "TREND_UP",
            out["regime_4h"] == "TREND_DOWN",
            out["regime_4h"] == "RANGE_QUIET",
            out["regime_4h"] == "RANGE_VOLATILE",
            out["regime_4h"] == "PARABOLIC",
        ],
        ["LONG", "SHORT", "BOTH", "BOTH", "LONG"],
        default="NONE",
    )
    return out


def enrich_1h(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    out["ema9"] = ema(out["close"], 9)
    out["ema21"] = ema(out["close"], 21)
    out["ema50"] = ema(out["close"], 50)
    out["rsi"] = rsi(out["close"], 14)
    out["adx"] = adx(out, 14)
    out["atr"] = atr(out, 14)
    out["vol_sma"] = out["volume"].rolling(20, min_periods=20).mean()
    lower, mid, upper = bollinger(out["close"], 20, 2.0)
    out["bb_lower"] = lower
    out["bb_mid"] = mid
    out["bb_upper"] = upper
    out["bb_pos"] = (out["close"] - lower) / (upper - lower)
    out["vwap_proxy"] = (out["close"] * out["volume"]).rolling(20, min_periods=20).sum() / out["volume"].rolling(20, min_periods=20).sum().replace(0.0, np.nan)
    out["trend_score"] = (
        np.where(out["ema9"] > out["ema21"], 1, 0)
        + np.where(out["close"] > out["ema21"], 1, 0)
        + np.where(out["rsi"] > 50, 1, 0)
    )
    return out


def merge_4h_into_1h(df_1h: pd.DataFrame, df_4h: pd.DataFrame) -> pd.DataFrame:
    df_4h = df_4h.rename(
        columns={
            "adx": "adx_4h",
            "atr_pct": "atr_pct_4h",
            "rsi": "rsi_4h",
            "ret_30d": "ret_30d_4h",
            "ema50": "ema50_4h",
            "ema200": "ema200_4h",
        }
    )
    keep_cols = [
        "dt",
        "regime_4h",
        "setup_quality_4h",
        "risk_mult_4h",
        "trade_bias_4h",
        "adx_4h",
        "atr_pct_4h",
        "rsi_4h",
        "ret_30d_4h",
        "ema50_4h",
        "ema200_4h",
    ]
    merged = pd.merge_asof(
        df_1h.sort_values("dt"),
        df_4h[keep_cols].sort_values("dt"),
        on="dt",
        direction="backward",
        suffixes=("", "_4h"),
    )
    return merged


def entry_thresholds(symbol: str, profile: str) -> dict[str, float]:
    profile = profile if profile in {"balanced", "lunet"} else "balanced"
    preferred = symbol in PREFERRED_SYMBOLS

    if profile == "lunet":
        if preferred:
            return {
                "long_rsi_min": 48.0,
                "short_rsi_max": 52.0,
                "vol_mult": 0.95,
                "range_vol_mult": 1.02,
                "bb_long": 0.30,
                "bb_short": 0.70,
            }
        return {
            "long_rsi_min": 50.0,
            "short_rsi_max": 50.0,
            "vol_mult": 1.00,
            "range_vol_mult": 1.08,
            "bb_long": 0.34,
            "bb_short": 0.66,
        }

    if preferred:
        return {
            "long_rsi_min": 50.0,
            "short_rsi_max": 50.0,
            "vol_mult": 1.00,
            "range_vol_mult": 1.08,
            "bb_long": 0.33,
            "bb_short": 0.67,
        }
    return {
        "long_rsi_min": 52.0,
        "short_rsi_max": 48.0,
        "vol_mult": 1.05,
        "range_vol_mult": 1.12,
        "bb_long": 0.36,
        "bb_short": 0.64,
    }


def generate_signals(df: pd.DataFrame, symbol: str, profile: str) -> pd.DataFrame:
    out = df.copy()
    t = entry_thresholds(symbol, profile)
    for col in ("funding_rate_4h", "oi_delta_24h_4h"):
        if col not in out.columns:
            out[col] = 0.0

    base_long = (
        out["setup_quality_4h"].isin(["A+", "A", "B"]) &
        out["trade_bias_4h"].isin(["LONG", "BOTH"]) &
        (out["close"] > out["ema21"]) &
        (out["ema9"] > out["ema21"]) &
        (out["rsi"] > t["long_rsi_min"]) &
        (out["volume"] > out["vol_sma"] * t["vol_mult"])
    )

    base_short = (
        out["setup_quality_4h"].isin(["A+", "A", "B"]) &
        out["trade_bias_4h"].isin(["SHORT", "BOTH"]) &
        (out["close"] < out["ema21"]) &
        (out["ema9"] < out["ema21"]) &
        (out["rsi"] < t["short_rsi_max"]) &
        (out["volume"] > out["vol_sma"] * t["vol_mult"])
    )

    trend_up_long = (
        (out["regime_4h"] == "TREND_UP") &
        base_long &
        (out["adx_4h"] >= 25.0) &
        (out["ema50_4h"] >= out["ema200_4h"]) &
        (out["bb_pos"] > t["bb_long"]) &
        (out["trend_score"] >= 2)
    )

    trend_down_short = (
        (out["regime_4h"] == "TREND_DOWN") &
        base_short &
        (out["adx_4h"] >= 25.0) &
        (out["ema50_4h"] < out["ema200_4h"]) &
        (out["bb_pos"] < t["bb_short"]) &
        (out["trend_score"] <= 1)
    )

    range_quiet_long = (
        (out["regime_4h"] == "RANGE_QUIET") &
        (out["close"] <= out["bb_lower"] * 1.01) &
        (out["rsi"] <= 35) &
        (out["adx_4h"] < 20.0) &
        (out["atr_pct_4h"] <= 25.0) &
        (out["volume"] > out["vol_sma"])
    )

    range_quiet_short = (
        (out["regime_4h"] == "RANGE_QUIET") &
        (out["close"] >= out["bb_upper"] * 0.99) &
        (out["rsi"] >= 65) &
        (out["adx_4h"] < 20.0) &
        (out["atr_pct_4h"] <= 25.0) &
        (out["volume"] > out["vol_sma"])
    )

    range_volatile_long = (
        (out["regime_4h"] == "RANGE_VOLATILE") &
        (out["close"] > out["bb_upper"]) &
        (out["rsi"] > 55) &
        (out["volume"] > out["vol_sma"] * t["range_vol_mult"])
    )

    range_volatile_short = (
        (out["regime_4h"] == "RANGE_VOLATILE") &
        (out["close"] < out["bb_lower"]) &
        (out["rsi"] < 45) &
        (out["volume"] > out["vol_sma"] * t["range_vol_mult"])
    )

    parabolic_long = (
        (out["regime_4h"] == "PARABOLIC") &
        (out["ret_30d_4h"] > 0.60) &
        (out["rsi_4h"] > 78.0) &
        (out["close"] > out["vwap_proxy"]) &
        (out["close"] < out["ema9"]) &
        (out["rsi"] >= 40) &
        (out["rsi"] <= 60)
    )

    out["side"] = "NONE"
    out.loc[trend_up_long | range_quiet_long | range_volatile_long | parabolic_long, "side"] = "LONG"
    out.loc[trend_down_short | range_quiet_short | range_volatile_short, "side"] = "SHORT"
    out["signal"] = out["side"] != "NONE"
    out["a_plus"] = out["setup_quality_4h"] == "A+"
    out["risk_mult"] = out["risk_mult_4h"].fillna(0.0)
    return out


def evaluate_symbol(symbol: str, profile: str) -> SymbolReport:
    c1h = fetch_klines(symbol, "60", limit=1000)
    c4h = fetch_klines(symbol, "240", limit=600)
    if len(c1h) < 250 or len(c4h) < 220:
        return SymbolReport(symbol, 0, 0, 0, 0, 0.0, 0.0, 0.0, 0.0)

    f1 = enrich_1h(c1h)
    f4 = classify_4h(c4h)
    merged = merge_4h_into_1h(f1, f4)
    merged = generate_signals(merged, symbol=symbol, profile=profile)

    # Future returns based on 4h and 24h closes, evaluated from the 1h entry bar.
    merged["fwd_4h"] = merged["close"].shift(-4) / merged["close"] - 1.0
    merged["fwd_24h"] = merged["close"].shift(-24) / merged["close"] - 1.0

    sig = merged[merged["signal"]].copy()
    if sig.empty:
        return SymbolReport(symbol, 0, 0, 0, 0, 0.0, 0.0, 0.0, 0.0)

    side_mult = np.where(sig["side"] == "LONG", 1.0, -1.0)
    ret4 = sig["fwd_4h"] * side_mult
    ret24 = sig["fwd_24h"] * side_mult
    weighted = ret24 * sig["risk_mult"].astype(float)

    return SymbolReport(
        symbol=symbol,
        signals=int(len(sig)),
        long_signals=int((sig["side"] == "LONG").sum()),
        short_signals=int((sig["side"] == "SHORT").sum()),
        a_plus_signals=int(sig["a_plus"].sum()),
        avg_ret_4h=round(float(ret4.mean()) * 100.0, 4),
        avg_ret_24h=round(float(ret24.mean()) * 100.0, 4),
        weighted_edge_24h=round(float(weighted.mean()) * 100.0, 4),
        winrate_24h=round(float((ret24 > 0).mean()) * 100.0, 2),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Backtrack the 7-regime 1h/4h Freqtrade-style strategy")
    parser.add_argument("--symbols", nargs="*", default=None)
    parser.add_argument("--output", default="logs/backtests/freqtrade_regime_30d.json")
    parser.add_argument("--profile", default="balanced", choices=["balanced", "lunet"])
    parser.add_argument("--focus", default="zec_hype", choices=["all", "zec_hype"])
    args = parser.parse_args()

    symbols = args.symbols if args.symbols else FOCUS_GROUPS[args.focus]
    reports = [evaluate_symbol(s, profile=args.profile) for s in symbols]
    reports.sort(key=lambda r: (r.weighted_edge_24h, r.avg_ret_24h, r.winrate_24h, r.signals), reverse=True)

    summary = {
        "generated_at": int(time.time()),
        "window": "~30 dager (1h entry, 4h regime)",
        "profile": args.profile,
        "focus": args.focus,
        "symbols": symbols,
        "notes": [
            "SQUEEZE_RISK blir i praksis no-trade uten funding/OI-input.",
            "Score er vektet av setup quality via risk_mult_4h.",
        ],
        "symbols": [r.__dict__ for r in reports],
    }

    out_file = Path(__file__).parent / args.output
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    print("Freqtrade regime backtrack ferdig. Lagret:", out_file)
    for r in reports:
        print(
            f"{r.symbol:8} | n={r.signals:3d} | L={r.long_signals:3d} S={r.short_signals:3d} | A+={r.a_plus_signals:3d}"
            f" | 4h={r.avg_ret_4h:7.3f}% | 24h={r.avg_ret_24h:7.3f}% | weighted={r.weighted_edge_24h:7.3f}% | WR={r.winrate_24h:5.1f}%"
        )


if __name__ == "__main__":
    main()