"""
exit_scout_agent.py - Exit-agent som vurderer når gevinst bør sikres.

Bruker trend + indikatorer + enkel backtrack av nylige trades for å foreslå exit.
"""
from __future__ import annotations

import os
import time

from state import SharedState


def _safe_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except Exception:
        return default


def _min_profit_target(decision_conf: int) -> float:
    try:
        min_locked = max(0.0, float(os.getenv("MIN_LOCKED_PROFIT_USD", "2") or 2.0))
    except Exception:
        min_locked = 2.0
    try:
        base = max(0.0, float(os.getenv("MIN_PROFIT_EXIT_USD_BASE", "5") or 5.0))
    except Exception:
        base = 5.0
    try:
        high = max(base, float(os.getenv("MIN_PROFIT_EXIT_USD_HIGH_CONF", "10") or 10.0))
    except Exception:
        high = 10.0
    try:
        threshold = int(os.getenv("MIN_PROFIT_EXIT_CONF_THRESHOLD", "90") or 90)
    except Exception:
        threshold = 90
    base = max(base, min_locked)
    high = max(high, min_locked)
    return high if int(decision_conf or 0) >= threshold else base


def _lightning_profit_target() -> float:
    try:
        min_locked = max(0.0, float(os.getenv("MIN_LOCKED_PROFIT_USD", "2") or 2.0))
    except Exception:
        min_locked = 2.0
    try:
        return max(min_locked, float(os.getenv("LIGHTNING_MIN_PROFIT_EXIT_USD", "3") or 3.0))
    except Exception:
        return max(min_locked, 3.0)


def _recent_symbol_stats(state: SharedState, symbol: str) -> tuple[float, int]:
    with state._lock:
        rows = list(getattr(state.performance, "trade_history", []) or [])
    closed = [
        t for t in rows
        if str(t.get("symbol", "")).upper() == symbol
        and "Close" in str(t.get("type", ""))
        and t.get("pnl") is not None
    ][:12]
    if not closed:
        return 0.0, 0
    pnl_values = [_safe_float(t.get("pnl", 0.0), 0.0) for t in closed]
    wins = sum(1 for p in pnl_values if p > 0)
    wr = (wins / max(1, len(pnl_values))) * 100.0
    return wr, len(pnl_values)


def _recent_symbol_capture_stats(state: SharedState, symbol: str) -> tuple[float, int]:
    with state._lock:
        rows = list(getattr(state.performance, "trade_history", []) or [])
    closed = [
        t for t in rows
        if str(t.get("symbol", "")).upper() == symbol
        and "Close" in str(t.get("type", ""))
        and t.get("capture_ratio") is not None
    ][:12]
    if not closed:
        return 0.0, 0
    capture_values = [_safe_float(t.get("capture_ratio", 0.0), 0.0) for t in closed]
    avg_capture = sum(capture_values) / max(1, len(capture_values))
    return avg_capture, len(capture_values)


