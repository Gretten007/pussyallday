from __future__ import annotations

import argparse
import json
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd
import requests

from policy_v3 import (
    HYSTERESIS_N_DEFAULT,
    HYSTERESIS_N_PARABOLIC,
    REGIME_ADX_RANGE,
    REGIME_ADX_TREND,
    REGIME_ATR_DEAD_PCT,
    REGIME_ATR_RANGE_HIGH_PCT,
    REGIME_ATR_RANGE_LOW_PCT,
    REGIME_PARABOLIC_RET_30D,
    REGIME_PARABOLIC_RSI,
    TIER1_UNIVERSE,
)

BYBIT_KLINE_URL = "https://api.bybit.com/v5/market/kline"
INTERVAL_HOURS = 4
BARS_FORWARD_24H = int(24 / INTERVAL_HOURS)


@dataclass
class BacktestConfig:
    hysteresis_n: int = HYSTERESIS_N_DEFAULT
    adx_trend: float = REGIME_ADX_TREND
    adx_range: float = REGIME_ADX_RANGE
    atr_dead_pct: float = REGIME_ATR_DEAD_PCT
    atr_range_low_pct: float = REGIME_ATR_RANGE_LOW_PCT
    atr_range_high_pct: float = REGIME_ATR_RANGE_HIGH_PCT


def _fetch_klines(symbol: str, start_ms: int, end_ms: int, limit: int = 1000) -> pd.DataFrame:
    step_ms = INTERVAL_HOURS * 60 * 60 * 1000
    rows: dict[int, list] = {}
    cursor = start_ms
    stall_guard = 0

    while cursor < end_ms and stall_guard < 50:
        params = {
            "category": "linear",
            "symbol": symbol,
            "interval": "240",
            "start": str(cursor),
            "end": str(end_ms),
            "limit": str(limit),
        }
        resp = requests.get(BYBIT_KLINE_URL, params=params, timeout=20)
        data = resp.json().get("result", {}).get("list", [])
        if not data:
            break

        batch = []
        for x in data:
            ts = int(x[0])
            batch.append([ts, float(x[1]), float(x[2]), float(x[3]), float(x[4]), float(x[5])])
            rows[ts] = [float(x[1]), float(x[2]), float(x[3]), float(x[4]), float(x[5])]

        batch.sort(key=lambda v: v[0])
        last_ts = batch[-1][0]
        if last_ts < cursor + step_ms:
            stall_guard += 1
        else:
            stall_guard = 0
        cursor = last_ts + step_ms
        time.sleep(0.05)

    if not rows:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])

    ordered = sorted(rows.items(), key=lambda kv: kv[0])
    df = pd.DataFrame(
        {
            "ts": [k for k, _ in ordered],
            "open": [v[0] for _, v in ordered],
            "high": [v[1] for _, v in ordered],
            "low": [v[2] for _, v in ordered],
            "close": [v[3] for _, v in ordered],
            "volume": [v[4] for _, v in ordered],
        }
    )
    df["dt"] = pd.to_datetime(df["ts"], unit="ms", utc=True)
    df = df.set_index("dt").sort_index()
    return df


def _adx(df: pd.DataFrame, period: int = 14) -> pd.Series:
    high, low, close = df["high"], df["low"], df["close"]
    up = high.diff()
    down = -low.diff()
    plus_dm = up.where((up > down) & (up > 0), 0.0)
    minus_dm = down.where((down > up) & (down > 0), 0.0)

    tr = pd.concat(
        [
            high - low,
            (high - close.shift(1)).abs(),
            (low - close.shift(1)).abs(),
        ],
        axis=1,
    ).max(axis=1)

    atr = tr.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    plus_di = 100 * plus_dm.ewm(alpha=1 / period, adjust=False, min_periods=period).mean() / atr.replace(0, np.nan)
    minus_di = 100 * minus_dm.ewm(alpha=1 / period, adjust=False, min_periods=period).mean() / atr.replace(0, np.nan)
    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
    return dx.ewm(alpha=1 / period, adjust=False, min_periods=period).mean().fillna(0.0)


