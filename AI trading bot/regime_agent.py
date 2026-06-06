from __future__ import annotations

import json
import time
from pathlib import Path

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
    REGIME_SQUEEZE_FUNDING_ABS,
    REGIME_SQUEEZE_OI_DELTA,
    RegimeSnapshot,
    SETUP_RISK_MULTIPLIERS,
)

BYBIT_URL = "https://api.bybit.com/v5/market/kline"
RUN_INTERVAL_SECONDS = 15 * 60

REGIME_TO_STRATEGY = {
    "TREND_UP": "trend_follower_long",
    "TREND_DOWN": "trend_follower_short",
    "RANGE_QUIET": "grid_bot",
    "RANGE_VOLATILE": "mean_reversion_bb",
    "SQUEEZE_RISK": "funding_fade_delta_neutral",
    "PARABOLIC": "pullback_buyer_tight_stop",
    "DEAD": "stand_down",
    "UNKNOWN": "stand_down",
}


def _ema(values: list[float], period: int) -> float:
    if not values:
        return 0.0
    alpha = 2.0 / (period + 1)
    out = values[0]
    for v in values[1:]:
        out = alpha * v + (1.0 - alpha) * out
    return out


def _rsi(closes: list[float], period: int = 14) -> float:
    if len(closes) <= period:
        return 50.0
    gains = []
    losses = []
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        gains.append(max(0.0, d))
        losses.append(max(0.0, -d))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_gain = ((avg_gain * (period - 1)) + gains[i]) / period
        avg_loss = ((avg_loss * (period - 1)) + losses[i]) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def _atr(highs: list[float], lows: list[float], closes: list[float], period: int = 14) -> list[float]:
    out: list[float] = []
    prev_close = closes[0] if closes else 0.0
    trs: list[float] = []
    for h, l, c in zip(highs, lows, closes):
        tr = max(h - l, abs(h - prev_close), abs(l - prev_close))
        trs.append(tr)
        prev_close = c
    if not trs:
        return out
    seed = sum(trs[:period]) / max(1, min(period, len(trs)))
    out = [seed]
    for tr in trs[period:]:
        out.append((out[-1] * (period - 1) + tr) / period)
    if len(out) < len(trs):
        out = [out[0]] * (len(trs) - len(out)) + out
    return out


def _adx(highs: list[float], lows: list[float], closes: list[float], period: int = 14) -> float:
    if len(closes) < period + 2:
        return 0.0
    plus_dm: list[float] = []
    minus_dm: list[float] = []
    trs: list[float] = []
    for i in range(1, len(closes)):
        up_move = highs[i] - highs[i - 1]
        down_move = lows[i - 1] - lows[i]
        plus_dm.append(up_move if (up_move > down_move and up_move > 0) else 0.0)
        minus_dm.append(down_move if (down_move > up_move and down_move > 0) else 0.0)
        tr = max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
        trs.append(tr)

    if len(trs) < period:
        return 0.0

    atr = sum(trs[:period]) / period
    p_dm = sum(plus_dm[:period]) / period
    m_dm = sum(minus_dm[:period]) / period
    dx_values: list[float] = []

    for i in range(period, len(trs)):
        atr = ((atr * (period - 1)) + trs[i]) / period
        p_dm = ((p_dm * (period - 1)) + plus_dm[i]) / period
        m_dm = ((m_dm * (period - 1)) + minus_dm[i]) / period
        if atr <= 0:
            continue
        p_di = 100.0 * (p_dm / atr)
        m_di = 100.0 * (m_dm / atr)
        denom = p_di + m_di
        dx = 0.0 if denom == 0 else 100.0 * abs(p_di - m_di) / denom
        dx_values.append(dx)

    if not dx_values:
        return 0.0
    return sum(dx_values[-period:]) / min(period, len(dx_values))


def _atr_percentile_rank(atr_series: list[float], lookback: int = 180) -> float:
    if not atr_series:
        return 0.0
    sample = atr_series[-lookback:] if len(atr_series) >= lookback else atr_series
    current = sample[-1]
    le = sum(1 for v in sample if v <= current)
    return 100.0 * le / max(1, len(sample))


