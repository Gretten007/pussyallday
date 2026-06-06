"""
indicator_agent.py – Entry-signaler fra 1h klines.

Beregner hvert 60s:
  - RSI(14)
  - Stochastic RSI (14,14,3,3)
  - MACD(12,26,9) histogram-retning
  - OBV-trend (siste 20 lys)
  - VWAP

Kombinerer til signal: LONG / SHORT / NEUTRAL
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

def _ema_series(values: list[float], period: int) -> list[float]:
    k = 2.0 / (period + 1)
    result = [values[0]]
    for v in values[1:]:
        result.append(v * k + result[-1] * (1.0 - k))
    return result


def _rsi(closes: list[float], period: int = 14) -> float:
    gains, losses = [], []
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        gains.append(max(d, 0.0))
        losses.append(max(-d, 0.0))
    if len(gains) < period:
        return 50.0
    avg_g = sum(gains[-period:]) / period
    avg_l = sum(losses[-period:]) / period
    if avg_l == 0:
        return 100.0
    return round(100.0 - 100.0 / (1.0 + avg_g / avg_l), 1)


def _rsi_series(closes: list[float], period: int = 14) -> list[float]:
    result = []
    for i in range(period, len(closes) + 1):
        result.append(_rsi(closes[max(0, i - period * 3):i], period))
    return result


def _stoch_rsi(closes: list[float], rsi_p: int = 14, stoch_p: int = 14, smooth: int = 3) -> tuple[float, float]:
    rsi_vals = _rsi_series(closes, rsi_p)
    if len(rsi_vals) < stoch_p + smooth * 2:
        return 50.0, 50.0
    raw_k = []
    for i in range(stoch_p, len(rsi_vals) + 1):
        window = rsi_vals[i - stoch_p:i]
        lo, hi = min(window), max(window)
        raw_k.append((rsi_vals[i - 1] - lo) / (hi - lo) * 100 if hi != lo else 50.0)
    if len(raw_k) < smooth * 2:
        return 50.0, 50.0
    k = sum(raw_k[-smooth:]) / smooth
    d = sum(raw_k[-smooth * 2:-smooth]) / smooth
    return round(k, 1), round(d, 1)


def _macd(closes: list[float]) -> tuple[float, float, float]:
    if len(closes) < 40:
        return 0.0, 0.0, 0.0
    ema12 = _ema_series(closes, 12)
    ema26 = _ema_series(closes, 26)
    macd_line = [e12 - e26 for e12, e26 in zip(ema12[25:], ema26[25:])]
    if len(macd_line) < 9:
        return macd_line[-1] if macd_line else 0.0, 0.0, 0.0
    signal_s = _ema_series(macd_line, 9)
    hist = macd_line[-1] - signal_s[-1]
    return round(macd_line[-1], 6), round(signal_s[-1], 6), round(hist, 6)


def _obv_trend(candles: list, lookback: int = 20) -> str:
    obv = 0.0
    obvs = []
    for i in range(1, len(candles)):
        close = float(candles[i][4])
        prev = float(candles[i - 1][4])
        vol = float(candles[i][5])
        obv += vol if close > prev else (-vol if close < prev else 0.0)
        obvs.append(obv)
    if len(obvs) < lookback:
        return "NEUTRAL"
    first, last = obvs[-lookback], obvs[-1]
    if last > first * 1.005:
        return "UP"
    if last < first * 0.995:
        return "DOWN"
    return "NEUTRAL"


def _vwap(candles: list) -> float:
    tp_vol = vol_sum = 0.0
    for c in candles:
        h, l, cl, v = float(c[2]), float(c[3]), float(c[4]), float(c[5])
        tp = (h + l + cl) / 3
        tp_vol += tp * v
        vol_sum += v
    return round(tp_vol / vol_sum, 4) if vol_sum > 0 else 0.0


def _calc_ema_cross(symbol: str, category: str, interval: str) -> tuple[bool, bool, float, float]:
    """Henter candles for valgt interval og beregner EMA50 vs EMA200."""
    try:
        resp = requests.get(
            KLINE_URL,
            params={"category": category, "symbol": symbol, "interval": str(interval), "limit": "210"},
            timeout=10,
        )
        candles = list(reversed(resp.json().get("result", {}).get("list", [])))
        if len(candles) < 205:
            return False, False, 0.0, 0.0
        closes = [float(c[4]) for c in candles]
        ema50_series = _ema_series(closes, 50)
        ema200_series = _ema_series(closes, 200)
        ema50_now  = ema50_series[-1]
        ema200_now = ema200_series[-1]
        golden = ema50_now > ema200_now
        death  = ema50_now < ema200_now
        return golden, death, round(ema50_now, 4), round(ema200_now, 4)
    except Exception:
        return False, False, 0.0, 0.0


def _calc_cvd(candles: list, lookback: int = 30, compare: int = 10) -> tuple[str, str, float]:
    """
    Cumulative Volume Delta (CVD) – approksimert fra OHLCV klines.

    For hvert lys:
        buy_vol  ≈ volume × (close - low)  / (high - low)   [bullish candle → mer kjøpspress]
        sell_vol ≈ volume × (high - close) / (high - low)   [bearish candle → mer salgspress]
        delta    = buy_vol - sell_vol

    CVD = kumulativ sum av delta.

    Returnerer (cvd_trend, cvd_divergence, cvd_value).
    cvd_trend:     UP | DOWN | NEUTRAL
    cvd_divergence: BULL_DIV | BEAR_DIV | NONE
    """
    if len(candles) < lookback + compare + 2:
        return "NEUTRAL", "NONE", 0.0

    deltas = []
    for c in candles:
        h, l, cl, v = float(c[2]), float(c[3]), float(c[4]), float(c[5])
        spread = h - l
        if spread < 1e-10:
            deltas.append(0.0)
            continue
        buy_vol  = v * (cl - l) / spread
        sell_vol = v * (h - cl) / spread
        deltas.append(buy_vol - sell_vol)

    # Bruk bare siste `lookback` candles for CVD
    window = deltas[-lookback:]
    cvd_now  = sum(window)
    cvd_prev = sum(deltas[-(lookback + compare):-compare])

    # Trend
    if cvd_now > cvd_prev * 1.02:
        cvd_trend = "UP"
    elif cvd_now < cvd_prev * 0.98:
        cvd_trend = "DOWN"
    else:
        cvd_trend = "NEUTRAL"

    # Divergens – sammenlign pris-retning vs CVD-retning siste 10 candles
    closes_recent = [float(c[4]) for c in candles[-compare:]]
    price_up   = closes_recent[-1] > closes_recent[0] * 1.005
    price_down = closes_recent[-1] < closes_recent[0] * 0.995
    cvd_recent_now  = sum(deltas[-compare:])
    cvd_recent_prev = sum(deltas[-(compare * 2):-compare])
    cvd_up   = cvd_recent_now > cvd_recent_prev
    cvd_down = cvd_recent_now < cvd_recent_prev

    divergence = "NONE"
    if price_up and cvd_down:
        divergence = "BEAR_DIV"   # Pris opp, CVD ned → svak rally
    elif price_down and cvd_up:
        divergence = "BULL_DIV"   # Pris ned, CVD opp → kjøpspress skjult

    return cvd_trend, divergence, round(cvd_now, 2)


def _calc_ema5m(symbol: str, category: str) -> tuple[float, float, str]:
    """
    Henter 5m-candles og beregner EMA9 vs EMA21.
    Returnerer (ema9, ema21, bias).
    bias: BULL (EMA9>EMA21), BEAR (EMA9<EMA21), NEUTRAL
    """
    try:
        resp = requests.get(
            KLINE_URL,
            params={"category": category, "symbol": symbol, "interval": "5", "limit": "50"},
            timeout=10,
        )
        candles_5m = list(reversed(resp.json().get("result", {}).get("list", [])))
        if len(candles_5m) < 25:
            return 0.0, 0.0, "NEUTRAL"
        closes_5m = [float(c[4]) for c in candles_5m]
        ema9  = _ema_series(closes_5m, 9)[-1]
        ema21 = _ema_series(closes_5m, 21)[-1]
        # Legg til litt hysterese (0.05%) for å unngå flapping
        if ema9 > ema21 * 1.0005:
            bias = "BULL"
        elif ema9 < ema21 * 0.9995:
            bias = "BEAR"
        else:
            bias = "NEUTRAL"
        return round(ema9, 4), round(ema21, 4), bias
    except Exception:
        return 0.0, 0.0, "NEUTRAL"


# ------------------------------------------------------------------ agent

def run(state: SharedState, symbol: str = "HYPEUSDT", category: str = "linear") -> None:
    indicator_interval = str(os.getenv("INDICATOR_INTERVAL_MIN", "60") or "60").strip()
    print(f"[IndicatorAgent] Starter ({indicator_interval}m klines – RSI, StochRSI, MACD, OBV, VWAP, Golden Cross, CVD, EMA5m)...")
    _gc_last_check = [0.0]   # liste for mutable closure
    _ema5m_last_check = [0.0]
    while state.is_running:
        sym = state.symbol or symbol  # Følger dynamisk symbol-bytte fra PatternAgent
        try:
            resp = requests.get(
                KLINE_URL,
                params={"category": category, "symbol": sym, "interval": indicator_interval, "limit": "120"},
                timeout=10,
            )
            resp.raise_for_status()
            candles = list(reversed(resp.json().get("result", {}).get("list", [])))

            if len(candles) < 40:
                time.sleep(60)
                continue

            closes = [float(c[4]) for c in candles]
            rsi = _rsi(closes, 14)
            stoch_k, stoch_d = _stoch_rsi(closes)
            _, _, macd_hist = _macd(closes)
            obv = _obv_trend(candles)
            vwap = _vwap(candles[-80:])

            # --- signal logikk (2-av-3 dimensjoner må peke samme vei) ---
            # Krev bekreftelse fra to ulike dimensjoner for å unngå dobbelttelling:
            #   1. Momentum: RSI ELLER StochRSI-kryss (ikke begge)
            #   2. Trend:    MACD-histogram
            #   3. Volum:    OBV + pris over/under VWAP
            # Streng AND (3/3) var for rigid – 2-av-3 fanger klare oppsett uten å kreve
            # at MACD (treg) og OBV (lagging) begge er perfekte samtidig.

            close_now = closes[-1]

            # Dim 1 – Momentum
            momentum_long  = (rsi < 42) or (stoch_k < 25 and stoch_k > stoch_d)
            momentum_short = (rsi > 62) or (stoch_k > 75 and stoch_k < stoch_d)

            # Dim 2 – Trend
            trend_long  = macd_hist > 0
            trend_short = macd_hist < 0

            # Dim 3 – Volum + VWAP-grenselinje
            volume_long  = (obv == "UP")   and (close_now > vwap)
            volume_short = (obv == "DOWN") and (close_now < vwap)

            # 2-av-3 krav (ikke streng AND som blokkerer klare RSI+MACD oppsett)
            long_dims  = sum([momentum_long,  trend_long,  volume_long])
            short_dims = sum([momentum_short, trend_short, volume_short])

            if long_dims >= 2 and long_dims > short_dims:
                signal = "LONG"
            elif short_dims >= 2 and short_dims > long_dims:
                signal = "SHORT"
            else:
                signal = "NEUTRAL"

            _lbl = f"{signal}  (L={long_dims}/3 S={short_dims}/3)"

            state.set_indicator(
                rsi=rsi,
                stoch_k=stoch_k,
                stoch_d=stoch_d,
                macd_hist=macd_hist,
                macd_bullish=macd_hist > 0,
                obv_trend=obv,
                vwap=vwap,
                signal=signal,
                updated=time.time(),
            )

            # MTF EMA-cross (base interval + 4h/12h/1d) – sjekk hvert 5. minutt
            now = time.time()
            if now - _gc_last_check[0] >= 300:
                cross_interval = str(os.getenv("CROSS_INTERVAL_MIN", os.getenv("INDICATOR_INTERVAL_MIN", "60")) or "60").strip()
                gc, dc, ema50, ema200 = _calc_ema_cross(sym, category, cross_interval)
                gc12, dc12, ema50_12h, ema200_12h = _calc_ema_cross(sym, category, "720")
                gc1d, dc1d, ema50_1d, ema200_1d = _calc_ema_cross(sym, category, "D")
                state.set_indicator(
                    golden_cross=gc,
                    death_cross=dc,
                    ema50_4h=ema50,
                    ema200_4h=ema200,
                    golden_cross_12h=gc12,
                    death_cross_12h=dc12,
                    ema50_12h=ema50_12h,
                    ema200_12h=ema200_12h,
                    golden_cross_1d=gc1d,
                    death_cross_1d=dc1d,
                    ema50_1d=ema50_1d,
                    ema200_1d=ema200_1d,
                )
                _gc_last_check[0] = now
                gc_lbl = "🟡 GOLDEN CROSS" if gc else ("💀 DEATH CROSS" if dc else "Ingen kryss")
                mtf_lbl = f"MTF 12h={'BULL' if gc12 else ('BEAR' if dc12 else 'NEUTRAL')} 1d={'BULL' if gc1d else ('BEAR' if dc1d else 'NEUTRAL')}"
                print(f"[IndicatorAgent] {gc_lbl}  EMA50({cross_interval})={ema50}  EMA200({cross_interval})={ema200} | {mtf_lbl}")

            print(
                f"[IndicatorAgent] RSI={rsi}  StochK={stoch_k}  MACD_h={macd_hist:.5f}"
                f"  OBV={obv}  VWAP={vwap:.2f}  signal={signal}  [{_lbl}]"
            )

        except Exception as e:
            print(f"[IndicatorAgent] Feil: {e}")
            from agent_health import heartbeat
            heartbeat("indicator", "ERROR", {"error": str(e)})

        else:
            from agent_health import heartbeat
            heartbeat("indicator", "OK")

        time.sleep(60)
