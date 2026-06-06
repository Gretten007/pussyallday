"""
coordinator.py – Trading Team (Bull Analyst vs Djevelens Advokat)

Kjører hvert 30s. 
1. Bull Analyst bygger case for LONG.
2. Djevelens Advokat bygger case for SHORT / Motvind.
3. Veilederen (Coordinator) veier argumentene og beregner Confidence %.
   Lav confidence = Avvent (PAUSE) / Grid. 
   Høy confidence = Trade.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
import requests

sys.path.insert(0, str(Path(__file__).parent.parent))
from runtime_config import load_config
from agent_health import AgentHealth
from state import SharedState

try:
    from regime_detection import RegimeDetectionEngine
    REGIME_ENGINE_AVAILABLE = True
except Exception:
    REGIME_ENGINE_AVAILABLE = False


ADVANCED_CHART_SYMBOLS = {
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "TONUSDT", "XLMUSDT", "DOGEUSDT",
    "ZECUSDT", "HYPEUSDT", "SUIUSDT", "AVAXUSDT", "QNTUSDT",
}
SNIPER_PRIORITY_SYMBOLS = {"BTCUSDT", "ZECUSDT", "QNTUSDT"}
VOLATILE_SCOUT_SYMBOLS = ADVANCED_CHART_SYMBOLS | {"HYPERUSDT", "LIQUSDT", "LIQUIDUSDT", "QUANTUSDT"}


def _canonical_symbol(symbol: str) -> str:
    sym = str(symbol or "").upper().strip()
    if sym == "HYPERUSDT":
        return "HYPEUSDT"
    if sym in ("LIQUSDT", "LIQUIDUSDT", "QUANTUSDT"):
        return "QNTUSDT"
    return sym


def _find_volatile_candidate(state: SharedState) -> dict | None:
    rows = list(getattr(state.alpha_scout, "market_candidates", []) or [])
    best = None
    for row in rows:
        sym = _canonical_symbol(row.get("symbol"))
        if sym not in ADVANCED_CHART_SYMBOLS:
            continue
        score = float(row.get("score", 0.0) or 0.0)
        chg = float(row.get("change24_pct", 0.0) or 0.0)
        turnover = float(row.get("turnover24h", 0.0) or 0.0)
        if abs(chg) < 6.0 or turnover < 20_000_000:
            continue
        item = dict(row)
        item["symbol"] = sym
        item["score"] = score
        rank_score = score + (6.0 if sym in SNIPER_PRIORITY_SYMBOLS else 0.0)
        item["rank_score"] = rank_score
        best_rank = float(best.get("rank_score", best.get("score", 0.0)) or 0.0) if best else 0.0
        if best is None or rank_score > best_rank:
            best = item
    return best


def _volatile_readiness_metrics(state: SharedState, action: str, candidate: dict) -> dict:
    score = float(candidate.get("score", 0.0) or 0.0)
    chg = float(candidate.get("change24_pct", 0.0) or 0.0)
    turnover = float(candidate.get("turnover24h", 0.0) or 0.0)
    ind_signal = getattr(state.indicator, "signal", "NEUTRAL")
    news_sent = str(getattr(state.news, "sentiment", "NEUTRAL") or "NEUTRAL")

    ema50 = float(getattr(state.indicator, "ema50_4h", 0.0) or 0.0)
    ema200 = float(getattr(state.indicator, "ema200_4h", 0.0) or 0.0)
    long_cross = bool(getattr(state.indicator, "golden_cross", False) or (ema50 > 0 and ema200 > 0 and ema50 > ema200))
    short_cross = bool(getattr(state.indicator, "death_cross", False) or (ema50 > 0 and ema200 > 0 and ema50 < ema200))
    cross_aligned = (action == "LONG" and long_cross) or (action == "SHORT" and short_cross)

    confirms, _ = _directional_confirmations(action, state.market, state.indicator, state.onchain, state.strategy, state.price)

    score_norm = max(0.0, min(1.0, score / 95.0))
    move_norm = max(0.0, min(1.0, abs(chg) / 14.0))
    liq_norm = max(0.0, min(1.0, turnover / 100_000_000.0))
    bonus = 0.0
    if ind_signal == action:
        bonus += 0.12
    elif ind_signal in ("LONG", "SHORT"):
        bonus -= 0.05
    if cross_aligned:
        bonus += 0.12
    if (action == "LONG" and news_sent == "BULLISH") or (action == "SHORT" and news_sent == "BEARISH"):
        bonus += 0.08
    if confirms >= 6:
        bonus += 0.10
    elif confirms >= 4:
        bonus += 0.05

    readiness = max(0, min(100, int(round((0.34 * score_norm + 0.24 * move_norm + 0.20 * liq_norm + bonus) * 100))))
    trigger = 76
    dist = max(0, trigger - readiness)
    pace_per_hour = max(1.5, abs(chg) / 3.5)
    eta_minutes = 0 if dist <= 0 else int(round((dist / pace_per_hour) * 60))
    return {
        "readiness": readiness,
        "trigger": trigger,
        "dist": dist,
        "eta_minutes": eta_minutes,
        "cross_aligned": cross_aligned,
        "confirms": confirms,
    }


def _queue_volatile_rotation(state: SharedState, profile: str, rotation_enabled: bool) -> None:
    if not rotation_enabled:
        return
    if profile not in ("auto", "alpha", "aggressive"):
        return
    if getattr(state.performance, "active_position_side", "NONE") not in ("NONE", ""):
        return
    if getattr(state, "next_symbol", ""):
        return

    candidate = _find_volatile_candidate(state)
    if not candidate:
        return

    symbol = candidate["symbol"]
    score = float(candidate.get("score", 0.0) or 0.0)
    bias = str(candidate.get("bias", "WAIT") or "WAIT").upper()
    if score < 58.0 or bias not in ("LONG", "SHORT"):
        return

    # Ikke spam rotasjon hvis vi allerede står på samme symbol.
    if _canonical_symbol(getattr(state, "symbol", "")) == symbol:
        return

    state.next_symbol = symbol
    state.next_symbol_score = 9
    state.next_symbol_action = bias


def _apply_volatile_pair_pressure(
    state: SharedState,
    action: str,
    confidence_pct: int,
    leverage: int,
    profile: str,
) -> tuple[int, int, str]:
    symbol = _canonical_symbol(getattr(state, "symbol", ""))
    if symbol not in ADVANCED_CHART_SYMBOLS:
        return confidence_pct, leverage, ""
    if action not in ("LONG", "SHORT"):
        return confidence_pct, leverage, ""

    candidate = _find_volatile_candidate(state)
    if not candidate or candidate.get("symbol") != symbol:
        return confidence_pct, leverage, ""

    score = float(candidate.get("score", 0.0) or 0.0)
    chg = float(candidate.get("change24_pct", 0.0) or 0.0)
    trend = getattr(state.market, "trend", "NEUTRAL")
    st = getattr(state.market, "supertrend", "NEUTRAL")
    ind_signal = getattr(state.indicator, "signal", "NEUTRAL")
    metrics = _volatile_readiness_metrics(state, action, candidate)
    readiness = int(metrics.get("readiness", 0) or 0)
    confirms = int(metrics.get("confirms", 0) or 0)
    eta_minutes = int(metrics.get("eta_minutes", 0) or 0)

    aligned = (
        (action == "LONG" and chg > 0 and trend == "BULL" and st == "UP")
        or (action == "SHORT" and chg < 0 and trend == "BEAR" and st == "DOWN")
    )
    if not aligned:
        return confidence_pct, leverage, ""

    conf_boost = 6 if score >= 70 else 4
    if ind_signal == action:
        conf_boost += 2

    hot_tag = ""
    if readiness >= 76:
        conf_boost += 5
        hot_tag = f" | VolatilityHOT:{readiness}%⚡ ETA~{eta_minutes}m"
    elif readiness >= 65:
        conf_boost += 2
        hot_tag = f" | VolatilityNear:{readiness}% ETA~{eta_minutes}m"

    boosted_conf = min(99, confidence_pct + conf_boost)

    boosted_lev = leverage
    if profile in ("alpha", "aggressive") and boosted_conf >= 78 and score >= 58:
        boosted_lev = leverage + 1
    if readiness >= 76 and profile in ("alpha", "aggressive"):
        boosted_lev += 1

    return boosted_conf, boosted_lev, (
        f"VolatilityWatch:{symbol} score={score:.1f} chg={chg:.2f}% confirms={confirms}{hot_tag}"
    )


def _apply_lightning_entry_override(
    state: SharedState,
    action: str,
    confidence_pct: int,
    leverage: int,
    profile: str,
) -> tuple[str, int, int, str]:
    def _lightning_confluence(direction: str) -> tuple[bool, int]:
        ind = state.indicator
        market = state.market
        price = float(getattr(state, "price", 0.0) or 0.0)
        score = 0

        # Krev minst to av disse fire for å unngå for tidlig lyn-entry.
        if direction == "LONG":
            if float(getattr(ind, "macd_hist", 0.0) or 0.0) >= -5.0:
                score += 1
            if str(getattr(ind, "obv_trend", "") or "").upper() == "UP":
                score += 1
            if price > 0 and float(getattr(ind, "vwap", 0.0) or 0.0) > 0 and price >= float(ind.vwap):
                score += 1
            if float(getattr(ind, "rsi", 50.0) or 50.0) <= 62.0:
                score += 1
        else:
            if float(getattr(ind, "macd_hist", 0.0) or 0.0) <= 5.0:
                score += 1
            if str(getattr(ind, "obv_trend", "") or "").upper() != "UP":
                score += 1
            if price > 0 and float(getattr(ind, "vwap", 0.0) or 0.0) > 0 and price <= float(ind.vwap):
                score += 1
            if float(getattr(ind, "rsi", 50.0) or 50.0) >= 38.0:
                score += 1

        return score >= 2, score

    if profile not in ("alpha", "aggressive"):
        return action, confidence_pct, leverage, ""
    if action not in ("PAUSE", "GRID"):
        return action, confidence_pct, leverage, ""

    symbol = _canonical_symbol(getattr(state, "symbol", ""))
    if symbol not in ADVANCED_CHART_SYMBOLS:
        return action, confidence_pct, leverage, ""

    candidate = _find_volatile_candidate(state)
    if candidate and candidate.get("symbol") == symbol:
        trend_ok = state.market.trend == "BULL" and state.market.supertrend == "UP"
        if not trend_ok:
            return action, confidence_pct, leverage, ""

        metrics = _volatile_readiness_metrics(state, "LONG", candidate)
        readiness = int(metrics.get("readiness", 0) or 0)
        confirms = int(metrics.get("confirms", 0) or 0)
        cross_aligned = bool(metrics.get("cross_aligned", False))
        eta_minutes = int(metrics.get("eta_minutes", 0) or 0)
        confluence_ok, confluence_score = _lightning_confluence("LONG")

        if readiness < 76 or confirms < 3 or not cross_aligned or not confluence_ok:
            return action, confidence_pct, leverage, ""

        new_conf = max(confidence_pct, 80)
        new_lev = max(leverage, 2)
        return (
            "LONG",
            new_conf,
            new_lev,
            f"LightningOverride:{symbol} ⚡ HOT {readiness}% | 1H align | C{confluence_score}/4 | ETA~{eta_minutes}m",
        )

    trend = str(getattr(state.market, "trend", "NEUTRAL") or "NEUTRAL").upper()
    st = str(getattr(state.market, "supertrend", "NEUTRAL") or "NEUTRAL").upper()
    ind_signal = str(getattr(state.indicator, "signal", "NEUTRAL") or "NEUTRAL").upper()
    direction = ""
    if trend == "BULL" and st == "UP" and ind_signal == "LONG":
        direction = "LONG"
    elif trend == "BEAR" and st == "DOWN" and ind_signal == "SHORT":
        direction = "SHORT"

    if not direction:
        return action, confidence_pct, leverage, ""

    price = float(getattr(state, "price", 0.0) or 0.0)
    confirms, _ = _directional_confirmations(
        direction, state.market, state.indicator, state.onchain, state.strategy, price
    )
    confluence_ok, confluence_score = _lightning_confluence(direction)
    if confirms < 3 or confidence_pct < 50 or not confluence_ok:
        return action, confidence_pct, leverage, ""

    new_conf = max(confidence_pct, 78)
    new_lev = max(leverage, 2)
    return (
        direction,
        new_conf,
        new_lev,
        f"LightningOverride:{symbol} ⚡ LocalAlign confirms={confirms} | C{confluence_score}/4",
    )


def _apply_eth_sniper_short_override(
    state: SharedState,
    action: str,
    confidence_pct: int,
    leverage: int,
    profile: str,
    bull_score: int,
    bear_score: int,
) -> tuple[str, int, int, str]:
    """ETH SHORT-override ved sterk bearish 4h-konfluens i flat struktur.

    "Mange lyn" i frontend finnes ikke i backend, så vi bruker en robust proxy:
    høy SHORT-bekreftelse + bearish trend/supertrend + nær motstand i flat range.
    """
    symbol = _canonical_symbol(getattr(state, "symbol", ""))
    if symbol != "ETHUSDT":
        return action, confidence_pct, leverage, ""
    if profile not in ("auto", "aggressive", "alpha"):
        return action, confidence_pct, leverage, ""

    market = state.market
    ind = state.indicator
    price = float(getattr(state, "price", 0.0) or 0.0)
    if price <= 0:
        return action, confidence_pct, leverage, ""

    support_gap = float(getattr(market, "support_gap_pct", 99.0) or 99.0)
    resistance_gap = float(getattr(market, "resistance_gap_pct", 99.0) or 99.0)
    flat_structure = support_gap <= 1.2 and resistance_gap <= 1.2
    near_resistance = resistance_gap <= 0.9

    short_confirms, _ = _directional_confirmations("SHORT", market, ind, state.onchain, state.strategy, price)
    bearish_core = (
        market.trend == "BEAR"
        and market.supertrend == "DOWN"
        and (ind.signal in ("SHORT", "NEUTRAL"))
        and float(getattr(ind, "macd_hist", 0.0) or 0.0) <= 0.0
        and bear_score >= bull_score + 2
        and short_confirms >= 5
    )

    if not (flat_structure and near_resistance and bearish_core):
        return action, confidence_pct, leverage, ""

    boosted_conf = max(confidence_pct, 84)
    boosted_lev = max(leverage, 3)
    return (
        "SHORT",
        boosted_conf,
        boosted_lev,
        f"ETHSniperShort: flat-range + nær motstand ({resistance_gap:.2f}%) | confirms={short_confirms}",
    )


def _apply_four_hour_conviction_pressure(
    state: SharedState,
    action: str,
    confidence_pct: int,
    leverage: int,
    profile: str,
) -> tuple[int, int, str]:
    if action not in ("LONG", "SHORT"):
        return confidence_pct, leverage, ""

    ind = state.indicator
    market = state.market
    news = state.news

    ema50 = float(getattr(ind, "ema50_4h", 0.0) or 0.0)
    ema200 = float(getattr(ind, "ema200_4h", 0.0) or 0.0)

    long_cross = bool(getattr(ind, "golden_cross", False) or (ema50 > 0 and ema200 > 0 and ema50 > ema200))
    short_cross = bool(getattr(ind, "death_cross", False) or (ema50 > 0 and ema200 > 0 and ema50 < ema200))

    trend_align = (
        (action == "LONG" and market.trend == "BULL" and market.supertrend == "UP")
        or (action == "SHORT" and market.trend == "BEAR" and market.supertrend == "DOWN")
    )
    cross_align = (action == "LONG" and long_cross) or (action == "SHORT" and short_cross)
    if not (trend_align and cross_align):
        return confidence_pct, leverage, ""

    confirms, _ = _directional_confirmations(action, market, ind, state.onchain, state.strategy, state.price)
    if confirms < 4:
        return confidence_pct, leverage, ""

    conf_boost = 4
    lev_boost = 1

    if confirms >= 6:
        conf_boost += 3
        # Nyhetskonfluens i samme retning gir ekstra trykk.
        sentiment = str(getattr(news, "sentiment", "NEUTRAL") or "NEUTRAL")
        if (
            (action == "LONG" and sentiment == "BULLISH")
            or (action == "SHORT" and sentiment == "BEARISH")
        ):
            lev_boost += 1

    if profile == "defensive":
        lev_boost = max(0, lev_boost - 1)

    return min(99, confidence_pct + conf_boost), leverage + lev_boost, (
        f"1HConviction: {action} confirms={confirms} cross+trend align"
    )


def _apply_mtf_chart_confluence(
    state: SharedState,
    action: str,
    confidence_pct: int,
    leverage: int,
) -> tuple[str, int, int, str]:
    """Bruk 4h/12h/1d EMA-konfluens som ekstra entry-filter."""
    if action not in ("LONG", "SHORT"):
        return action, confidence_pct, leverage, ""

    ind = state.indicator
    tf_checks = [
        ("4h", bool(getattr(ind, "golden_cross", False)), bool(getattr(ind, "death_cross", False))),
        ("12h", bool(getattr(ind, "golden_cross_12h", False)), bool(getattr(ind, "death_cross_12h", False))),
        ("1d", bool(getattr(ind, "golden_cross_1d", False)), bool(getattr(ind, "death_cross_1d", False))),
    ]

    aligned = 0
    opposed = 0
    neutral = 0
    for _, bull_tf, bear_tf in tf_checks:
        if action == "LONG":
            if bull_tf:
                aligned += 1
            elif bear_tf:
                opposed += 1
            else:
                neutral += 1
        else:
            if bear_tf:
                aligned += 1
            elif bull_tf:
                opposed += 1
            else:
                neutral += 1

    if opposed >= 2 and aligned == 0:
        return "PAUSE", 0, 1, f"MTF-gate: {action} blokkert (opposed={opposed})"

    new_conf = confidence_pct
    new_lev = leverage
    if aligned >= 2:
        new_conf = min(99, confidence_pct + 7)
        new_lev = min(6, leverage + 1)
    elif aligned == 0 and neutral >= 2:
        new_conf = max(0, confidence_pct - 8)
        new_lev = max(1, leverage - 1)

    return action, new_conf, new_lev, f"MTF-gate: aligned={aligned} opposed={opposed} neutral={neutral}"


def _apply_mtf_profit_initiation(
    state: SharedState,
    action: str,
    confidence_pct: int,
    leverage: int,
    sl_pct: float,
    tp_pct: float,
) -> tuple[int, int, float, float, str]:
    """Justerer profit-initiering ut fra 12h/1d trend-alignment.

    Full alignment gir litt mer runner-rom.
    Headwind gir tidligere gevinstsikring (strammere TP/SL) og lavere aggressivitet.
    """
    if action not in ("LONG", "SHORT"):
        return confidence_pct, leverage, sl_pct, tp_pct, ""

    ind = state.indicator
    if action == "LONG":
        aligned = int(bool(getattr(ind, "golden_cross_12h", False))) + int(bool(getattr(ind, "golden_cross_1d", False)))
        headwind = int(bool(getattr(ind, "death_cross_12h", False))) + int(bool(getattr(ind, "death_cross_1d", False)))
    else:
        aligned = int(bool(getattr(ind, "death_cross_12h", False))) + int(bool(getattr(ind, "death_cross_1d", False)))
        headwind = int(bool(getattr(ind, "golden_cross_12h", False))) + int(bool(getattr(ind, "golden_cross_1d", False)))

    new_conf = confidence_pct
    new_lev = leverage
    new_sl = float(sl_pct)
    new_tp = float(tp_pct)

    if aligned == 2 and headwind == 0:
        new_tp = round(max(new_tp, new_tp * 1.18), 1)
        return new_conf, new_lev, new_sl, new_tp, "MTF-TP: full 12h+1d align -> lar vinneren loppe"

    if headwind >= 1:
        tp_factor = 0.78 if headwind == 1 else 0.65
        sl_factor = 0.92 if headwind == 1 else 0.85
        conf_cut = 4 if headwind == 1 else 8
        lev_cut = 1

        new_tp = round(max(0.8, new_tp * tp_factor), 1)
        new_sl = round(max(0.6, new_sl * sl_factor), 1)
        new_conf = max(0, confidence_pct - conf_cut)
        new_lev = max(1, leverage - lev_cut)
        return new_conf, new_lev, new_sl, new_tp, f"MTF-TP: headwind={headwind} -> tidlig gevinstsikring"

    return new_conf, new_lev, new_sl, new_tp, ""


def _apply_asymmetric_trade_edge(
    state: SharedState,
    action: str,
    confidence_pct: int,
    leverage: int,
    sl_pct: float,
    tp_pct: float,
    profile: str,
) -> tuple[int, int, float, float, str]:
    """Favoriser asymmetriske setups (hoy reward/risk) uten a bryte guardrails."""
    if action not in ("LONG", "SHORT"):
        return confidence_pct, leverage, sl_pct, tp_pct, ""

    market = state.market
    ind_signal = str(getattr(state.indicator, "signal", "NEUTRAL") or "NEUTRAL").upper()
    if ind_signal in ("LONG", "SHORT") and ind_signal != action:
        return confidence_pct, leverage, sl_pct, tp_pct, ""

    support_gap = float(getattr(market, "support_gap_pct", 99.0) or 99.0)
    resistance_gap = float(getattr(market, "resistance_gap_pct", 99.0) or 99.0)

    if action == "LONG":
        risk_gap = support_gap if 0.0 < support_gap <= 8.0 else float(sl_pct)
        reward_gap = resistance_gap if 0.0 < resistance_gap <= 14.0 else float(tp_pct)
    else:
        risk_gap = resistance_gap if 0.0 < resistance_gap <= 8.0 else float(sl_pct)
        reward_gap = support_gap if 0.0 < support_gap <= 14.0 else float(tp_pct)

    risk_gap = max(0.5, float(risk_gap))
    reward_gap = max(0.8, float(reward_gap))
    rr = reward_gap / risk_gap
    if rr < 1.9:
        return confidence_pct, leverage, sl_pct, tp_pct, ""

    confirms, _ = _directional_confirmations(action, market, state.indicator, state.onchain, state.strategy, state.price)
    if confirms < 4:
        return confidence_pct, leverage, sl_pct, tp_pct, ""

    conf_boost = 2
    lev_boost = 0
    if rr >= 2.2:
        conf_boost += 2
        lev_boost += 1
    if rr >= 2.8:
        conf_boost += 2
        lev_boost += 1

    if profile == "defensive":
        lev_boost = max(0, lev_boost - 1)

    # Utnytt asymmetri: strammere risiko og litt mer upside i gode setups.
    new_sl = round(max(0.8, float(sl_pct) * (0.90 if rr >= 2.8 else 0.95)), 1)
    rr_tp_cap = round(max(float(tp_pct), reward_gap * 0.95), 1)
    new_tp = round(max(float(tp_pct), min(rr_tp_cap, float(tp_pct) * (1.45 if rr >= 2.8 else 1.25))), 1)

    return min(99, confidence_pct + conf_boost), leverage + lev_boost, new_sl, new_tp, (
        f"AsymEdge:{action} RR~{rr:.2f} (reward={reward_gap:.2f}% risk={risk_gap:.2f}% confirms={confirms})"
    )

def _telegram(msg: str) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "")
    if not token or not chat_id: return
    try:
        requests.get(
            f"https://api.telegram.org/bot{token}/sendMessage",
            params={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"},
            timeout=5,
        )
    except: pass


def _strategy_confidence_multiplier(strategy) -> tuple[float, list[str]]:
    multiplier = 1.0
    penalties: list[str] = []

    strat_conf = max(0, min(int(getattr(strategy, "confidence", 0) or 0), 100))
    regime = getattr(strategy, "regime", "unknown")
    edge = getattr(strategy, "edge", "none")
    tactic = getattr(strategy, "tactic", "WAIT")

    if strat_conf < 40:
        multiplier *= 0.70
        penalties.append(f"StrategConf={strat_conf}%")
    if regime == "ranging":
        multiplier *= 0.60
        penalties.append("Strateg:Ranging")
    if edge == "none":
        multiplier *= 0.70
        penalties.append("Strateg:Edge=None")
    if tactic == "WAIT":
        multiplier *= 0.60
        penalties.append("Strateg:Tactic=WAIT")

    return multiplier, penalties


def _brain_multiplier(regime: str, edge: str, tactic: str) -> tuple[float, list[str]]:
    """Les brain.json og juster confidence basert på historisk win rate for dette setuppet."""
    brain_path = Path(__file__).parent / "brain.json"
    if not brain_path.exists():
        return 1.0, []
    try:
        brain: dict = json.loads(brain_path.read_text(encoding="utf-8"))
    except Exception:
        return 1.0, []
    key = f"{regime}|{edge}|{tactic}"
    entry = brain.get(key)
    if not entry:
        return 1.0, []
    wins = int(entry.get("wins", 0))
    losses = int(entry.get("losses", 0))
    total = wins + losses
    if total < 3:
        return 1.0, []   # For lite data – ikke juster
    wr = wins / total * 100
    # Hard-blokkering: 0% WR etter kun 3 trades er nok bevis
    if total >= 3 and wr == 0:
        return 0.0, [f"Brain:BLOCKED(0%WR/{total}trades)"]
    # Hard-blokkering: vedvarende taper med nok data (fanger accumulation|none|LONG @37%)
    if total >= 10 and wr <= 40:
        return 0.0, [f"Brain:BLOCKED(WR={wr:.0f}%/{total}trades)"]
    # Eksisterende blokkering for tidlige tapere
    if total >= 5 and wr <= 30:
        return 0.0, [f"Brain:BLOCKED(WR={wr:.0f}%↓)"]
    # Sterk boost for velprøvde vinnere (liquidity_hunt@82% WR skal prioriteres hardt)
    if wr >= 75 and total >= 5:
        return 1.5, [f"Brain:ELITE(WR={wr:.0f}%/{total}trades)↑↑"]
    if wr >= 60:
        return 1.2, [f"Brain:WR={wr:.0f}%↑"]
    if wr <= 35:
        return 0.75, [f"Brain:WR={wr:.0f}%↓"]
    if wr <= 40:
        return 0.65, [f"Brain:WR={wr:.0f}%↓"]
    return 1.0, []


def _brain_setup_stats(regime: str, edge: str, action: str) -> dict | None:
    """Hent historikk for konkret setup fra brain.json."""
    brain_path = Path(__file__).parent / "brain.json"
    if not brain_path.exists():
        return None
    try:
        brain: dict = json.loads(brain_path.read_text(encoding="utf-8"))
    except Exception:
        return None

    key = f"{regime}|{edge}|{action}"
    entry = brain.get(key)
    if not entry:
        return None

    wins = int(entry.get("wins", 0))
    losses = int(entry.get("losses", 0))
    total = wins + losses
    if total <= 0:
        return None
    wr = wins / total * 100
    pnl = float(entry.get("total_pnl", 0.0) or 0.0)
    return {"key": key, "wr": wr, "total": total, "pnl": pnl}


def _adaptive_degen_adjustment(
    state: SharedState,
    action: str,
    confidence_pct: int,
    leverage: int,
    profile: str,
) -> tuple[str, int, int, str]:
    """Adaptive degen: strup tapere, press vinnere basert pa live setup-historikk."""
    if action not in ("LONG", "SHORT"):
        return action, confidence_pct, leverage, ""

    regime = getattr(state.strategy, "regime", "unknown")
    edge = getattr(state.strategy, "edge", "none")
    stats = _brain_setup_stats(regime, edge, action)
    if not stats:
        return action, confidence_pct, leverage, ""

    wr = float(stats["wr"])
    total = int(stats["total"])
    pnl = float(stats["pnl"])
    key = str(stats["key"])

    # Data-driven hard blocks pa vedvarende tapende setups.
    if total >= 4 and pnl <= -3.0:
        # Alpha: gi sjelden trend-long en siste sjanse ved ekstremt sterk konfluens.
        if (
            profile == "alpha"
            and action == "LONG"
            and confidence_pct >= 82
            and state.market.supertrend == "UP"
            and state.market.trend in ("BULL", "NEUTRAL")
        ):
            softened_conf = max(60, confidence_pct - 6)
            softened_lev = max(1, leverage - 1)
            return action, softened_conf, softened_lev, (
                f"AdaptiveDegen: SOFT-BLOCK {key} (trend-long override, PnL {pnl:.2f})"
            )
        return "PAUSE", 0, 1, f"AdaptiveDegen: BLOCK {key} (tidlig PnL-stop {pnl:.2f})"
    if total >= 3 and wr == 0:
        return "PAUSE", 0, 1, f"AdaptiveDegen: BLOCK {key} (0% WR/{total})"
    if total >= 8 and (wr < 35 or pnl <= -1.0):
        return "PAUSE", 0, 1, f"AdaptiveDegen: BLOCK {key} (WR={wr:.0f}%, PnL={pnl:.2f})"
    if total >= 15 and (wr < 45 or pnl <= 0):
        return "PAUSE", 0, 1, f"AdaptiveDegen: BLOCK {key} (stor sample, negativ edge)"

    # Tidlig læring: demp risiko før full blokkering når setup begynner å vise svak edge.
    if total >= 4 and wr < 50 and pnl < 0:
        damped_conf = max(0, confidence_pct - 12)
        damped_lev = max(1, leverage - 1)
        return action, damped_conf, damped_lev, (
            f"AdaptiveDegen: THROTTLE {key} (WR={wr:.0f}%, PnL={pnl:.2f})"
        )

    # Unnga mot-trend shorts i sterk bull med mindre setup faktisk beviser edge.
    if (
        profile == "alpha"
        and action == "SHORT"
        and state.market.trend == "BULL"
        and state.market.supertrend == "UP"
        and (total < 8 or wr < 55 or pnl <= 0)
    ):
        return "PAUSE", min(confidence_pct, 25), 1, "AdaptiveDegen: blokker mot-trend SHORT i bull-regime"

    # Aggressivt pa dokumenterte vinnere.
    if pnl > 0 and wr >= 60 and total >= 10:
        boosted_conf = min(99, confidence_pct + 8)
        boosted_lev = leverage + 1
        return action, boosted_conf, boosted_lev, f"AdaptiveDegen: BOOST {key} (WR={wr:.0f}%, n={total})"

    if pnl > 0 and wr >= 55 and total >= 5:
        boosted_conf = min(96, confidence_pct + 4)
        return action, boosted_conf, leverage, f"AdaptiveDegen: lett boost {key}"

    return action, confidence_pct, leverage, ""


def _recent_loss_streak(state: SharedState, max_lookback: int = 6) -> int:
    """Antall nylige tap pa rad basert pa siste lukkede trades."""
    with state._lock:
        history = list(getattr(state.performance, "trade_history", []))

    closed = [
        t for t in history
        if t.get("pnl") is not None and "Close" in str(t.get("type", ""))
    ]
    if not closed:
        return 0

    streak = 0
    for trade in closed[:max_lookback]:
        pnl = float(trade.get("pnl", 0.0) or 0.0)
        if abs(pnl) < 1.0:
            # Mikro-PnL ignoreres helt i streak-vurdering.
            continue
        if pnl < 0:
            streak += 1
        else:
            break
    return streak


def _apply_loss_streak_throttle(
    state: SharedState,
    action: str,
    confidence_pct: int,
    leverage: int,
    profile: str,
) -> tuple[str, int, int, str]:
    """Demp risiko etter flere tap pa rad uten aa deaktivere degen-modus helt."""
    if action not in ("LONG", "SHORT"):
        return action, confidence_pct, leverage, ""

    streak = _recent_loss_streak(state)
    # Alpha: behold convex payoff. Ikke pause tidlig, bare lett risikodemping ved lang tapstreak.
    if profile == "alpha":
        if streak >= 5:
            return action, min(confidence_pct, 72), max(1, leverage - 1), f"LossThrottle(alpha): {streak} tap pa rad -> lett demping"
        return action, confidence_pct, leverage, ""

    if streak >= 3:
        return "PAUSE", min(confidence_pct, 35), 1, f"LossThrottle: {streak} tap pa rad -> 30m cooldown"
    if streak == 2:
        return action, min(confidence_pct, 75), max(1, leverage - 1), "LossThrottle: 2 tap pa rad -> reduserer risiko"
    return action, confidence_pct, leverage, ""


def _cap_news_long_confidence(state: SharedState, action: str, confidence_pct: int) -> tuple[int, str]:
    """Capper news-drevet LONG-confidence nar intern teknisk bekreftelse er svak."""
    if action != "LONG":
        return confidence_pct, ""

    news = state.news
    if not (getattr(news, "breaking", False) and getattr(news, "sentiment", "NEUTRAL") == "BULLISH"):
        return confidence_pct, ""

    ind = state.indicator
    strategy = state.strategy
    price = float(getattr(state, "price", 0.0) or 0.0)

    strong_internal = (
        ind.macd_hist > 0
        and ind.obv_trend == "UP"
        and price > 0
        and price >= ind.vwap
        and getattr(strategy, "mtf_aligned", False)
    )
    if strong_internal:
        return confidence_pct, ""

    # Alpha: behold aggressivitet, men unnga helt blind news-jakt.
    profile = load_config().get("profile", "auto")
    cap_level = 92
    if profile != "alpha":
        cap_level = 85

    capped = min(confidence_pct, cap_level)
    if capped < confidence_pct:
        return capped, f"NewsCap: LONG conf cap {cap_level} (mangler full intern bekreftelse)"
    return confidence_pct, ""


def _apply_data_freshness_guard(
    state: SharedState,
    action: str,
    confidence_pct: int,
    leverage: int,
) -> tuple[str, int, int, str]:
    """Stopp nye retningsentries hvis market/onchain-data er for gammel."""
    now = time.time()
    market_updated = float(getattr(state.market, "updated", 0.0) or 0.0)
    onchain_updated = float(getattr(state.onchain, "updated", 0.0) or 0.0)

    # Terskler holdes romslige for ikke å kvele beastmode i normal drift.
    market_max_age = max(60, int(os.getenv("MARKET_STALE_MAX_SECONDS", "210") or 210))
    onchain_max_age = max(60, int(os.getenv("ONCHAIN_STALE_MAX_SECONDS", "240") or 240))

    market_age = (now - market_updated) if market_updated > 0 else 9999.0
    onchain_age = (now - onchain_updated) if onchain_updated > 0 else 9999.0

    if action not in ("LONG", "SHORT"):
        return action, confidence_pct, leverage, ""

    stale_parts: list[str] = []
    if market_age > market_max_age:
        stale_parts.append(f"market_age={market_age:.0f}s>{market_max_age}s")
    if onchain_age > onchain_max_age:
        stale_parts.append(f"onchain_age={onchain_age:.0f}s>{onchain_max_age}s")

    if not stale_parts:
        return action, confidence_pct, leverage, ""

    reason = "DataFreshnessGuard: " + ", ".join(stale_parts)
    return "PAUSE", min(confidence_pct, 20), 1, reason


def _regime_filter_4h(state: SharedState) -> tuple[bool, str, str]:
    """Harde regimekrav for 1h intraday-struktur.

    Returnerer (ok, block_reason, funding_flag_reason).
    funding_flag_reason er soft-varsel som kan brukes til å dempe leverage.
    """
    market = state.market
    onchain = state.onchain

    atr_now = float(getattr(market, "atr", 0.0) or 0.0)
    atr_ma50 = float(getattr(market, "atr_ma50_4h", 0.0) or 0.0)
    if atr_now <= 0 or atr_ma50 <= 0:
        return False, "RegimeFilter: mangler ATR-baseline (1h)", ""
    if atr_now <= atr_ma50:
        # Kontrollert near-miss-override: tillat entries litt tidligere i alpha/aggressive
        # når vi er tett på baseline og markedet allerede viser trendretning.
        profile = str(load_config().get("profile", "auto") or "auto").lower()
        atr_ratio = (atr_now / atr_ma50) if atr_ma50 > 0 else 0.0
        trend = str(getattr(market, "trend", "") or "").upper()
        supertrend = str(getattr(market, "supertrend", "") or "").upper()
        if profile in ("alpha", "aggressive") and atr_ratio >= 0.75 and (
            (trend in ("BULL", "NEUTRAL") and supertrend == "UP")
            or (trend in ("BEAR", "NEUTRAL") and supertrend == "DOWN")
        ):
            return True, "", f"RegimeNearMiss: ATR/MA50 {atr_ratio:.2f} ({profile})"
        return False, f"RegimeFilter: ATR {atr_now:.2f} <= MA50 {atr_ma50:.2f}", ""

    btc_dom_chg_24h = abs(float(getattr(market, "btc_dominance_change24", 0.0) or 0.0))
    if btc_dom_chg_24h >= 1.5:
        return False, f"RegimeFilter: |ΔBTC.D 24h| {btc_dom_chg_24h:.2f}pp >= 1.5pp", ""

    funding_rate = abs(float(getattr(onchain, "funding_rate", 0.0) or 0.0))
    if funding_rate >= 0.0005:  # 0.05% per 8h
        return True, "", f"FundingFlag: |funding| {funding_rate*100:.3f}% >= 0.05%"

    return True, "", ""


def _apply_social_impulse_controls(
    state: SharedState,
    action: str,
    confidence_pct: int,
    leverage: int,
) -> tuple[str, int, int, str]:
    news = state.news
    if action not in ("LONG", "SHORT"):
        return action, confidence_pct, leverage, ""
    if not bool(getattr(news, "social_impulse_active", False)):
        return action, confidence_pct, leverage, ""

    social_sent = str(getattr(news, "social_sentiment", "NEUTRAL") or "NEUTRAL")
    social_conf = int(getattr(news, "social_confidence", 0) or 0)
    social_cap = max(1, int(getattr(news, "social_leverage_cap", 2) or 2))
    social_source = str(getattr(news, "social_source", "SoMe") or "SoMe")

    if social_conf < 55 or social_sent == "NEUTRAL":
        applied_lev = min(leverage, social_cap)
        if applied_lev < leverage:
            return action, confidence_pct, applied_lev, f"SoMe-cap: {applied_lev}x ({social_source})"
        return action, confidence_pct, leverage, ""

    aligned = (action == "LONG" and social_sent == "BULLISH") or (action == "SHORT" and social_sent == "BEARISH")
    opposed = (action == "LONG" and social_sent == "BEARISH") or (action == "SHORT" and social_sent == "BULLISH")

    if opposed and social_conf >= 65:
        return "PAUSE", min(confidence_pct, 45), 1, f"SoMe-guard: blokkert mot {social_sent} ({social_conf}% {social_source})"

    applied_lev = min(leverage, social_cap)
    if aligned:
        boost = min(8, max(2, (social_conf - 50) // 8))
        boosted_conf = min(96, confidence_pct + boost)
        return action, boosted_conf, applied_lev, f"SoMe-impuls: {social_sent} {social_conf}% ({social_source})"

    if applied_lev < leverage:
        return action, confidence_pct, applied_lev, f"SoMe-cap: {applied_lev}x ({social_source})"
    return action, confidence_pct, leverage, ""


def _apply_event_confluence_controls(
    state: SharedState,
    action: str,
    confidence_pct: int,
    leverage: int,
) -> tuple[str, int, int, str]:
    """Polymarket + Trump/SoMe-konfluens skal telle tungt, men med risikokontroll."""
    if action not in ("LONG", "SHORT"):
        return action, confidence_pct, leverage, ""

    news = state.news
    poly_bias = str(getattr(news, "polymarket_bias", "NEUTRAL") or "NEUTRAL")
    poly_conf = int(getattr(news, "polymarket_confidence", 0) or 0)
    social_active = bool(getattr(news, "social_impulse_active", False))
    social_sent = str(getattr(news, "social_sentiment", "NEUTRAL") or "NEUTRAL")
    social_conf = int(getattr(news, "social_confidence", 0) or 0)
    social_source = str(getattr(news, "social_source", "") or "")
    social_headline = str(getattr(news, "social_headline", "") or "")

    social_text = f"{social_source} {social_headline}".lower()
    trump_event = social_active and any(k in social_text for k in ("trump", "truth social", "truthsocial", "@realdonaldtrump"))

    same_bull = poly_bias == "BULLISH" and social_sent == "BULLISH"
    same_bear = poly_bias == "BEARISH" and social_sent == "BEARISH"
    has_confluence = social_active and poly_conf >= 65 and social_conf >= 60 and (same_bull or same_bear)

    event_side = ""
    event_strength = 0
    if has_confluence:
        event_side = "LONG" if same_bull else "SHORT"
        event_strength = int((poly_conf + social_conf) / 2)
        if trump_event:
            event_strength = min(95, event_strength + 6)
    elif poly_conf >= 78 and poly_bias in ("BULLISH", "BEARISH"):
        event_side = "LONG" if poly_bias == "BULLISH" else "SHORT"
        event_strength = poly_conf

    if not event_side:
        return action, confidence_pct, leverage, ""

    if action != event_side and event_strength >= 78:
        return "PAUSE", min(confidence_pct, 42), 1, f"EventConfluence: blokkerer mot {event_side} ({event_strength}%)"

    if action == event_side:
        if has_confluence:
            boost = 6 if event_strength < 80 else 9
            if trump_event:
                boost += 2
        else:
            boost = 4
        boosted_conf = min(98, confidence_pct + boost)
        boosted_lev = leverage + (1 if event_strength >= 80 else 0)
        tag = "Trump+Polymarket" if (has_confluence and trump_event) else "Polymarket+SoMe" if has_confluence else "Polymarket"
        return action, boosted_conf, boosted_lev, f"EventConfluence: {tag} {event_side} {event_strength}%"

    return action, confidence_pct, leverage, ""


def _directional_confirmations(side: str, market, ind, onchain, strategy, price: float) -> tuple[int, list[str]]:
    confirmations: list[str] = []
    support = float(getattr(market, "support_4h", 0.0) or 0.0)
    resistance = float(getattr(market, "resistance_4h", 0.0) or 0.0)
    atr = float(getattr(market, "atr", 0.0) or 0.0)
    sr_buffer_pct = max(0.6, min(1.8, (atr / price * 100 * 1.2) if price > 0 and atr > 0 else 0.9))

    if side == "LONG":
        if ind.signal == "LONG":
            confirmations.append("Ind:LONG")
        if market.supertrend == "UP":
            confirmations.append("ST:UP")
        if market.trend == "BULL":
            confirmations.append("Trend:BULL")
        if ind.macd_hist > 0:
            confirmations.append("MACD:+")
        if ind.obv_trend == "UP" and price >= ind.vwap:
            confirmations.append("OBV/VWAP:+")
        if onchain.signal == "BULLISH" or onchain.funding_zscore < -1.5:
            confirmations.append("Onchain:BULL")
        if support > 0 and support <= price <= support * (1 + sr_buffer_pct / 100):
            confirmations.append("SR:NearSupport")
        if resistance > 0 and price >= resistance * 0.998:
            confirmations.append("SR:BreakRes")
        if getattr(strategy, "tactic", "WAIT") in ("LONG", "SCALP_LONG"):
            confirmations.append("Strateg:Tactic=LONG")
        if getattr(strategy, "mtf_aligned", False) and getattr(strategy, "tactic", "WAIT") in ("LONG", "SCALP_LONG"):
            confirmations.append("Strateg:MTF")
    else:
        if ind.signal == "SHORT":
            confirmations.append("Ind:SHORT")
        if market.supertrend == "DOWN":
            confirmations.append("ST:DOWN")
        if market.trend == "BEAR":
            confirmations.append("Trend:BEAR")
        if ind.macd_hist < 0:
            confirmations.append("MACD:-")
        if ind.obv_trend == "DOWN" and price <= ind.vwap:
            confirmations.append("OBV/VWAP:-")
        if onchain.signal == "BEARISH" or onchain.funding_zscore > 1.5:
            confirmations.append("Onchain:BEAR")
        if resistance > 0 and resistance * (1 - sr_buffer_pct / 100) <= price <= resistance:
            confirmations.append("SR:NearRes")
        if support > 0 and price <= support * 1.002:
            confirmations.append("SR:BreakSup")
        if getattr(strategy, "tactic", "WAIT") in ("SHORT", "SCALP_SHORT"):
            confirmations.append("Strateg:Tactic=SHORT")
        if getattr(strategy, "mtf_aligned", False) and getattr(strategy, "tactic", "WAIT") in ("SHORT", "SCALP_SHORT"):
            confirmations.append("Strateg:MTF")

    return len(confirmations), confirmations


def _decision_thresholds(profile: str) -> dict[str, float]:
    if profile == "alpha":
        # Alpha sniper-modus: hold aggressiv execution, men krev tydelig edge.
        return {
            "min_directional_conf": 48,
            "min_long_confirms": 2,
            "min_short_confirms": 2,
            "min_winner_score": 4,
            "min_net_margin": 1,
            "strategy_block_conf": 46,
            "adx_ranging_threshold": 15,  # was 20 — mer tolerant for ranging
            "bull_wait_rsi": 68,           # was 58 — kjøp tidligere i rally
            "bear_wait_rsi": 32,           # was 44
            "squeeze_wait_minutes": 1,     # was 2
        }
    if profile == "aggressive":
        return {
            "min_directional_conf": 52,
            "min_long_confirms": 1,
            "min_short_confirms": 1,
            "min_winner_score": 4,
            "min_net_margin": 1,
            "strategy_block_conf": 52,
            "adx_ranging_threshold": 12,
            "bull_wait_rsi": 62,
            "bear_wait_rsi": 38,
            "squeeze_wait_minutes": 1,
        }
    return {
        "min_directional_conf": 70,
        "min_long_confirms": 2,
        "min_short_confirms": 3,
        "min_winner_score": 6,
        "min_net_margin": 4,
        "strategy_block_conf": 70,
        "adx_ranging_threshold": 20,
        "bull_wait_rsi": 45,
        "bear_wait_rsi": 55,
        "squeeze_wait_minutes": 12,
    }


def _breaking_bear_requires_hard_block(news, symbol: str) -> bool:
    headline = str(getattr(news, "headline", "") or "").lower()
    source = str(getattr(news, "source", "") or "").lower()
    text = f"{source} {headline}"

    macro_terms = (
        "fed", "fomc", "powell", "cpi", "inflation", "tariff", "recession",
        "treasury", "rate hike", "rates", "sec", "etf", "war", "missile",
        "iran", "israel", "china", "default",
    )
    systemic_entities = (
        "binance", "coinbase", "bybit", "kraken", "okx", "tether", "usdc",
        "blackrock", "microstrategy", "strategy",
    )
    severe_terms = (
        "hack", "hacked", "exploit", "lawsuit", "ban", "bankruptcy", "collapse",
        "liquidation", "frozen", "insolvency", "depeg",
    )
    symbol_terms = {
        "BTCUSDT": ("bitcoin", "btc"),
        "ETHUSDT": ("ethereum", "eth"),
        "SOLUSDT": ("solana", "sol"),
    }.get(symbol, (symbol.replace("USDT", "").lower(),))

    if any(term in text for term in macro_terms):
        return True
    if any(term in text for term in symbol_terms):
        return True
    if any(term in text for term in systemic_entities) and any(term in text for term in severe_terms):
        return True
    return False


def _max_allowed_leverage(state: SharedState, action: str, confidence_pct: int) -> int:
    """Immutable leverage-tak for liten konto: normalt 2x, men 3x ved sterk 4h-konfluens."""
    if action in ("LONG", "SHORT"):
        symbol = _canonical_symbol(getattr(state, "symbol", ""))
        ind = state.indicator
        market = state.market
        ema50 = float(getattr(ind, "ema50_4h", 0.0) or 0.0)
        ema200 = float(getattr(ind, "ema200_4h", 0.0) or 0.0)
        long_cross = bool(getattr(ind, "golden_cross", False) or (ema50 > 0 and ema200 > 0 and ema50 > ema200))
        short_cross = bool(getattr(ind, "death_cross", False) or (ema50 > 0 and ema200 > 0 and ema50 < ema200))
        cross_align = (action == "LONG" and long_cross) or (action == "SHORT" and short_cross)
        trend_align = (
            (action == "LONG" and market.trend == "BULL" and market.supertrend == "UP")
            or (action == "SHORT" and market.trend == "BEAR" and market.supertrend == "DOWN")
        )
        if symbol == "ETHUSDT" and action == "SHORT" and confidence_pct >= 84 and trend_align:
            return 3
        if symbol in SNIPER_PRIORITY_SYMBOLS and confidence_pct >= 82:
            return 3
        if confidence_pct >= 88 and cross_align and trend_align:
            return 3
        return 2
    return 1


def _trend_follow_override(state: SharedState, confidence_pct: int, bull_score: int, bear_score: int) -> tuple[bool, int, str]:
    market = state.market
    ind = state.indicator
    news = state.news
    strategy = state.strategy

    try:
        from runtime_config import load_config as _lc2
        _tf_profile = _lc2().get("profile", "auto")
    except Exception:
        _tf_profile = "auto"

    # Alpha degen: trend follow uten Polymarket-krav (inspirert av Freqtrade ROI-table)
    if _tf_profile == "alpha":
        bullish_bias_alpha = (
            market.trend == "BULL"
            and market.supertrend == "UP"
            and ind.rsi <= 68
            and ind.signal in ("LONG", "NEUTRAL")
            and bull_score >= bear_score
        )
        if bullish_bias_alpha:
            leverage = 3 if confidence_pct >= 55 else 2
            reason = (
                f"Alpha trend-follow: BULL/ST UP, RSI={ind.rsi:.0f}, bull={bull_score}v{bear_score} – ingen Polymarket-krav"
            )
            return True, leverage, reason
        return False, 1, ""

    bullish_bias = (
        market.trend == "BULL"
        and market.supertrend == "UP"
        and market.btc_trend == "BULL"
        and ind.rsi <= 62
        and ind.signal in ("LONG", "NEUTRAL")
        and getattr(strategy, "tactic", "WAIT") in ("LONG", "SCALP_LONG", "WAIT")
        and getattr(news, "polymarket_bias", "NEUTRAL") == "BULLISH"
        and int(getattr(news, "polymarket_confidence", 0) or 0) >= 65
        and bull_score >= bear_score + 1
    )
    if bullish_bias:
        leverage = 2 if confidence_pct < 75 else 3
        reason = (
            f"Trend follow override: BULL/ST UP/BTC BULL + Polymarket {getattr(news, 'polymarket_confidence', 0)}% "
            f"selv om edge er svak akkurat nå"
        )
        return True, leverage, reason
    return False, 1, ""


def _bad_market_short_override(state: SharedState, confidence_pct: int, bear_score: int, bull_score: int) -> tuple[bool, int, str]:
    market = state.market
    ind = state.indicator
    onchain = state.onchain
    news = state.news
    strategy = state.strategy
    price = state.price

    bearish_event = (
        (getattr(news, "breaking", False) and getattr(news, "sentiment", "NEUTRAL") == "BEARISH")
        or (
            getattr(news, "polymarket_bias", "NEUTRAL") == "BEARISH"
            and int(getattr(news, "polymarket_confidence", 0) or 0) >= 80
        )
    )
    sell_pressure = (
        getattr(ind, "obv_trend", "NEUTRAL") == "DOWN"
        or getattr(ind, "cvd_trend", "NEUTRAL") == "DOWN"
        or getattr(ind, "cvd_divergence", "NONE") == "BEAR_DIV"
        or getattr(strategy, "ob_imbalance", "NEUTRAL") == "SELL_HEAVY"
        or getattr(strategy, "wall_side", "NONE") == "SELL_WALL"
    )
    bearish_structure = (
        market.adx < 22
        and (ind.signal == "SHORT" or getattr(ind, "ema_5m_bias", "NEUTRAL") == "BEAR")
        and ind.macd_hist < 0
        and sell_pressure
        and ind.rsi <= 48
        and price <= ind.vwap * 1.001
        and (getattr(onchain, "funding_zscore", 0.0) > 0.8 or getattr(onchain, "signal", "NEUTRAL") == "BEARISH")
        and bear_score >= max(5, bull_score)
        and bearish_event
    )
    if bearish_structure:
        leverage = 1 if confidence_pct < 68 else 2
        reason = (
            f"Dårlig-marked SHORT override: bearish sentiment + salgspress + svak intradag "
            f"({bear_score}v{bull_score})"
        )
        return True, leverage, reason
    return False, 1, ""


def _apply_devils_advocate_gate(
    state: SharedState,
    action: str,
    confidence_pct: int,
    leverage: int,
    bull_score: int,
    bear_score: int,
    config: dict,
) -> tuple[str, int, int, str]:
    """Kritisk motstemme: demper risiko, hardblokkerer kun ved ekstreme svakheter."""
    if not bool(config.get("devils_advocate_enabled", True)):
        return action, confidence_pct, leverage, ""
    if action not in ("LONG", "SHORT"):
        return action, confidence_pct, leverage, ""

    strictness = max(1, min(3, int(config.get("devils_advocate_strictness", 2) or 2)))
    market = state.market
    ind = state.indicator
    onchain = state.onchain
    strategy = state.strategy

    directional_confirms, _ = _directional_confirmations(action, market, ind, onchain, strategy, state.price)
    opposite_side = "SHORT" if action == "LONG" else "LONG"
    opposite_confirms, _ = _directional_confirmations(opposite_side, market, ind, onchain, strategy, state.price)

    score_margin = abs(bull_score - bear_score)
    min_conf = 58 + (strictness * 4)  # 62/66/70
    min_margin = 2 + strictness       # 3/4/5
    min_confirms = 3 + strictness     # 4/5/6
    max_opposite = max(0, 4 - strictness)  # 3/2/1

    hard_fail_count = 0
    soft_labels: list[str] = []

    if confidence_pct < min_conf:
        hard_fail_count += 1
        soft_labels.append(f"conf<{min_conf}")

    if score_margin < min_margin:
        hard_fail_count += 1
        soft_labels.append(f"margin<{min_margin}")

    if directional_confirms < min_confirms:
        hard_fail_count += 1
        soft_labels.append(f"confirms<{min_confirms}")

    if opposite_confirms > max_opposite:
        hard_fail_count += 1
        soft_labels.append(f"opp>{max_opposite}")

    trend_conflict = (
        (action == "LONG" and market.trend == "BEAR" and market.supertrend == "DOWN")
        or (action == "SHORT" and market.trend == "BULL" and market.supertrend == "UP")
    )
    if trend_conflict and strictness >= 2:
        hard_fail_count += 1
        soft_labels.append("trend_conflict")

    # Hard block kun i ekstremtilfeller pa strengeste niva.
    if strictness == 3 and hard_fail_count >= 3:
        return "PAUSE", min(confidence_pct, 42), 1, (
            f"DevilsAdvocate: HARD-BLOCK ({action}) {'/'.join(soft_labels)}"
        )

    # Soft-mode: behold trade, men demp confidence/gir ved svake signaler.
    if hard_fail_count > 0:
        conf_cut = min(14, hard_fail_count * (3 + strictness))
        lev_cut = 1 if hard_fail_count >= 1 else 0
        return (
            action,
            max(35, confidence_pct - conf_cut),
            max(1, leverage - lev_cut),
            f"DevilsAdvocate: risk-damp ({'/'.join(soft_labels)})",
        )

    # Kritiker kan fortsatt dempe gir ved borderline tilfeller.
    if strictness == 3 and confidence_pct < 75:
        return action, confidence_pct, max(1, leverage - 1), "DevilsAdvocate: strammer risiko (strict=3)"

    return action, confidence_pct, leverage, ""


def _hard_block_losing_long_setup(state: SharedState) -> tuple[bool, str]:
    market = state.market
    news = state.news
    strategy = state.strategy

    breakout_long_chop = (
        getattr(strategy, "regime", "unknown") == "accumulation"
        and getattr(strategy, "edge", "none") == "breakout"
        and getattr(strategy, "tactic", "WAIT") in ("LONG", "SCALP_LONG")
        and market.adx < 23
    )
    bearish_backdrop = (
        getattr(news, "sentiment", "NEUTRAL") == "BEARISH"
        or getattr(news, "polymarket_bias", "NEUTRAL") == "BEARISH"
    )
    if breakout_long_chop and bearish_backdrop:
        return True, "Veileder: Blokkerer breakout-LONG i accumulation mot bearish sentiment."
    if breakout_long_chop:
        return True, "Veileder: Blokkerer accumulation|breakout|LONG i svak trend (0% WR historisk)."
    return False, ""


def _sideways_reversion_override(state: SharedState, bull_score: int, bear_score: int) -> tuple[bool, str, int, str]:
    market = state.market
    ind = state.indicator
    news = state.news
    price = state.price

    if market.adx >= 18.5:
        return False, "PAUSE", 1, ""

    bearish_backdrop = (
        getattr(news, "sentiment", "NEUTRAL") == "BEARISH"
        or getattr(news, "polymarket_bias", "NEUTRAL") == "BEARISH"
    )
    bullish_backdrop = (
        getattr(news, "sentiment", "NEUTRAL") == "BULLISH"
        or getattr(news, "polymarket_bias", "NEUTRAL") == "BULLISH"
    )

    long_reversion = (
        market.trend == "BULL"
        and market.supertrend == "UP"
        and ind.rsi <= 38
        and ind.stoch_k <= 35
        and price <= ind.vwap * 0.996
        and ind.signal in ("LONG", "NEUTRAL", "SHORT")
        and not bearish_backdrop
        and bull_score >= max(5, bear_score)
    )
    if long_reversion:
        return True, "LONG", 1, "Sideveis-reversering LONG: lav ADX, oversolgt og under VWAP"

    short_reversion = (
        ind.rsi >= 62
        and ind.stoch_k >= 75
        and price >= ind.vwap * 1.004
        and ind.signal in ("SHORT", "NEUTRAL")
        and bearish_backdrop
        and bear_score >= max(5, bull_score)
    )
    if short_reversion:
        return True, "SHORT", 1, "Sideveis-reversering SHORT: lav ADX, overkjopt og over VWAP"

    if bullish_backdrop and market.trend == "BULL" and ind.rsi <= 35 and price <= ind.vwap * 0.994 and bull_score >= bear_score:
        return True, "LONG", 1, "Sideveis dip-buy LONG: bullish makrobias i lav ADX"

    return False, "PAUSE", 1, ""


def _regime_confidence_multiplier(regime_label: str, action: str) -> tuple[float, str]:
    """
    Bruk HMM-regime til å justere confidence:
    - Bull Run + LONG → boost
    - Bear Market + SHORT → boost
    - Upassende setup → damp
    """
    if not regime_label or regime_label == "Neutral":
        return 1.0, ""
    
    multiplier = 1.0
    reason = ""
    
    if regime_label == "Bull Run":
        if action == "LONG":
            multiplier = 1.15
            reason = "Regime↑(Bull+LONG)"
        elif action == "SHORT":
            multiplier = 0.70
            reason = "Regime↓(Bull+SHORT)"
    elif regime_label == "High Vol Crash":
        if action == "SHORT":
            multiplier = 1.15
            reason = "Regime↑(Crash+SHORT)"
        elif action == "LONG":
            multiplier = 0.75
            reason = "Regime↓(Crash+LONG)"
    elif regime_label == "Bear Market":
        if action == "SHORT":
            multiplier = 1.10
            reason = "Regime↑(Bear+SHORT)"
        elif action == "LONG":
            multiplier = 0.80
            reason = "Regime↓(Bear+LONG)"
    
    return multiplier, reason


def _squeeze_override(state: SharedState, profile: str, squeeze_age: float) -> tuple[bool, int, str]:
    market = state.market
    ind = state.indicator
    news = state.news
    strategy = state.strategy
    price = state.price
    thresholds = _decision_thresholds(profile)

    bullish_bias = (
        squeeze_age >= thresholds["squeeze_wait_minutes"]
        and market.trend == "BULL"
        and market.supertrend == "UP"
        and market.btc_trend == "BULL"
        and ind.rsi < 68
        and price >= ind.vwap * 0.992
        and (
            ind.signal in ("LONG", "NEUTRAL")
            or getattr(strategy, "tactic", "WAIT") in ("LONG", "SCALP_LONG")
            or int(getattr(news, "polymarket_confidence", 0) or 0) >= 75
        )
    )
    if bullish_bias:
        btc_push = (
            state.symbol == "BTCUSDT"
            and squeeze_age >= max(3.0, thresholds["squeeze_wait_minutes"])
            and ind.signal == "LONG"
            and ind.macd_hist > 0
            and getattr(strategy, "tactic", "WAIT") in ("LONG", "SCALP_LONG")
            and int(getattr(strategy, "confidence", 0) or 0) >= 50
        )
        if profile in ("aggressive", "alpha"):
            lev = 3 if btc_push and getattr(strategy, "edge", "none") in ("liquidity_hunt", "momentum", "breakout") else 2
        else:
            lev = 2 if btc_push else 1
        reason = "BB Squeeze override: bull-struktur fortsatt intakt"
        if btc_push:
            reason += " og BTC-momentum bekreftet"
        return True, lev, f"{reason} etter {squeeze_age:.0f} min"

    bearish_momentum = (
        profile == "aggressive"
        and squeeze_age >= thresholds["squeeze_wait_minutes"]
        and ind.signal == "SHORT"
        and ind.macd_hist < 0
        and ind.obv_trend == "DOWN"
        and price <= ind.vwap * 1.003
    )
    if bearish_momentum:
        return True, 1, f"BB Squeeze override etter {squeeze_age:.0f} min: kortsiktig bearish momentum tillatt"

    return False, 1, ""


class BullAnalyst:
    """Leter etter kjøpssignaler, oversold, positiv adopsjon, trend-støtte."""
    def analyze(self, market, ind, onchain, news, profile) -> tuple[int, list[str]]:
        score = 0
        args = []
        if market.trend == "BULL":
            score += 2; args.append("Trend:BULL")
        if market.supertrend == "UP":
            score += 2; args.append("ST:UP")
        if ind.signal == "LONG":
            score += 2; args.append("Ind:LONG")
        if ind.rsi < 40:
            score += 1; args.append(f"Oversold (RSI={ind.rsi})")
        if onchain.signal == "BULLISH":
            score += 1; args.append("Onchain:BULL")
        if onchain.funding_zscore < -1.5:
            score += 2; args.append("Short Squeeze Risk")
        if news.breaking and news.sentiment == "BULLISH":
            score += 1; args.append(f"BREAKING BULL: {news.headline[:20]}")
        social_conf = int(getattr(news, "social_confidence", 0) or 0)
        if bool(getattr(news, "social_impulse_active", False)) and getattr(news, "social_sentiment", "NEUTRAL") == "BULLISH" and social_conf >= 60:
            score += 1; args.append(f"SoMe:BULL ({social_conf}%)")
        poly_conf = int(getattr(news, "polymarket_confidence", 0) or 0)
        if getattr(news, "polymarket_bias", "NEUTRAL") == "BULLISH":
            poly_boost = 2 if poly_conf >= 75 else 1
            score += poly_boost; args.append(f"Polymarket:BULL ({poly_conf}%)")
        if (
            poly_conf >= 65
            and social_conf >= 60
            and bool(getattr(news, "social_impulse_active", False))
            and getattr(news, "social_sentiment", "NEUTRAL") == "BULLISH"
            and getattr(news, "polymarket_bias", "NEUTRAL") == "BULLISH"
        ):
            score += 2; args.append("EventConfluence:BULL")
        if market.btc_trend == "BULL":
            score += 1; args.append("Macrowind: BTC Bull")
        
        # Altcoin Season Index – boost alt-LONG når det er alt season
        alt_idx = getattr(market, 'altseason_index', 0)
        if alt_idx >= 75:
            score += 2; args.append(f"Alt Season ({alt_idx})")
        elif alt_idx >= 50:
            score += 1; args.append(f"Alt Trend ({alt_idx})")

        # Fear & Greed – Extreme Fear = kjøpsmulighet
        fg = getattr(market, 'fear_greed', 0)
        if fg > 0 and fg <= 20:
            score += 2; args.append(f"Extreme Fear ({fg}) – kontrær kjøp")
        elif fg > 0 and fg <= 35:
            score += 1; args.append(f"Fear ({fg}) – mulig bunn")

        # ETH/BTC ratio – stigende = altcoin-styrke
        eth_btc_chg = getattr(market, 'eth_btc_change24', 0)
        if eth_btc_chg > 0.02:
            score += 1; args.append(f"ETH/BTC stigende ({eth_btc_chg*100:+.1f}%)")

        # Golden Cross (EMA50 > EMA200 på 1h) – intraday bull-bekreftelse
        if getattr(ind, 'golden_cross', False):
            score += 2; args.append("🟡 Golden Cross (1h EMA50>EMA200)")

        # CVD – kjøpspress bekreftet i orderflow
        cvd_trend = getattr(ind, 'cvd_trend', 'NEUTRAL')
        cvd_div   = getattr(ind, 'cvd_divergence', 'NONE')
        if cvd_trend == 'UP':
            score += 2; args.append("CVD: stiger (kjøpspress dominerer)")
        if cvd_div == 'BULL_DIV':
            score += 2; args.append("CVD Divergens: Pris↓ men CVD↑ (skjult kjøp)")
        if cvd_div == 'BEAR_DIV':                 # Advar bulla: salgspress skjult
            score = max(0, score - 1); args.append("CVD BEAR DIV – svak rally (trekk 1)")

        # EMA 9/21 på 5m – momentum-filter (ALDRI mot retningen)
        ema_bias = getattr(ind, 'ema_5m_bias', 'NEUTRAL')
        if ema_bias == 'BULL':
            score += 1; args.append("EMA5m: BULL (9>21)")
        elif ema_bias == 'BEAR':
            score = max(0, score - 2); args.append("EMA5m: BEAR – mot-trend LONG (trekk 2)")

        # BTC kraftig nedgang – reduser bull-score
        btc_24h = getattr(market, 'btc_change24', 0)
        if btc_24h < -0.02:
            penalty = min(3, int(abs(btc_24h) * 100))
            score = max(0, score - penalty)
            args.append(f"BTC fall {btc_24h*100:.1f}% (trekk {penalty})")

        # Profil
        if profile in ("aggressive", "alpha") and market.supertrend == "UP":
            score += 1; args.append("Aggressive: Trend-rider")
        if profile in ("aggressive", "alpha") and ind.rsi >= 55:
            score += 1; args.append("Aggressive: Momentum")
            
        return score, args


class BearAdvocate:
    """Djevelens Advokat leter etter motvind, resistance traps, divergenser."""
    def analyze(self, market, ind, onchain, news, profile) -> tuple[int, list[str]]:
        score = 0
        args = []
        if market.trend == "BEAR":
            score += 2; args.append("Trend:BEAR")
        if market.supertrend == "DOWN":
            score += 2; args.append("ST:DOWN")
        if ind.signal == "SHORT":
            score += 2; args.append("Ind:SHORT")
        if ind.rsi > 60:
            score += 1; args.append(f"Overbought (RSI={ind.rsi})")
        if onchain.signal == "BEARISH":
            score += 1; args.append("Onchain:BEAR")
        if onchain.funding_zscore > 1.5:
            score += 2; args.append("Long Liquidation Risk")
        if news.breaking and news.sentiment == "BEARISH":
            score += 1; args.append(f"BREAKING BEAR: {news.headline[:20]}")
        social_conf = int(getattr(news, "social_confidence", 0) or 0)
        if bool(getattr(news, "social_impulse_active", False)) and getattr(news, "social_sentiment", "NEUTRAL") == "BEARISH" and social_conf >= 60:
            score += 1; args.append(f"SoMe:BEAR ({social_conf}%)")
        poly_conf = int(getattr(news, "polymarket_confidence", 0) or 0)
        if getattr(news, "polymarket_bias", "NEUTRAL") == "BEARISH":
            poly_boost = 2 if poly_conf >= 75 else 1
            score += poly_boost; args.append(f"Polymarket:BEAR ({poly_conf}%)")
        if (
            poly_conf >= 65
            and social_conf >= 60
            and bool(getattr(news, "social_impulse_active", False))
            and getattr(news, "social_sentiment", "NEUTRAL") == "BEARISH"
            and getattr(news, "polymarket_bias", "NEUTRAL") == "BEARISH"
        ):
            score += 2; args.append("EventConfluence:BEAR")
        if market.btc_trend == "BEAR":
            score += 1; args.append("Macrowind: BTC Bear")

        # Altcoin Season Index – Bitcoin Season = forsiktig med alts
        alt_idx = getattr(market, 'altseason_index', 0)
        if alt_idx <= 25:
            score += 2; args.append(f"BTC Season ({alt_idx}) – unngå alts")
        elif alt_idx <= 40:
            score += 1; args.append(f"BTC Dominans ({alt_idx})")

        # Fear & Greed – Extreme Greed = topp-signal
        fg = getattr(market, 'fear_greed', 0)
        if fg >= 80:
            score += 2; args.append(f"Extreme Greed ({fg}) – topp-fare")
        elif fg >= 65:
            score += 1; args.append(f"Greed ({fg}) – forsiktig")

        # ETH/BTC ratio – fallende = BTC suger kapital fra alts
        eth_btc_chg = getattr(market, 'eth_btc_change24', 0)
        if eth_btc_chg < -0.02:
            score += 1; args.append(f"ETH/BTC fallende ({eth_btc_chg*100:+.1f}%)")

        # BTC Dominance – høy = alts svake
        btc_dom = getattr(market, 'btc_dominance', 0)
        if btc_dom >= 60:
            score += 1; args.append(f"BTC Dom {btc_dom:.0f}% – alts svake")

        # Death Cross (EMA50 < EMA200 på 1h) – intraday bear-bekreftelse
        if getattr(ind, 'death_cross', False):
            score += 2; args.append("💀 Death Cross (1h EMA50<EMA200)")

        # CVD – salgspress bekreftet
        cvd_trend = getattr(ind, 'cvd_trend', 'NEUTRAL')
        cvd_div   = getattr(ind, 'cvd_divergence', 'NONE')
        if cvd_trend == 'DOWN':
            score += 2; args.append("CVD: faller (salgspress dominerer)")
        if cvd_div == 'BEAR_DIV':
            score += 2; args.append("CVD Divergens: Pris↑ men CVD↓ (skjult salg)")
        if cvd_div == 'BULL_DIV':                # Advar bear: kjøpspress skjult
            score = max(0, score - 1); args.append("CVD BULL DIV – m. kjøp (trekk 1)")

        # EMA 9/21 på 5m – momentum-filter
        ema_bias = getattr(ind, 'ema_5m_bias', 'NEUTRAL')
        if ema_bias == 'BEAR':
            score += 1; args.append("EMA5m: BEAR (9<21)")
        elif ema_bias == 'BULL':
            score = max(0, score - 2); args.append("EMA5m: BULL – mot-trend SHORT (trekk 2)")

        # Profil
        if profile == "defensive":
            score += 1; args.append("Defensive: Base fear")
        if profile == "aggressive" and market.supertrend == "DOWN":
            score += 1; args.append("Aggressive: Short-rider")
            
        return score, args


class StrategistAdvisor:
    """
    Leser StrategySignal fra strategist_agent og oversetter til
    bull/bear score-justeringer for Veilederen.
    """

    def advise(self, strategy) -> tuple[int, int, list[str], list[str]]:
        """Returnerer (bull_boost, bear_boost, bull_reasons, bear_reasons)."""
        bb = 0
        be = 0
        b_r: list[str] = []
        e_r: list[str] = []

        age = time.time() - strategy.updated
        if age > 180:          # Signal eldre enn 3 min → ignorer
            return 0, 0, [], []

        # Regime-signal
        if strategy.regime == "markup":
            bb += 2; b_r.append("Strateg:Regime=Markup")
        elif strategy.regime == "accumulation":
            bb += 1; b_r.append("Strateg:Regime=Akkumulering")
        elif strategy.regime == "markdown":
            be += 2; e_r.append("Strateg:Regime=Markdown")
        elif strategy.regime == "distribution":
            be += 1; e_r.append("Strateg:Regime=Distribusjon")

        # Edge-signal
        edge_tactic = strategy.tactic
        if strategy.edge == "breakout":
            if edge_tactic in ("LONG", "SCALP_LONG"):
                bb += 3; b_r.append("Strateg:Breakout↑")
            else:
                be += 3; e_r.append("Strateg:Breakout↓")
        elif strategy.edge == "momentum":
            if edge_tactic in ("LONG", "SCALP_LONG"):
                bb += 2; b_r.append("Strateg:Momentum↑")
            elif edge_tactic in ("SHORT", "SCALP_SHORT"):
                be += 2; e_r.append("Strateg:Momentum↓")
        elif strategy.edge == "reversal":
            if edge_tactic in ("LONG", "SCALP_LONG"):
                bb += 2; b_r.append("Strateg:Reversal↑")
            else:
                be += 2; e_r.append("Strateg:Reversal↓")
        elif strategy.edge == "liquidity_hunt":
            if edge_tactic in ("LONG", "SCALP_LONG"):
                bb += 1; b_r.append("Strateg:LiqJakt↑")
            else:
                be += 1; e_r.append("Strateg:LiqJakt↓")

        # Orderboka
        if strategy.ob_imbalance == "BUY_HEAVY":
            bb += 1; b_r.append(f"Strateg:OB=KjøpsTungt")
        elif strategy.ob_imbalance == "SELL_HEAVY":
            be += 1; e_r.append(f"Strateg:OB=SalgsTungt")

        # Volum og MTF
        if strategy.volume_surge and strategy.tactic in ("LONG", "SCALP_LONG"):
            bb += 1; b_r.append("Strateg:Volum-surge↑")
        elif strategy.volume_surge and strategy.tactic in ("SHORT", "SCALP_SHORT"):
            be += 1; e_r.append("Strateg:Volum-surge↓")

        if strategy.mtf_aligned and strategy.tactic in ("LONG", "SCALP_LONG"):
            bb += 1; b_r.append("Strateg:MTF-aligned↑")
        elif strategy.mtf_aligned and strategy.tactic in ("SHORT", "SCALP_SHORT"):
            be += 1; e_r.append("Strateg:MTF-aligned↓")

        # Høy risikoscore trimmer begge sider
        if strategy.risk_score >= 8:
            trim = min(bb, be, 1)
            bb = max(0, bb - trim)
            be = max(0, be - trim)
            b_r.append(f"Strateg:Risiko={strategy.risk_score}/10 (trimmet)")

        return bb, be, b_r, e_r


def _evaluate_alt_hunt_signal(state: SharedState, config: dict) -> None:
    """Signal-only alt-news hunt. Skriver til state.hunt_intent og logs/hunt_signals.jsonl.
    Plasserer aldri ordre. Bak feature flag alt_news_hunt_signal_only."""
    if not config.get("alt_news_hunt_signal_only", False):
        return

    now = time.time()

    # Guardrail: cooldown
    if now < state.alt_hunt_cooldown_until:
        return

    # Guardrail: BTC har aktiv posisjon med høy confidence → skip
    if state.decision.confidence >= 70 and state.decision.action in ("LONG", "SHORT"):
        return

    news = state.news
    ind = state.indicator
    strategy = state.strategy
    onchain = state.onchain

    confirmations_met: list[str] = []

    # 1. Volume spike
    if strategy.volume_surge:
        confirmations_met.append("volume_surge")

    # 2. Pris-momentum (EMA 5m bias)
    if ind.ema_5m_bias == "BULL":
        confirmations_met.append("ema_5m_bullish")

    # 3. Breaking bullish news (< 5 min gammel)
    news_age = now - news.updated if news.updated > 0 else 9999
    if news.breaking and news.sentiment == "BULLISH" and news_age < 300:
        confirmations_met.append("breaking_bullish_news")

    # 4. Multiple sources
    if news.source_count >= 2:
        confirmations_met.append("multi_source")

    # 5. Funding nøytral
    if onchain.funding_zscore <= 0.5:
        confirmations_met.append("funding_neutral")

    score = len(confirmations_met)
    if score < 3:
        return

    high_conviction = score == 5
    candidate_symbol = news.suggested_symbol or state.symbol
    is_alt_candidate = candidate_symbol != state.symbol

    hunt_params: dict = {
        "candidate_symbol": candidate_symbol,
        "is_alt_candidate": is_alt_candidate,
        "confirmation_score": score,
        "confirmations_met": confirmations_met,
        "high_conviction": high_conviction,
        "leverage_cap": 3 if high_conviction else 2,
        "hard_stop_pct": 1.2,
        "trail_activate_pct": 1.5,
        "trail_distance_pct": 0.8,
        "hard_time_stop_seconds": 900,
        "scale_out_at_r": 1.5,
        "cooldown_after_exit": 3600,
        "ts": now,
    }

    with state._lock:
        state.hunt_intent = hunt_params
        state.alt_hunt_cooldown_until = now + 300  # 5 min cooldown mot duplikat-spam

    # Logg til JSONL med full kontekst for analyse
    log_entry = {
        **hunt_params,
        "btc_decision": state.decision.action,
        "btc_confidence": state.decision.confidence,
        "btc_price": state.price,
        "news_headline": news.headline[:100],
        "news_source": news.source,
    }
    log_path = Path(__file__).with_name("logs") / "hunt_signals.jsonl"
    log_path.parent.mkdir(exist_ok=True)
    try:
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(log_entry) + "\n")
    except OSError:
        pass

    alt_label = "ALT" if is_alt_candidate else "BTC-confirm"
    conviction_label = "HIGH_CONVICTION" if high_conviction else "standard"
    print(
        f"[AltHunt] {alt_label} {conviction_label} {score}/5 – {candidate_symbol} "
        f"| {', '.join(confirmations_met)}"
    )


def run(state: SharedState) -> None:
    print("[Coordinator - Veilederen] Trading Team (MoE) overtatt kontrollen...")
    bull_agent = BullAnalyst()
    bear_agent = BearAdvocate()
    strateg = StrategistAdvisor()
    health = AgentHealth()
    last_action = ""
    squeeze_since: float = 0.0  # Sporer når BB squeeze startet
    breaking_bear_cooldown_until: float = 0.0
    
    # Regime detection engine
    regime_engine = None
    regime_labels = None
    if REGIME_ENGINE_AVAILABLE:
        try:
            regime_engine = RegimeDetectionEngine()
            regime_labels = regime_engine.run_pipeline(start="2024-01-01", end=None, retrain=False, persist_model=True)
            regime_labels = regime_labels.set_index(__import__("pandas").to_datetime(regime_labels["date"]))
            print("[Coordinator] Regime detection engine lastet.")
        except Exception as e:
            print(f"[Coordinator] Regime engine init feilet: {e} – fortsetter uten HMM")
            regime_engine = None

    while state.is_running:
        try:
            config = load_config()
            profile = config.get("profile", "auto")
            market, ind, onchain, news, price = state.market, state.indicator, state.onchain, state.news, state.price
            if price == 0.0:
                time.sleep(30); continue

            # ── Agent-health watchdog ──────────────────────────────────────────
            health_status, health_problems = health.check_all()
            if health_status == "PAUSE":
                state.set_decision(
                    action="PAUSE", leverage=1, confidence=0,
                    stop_loss_pct=1.0, take_profit_pct=1.0,
                    reason=f"🚨 Agent nede: {', '.join(health_problems)} — pauser trading",
                    updated=time.time()
                )
                time.sleep(30)
                continue
            # Oppdater health-info i state for dashboard uten å miste runtime-felt fra supervisor.
            _existing_health = dict(getattr(state, "agent_health", {}) or {})
            _existing_health["status"] = health_status
            _existing_health["problems"] = health_problems
            state.agent_health = _existing_health

            # ── Alt-news hunt signal (signal-only, ingen ordre) ───────────────
            _evaluate_alt_hunt_signal(state, config)
            _queue_volatile_rotation(state, profile, bool(config.get("top_candidate_rotation", True)))

            regime_ok, regime_block_reason, funding_flag_reason = _regime_filter_4h(state)
            if not regime_ok:
                state.set_decision(
                    action="PAUSE", leverage=1, confidence=0,
                    stop_loss_pct=1.0, take_profit_pct=1.0,
                    reason=regime_block_reason,
                    updated=time.time()
                )
                time.sleep(30)
                continue

            # Avventende squeeze – med timeout for vedvarende bull-regime
            if market.bb_squeeze:
                thresholds = _decision_thresholds(profile)
                if squeeze_since == 0.0:
                    if (
                        profile == "aggressive"
                        and market.trend == "BULL"
                        and market.supertrend == "UP"
                        and market.btc_trend == "BULL"
                    ):
                        squeeze_since = time.time() - ((thresholds["squeeze_wait_minutes"] * 60) + 2)
                    else:
                        squeeze_since = time.time()
                squeeze_age = (time.time() - squeeze_since) / 60  # minutter
                squeeze_ok, squeeze_leverage, squeeze_reason = _squeeze_override(state, profile, squeeze_age)
                if not squeeze_ok:
                    state.set_decision(action="PAUSE", leverage=1, confidence=0, stop_loss_pct=1.0, take_profit_pct=1.0,
                                       reason=f"Veileder: BB Squeeze ({squeeze_age:.0f} min), venter på utbrudd",
                                       updated=time.time())
                    time.sleep(30)
                    continue
                print(f"[Veileder] {squeeze_reason} (lev {squeeze_leverage}x) – tillater analyse.")
            else:
                squeeze_since = 0.0  # Squeeze avsluttet, reset timer

            # 1 & 2: Agentene analyserer uavhengig
            bull_score, bull_args = bull_agent.analyze(market, ind, onchain, news, profile)
            bear_score, bear_args = bear_agent.analyze(market, ind, onchain, news, profile)

            # 2b: Strateg-bidrag (Økonom + Mikrostruktur)
            s_bb, s_be, s_br, s_er = strateg.advise(state.strategy)
            bull_score += s_bb
            bear_score += s_be
            bull_args.extend(s_br)
            bear_args.extend(s_er)

            # 2c: Hummingbot-inspirert funding arb boost ─────────────────────
            # Negativ funding = shorts betaler longs = gratis edge for LONG
            _fz = getattr(onchain, "funding_zscore", 0.0) or 0.0
            if profile == "alpha" and _fz < -0.5:
                _funding_boost = min(3, int(abs(_fz) * 2))
                bull_score += _funding_boost
                bull_args.append(f"FundingArb:+{_funding_boost}(Z={_fz:.2f})")
                print(f"  💰 FUNDING ARB: Z={_fz:.2f} → longs tjener funding, bull+{_funding_boost}")

            # 2d: Passivbot-inspirert mean-reversion bounce ──────────────────
            # Oversold + intakt struktur = statistisk edge UTEN prispredikasjon
            _pb_bounce = (
                profile == "alpha"
                and market.trend == "BULL"
                and ind.rsi < 42
                and price <= getattr(ind, "vwap", price * 1.01) * 1.008
            )
            if _pb_bounce:
                bull_score = max(bull_score, bear_score + 3)
                bull_args.append(f"PassivBounce:RSI{ind.rsi:.0f}+BULL")
                print(f"  🔄 PASSIVBOT BOUNCE: RSI={ind.rsi:.1f} oversold i BULL trend → bull_score={bull_score}")

            # ── HARD BLOKKERING: Breaking Bearish news ─────────────────────
            # Alpha: ignorer blokkering om nyheten ikke retter seg mot trading-symbolet
            _news_targets_us = (
                not getattr(news, "suggested_symbol", None)
                or news.suggested_symbol == state.symbol
            )
            if news.breaking and news.sentiment == "BEARISH" and (profile != "alpha" or _news_targets_us):
                now_ts = time.time()
                hard_block = _breaking_bear_requires_hard_block(news, state.symbol)
                cooldown_seconds = 180 if hard_block else 90
                breaking_bear_cooldown_until = max(
                    breaking_bear_cooldown_until,
                    now_ts + cooldown_seconds,
                )
                long_confirms, long_reasons = _directional_confirmations(
                    "LONG", market, ind, onchain, state.strategy, price
                )
                short_confirms, short_reasons = _directional_confirmations(
                    "SHORT", market, ind, onchain, state.strategy, price
                )
                aggressive_long_override = (
                    profile == "aggressive"
                    and bull_score >= 8
                    and bull_score >= bear_score + 2
                    and long_confirms >= 4
                    and market.trend == "BULL"
                    and market.supertrend == "UP"
                    and market.btc_trend == "BULL"
                    and getattr(state.strategy, "tactic", "WAIT") in ("LONG", "SCALP_LONG")
                    and getattr(state.strategy, "mtf_aligned", False)
                    and getattr(state.strategy, "edge", "none") in ("liquidity_hunt", "momentum", "breakout")
                )
                # Auto-profil override: strukturelt bullish og nyheten prises ikke inn i pris
                auto_long_override = (
                    profile in ("auto", "aggressive", "alpha")
                    and bull_score >= 10
                    and bull_score >= bear_score + 3
                    and long_confirms >= 3
                    and market.trend == "BULL"
                    and market.supertrend == "UP"
                    and market.btc_trend == "BULL"
                    and ind.signal == "LONG"
                    and price >= ind.vwap
                    and getattr(state.strategy, "edge", "none") in ("liquidity_hunt", "momentum", "breakout")
                )
                if bear_score >= 6 and short_confirms >= 3 and (profile != "alpha" or short_confirms >= 5):
                    _action = "SHORT"
                    reason_suffix = "SHORT bekreftet av " + ', '.join(short_reasons[:4])
                    leverage = 2 if short_confirms >= 5 else 1
                elif aggressive_long_override:
                    _action = "LONG"
                    reason_suffix = "Aggressiv override: LONG bekreftet av " + ', '.join(long_reasons[:5])
                    leverage = 2
                elif auto_long_override:
                    _action = "LONG"
                    reason_suffix = "Strukturell override (auto): Bearish nyhet prises ikke inn – " + ', '.join(long_reasons[:4])
                    leverage = 2
                else:
                    _action = "PAUSE"
                    leverage = 1
                    reason_suffix = "Pauser: for få bearish bekreftelser"

                breaking_confidence = 100
                if _action in ("LONG", "SHORT"):
                    # Selv ved breaking-news override må historisk tapende setups kunne blokkeres.
                    brain_mult, brain_labels = _brain_multiplier(
                        getattr(state.strategy, "regime", "unknown"),
                        getattr(state.strategy, "edge", "none"),
                        _action,
                    )
                    if brain_mult == 0.0:
                        _action = "PAUSE"
                        leverage = 1
                        breaking_confidence = 0
                        reason_suffix += f" | {'/'.join(brain_labels)}"
                    elif brain_mult != 1.0:
                        breaking_confidence = max(1, min(100, int(breaking_confidence * brain_mult)))
                        reason_suffix += f" | {'/'.join(brain_labels)}"

                state.set_decision(
                    action=_action, leverage=leverage, confidence=breaking_confidence,
                    stop_loss_pct=1.6 if _action in ("LONG", "SHORT") else 1.0,
                    take_profit_pct=2.2 if _action in ("LONG", "SHORT") else 1.0,
                    reason=(
                        f"🚨 BREAKING BEARISH NEWS – {news.headline[:40]} | "
                        f"{reason_suffix} | cooldown {cooldown_seconds}s"
                    ),
                    updated=time.time()
                )
                if _action != last_action:
                    _telegram(f"🚨 <b>BREAKING BEARISH NEWS</b>\n{news.headline}\n→ {_action} (HARD BLOKKERING)")
                    last_action = _action
                print(f"[Veileder] BREAKING BEARISH blokkering aktiv – {_action}")
                time.sleep(30)
                continue

            # 3: Veilederen sammenligner og avgjør
            total = bull_score + bear_score
            # winner/total = "andel av all evidens som peker på vinneren" (kompis 2, verifisert korrekt)
            # Eks: 8v2 → 80%, 7v3 → 70%, 6v2 → 75% – alle rimelig klare vinnere
            winner_score   = max(bull_score, bear_score)
            confidence_pct = int((winner_score / total) * 100) if total > 0 else 0
            net_margin     = abs(bull_score - bear_score)
            
            # ── Regime-justering ────────────────────────────────────────────
            regime_label = "Neutral"
            regime_mult = 1.0
            regime_reason = ""
            if regime_engine and regime_labels is not None:
                try:
                    latest_regime = regime_engine.latest_regime(regime_labels)
                    regime_label = latest_regime.get("regime", "Neutral")
                    regime_conf_pct = latest_regime.get("confidence_pct", 0.0)
                    if regime_conf_pct > 60:  # Kun påvirk hvis HMM er sikker
                        tentative_action = "LONG" if bull_score >= bear_score else "SHORT"
                        regime_mult, regime_reason = _regime_confidence_multiplier(regime_label, tentative_action)
                        if regime_mult != 1.0:
                            old_conf = confidence_pct
                            confidence_pct = max(1, min(100, int(confidence_pct * regime_mult)))
                except Exception:
                    pass

            atr = market.atr or price * 0.03
            sl_pct = round(1.5 * atr / price * 100, 1)
            tp_pct = round(3.0 * atr / price * 100, 1)

            action = "PAUSE"
            leverage = 1
            final_reason = ""
            thresholds = _decision_thresholds(profile)
            adx_ranging_threshold = float(thresholds["adx_ranging_threshold"])
            adx_ranging = market.adx < adx_ranging_threshold
            min_directional_conf = int(thresholds["min_directional_conf"])
            min_long_confirms = int(thresholds["min_long_confirms"])
            min_short_confirms = int(thresholds["min_short_confirms"])
            min_winner_score = int(thresholds["min_winner_score"])
            min_net_margin = int(thresholds["min_net_margin"])
            bull_wait_rsi = float(thresholds["bull_wait_rsi"])
            bear_wait_rsi = float(thresholds["bear_wait_rsi"])
            if market.bb_squeeze:
                squeeze_floor = 2 if profile in ("aggressive", "alpha") else 3
                min_long_confirms = max(min_long_confirms, squeeze_floor)
                min_short_confirms = max(min_short_confirms, squeeze_floor)

            # Konklusjon: krever solid margin (4p) OG vinner >65% av stemmene
            if total == 0 or net_margin < min_net_margin or confidence_pct < min_directional_conf:
                sideways_mode = config.get("sideways_mode", "auto")
                sideways_ok, sideways_action, sideways_lev, sideways_reason = _sideways_reversion_override(state, bull_score, bear_score)
                if sideways_ok:
                    action = sideways_action
                    leverage = sideways_lev
                    final_reason = sideways_reason
                if sideways_mode == "grid" or (profile == "aggressive" and market.adx < 25):
                    if action == "PAUSE":
                        action = "GRID"
                        leverage = 2 if profile == "aggressive" else 1
                        final_reason = f"Veileder [Conf {confidence_pct}%, Margin {net_margin}]: Uavklart. Kjører GRID."
                elif sideways_mode == "trend":
                    if action == "PAUSE":
                        trend_ok, trend_lev, trend_reason = _trend_follow_override(state, confidence_pct, bull_score, bear_score)
                        if trend_ok:
                            action = "LONG"
                            leverage = trend_lev
                            final_reason = trend_reason
                        else:
                            bad_short_ok, bad_short_lev, bad_short_reason = _bad_market_short_override(state, confidence_pct, bear_score, bull_score)
                            if bad_short_ok:
                                action = "SHORT"
                                leverage = bad_short_lev
                                final_reason = bad_short_reason
                            else:
                                action = "PAUSE"
                                final_reason = f"Veileder [Conf {confidence_pct}%, Margin {net_margin}]: Trend-modus aktiv, men bias er ikke sterk nok ennå."
                else:
                    if action == "PAUSE":
                        action = "PAUSE"
                        final_reason = f"Veileder [Conf {confidence_pct}%, Margin {net_margin}]: Ikke nok overbevisning ({bull_score}v{bear_score}). Venter."

            elif bull_score > bear_score:
                # BULL vinner
                # Regime filter: ADX under terskel = ranging. Litt løsnet til RSI < 45 (kompis 2: 40 er for streng)
                if adx_ranging and ind.rsi > bull_wait_rsi:
                    sideways_ok, sideways_action, sideways_lev, sideways_reason = _sideways_reversion_override(state, bull_score, bear_score)
                    if sideways_ok:
                        action = sideways_action
                        leverage = sideways_lev
                        final_reason = sideways_reason + f" | Ranging override (ADX {market.adx:.1f} < {adx_ranging_threshold:.1f})"
                    elif config.get("sideways_mode", "auto") == "trend":
                        trend_ok, trend_lev, trend_reason = _trend_follow_override(state, confidence_pct, bull_score, bear_score)
                        if trend_ok:
                            action = "LONG"
                            leverage = trend_lev
                            final_reason = trend_reason + f" | Ranging override (ADX {market.adx:.1f} < {adx_ranging_threshold:.1f})"
                        else:
                            action = "PAUSE"
                            final_reason = f"Veileder: Ranging (ADX {market.adx:.1f} < {adx_ranging_threshold:.1f}). Venter dip (RSI {ind.rsi:.1f} > {bull_wait_rsi:.1f})."
                    else:
                        action = "PAUSE"
                        final_reason = f"Veileder: Ranging (ADX {market.adx:.1f} < {adx_ranging_threshold:.1f}). Venter dip (RSI {ind.rsi:.1f} > {bull_wait_rsi:.1f})."
                elif "Macrowind: BTC Bear" in bear_args and profile not in ("aggressive", "alpha"):
                    long_confirms, long_reasons = _directional_confirmations(
                        "LONG", market, ind, onchain, state.strategy, price
                    )
                    mtf_support = bool(
                        getattr(ind, "golden_cross", False)
                        or (float(getattr(ind, "ema50_4h", 0.0) or 0.0) > 0 and float(getattr(ind, "ema200_4h", 0.0) or 0.0) > 0 and float(getattr(ind, "ema50_4h", 0.0) or 0.0) > float(getattr(ind, "ema200_4h", 0.0) or 0.0))
                        or getattr(ind, "golden_cross_12h", False)
                        or getattr(ind, "golden_cross_1d", False)
                        or getattr(state.strategy, "mtf_aligned", False)
                    )
                    alt_symbol = str(state.symbol or "").upper() in (
                        "HYPEUSDT", "ZECUSDT", "TONUSDT", "XLMUSDT", "SOLUSDT", "DOGEUSDT"
                    )
                    allow_btc_bear_override = (
                        alt_symbol
                        and (
                            (
                                market.supertrend == "UP"
                                and ind.signal == "LONG"
                                and mtf_support
                                and (
                                    bull_score >= 8 and long_confirms >= max(3, min_long_confirms + 1)
                                )
                            )
                            or (bull_score >= 6 and long_confirms >= min_long_confirms)
                            or (confidence_pct >= 82 and bull_score >= bear_score + 2)
                        )
                    )
                    if allow_btc_bear_override:
                        action = "LONG"
                        leverage = 1 if profile == "defensive" else 2
                        confidence_pct = max(confidence_pct, 68)
                        final_reason = (
                            "Veileder: BTC Bear override for sterk alt-long konfluens "
                            f"({', '.join(long_reasons[:4])})"
                        )
                    else:
                        action = "PAUSE"
                        final_reason = "Veileder: Bull vinner, men stoppet av Djevelens advarsel om BTC Bear."
                elif bull_score >= min_winner_score:
                    long_confirms, long_reasons = _directional_confirmations(
                        "LONG", market, ind, onchain, state.strategy, price
                    )
                    if long_confirms < min_long_confirms:
                        action = "PAUSE"
                        final_reason = (
                            f"Veileder: Bull vant, men bare {long_confirms}/{min_long_confirms} LONG-bekreftelser. "
                            f"Har: {', '.join(long_reasons) or 'ingen'}"
                        )
                    else:
                        action = "LONG"
                        leverage = 3 if confidence_pct >= 75 else 2
                        if profile == "defensive": leverage = 1
                        if profile == "aggressive": leverage += 1
                        if profile == "alpha": leverage += 2
                        strat_lev = state.strategy.optimal_leverage
                        if strat_lev > 0 and state.strategy.updated > 0:
                            leverage = max(leverage, min(leverage + 1, strat_lev))
                        final_reason = (
                            f"Bull-Team vant ({bull_score} v {bear_score}) Conf: {confidence_pct}% | "
                            f"Bekreftet av {', '.join(long_reasons[:4])} | Args: " + " & ".join(bull_args)
                        )
                else:
                    action = "PAUSE"
                    final_reason = f"Veileder: Bull marginal dominans, men for lav styrke ({bull_score})."

            elif bear_score > bull_score:
                # BEAR vinner
                # Regime filter: ADX under terskel = ranging. Løsnet til RSI > 55 (kompis 2: 60 er for streng)
                if adx_ranging and ind.rsi < bear_wait_rsi:
                    sideways_ok, sideways_action, sideways_lev, sideways_reason = _sideways_reversion_override(state, bull_score, bear_score)
                    if sideways_ok:
                        action = sideways_action
                        leverage = sideways_lev
                        final_reason = sideways_reason + f" | Ranging override (ADX {market.adx:.1f} < {adx_ranging_threshold:.1f})"
                    else:
                        bad_short_ok, bad_short_lev, bad_short_reason = _bad_market_short_override(state, confidence_pct, bear_score, bull_score)
                        if bad_short_ok:
                            action = "SHORT"
                            leverage = bad_short_lev
                            final_reason = bad_short_reason + f" | Ranging override (ADX {market.adx:.1f} < {adx_ranging_threshold:.1f})"
                        else:
                            action = "PAUSE"
                            final_reason = f"Veileder: Ranging (ADX {market.adx:.1f} < {adx_ranging_threshold:.1f}). Venter pump (RSI {ind.rsi:.1f} < {bear_wait_rsi:.1f})."
                elif "Macrowind: BTC Bull" in bull_args and profile != "aggressive":
                    action = "PAUSE"
                    final_reason = "Veileder: Bear vinner, men stoppet av Optimistens advarsel om BTC Bull."
                elif bear_score >= min_winner_score:
                    short_confirms, short_reasons = _directional_confirmations(
                        "SHORT", market, ind, onchain, state.strategy, price
                    )
                    if profile == "alpha" and (confidence_pct < 60 or short_confirms < 5):
                        action = "PAUSE"
                        final_reason = (
                            f"Veileder: Alpha LONG-bias blokkerte SHORT ({confidence_pct}%/{short_confirms} bekreftelser)."
                        )
                        short_confirms = 0
                    if short_confirms < min_short_confirms:
                        action = "PAUSE"
                        final_reason = (
                            f"Veileder: Bear vant, men bare {short_confirms}/{min_short_confirms} SHORT-bekreftelser. "
                            f"Har: {', '.join(short_reasons) or 'ingen'}"
                        )
                    else:
                        action = "SHORT"
                        leverage = 2 if confidence_pct >= 65 else 1
                        if profile == "aggressive": leverage += 1
                        strat_lev = state.strategy.optimal_leverage
                        if strat_lev > 0 and state.strategy.updated > 0:
                            leverage = max(leverage, min(leverage + 1, strat_lev))
                        final_reason = (
                            f"Devil's Advocate vant ({bear_score} v {bull_score}) Conf: {confidence_pct}% | "
                            f"Bekreftet av {', '.join(short_reasons[:4])} | Args: " + " & ".join(bear_args)
                        )
                else:
                    action = "PAUSE"
                    final_reason = f"Veileder: Bear marginal dominans, men for lav styrke ({bear_score})."

            # Strategist er regime-vakt, ikke bare pynt. Demper directional trades i chop/WAIT.
            # Alpha: Strateg brukes som BOOSTER (ikke straffer), Brain-blokk beholdes for 0% WR
            if action in ("LONG", "SHORT"):
                if profile == "alpha":
                    _s_tactic  = getattr(state.strategy, "tactic", "WAIT")
                    _s_regime  = getattr(state.strategy, "regime", "unknown")
                    _alpha_boost = 1.0
                    _alpha_labels: list[str] = []
                    if _s_tactic == action:                  # Strateg enig med retning
                        _alpha_boost *= 1.15
                        _alpha_labels.append(f"Strateg:{action}↑")
                    elif _s_tactic not in ("WAIT", "NEUTRAL"):  # Strateg mot retning
                        _alpha_boost *= 0.85
                        _alpha_labels.append(f"Strateg:{_s_tactic}↓")
                    if _s_regime == "markup" and action == "LONG":
                        _alpha_boost *= 1.10
                        _alpha_labels.append("Regime:Markup↑")
                    elif _s_regime == "distribution" and action == "LONG":
                        _alpha_boost *= 0.85
                        _alpha_labels.append("Regime:Dist↓")
                    if _alpha_boost != 1.0:
                        confidence_pct = min(95, int(confidence_pct * _alpha_boost))
                        final_reason += f" | Alpha-boost: {'/'.join(_alpha_labels)} → {confidence_pct}%"
                    strategy_multiplier, strategy_penalties = 1.0, []
                    # Brain-blokk beholdes: 0% WR er reell data selv i alpha
                    brain_mult, brain_labels = _brain_multiplier(
                        _s_regime,
                        getattr(state.strategy, "edge", "none"),
                        action,
                    )
                else:
                    strategy_multiplier, strategy_penalties = _strategy_confidence_multiplier(state.strategy)
                    strong_internal_long = (
                        action == "LONG"
                        and ind.signal == "LONG"
                        and market.supertrend == "UP"
                        and (
                            bool(getattr(ind, "golden_cross", False))
                            or (float(getattr(ind, "ema50_4h", 0.0) or 0.0) > 0 and float(getattr(ind, "ema200_4h", 0.0) or 0.0) > 0 and float(getattr(ind, "ema50_4h", 0.0) or 0.0) > float(getattr(ind, "ema200_4h", 0.0) or 0.0))
                        )
                    )
                    if strong_internal_long and strategy_multiplier < 0.70:
                        strategy_multiplier = 0.70
                        strategy_penalties.append("StrategFloor:StrongLONG")
                    adjusted_confidence = int(confidence_pct * strategy_multiplier)
                    if strategy_penalties:
                        final_reason += f" | Strateg-demper: {'/'.join(strategy_penalties)} -> {adjusted_confidence}%"
                    confidence_pct = adjusted_confidence
                    brain_mult, brain_labels = _brain_multiplier(
                        getattr(state.strategy, "regime", "unknown"),
                        getattr(state.strategy, "edge", "none"),
                        action,
                    )
                    if brain_mult != 1.0:
                        confidence_pct = int(confidence_pct * brain_mult)
                        final_reason += f" | {'/'.join(brain_labels)}"

                if brain_mult == 0.0:
                    action = "PAUSE"
                    leverage = 1
                    final_reason = (
                        f"Veileder: Brain blokkerte setupet. {'/'.join(brain_labels)}"
                    )
                    confidence_pct = 0

                effective_min_conf = min_directional_conf
                asym_relaxed = False
                if profile == "alpha" and action == "LONG":
                    support_gap = float(getattr(market, "support_gap_pct", 99.0) or 99.0)
                    resistance_gap = float(getattr(market, "resistance_gap_pct", 99.0) or 99.0)
                    risk_gap = max(0.5, support_gap if 0.0 < support_gap <= 8.0 else float(sl_pct))
                    reward_gap = max(0.8, resistance_gap if 0.0 < resistance_gap <= 14.0 else float(tp_pct))
                    rr_hint = reward_gap / risk_gap
                    long_confirms, _ = _directional_confirmations(
                        "LONG", market, ind, onchain, state.strategy, price
                    )
                    if rr_hint >= 1.9 and long_confirms >= 4 and market.supertrend == "UP":
                        effective_min_conf = min(min_directional_conf, 55)
                        asym_relaxed = True
                elif action == "LONG":
                    strong_internal_long = (
                        ind.signal == "LONG"
                        and market.supertrend == "UP"
                        and (
                            bool(getattr(ind, "golden_cross", False))
                            or (float(getattr(ind, "ema50_4h", 0.0) or 0.0) > 0 and float(getattr(ind, "ema200_4h", 0.0) or 0.0) > 0 and float(getattr(ind, "ema50_4h", 0.0) or 0.0) > float(getattr(ind, "ema200_4h", 0.0) or 0.0))
                        )
                    )
                    if strong_internal_long and confidence_pct >= 58:
                        effective_min_conf = min(min_directional_conf, 60)
                        asym_relaxed = True

                if confidence_pct < effective_min_conf:
                    action = "PAUSE"
                    leverage = 1
                    final_reason = (
                        f"Veileder: Strategist blokkerte retnings-trade. "
                        f"Justerte conf {confidence_pct}% < {effective_min_conf}% "
                        f"({', '.join(strategy_penalties) or 'ingen edge'})."
                    )
                elif asym_relaxed and confidence_pct < min_directional_conf:
                    final_reason += f" | AsymGate: tillot conf {confidence_pct}% med sterk RR/konfluens"

            # Degraded-penalty: reduser confidence ved manglende valgfrie agenter
            if health_status == "DEGRADED" and action in ("LONG", "SHORT"):
                confidence_pct = int(confidence_pct * 0.85)
                if confidence_pct < 35:
                    action = "PAUSE"
                    final_reason = f"Degraded modus ({', '.join(health_problems)}) → conf {confidence_pct}% < 35% terskel"

            if action == "LONG" and time.time() < breaking_bear_cooldown_until:
                remain = int(max(0, breaking_bear_cooldown_until - time.time()))
                action = "PAUSE"
                leverage = 1
                final_reason = (
                    f"Veileder: LONG blokkert av breaking-bear cooldown ({remain}s gjenstår)."
                )
                confidence_pct = min(confidence_pct, 45)

            if action == "LONG":
                hard_block_long, hard_block_reason = _hard_block_losing_long_setup(state)
                if hard_block_long:
                    action = "PAUSE"
                    leverage = 1
                    final_reason = hard_block_reason
                    confidence_pct = min(confidence_pct, 40)

            # Adaptiv degen-motor: deaktiverer kroniske tapere og gasser pa beviste vinnere.
            action, confidence_pct, leverage, adaptive_reason = _adaptive_degen_adjustment(
                state,
                action,
                confidence_pct,
                leverage,
                profile,
            )
            if adaptive_reason:
                final_reason = f"{final_reason} | {adaptive_reason}" if final_reason else adaptive_reason

            action, confidence_pct, leverage, throttle_reason = _apply_loss_streak_throttle(
                state,
                action,
                confidence_pct,
                leverage,
                profile,
            )
            if throttle_reason:
                final_reason = f"{final_reason} | {throttle_reason}" if final_reason else throttle_reason

            confidence_pct, news_cap_reason = _cap_news_long_confidence(state, action, confidence_pct)
            if news_cap_reason:
                final_reason = f"{final_reason} | {news_cap_reason}" if final_reason else news_cap_reason

            action, confidence_pct, leverage, social_reason = _apply_social_impulse_controls(
                state,
                action,
                confidence_pct,
                leverage,
            )
            if social_reason:
                final_reason = f"{final_reason} | {social_reason}" if final_reason else social_reason

            action, confidence_pct, leverage, event_reason = _apply_event_confluence_controls(
                state,
                action,
                confidence_pct,
                leverage,
            )
            if event_reason:
                final_reason = f"{final_reason} | {event_reason}" if final_reason else event_reason

            confidence_pct, leverage, pressure_reason = _apply_four_hour_conviction_pressure(
                state,
                action,
                confidence_pct,
                leverage,
                profile,
            )
            if pressure_reason:
                final_reason = f"{final_reason} | {pressure_reason}" if final_reason else pressure_reason

            action, confidence_pct, leverage, mtf_reason = _apply_mtf_chart_confluence(
                state,
                action,
                confidence_pct,
                leverage,
            )
            if mtf_reason:
                final_reason = f"{final_reason} | {mtf_reason}" if final_reason else mtf_reason

            confidence_pct, leverage, sl_pct, tp_pct, asym_reason = _apply_asymmetric_trade_edge(
                state,
                action,
                confidence_pct,
                leverage,
                sl_pct,
                tp_pct,
                profile,
            )
            if asym_reason:
                final_reason = f"{final_reason} | {asym_reason}" if final_reason else asym_reason

            confidence_pct, leverage, sl_pct, tp_pct, mtf_profit_reason = _apply_mtf_profit_initiation(
                state,
                action,
                confidence_pct,
                leverage,
                sl_pct,
                tp_pct,
            )
            if mtf_profit_reason:
                final_reason = f"{final_reason} | {mtf_profit_reason}" if final_reason else mtf_profit_reason

            confidence_pct, leverage, volatile_reason = _apply_volatile_pair_pressure(
                state,
                action,
                confidence_pct,
                leverage,
                profile,
            )
            if volatile_reason:
                final_reason = f"{final_reason} | {volatile_reason}" if final_reason else volatile_reason

            action, confidence_pct, leverage, lightning_reason = _apply_lightning_entry_override(
                state,
                action,
                confidence_pct,
                leverage,
                profile,
            )
            if lightning_reason:
                final_reason = f"{final_reason} | {lightning_reason}" if final_reason else lightning_reason

            action, confidence_pct, leverage, eth_sniper_reason = _apply_eth_sniper_short_override(
                state,
                action,
                confidence_pct,
                leverage,
                profile,
                bull_score,
                bear_score,
            )
            if eth_sniper_reason:
                final_reason = f"{final_reason} | {eth_sniper_reason}" if final_reason else eth_sniper_reason

            if funding_flag_reason and action in ("LONG", "SHORT"):
                leverage = min(leverage, 2)
                confidence_pct = max(0, confidence_pct - 10)
                final_reason = f"{final_reason} | {funding_flag_reason} -> defensiv cap" if final_reason else f"{funding_flag_reason} -> defensiv cap"

            action, confidence_pct, leverage, critic_reason = _apply_devils_advocate_gate(
                state,
                action,
                confidence_pct,
                leverage,
                bull_score,
                bear_score,
                config,
            )
            if critic_reason:
                final_reason = f"{final_reason} | {critic_reason}" if final_reason else critic_reason

            action, confidence_pct, leverage, freshness_reason = _apply_data_freshness_guard(
                state,
                action,
                confidence_pct,
                leverage,
            )
            if freshness_reason:
                final_reason = f"{final_reason} | {freshness_reason}" if final_reason else freshness_reason

            # Update state
            max_allowed_leverage = _max_allowed_leverage(state, action, confidence_pct)
            if action in ("LONG", "SHORT") and bool(getattr(state.news, "social_impulse_active", False)):
                social_cap = int(getattr(state.news, "social_leverage_cap", 0) or 0)
                if social_cap > 0:
                    max_allowed_leverage = min(max_allowed_leverage, social_cap)
            applied_leverage = min(leverage, max_allowed_leverage)
            if applied_leverage < leverage and action in ("LONG", "SHORT"):
                final_reason += f" | Leverage-cap: {applied_leverage}x"

            state.set_decision(
                action=action,
                leverage=applied_leverage,
                confidence=confidence_pct,
                stop_loss_pct=sl_pct,
                take_profit_pct=tp_pct,
                reason=final_reason,
                updated=time.time()
            )

            if action != last_action:
                emoji = {"LONG": "📈", "SHORT": "📉", "GRID": "📲", "PAUSE": "⏸"}.get(action, "🤖")
                _telegram(f"{emoji} <b>Veilederen: {action}</b>\nConf: {confidence_pct}%\nBull {bull_score} vs Bear {bear_score}\nTanker: {final_reason}")
                last_action = action

            print(f"[Veileder] {action} (Conf {confidence_pct}%) | Bull: {bull_score} Bear: {bear_score} | {final_reason}")

        except Exception as e:
            print(f"[Coordinator] Feil: {e}")
        
        time.sleep(30)