def _fetch_4h_klines(symbol: str, limit: int = 260) -> list[dict]:
    try:
        resp = requests.get(
            BYBIT_URL,
            params={"category": "linear", "symbol": symbol, "interval": "240", "limit": limit},
            timeout=10,
        )
        data = resp.json().get("result", {}).get("list", [])
    except Exception:
        return []
    rows = [
        {
            "ts": int(x[0]),
            "open": float(x[1]),
            "high": float(x[2]),
            "low": float(x[3]),
            "close": float(x[4]),
            "volume": float(x[5]),
        }
        for x in data
    ]
    rows.sort(key=lambda x: x["ts"])
    return rows


class RegimeAgent:
    def __init__(self, hysteresis_n: int = HYSTERESIS_N_DEFAULT) -> None:
        self.hysteresis_n = hysteresis_n

    @staticmethod
    def _raw_from_window(
        closes: list[float],
        highs: list[float],
        lows: list[float],
        funding_rate: float,
        oi_delta_24h: float,
    ) -> str:
        if len(closes) < 220:
            return "UNKNOWN"

        ema50 = _ema(closes[-120:], 50)
        ema200 = _ema(closes[-220:], 200)
        adx = _adx(highs[-240:], lows[-240:], closes[-240:], period=14)
        atr_series = _atr(highs[-240:], lows[-240:], closes[-240:], period=14)
        atr_pct = _atr_percentile_rank(atr_series, lookback=180)
        rsi = _rsi(closes[-120:], period=14)

        bars_30d = 180  # 30d on 4h bars
        ret_30d = 0.0
        if len(closes) > bars_30d:
            ret_30d = closes[-1] / closes[-(bars_30d + 1)] - 1.0

        if ret_30d > REGIME_PARABOLIC_RET_30D and rsi > REGIME_PARABOLIC_RSI:
            return "PARABOLIC"
        if abs(funding_rate) > REGIME_SQUEEZE_FUNDING_ABS and oi_delta_24h > REGIME_SQUEEZE_OI_DELTA:
            return "SQUEEZE_RISK"
        if atr_pct < REGIME_ATR_DEAD_PCT:
            return "DEAD"
        if adx >= REGIME_ADX_TREND and ema50 >= ema200:
            return "TREND_UP"
        if adx >= REGIME_ADX_TREND and ema50 < ema200:
            return "TREND_DOWN"
        if adx < REGIME_ADX_RANGE:
            return "RANGE_QUIET" if atr_pct < REGIME_ATR_RANGE_HIGH_PCT else "RANGE_VOLATILE"
        return "UNKNOWN"

    @staticmethod
    def _replay_hysteresis(raw_history: list[str], hysteresis_n: int) -> str:
        active = "UNKNOWN"
        streak = 0
        last = None
        for raw in raw_history:
            needed = HYSTERESIS_N_PARABOLIC if raw == "PARABOLIC" else hysteresis_n
            if raw == last:
                streak += 1
            else:
                last = raw
                streak = 1
            if streak >= needed:
                active = raw
        return active

    @classmethod
    def _walk_forward_confirmed(cls, raw_series: list[str], hysteresis_n: int) -> list[str]:
        # Deterministisk walk-forward: hver bar klassifiseres av en "fresh agent" via replay av historikk.
        confirmed: list[str] = []
        for i in range(1, len(raw_series) + 1):
            confirmed.append(cls._replay_hysteresis(raw_series[:i], hysteresis_n))
        return confirmed

    def classify(self, symbol: str, funding_rate: float, oi_delta_24h: float) -> RegimeSnapshot:
        candles = _fetch_4h_klines(symbol, limit=280)
        if len(candles) < 220:
            return RegimeSnapshot("UNKNOWN", "SKIP", 0.0, REGIME_TO_STRATEGY["UNKNOWN"], 0.0, 0.0, 50.0, 0.0, funding_rate, oi_delta_24h)

        closes = [c["close"] for c in candles]
        highs = [c["high"] for c in candles]
        lows = [c["low"] for c in candles]

        raw_series: list[str] = []
        for i in range(1, len(candles) + 1):
            raw_series.append(
                self._raw_from_window(
                    closes[:i],
                    highs[:i],
                    lows[:i],
                    funding_rate=funding_rate,
                    oi_delta_24h=oi_delta_24h,
                )
            )
        confirmed_series = self._walk_forward_confirmed(raw_series, self.hysteresis_n)
        regime = confirmed_series[-1] if confirmed_series else "UNKNOWN"

        adx = _adx(highs[-240:], lows[-240:], closes[-240:], period=14)
        atr_series = _atr(highs[-240:], lows[-240:], closes[-240:], period=14)
        atr_pct = _atr_percentile_rank(atr_series, lookback=180)
        rsi = _rsi(closes[-120:], period=14)
        bars_30d = 180
        ret_30d = closes[-1] / closes[-(bars_30d + 1)] - 1.0 if len(closes) > bars_30d else 0.0

        setup_quality = "B"
        if regime in ("UNKNOWN", "DEAD"):
            setup_quality = "SKIP"
        else:
            same_tail = 0
            for v in reversed(confirmed_series):
                if v == regime:
                    same_tail += 1
                else:
                    break
            if regime == "SQUEEZE_RISK" or (same_tail >= 6 and adx > 30 and atr_pct > 50):
                setup_quality = "A+"
            elif same_tail >= 3:
                setup_quality = "A"

        risk_multiplier = SETUP_RISK_MULTIPLIERS.get(setup_quality, 0.0)
        return RegimeSnapshot(
            regime=regime,
            setup_quality=setup_quality,
            risk_multiplier=risk_multiplier,
            strategy=REGIME_TO_STRATEGY.get(regime, "stand_down"),
            adx=adx,
            atr_percentile=atr_pct,
            rsi=rsi,
            ret_30d=ret_30d,
            funding_rate=funding_rate,
            oi_delta_24h=oi_delta_24h,
        )