def _atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    high, low, close = df["high"], df["low"], df["close"]
    tr = pd.concat(
        [
            high - low,
            (high - close.shift(1)).abs(),
            (low - close.shift(1)).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return tr.ewm(alpha=1 / period, adjust=False, min_periods=period).mean().bfill()


def _rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    avg_loss = loss.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    out = 100 - (100 / (1 + rs))
    return out.fillna(50.0)


def _atr_percentile(atr: pd.Series, lookback: int = 180) -> pd.Series:
    out = pd.Series(index=atr.index, dtype=float)
    vals = atr.values
    for i in range(len(vals)):
        lo = max(0, i - lookback + 1)
        window = vals[lo : i + 1]
        if len(window) == 0:
            out.iloc[i] = 0.0
            continue
        out.iloc[i] = 100.0 * float(np.sum(window <= vals[i])) / float(len(window))
    return out.fillna(0.0)


def _raw_regime(row: pd.Series, cfg: BacktestConfig) -> str:
    if row["ret_30d"] > REGIME_PARABOLIC_RET_30D and row["rsi"] > REGIME_PARABOLIC_RSI:
        return "PARABOLIC"
    if row["atr_pct_rank"] < cfg.atr_dead_pct:
        return "DEAD"
    if row["adx"] >= cfg.adx_trend and row["ema50"] >= row["ema200"]:
        return "TREND_UP"
    if row["adx"] >= cfg.adx_trend and row["ema50"] < row["ema200"]:
        return "TREND_DOWN"
    if row["adx"] < cfg.adx_range:
        if row["atr_pct_rank"] >= cfg.atr_range_high_pct:
            return "RANGE_VOLATILE"
        if row["atr_pct_rank"] <= cfg.atr_range_low_pct:
            return "RANGE_QUIET"
        return "RANGE_QUIET"
    return "UNKNOWN"


def _apply_hysteresis(raw: pd.Series, n: int) -> pd.Series:
    confirmed = []
    active = "UNKNOWN"
    streak = 0
    last = None
    for val in raw.fillna("UNKNOWN"):
        needed = HYSTERESIS_N_PARABOLIC if val == "PARABOLIC" else n
        if val == last:
            streak += 1
        else:
            last = val
            streak = 1
        if streak >= needed:
            active = val
        confirmed.append(active)
    return pd.Series(confirmed, index=raw.index)


def _prepare_features(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    out["ema50"] = out["close"].ewm(span=50, adjust=False).mean()
    out["ema200"] = out["close"].ewm(span=200, adjust=False).mean()
    out["adx"] = _adx(out)
    out["atr"] = _atr(out)
    out["atr_pct_rank"] = _atr_percentile(out["atr"], lookback=180)
    out["rsi"] = _rsi(out["close"], period=14)
    bars_30d = int((30 * 24) / INTERVAL_HOURS)
    out["ret_30d"] = out["close"].pct_change(bars_30d).fillna(0.0)
    out["fwd_24h"] = out["close"].shift(-BARS_FORWARD_24H) / out["close"] - 1.0
    return out


def run_backtest(symbol: str, cfg: BacktestConfig, start_ms: int, end_ms: int) -> dict:
    df = _fetch_klines(symbol, start_ms, end_ms)
    if df.empty or len(df) < 400:
        return {"symbol": symbol, "error": "not_enough_data"}

    feat = _prepare_features(df)
    feat["raw_regime"] = feat.apply(lambda r: _raw_regime(r, cfg), axis=1)
    feat["regime"] = _apply_hysteresis(feat["raw_regime"], cfg.hysteresis_n)

    clean = feat.dropna(subset=["fwd_24h"]).copy()
    grouped = clean.groupby("regime")["fwd_24h"].agg(["mean", "count"]).reset_index()
    regime_stats = {
        str(r["regime"]): {"mean": float(r["mean"]), "count": int(r["count"])}
        for _, r in grouped.iterrows()
    }

    switches = int((clean["regime"] != clean["regime"].shift(1)).sum() - 1)
    return {
        "symbol": symbol,
        "rows": int(len(clean)),
        "switches": max(0, switches),
        "regime_stats": regime_stats,
    }


def _score(results: list[dict]) -> dict:
    means = {"TREND_UP": [], "RANGE_VOLATILE": [], "TREND_DOWN": []}
    for r in results:
        if "regime_stats" not in r:
            continue
        stats = r["regime_stats"]
        for k in means:
            if k in stats and stats[k]["count"] >= 30:
                means[k].append(stats[k]["mean"])

    avg = {k: (float(np.mean(v)) if v else float("nan")) for k, v in means.items()}
    pass_edge = (
        not np.isnan(avg["TREND_UP"])
        and not np.isnan(avg["RANGE_VOLATILE"])
        and not np.isnan(avg["TREND_DOWN"])
        and avg["TREND_UP"] > 0
        and avg["RANGE_VOLATILE"] > 0
        and avg["TREND_DOWN"] < 0
    )

    return {
        "edge_ok": bool(pass_edge),
        "avg_regime_24h": avg,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Backtest regime classifier against 24h forward returns")
    parser.add_argument("--years", type=float, default=2.0)
    parser.add_argument("--hysteresis", type=int, default=HYSTERESIS_N_DEFAULT)
    parser.add_argument("--adx-trend", type=float, default=REGIME_ADX_TREND)
    parser.add_argument("--adx-range", type=float, default=REGIME_ADX_RANGE)
    parser.add_argument("--atr-dead", type=float, default=REGIME_ATR_DEAD_PCT)
    parser.add_argument("--atr-low", type=float, default=REGIME_ATR_RANGE_LOW_PCT)
    parser.add_argument("--atr-high", type=float, default=REGIME_ATR_RANGE_HIGH_PCT)
    parser.add_argument("--out", default="logs/regime_backtest_report.json")
    args = parser.parse_args()

    end_ms = int(time.time() * 1000)
    start_ms = end_ms - int(args.years * 365.25 * 24 * 60 * 60 * 1000)

    cfg = BacktestConfig(
        hysteresis_n=args.hysteresis,
        adx_trend=args.adx_trend,
        adx_range=args.adx_range,
        atr_dead_pct=args.atr_dead,
        atr_range_low_pct=args.atr_low,
        atr_range_high_pct=args.atr_high,
    )

    results = []
    for symbol in TIER1_UNIVERSE:
        print(f"[backtest] {symbol} ...")
        res = run_backtest(symbol, cfg, start_ms=start_ms, end_ms=end_ms)
        results.append(res)

    summary = _score(results)

    switches = {r["symbol"]: r.get("switches", -1) for r in results if "symbol" in r}
    over_200 = {k: v for k, v in switches.items() if v > 200}

    report = {
        "ts": int(time.time()),
        "config": {
            "years": args.years,
            "hysteresis_n": cfg.hysteresis_n,
            "adx_trend": cfg.adx_trend,
            "adx_range": cfg.adx_range,
            "atr_dead_pct": cfg.atr_dead_pct,
            "atr_range_low_pct": cfg.atr_range_low_pct,
            "atr_range_high_pct": cfg.atr_range_high_pct,
        },
        "summary": summary,
        "switches": switches,
        "switches_over_200": over_200,
        "symbols": results,
    }

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    print("\n=== Regime Backtest Summary ===")
    print(json.dumps(summary, indent=2))
    print(f"switches_over_200: {over_200}")
    print(f"report: {out_path}")


if __name__ == "__main__":
    main()
