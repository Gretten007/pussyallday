"""
market_agent.py – Overvåker 4h trend.

Beregner hvert 60s:
  - EMA55 + EMA200  → BULL/BEAR/NEUTRAL trend
  - ATR(14)         → volatilitet / stop-størrelser
  - Bollinger Bands width + squeeze-detektor
  - Supertrend(10, 3.0)
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).parent.parent))
from state import SharedState

KLINE_URL = "https://api.bybit.com/v5/market/kline"


# ------------------------------------------------------------------ math

def _vwma(candles: list, period: int) -> float:
    if len(candles) < period:
        return 0.0
    recent = candles[-period:]
    sum_cv = sum(float(c[4]) * float(c[5]) for c in recent)
    sum_v = sum(float(c[5]) for c in recent)
    return sum_cv / sum_v if sum_v > 0 else 0.0

def _adx(candles: list, period: int = 14) -> float:
    if len(candles) < period * 2:
        return 20.0
    tr_list, pdm_list, ndm_list = [], [], []
    for i in range(1, len(candles)):
        h, l = float(candles[i][2]), float(candles[i][3])
        ph, pl, pc = float(candles[i-1][2]), float(candles[i-1][3]), float(candles[i-1][4])
        tr_list.append(max(h - l, abs(h - pc), abs(l - pc)))
        up = h - ph
        dn = pl - l
        pdm_list.append(up if up > dn and up > 0 else 0.0)
        ndm_list.append(dn if dn > up and dn > 0 else 0.0)
    
    # Wilder's Smoothing
    def smooth(vals):
        res = [sum(vals[:period])]
        for v in vals[period:]:
            res.append(res[-1] - (res[-1]/period) + v)
        return res
    
    tr_s = smooth(tr_list)
    pdm_s = smooth(pdm_list)
    ndm_s = smooth(ndm_list)
    
    dx_list = []
    for tr, p, n in zip(tr_s, pdm_s, ndm_s):
        if tr == 0:
            dx_list.append(0.0)
            continue
        pdi = 100 * p / tr
        ndi = 100 * n / tr
        if pdi + ndi == 0:
            dx_list.append(0.0)
        else:
            dx_list.append(100 * abs(pdi - ndi) / (pdi + ndi))
            
    if len(dx_list) < period:
        return 20.0
    
    adx_val = sum(dx_list[:period]) / period
    for dx in dx_list[period:]:
        adx_val = (adx_val * (period - 1) + dx) / period
    return round(adx_val, 2)


def _atr_series(candles: list, period: int = 14) -> list[float]:
    trs = []
    for i in range(1, len(candles)):
        h = float(candles[i][2])
        l = float(candles[i][3])
        pc = float(candles[i - 1][4])
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    if not trs:
        return []
    atr = sum(trs[:period]) / period
    result = [atr]
    for tr in trs[period:]:
        atr = (atr * (period - 1) + tr) / period
        result.append(atr)
    return result


def _supertrend(candles: list, period: int = 10, mult: float = 3.0) -> tuple[str, float]:
    atrs = _atr_series(candles, period)
    if len(atrs) < 5:
        return "NEUTRAL", 0.0

    direction = "UP"
    upper_prev = lower_prev = 0.0
    st_level = 0.0

    for i, atr_val in enumerate(atrs):
        ci = i + period  # candle index
        if ci >= len(candles):
            break
        hl2 = (float(candles[ci][2]) + float(candles[ci][3])) / 2
        basic_upper = hl2 + mult * atr_val
        basic_lower = hl2 - mult * atr_val

        lower = basic_lower if (lower_prev == 0.0 or basic_lower > lower_prev) else lower_prev
        upper = basic_upper if (upper_prev == 0.0 or basic_upper < upper_prev) else upper_prev

        close = float(candles[ci][4])
        if direction == "UP":
            if close < lower:
                direction = "DOWN"
                st_level = upper
            else:
                st_level = lower
        else:
            if close > upper:
                direction = "UP"
                st_level = lower
            else:
                st_level = upper

        upper_prev, lower_prev = upper, lower

    return direction, round(st_level, 4)


def _bollinger(closes: list[float], period: int = 20) -> tuple[float, float, float, bool]:
    if len(closes) < period:
        return 0.0, closes[-1], 0.0, False
    recent = closes[-period:]
    mid = sum(recent) / period
    std = (sum((c - mid) ** 2 for c in recent) / period) ** 0.5
    upper = mid + 2 * std
    lower = mid - 2 * std
    width = (upper - lower) / mid if mid > 0 else 0.0
    squeeze = width < 0.04  # < 4% = squeeze
    return upper, mid, lower, squeeze


def _support_resistance(candles: list, price: float, lookback: int = 40, swing_window: int = 2) -> tuple[float, float]:
    if len(candles) < max(lookback, swing_window * 2 + 3):
        return 0.0, 0.0

    sample = candles[-lookback:]
    pivot_lows: list[float] = []
    pivot_highs: list[float] = []

    for idx in range(swing_window, len(sample) - swing_window):
        low = float(sample[idx][3])
        high = float(sample[idx][2])
        left = sample[idx - swing_window:idx]
        right = sample[idx + 1:idx + 1 + swing_window]

        if all(low <= float(c[3]) for c in left + right):
            pivot_lows.append(low)
        if all(high >= float(c[2]) for c in left + right):
            pivot_highs.append(high)

    support_candidates = [level for level in pivot_lows if level <= price]
    resistance_candidates = [level for level in pivot_highs if level >= price]

    if not support_candidates:
        support_candidates = [min(float(c[3]) for c in sample)]
    if not resistance_candidates:
        resistance_candidates = [max(float(c[2]) for c in sample)]

    support = max(support_candidates) if support_candidates else 0.0
    resistance = min(resistance_candidates) if resistance_candidates else 0.0
    return round(support, 4), round(resistance, 4)


# ------------------------------------------------------------------ agent

def run(state: SharedState, symbol: str = "HYPEUSDT", category: str = "linear") -> None:
    market_interval = str(os.getenv("MARKET_INTERVAL_MIN", "60") or "60").strip()
    btc_interval = str(os.getenv("BTC_TREND_INTERVAL_MIN", market_interval) or market_interval).strip()
    print(f"[MarketAgent] Starter ({market_interval}m klines – VWMA/ADX, ATR, Supertrend, BB)...")
    while state.is_running:
        sym = state.symbol or symbol  # Følger dynamisk symbol-bytte fra PatternAgent
        try:
            resp = requests.get(
                KLINE_URL,
                params={"category": category, "symbol": sym, "interval": market_interval, "limit": "210"},
                timeout=10,
            )
            resp.raise_for_status()
            candles = list(reversed(resp.json().get("result", {}).get("list", [])))

            if len(candles) < 60:
                time.sleep(60)
                continue

            closes = [float(c[4]) for c in candles]
            price = closes[-1]

            vwma55 = _vwma(candles, 55)
            vwma200 = _vwma(candles, min(200, len(candles)))
            adx_val = _adx(candles, 14)

            atrs = _atr_series(candles, 14)
            atr = atrs[-1] if atrs else 0.0
            atr_ma50 = (sum(atrs[-50:]) / min(len(atrs), 50)) if atrs else 0.0
            support_4h, resistance_4h = _support_resistance(candles, price)
            support_gap_pct = ((price - support_4h) / price * 100) if price > 0 and support_4h > 0 else 0.0
            resistance_gap_pct = ((resistance_4h - price) / price * 100) if price > 0 and resistance_4h > 0 else 0.0

            _, _, _, squeeze = _bollinger(closes, 20)
            bb_upper, bb_mid, bb_lower, _ = _bollinger(closes, 20)
            bb_width = (bb_upper - bb_lower) / bb_mid if bb_mid > 0 else 0.0

            st_dir, st_level = _supertrend(candles, 10, 3.0)

            if price > vwma55 and price > vwma200:
                trend = "BULL"
            elif price < vwma55 and price < vwma200:
                trend = "BEAR"
            else:
                trend = "NEUTRAL"

            # --- BTC Trend Filter ---
            btc_trend = "NEUTRAL"
            try:
                btc_resp = requests.get(
                    KLINE_URL,
                    params={"category": category, "symbol": "BTCUSDT", "interval": btc_interval, "limit": "60"},
                    timeout=5,
                )
                if btc_resp.status_code == 200:
                    btc_candles = list(reversed(btc_resp.json().get("result", {}).get("list", [])))
                    if len(btc_candles) >= 55:
                        btc_vwma55 = _vwma(btc_candles, 55)
                        btc_price = float(btc_candles[-1][4])
                        btc_trend = "BULL" if btc_price > btc_vwma55 else "BEAR"
            except Exception:
                pass

            state.set_market(
                vwma55=round(vwma55, 4),
                vwma200=round(vwma200, 4),
                adx=adx_val,
                atr=round(atr, 4),
                atr_ma50_4h=round(atr_ma50, 4),
                support_4h=support_4h,
                resistance_4h=resistance_4h,
                support_gap_pct=round(support_gap_pct, 2),
                resistance_gap_pct=round(resistance_gap_pct, 2),
                bb_width=round(bb_width, 4),
                bb_squeeze=squeeze,
                supertrend=st_dir,
                trend=trend,
                btc_trend=btc_trend,
                updated=time.time(),
            )
            state.set_price(price)

            print(
                f"[MarketAgent] pris={price:.2f}  VWMA55={vwma55:.2f}  trend={trend}  btc={btc_trend}"
                f"  ADX={adx_val}  ATR={atr:.2f}  ST={st_dir}  S={support_4h:.2f}  R={resistance_4h:.2f}  squeeze={squeeze}"
            )

        except Exception as e:
            print(f"[MarketAgent] Feil: {e}")
            from agent_health import heartbeat
            heartbeat("market", "ERROR", {"error": str(e)})

        else:
            from agent_health import heartbeat
            heartbeat("market", "OK")

        time.sleep(60)