def run(state, symbol: str, category: str = "linear") -> None:
    agent = RegimeAgent(hysteresis_n=HYSTERESIS_N_DEFAULT)
    switches_path = Path(__file__).with_name("regime_switches.jsonl")
    while state.is_running:
        try:
            sym = str(getattr(state, "symbol", symbol) or symbol).upper()
            oi_prev = float(getattr(state.onchain, "oi_prev", 0.0) or 0.0)
            oi_now = float(getattr(state.onchain, "open_interest", 0.0) or 0.0)
            oi_delta_24h = 0.0
            if oi_prev > 0:
                oi_delta_24h = (oi_now - oi_prev) / oi_prev
            funding_rate = float(getattr(state.onchain, "funding_rate", 0.0) or 0.0)

            prev_regime = getattr(state.strategy, "regime", "unknown")
            snap = agent.classify(sym, funding_rate=funding_rate, oi_delta_24h=oi_delta_24h)

            state.set_strategy(
                regime=snap.regime.lower(),
                edge=getattr(state.strategy, "edge", "none"),
                tactic=getattr(state.strategy, "tactic", "WAIT"),
                confidence=max(0, min(100, int(round(snap.risk_multiplier * 40)))),
                risk_score=max(1, min(10, int(round(11 - (snap.risk_multiplier * 3))))),
                reason=(
                    f"RegimeAgent: {snap.regime} | setup={snap.setup_quality} | strat={snap.strategy} "
                    f"| adx={snap.adx:.1f} atrp={snap.atr_percentile:.1f} rsi={snap.rsi:.1f}"
                ),
                updated=time.time(),
            )

            if prev_regime and prev_regime.lower() != snap.regime.lower():
                rec = {
                    "ts": int(time.time()),
                    "symbol": sym,
                    "from_regime": str(prev_regime).upper(),
                    "to_regime": snap.regime,
                    "features": {
                        "adx": round(snap.adx, 4),
                        "atr_percentile": round(snap.atr_percentile, 4),
                        "rsi": round(snap.rsi, 4),
                        "ret_30d": round(snap.ret_30d, 6),
                        "funding_rate": round(snap.funding_rate, 8),
                        "oi_delta_24h": round(snap.oi_delta_24h, 6),
                    },
                }
                with switches_path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=True) + "\n")

        except Exception:
            pass
        time.sleep(RUN_INTERVAL_SECONDS)