def run(state: SharedState) -> None:
    interval_sec = int(os.getenv("EXIT_SCOUT_INTERVAL_SECONDS", "30") or 30)
    prev_rsi = 50.0
    prev_macd_hist = 0.0
    prev_price = 0.0
    prev_vwap = 0.0

    while state.is_running:
        now = time.time()
        status = "OK"
        should_exit = False
        confidence = 0
        reason = "Ingen aktiv posisjon"

        try:
            side = str(getattr(state.performance, "active_position_side", "NONE") or "NONE")
            qty = _safe_float(getattr(state.performance, "active_position_qty", 0.0), 0.0)
            entry = _safe_float(getattr(state.performance, "active_position_entry", 0.0), 0.0)
            price = _safe_float(getattr(state, "price", 0.0), 0.0)
            symbol = str(getattr(state, "symbol", "") or "").upper()
            decision_conf = int(getattr(state.decision, "confidence", 0) or 0)
            min_profit_target = _min_profit_target(decision_conf)
            is_lightning = bool(getattr(state.performance, "active_position_is_lightning", False))
            if is_lightning:
                min_profit_target = min(min_profit_target, _lightning_profit_target())

            if side in ("LONG", "SHORT") and qty > 0 and entry > 0 and price > 0:
                pnl_usd = (price - entry) * qty if side == "LONG" else (entry - price) * qty

                ind = state.indicator
                market = state.market

                rsi = _safe_float(getattr(ind, "rsi", 50.0), 50.0)
                macd_hist = _safe_float(getattr(ind, "macd_hist", 0.0), 0.0)
                signal = str(getattr(ind, "signal", "NEUTRAL") or "NEUTRAL")
                obv_trend = str(getattr(ind, "obv_trend", "NEUTRAL") or "NEUTRAL")
                cvd_div = str(getattr(ind, "cvd_divergence", "NONE") or "NONE")
                ema_5m = str(getattr(ind, "ema_5m_bias", "NEUTRAL") or "NEUTRAL")
                vwap = _safe_float(getattr(ind, "vwap", 0.0), 0.0)
                decision_action = str(getattr(state.decision, "action", "PAUSE") or "PAUSE")

                trend = str(getattr(market, "trend", "NEUTRAL") or "NEUTRAL")
                st = str(getattr(market, "supertrend", "NEUTRAL") or "NEUTRAL")

                wr, sample_n = _recent_symbol_stats(state, symbol)
                avg_capture, capture_n = _recent_symbol_capture_stats(state, symbol)

                score = 0
                flags: list[str] = []

                if side == "LONG":
                    if signal == "SHORT":
                        score += 2
                        flags.append("Ind:SHORT")
                    if trend == "BEAR":
                        score += 1
                        flags.append("Trend:BEAR")
                    if st == "DOWN":
                        score += 1
                        flags.append("ST:DOWN")
                    if ema_5m == "BEAR":
                        score += 1
                        flags.append("EMA5m:BEAR")
                    if macd_hist < 0:
                        score += 1
                        flags.append("MACD:-")
                    if rsi >= 64:
                        score += 1
                        flags.append("RSI:H")
                    if obv_trend == "DOWN":
                        score += 1
                        flags.append("OBV:DOWN")
                    if cvd_div == "BEAR_DIV":
                        score += 1
                        flags.append("CVD:BEAR_DIV")
                    if vwap > 0 and price < vwap:
                        score += 1
                        flags.append("Price<VWAP")
                    if decision_action in ("PAUSE", "SHORT"):
                        score += 1
                        flags.append(f"Decision:{decision_action}")
                    elif is_lightning and decision_action == "GRID":
                        score += 1
                        flags.append("Decision:GRID")
                    if is_lightning and rsi >= 58:
                        score += 1
                        flags.append("LightningRSI")

                    # Backend-proxy for chartets ⚡▼: RSI rejection + MACD cross-down + prisfade.
                    lux_bear_score = 0
                    lux_flags: list[str] = []
                    if ema_5m == "BEAR" or signal == "SHORT":
                        lux_bear_score += 1
                        lux_flags.append("TrendFlip")
                    if prev_rsi > 62 and rsi <= 62:
                        lux_bear_score += 2
                        lux_flags.append("RSIReject")
                    if prev_macd_hist > 0 and macd_hist <= 0:
                        lux_bear_score += 1
                        lux_flags.append("MACDCrossDown")
                    if prev_vwap > 0 and prev_price >= prev_vwap and vwap > 0 and price < vwap:
                        lux_bear_score += 1
                        lux_flags.append("PriceBelowVWAP")
                    if cvd_div == "BEAR_DIV" or obv_trend == "DOWN":
                        lux_bear_score += 1
                        lux_flags.append("FlowFade")

                    if lux_bear_score >= 3:
                        score += 2 if is_lightning else 1
                        flags.append("LuxSell:" + "/".join(lux_flags[:3]))
                else:
                    if signal == "LONG":
                        score += 2
                        flags.append("Ind:LONG")
                    if trend == "BULL":
                        score += 1
                        flags.append("Trend:BULL")
                    if st == "UP":
                        score += 1
                        flags.append("ST:UP")
                    if ema_5m == "BULL":
                        score += 1
                        flags.append("EMA5m:BULL")
                    if macd_hist > 0:
                        score += 1
                        flags.append("MACD:+")
                    if rsi <= 36:
                        score += 1
                        flags.append("RSI:L")
                    if obv_trend == "UP":
                        score += 1
                        flags.append("OBV:UP")
                    if cvd_div == "BULL_DIV":
                        score += 1
                        flags.append("CVD:BULL_DIV")
                    if vwap > 0 and price > vwap:
                        score += 1
                        flags.append("Price>VWAP")

                # Enkel backtrack: svak historikk skjerper exit-villigheten.
                if sample_n >= 4 and wr < 40:
                    score += 1
                    flags.append(f"Backtrack:WR{wr:.0f}%")

                # Symbol-læring: hvis siste exits har svak capture, bli litt mer
                # aggressiv på å sikre gevinst før den forsvinner.
                if capture_n >= 4 and avg_capture < 0.30:
                    score += 1
                    flags.append(f"Backtrack:CAP{avg_capture:.2f}")

                confidence = max(0, min(99, score * 12))
                exit_score_needed = 3 if is_lightning else 4
                if capture_n >= 4 and avg_capture < 0.30:
                    exit_score_needed = 2 if is_lightning else 3
                should_exit = score >= exit_score_needed and pnl_usd >= min_profit_target
                reason = (
                    f"ExitScout{'⚡' if is_lightning else ''} score={score} conf={confidence}% pnl=${pnl_usd:.2f} "
                    f"target=${min_profit_target:.2f} | " + ", ".join(flags[:5])
                )

                state.set_exit_scout(
                    status=status,
                    should_exit=should_exit,
                    confidence=confidence,
                    min_profit_target_usd=min_profit_target,
                    reason=reason,
                    updated=now,
                )
            else:
                state.set_exit_scout(
                    status=status,
                    should_exit=False,
                    confidence=0,
                    min_profit_target_usd=_min_profit_target(0),
                    reason=reason,
                    updated=now,
                )
        except Exception as error:
            state.set_exit_scout(
                status="ERROR",
                should_exit=False,
                confidence=0,
                min_profit_target_usd=_min_profit_target(0),
                reason=f"ExitScout-feil: {error}",
                updated=now,
            )

        prev_rsi = rsi if 'rsi' in locals() else prev_rsi
        prev_macd_hist = macd_hist if 'macd_hist' in locals() else prev_macd_hist
        prev_price = price if 'price' in locals() else prev_price
        prev_vwap = vwap if 'vwap' in locals() else prev_vwap

        time.sleep(interval_sec)
