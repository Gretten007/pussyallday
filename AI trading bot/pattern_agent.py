"""
pattern_agent.py – Kaptein-agent som observerer markeds-mønstre og PnL-trender.

Kjøres som daemon-tråd. Våkner hvert 60. minutt ELLER ved regime-endring.
Analyserer brain.json, nylige trades og markedsdata.
Sender Telegram-rapport og logger til pattern_log.json.

Coach-modus: justerer tactics (profile + sideways_mode) automatisk etter marked/regime.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
from market_agent import _adx, _support_resistance, _supertrend, _vwma

sys.path.insert(0, str(Path(__file__).parent.parent))
from runtime_config import load_config, save_config
from state import SharedState

BRAIN_PATH = Path(__file__).with_name("brain.json")
LOG_PATH = Path(__file__).with_name("pattern_log.json")
SLEEP_SECS = 3600  # 1 time mellom normale sykluser
MIN_TRADES = 3  # Minimum trades for at en konklusjon er troverdig
COACH_MIN_INTERVAL = 900  # Min 15 min mellom taktikk-endringer
REVIEW_INTERVAL = 14400  # 4 timer mellom adaptive parameterjusteringer
REVIEW_MIN_TRADES = 3    # Minimum avsluttede trades for at review er meningsfylt
LEADER_SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "LINKUSDT", "DOGEUSDT", "ZECUSDT", "HYPEUSDT"]
KLINE_URL = "https://api.bybit.com/v5/market/kline"
TICKER_URL = "https://api.bybit.com/v5/market/tickers"


def _telegram(msg: str) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "")
    if not token or not chat_id:
        return
    try:
        requests.get(
            f"https://api.telegram.org/bot{token}/sendMessage",
            params={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"},
            timeout=8,
        )
    except Exception:
        pass


def _load_brain() -> dict:
    try:
        return json.loads(BRAIN_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _brain_regime_alias(regime: str) -> str:
    mapping = {
        "markdown": "distribution",
        "markup": "accumulation",
        "trend_bull": "markup",
        "trend_bear": "distribution",
        "neutral_bull": "accumulation",
        "neutral_bear": "distribution",
        "chop": "ranging",
    }
    return mapping.get(str(regime).lower(), str(regime).lower())


def _append_log(entry: dict) -> None:
    try:
        if LOG_PATH.exists():
            log = json.loads(LOG_PATH.read_text(encoding="utf-8"))
        else:
            log = []
        log.append(entry)
        if len(log) > 100:
            log = log[-100:]
        LOG_PATH.write_text(json.dumps(log, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _analyse_brain(brain: dict) -> list[str]:
    lines: list[str] = []
    bad: list[tuple] = []
    good: list[tuple] = []

    for key, data in brain.items():
        wins = int(data.get("wins", 0))
        losses = int(data.get("losses", 0))
        total = wins + losses
        pnl = float(data.get("total_pnl", 0.0))
        if total < MIN_TRADES:
            continue
        wr = wins / total * 100
        if wr <= 33 and pnl < 0:
            bad.append((key, wr, total, pnl))
        elif wr >= 65 and pnl > 0:
            good.append((key, wr, total, pnl))

    if bad:
        lines.append("🔴 <b>Tapende setups (bør unngås):</b>")
        for key, wr, total, pnl in sorted(bad, key=lambda x: x[3]):
            lines.append(f"  • {key} → WR {wr:.0f}% ({total} trades), PnL {pnl:+.2f}")
    if good:
        lines.append("🟢 <b>Vinnende setups (prioriter disse):</b>")
        for key, wr, total, pnl in sorted(good, key=lambda x: -x[3]):
            lines.append(f"  • {key} → WR {wr:.0f}% ({total} trades), PnL {pnl:+.2f}")

    return lines


def _best_combo_preferences(state: SharedState, brain: dict) -> dict:
    """Velg beste regime/action/indikator-kompromiss for aktuell equity-band."""
    equity = float(getattr(state.performance, "equity", 0.0) or 0.0)
    equity_band = "100-200" if 100 <= equity <= 200 else ("0-100" if equity < 100 else ("200+" if equity > 200 else "unknown"))
    current_regime = _brain_regime_alias(getattr(state.strategy, "regime", "unknown") or "unknown")

    def _pick_best_entries(entries: list[tuple[str, dict]], label_regime: str) -> tuple[str, str, str, dict | None, float]:
        best_action_local = ""
        best_edge_local = ""
        best_setup_local = ""
        best_score_local = float("-inf")
        best_stats_local: dict | None = None
        for key, data in entries:
            try:
                regime, edge, action = key.split("|")
            except ValueError:
                continue
            wins = int(data.get("wins", 0))
            losses = int(data.get("losses", 0))
            total = wins + losses
            if total < MIN_TRADES:
                continue
            pnl = float(data.get("total_pnl", 0.0) or 0.0)
            wr = wins / total * 100
            expectancy = pnl / total
            score = (expectancy * 120.0) + (pnl * 1.5) + (wr * 0.08) + (total * 0.04)
            if equity_band == "100-200":
                score += 1.0 if action in ("LONG", "SHORT") else 0.0
            if score > best_score_local:
                best_score_local = score
                best_action_local = action
                best_edge_local = edge
                best_setup_local = key
                best_stats_local = {"wins": wins, "losses": losses, "total": total, "pnl": pnl, "wr": wr, "expectancy": expectancy, "regime": regime, "label_regime": label_regime}
        return best_action_local, best_edge_local, best_setup_local, best_stats_local, best_score_local

    regime_entries = [(key, data) for key, data in brain.items() if key.split("|")[0] == current_regime]
    best_action, best_edge, best_setup, best_stats, best_score = _pick_best_entries(regime_entries, current_regime)
    global_action, global_edge, global_setup, global_stats, global_score = _pick_best_entries(list(brain.items()), "global")
    if global_stats and (not best_stats or global_score > best_score):
        best_action, best_edge, best_setup, best_stats = global_action, global_edge, global_setup, global_stats

    indicator_bias = "trend_long" if best_action == "LONG" else ("trend_short" if best_action == "SHORT" else "wait")
    if equity_band == "100-200":
        if best_action == "LONG":
            indicator_bias = "trend_long+mtf+volume"
        elif best_action == "SHORT":
            indicator_bias = "trend_short+death_cross+funding"

    return {
        "equity_band": equity_band,
        "preferred_regime": current_regime,
        "preferred_edge": best_edge,
        "preferred_action": best_action,
        "preferred_setup": best_setup,
        "indicator_bias": indicator_bias,
        "best_stats": best_stats or {},
    }


def _analyse_recent_trades(history: list, n: int = 12) -> list[str]:
    recent = history[-n:] if len(history) >= n else history
    lines: list[str] = []
    if not recent:
        return lines

    wins = sum(1 for t in recent if float(t.get("pnl") or 0) > 0)
    losses = sum(1 for t in recent if float(t.get("pnl") or 0) < 0)
    pnl_sum = sum(float(t.get("pnl") or 0) for t in recent)
    wr = wins / len(recent) * 100 if recent else 0

    lines.append(f"📊 <b>Siste {len(recent)} trades:</b> {wins}W/{losses}L (WR {wr:.0f}%) | PnL {pnl_sum:+.2f}")

    streak = 0
    streak_sign = None
    for t in reversed(recent):
        p = float(t.get("pnl") or 0)
        s = 1 if p > 0 else -1 if p < 0 else 0
        if s == 0:
            break
        if streak_sign is None:
            streak_sign = s
        if s == streak_sign:
            streak += 1
        else:
            break

    if streak >= 3:
        word = "vinnende" if streak_sign == 1 else "tapende"
        lines.append(f"⚡ <b>Streak:</b> {streak} {word} trades på rad")

    last3 = recent[-3:]
    l3_str = " / ".join(
        f"{'✅' if float(t.get('pnl') or 0) > 0 else '❌'} {t.get('type', '?')} {float(t.get('pnl') or 0):+.2f}"
        for t in last3
    )
    lines.append(f"🕐 Siste 3: {l3_str}")

    return lines


def _analyse_regime_opportunity(state: SharedState) -> list[str]:
    lines: list[str] = []
    market = state.market
    ind = state.indicator

    adx = market.adx
    trend = market.trend
    rsi = ind.rsi
    change = market.btc_change24 * 100

    regime_label = "Sideveis/chop" if adx < 18 else ("Svakt trend" if adx < 25 else "Sterk trend")
    lines.append(f"📈 <b>Marked nå:</b> {trend} | ADX {adx:.1f} ({regime_label}) | RSI {rsi:.0f} | BTC {change:+.1f}% 24h")

    if adx > 25 and trend == "BULL" and rsi < 70:
        lines.append("✅ <b>GRØNT LYS:</b> Momentum-marked med ADX>25 og BULL – prioriter LONG breakouts!")
    elif adx > 25 and trend == "BEAR" and rsi > 30:
        lines.append("⚠️ <b>BEAR MOMENTUM:</b> ADX>25 og nedtrend – pass på LONG, short er farlig men mulig")
    elif adx < 18:
        if rsi <= 38:
            lines.append("🔄 <b>Sideveis + oversold:</b> Mean-reversion LONG kan fungere (RSI lav)")
        elif rsi >= 62:
            lines.append("🔄 <b>Sideveis + overkjøpt:</b> Mean-reversion SHORT kan fungere (RSI høy)")
        else:
            lines.append("😴 <b>Chop-marked:</b> ADX<18 og RSI midt på – unngå nye posisjoner")
    else:
        lines.append(f"⏳ <b>Overgangsmarked:</b> ADX {adx:.1f} – vent på retning")

    if change > 2.0 and trend == "BULL" and adx > 20:
        lines.append(f"🚀 <b>Grønn dag!</b> BTC +{change:.1f}% – økt konfidans for LONG setups")
    elif change > 1.0 and trend == "BULL":
        lines.append(f"📗 BTC +{change:.1f}% – bullish bias, men ADX {adx:.1f} (ikke momentum ennå)")

    fr = state.onchain.funding_rate * 100
    fz = state.onchain.funding_zscore
    if fz < -2.0:
        lines.append(f"💸 <b>Funding:</b> Svært negativ ({fr:.4f}%) – shorts betaler longs. LONG-fordel!")
    elif fz > 2.0:
        lines.append(f"💸 <b>Funding:</b> Svært positiv ({fr:.4f}%) – longs betaler shorts. Forsiktig med LONG")

    return lines


def _fetch_leader_candidates(symbols: list[str]) -> list[dict]:
    rows: list[dict] = []
    try:
        ticker_resp = requests.get(TICKER_URL, params={"category": "linear"}, timeout=10)
        ticker_resp.raise_for_status()
        ticker_map = {item["symbol"]: item for item in ticker_resp.json().get("result", {}).get("list", [])}
    except Exception:
        return rows

    for symbol in symbols:
        ticker = ticker_map.get(symbol)
        if not ticker:
            continue
        try:
            kline_resp = requests.get(
                KLINE_URL,
                params={"category": "linear", "symbol": symbol, "interval": "240", "limit": "140"},
                timeout=10,
            )
            kline_resp.raise_for_status()
            candles = list(reversed(kline_resp.json().get("result", {}).get("list", [])))
            if len(candles) < 60:
                continue

            closes = [float(c[4]) for c in candles]
            price = closes[-1]
            vwma55 = _vwma(candles, 55)
            vwma200 = _vwma(candles, min(200, len(candles)))
            adx = _adx(candles, 14)
            st_dir, _ = _supertrend(candles, 10, 3.0)
            support, resistance = _support_resistance(candles, price)

            trend = "BULL" if price > vwma55 and price > vwma200 else ("BEAR" if price < vwma55 and price < vwma200 else "NEUTRAL")
            chg24 = float(ticker.get("price24hPcnt", "0") or "0") * 100
            funding = float(ticker.get("fundingRate", "0") or "0") * 100
            support_gap = ((price - support) / price * 100) if support > 0 and price > 0 else 999.0
            resistance_gap = ((resistance - price) / price * 100) if resistance > 0 and price > 0 else 999.0

            long_score = 0
            short_score = 0

            if trend == "BULL":
                long_score += 3
            if st_dir == "UP":
                long_score += 2
            if chg24 > 2:
                long_score += 2
            elif chg24 > 0:
                long_score += 1
            if adx >= 20:
                long_score += 2
            elif adx >= 16:
                long_score += 1
            elif adx < 12:
                long_score -= 2
            if support_gap <= 2.0:
                long_score += 1
            if resistance_gap <= 1.0:
                long_score += 1

            if trend == "BEAR":
                short_score += 3
            if st_dir == "DOWN":
                short_score += 2
            if chg24 < -2:
                short_score += 2
            elif chg24 < 0:
                short_score += 1
            if adx >= 20:
                short_score += 2
            elif adx >= 16:
                short_score += 1
            elif adx < 12:
                short_score -= 2
            if resistance_gap <= 2.0:
                short_score += 1
            if support_gap <= 1.0:
                short_score += 1
            if funding > 0.01:
                short_score += 1

            # DOGE er tradbar, men skal behandles som opportunistisk coin.
            if symbol == "DOGEUSDT":
                if adx >= 20 and abs(chg24) >= 0.5:
                    long_score += 1
                    short_score += 1
                else:
                    long_score -= 1
                    short_score -= 1

            rows.append(
                {
                    "symbol": symbol,
                    "price": round(price, 4),
                    "trend": trend,
                    "st": st_dir,
                    "adx": round(adx, 1),
                    "chg24": round(chg24, 2),
                    "funding": round(funding, 4),
                    "support": round(support, 4),
                    "resistance": round(resistance, 4),
                    "support_gap": round(support_gap, 2),
                    "resistance_gap": round(resistance_gap, 2),
                    "long_score": long_score,
                    "short_score": short_score,
                }
            )
        except Exception:
            continue
    return rows


def _analyse_coin_leaders(state=None) -> list[str]:
    rows = _fetch_leader_candidates(LEADER_SYMBOLS)
    if not rows:
        return []

    lines: list[str] = ["🪙 <b>Toppkandidater nå:</b>"]
    longs = sorted(rows, key=lambda row: (row["long_score"], row["adx"], row["chg24"]), reverse=True)[:3]
    shorts = sorted(rows, key=lambda row: (row["short_score"], row["adx"], -row["chg24"]), reverse=True)[:2]

    for row in longs:
        lines.append(
            f"  • LONG {row['symbol']} | score {row['long_score']} | ADX {row['adx']:.1f} | "
            f"S {row['support']:.4f} ({row['support_gap']:.2f}%) | R {row['resistance']:.4f} ({row['resistance_gap']:.2f}%)"
        )
    for row in shorts:
        lines.append(
            f"  • SHORT {row['symbol']} | score {row['short_score']} | ADX {row['adx']:.1f} | "
            f"S {row['support']:.4f} ({row['support_gap']:.2f}%) | R {row['resistance']:.4f} ({row['resistance_gap']:.2f}%)"
        )

    best_long = longs[0] if longs else None
    best_short = shorts[0] if shorts else None
    if best_long and best_long["long_score"] >= 8 and best_long["adx"] >= 12:
        lines.append(f"  → Beste LONG-leder: {best_long['symbol']} ({best_long['trend']}/{best_long['st']}, +{best_long['chg24']:.2f}% 24h)")
    if best_short and best_short["short_score"] >= 6 and best_short["adx"] >= 12:
        lines.append(f"  → Beste SHORT-watch: {best_short['symbol']} ({best_short['trend']}/{best_short['st']}, {best_short['chg24']:+.2f}% 24h)")

    # Lagre beste kandidat for dynamisk symbol-bytte
    if state is not None:
        if longs and longs[0]["long_score"] >= 7 and longs[0]["adx"] >= 15:
            best = longs[0]
            state.next_symbol = best["symbol"]
            state.next_symbol_action = "LONG"
            state.next_symbol_score = best["long_score"]
        elif shorts and shorts[0]["short_score"] >= 7 and shorts[0]["adx"] >= 15:
            best = shorts[0]
            state.next_symbol = best["symbol"]
            state.next_symbol_action = "SHORT"
            state.next_symbol_score = best["short_score"]

    # Alltid vis BTC-status separat uansett rangering
    btc_row = next((r for r in rows if r["symbol"] == "BTCUSDT"), None)
    if btc_row:
        btc_signal = "🟢 LONG" if btc_row["long_score"] >= btc_row["short_score"] else "🔴 SHORT"
        btc_trend_icon = "↑" if btc_row["trend"] == "BULL" else ("↓" if btc_row["trend"] == "BEAR" else "→")
        lines.append(
            f"  🟡 BTC-watch: {btc_signal} | score L{btc_row['long_score']}/S{btc_row['short_score']} | "
            f"trend={btc_row['trend']}{btc_trend_icon} ST={btc_row['st']} ADX={btc_row['adx']:.1f} | "
            f"{btc_row['chg24']:+.2f}% 24h | $S={btc_row['support']:.0f} $R={btc_row['resistance']:.0f}"
        )

    return lines


def _detect_regime_change(prev_regime: str, state: SharedState) -> str:
    adx = state.market.adx
    trend = state.market.trend
    strat = state.strategy.regime

    if adx > 25 and trend in ("BULL", "BEAR"):
        regime = f"TREND_{trend}"
    elif adx < 18:
        regime = "CHOP"
    else:
        regime = f"NEUTRAL_{trend}"

    if strat and strat not in ("unknown", "ranging"):
        regime = f"{regime}|{strat}"

    if regime != prev_regime:
        return regime
    return ""


def _4h_review(state: SharedState) -> str:
    """
    Kjøres hvert 4. time. Analyserer siste avsluttede trades og justerer
    adaptive parametere (konfidens-gulv, SL/TP-offsetter) automatisk.
    Skriver endringer til dashboard_config.json via save_adaptive().
    """
    from runtime_config import load_adaptive, save_adaptive

    history = state.performance.trade_history or []
    # Bruk siste N avsluttede trades som proxy for «siste 4 timer»
    closed = [t for t in history if t.get("pnl") is not None]
    recent = closed[:8]  # Nyeste trades ligger først (insert(0, ...))

    if len(recent) < REVIEW_MIN_TRADES:
        return f"4h-review: Bare {len(recent)} trades — holder parametre uendret"

    wins    = sum(1 for t in recent if float(t.get("pnl") or 0) > 0)
    losses  = len(recent) - wins
    wr      = wins / len(recent) * 100
    pnl_sum = sum(float(t.get("pnl") or 0) for t in recent)
    r_vals  = [float(t["r_multiple"]) for t in recent if t.get("r_multiple") is not None]
    avg_r   = sum(r_vals) / len(r_vals) if r_vals else 0.0

    current   = load_adaptive()
    new_p     = dict(current)
    changes: list[str] = []

    # ── 1. Confidence-gulv ────────────────────────────────────────────────────
    # Dårlig periode: hev gulvet slik at vi kun handler på sterkere signaler.
    if wr < 30 and losses >= 3:
        new_floor = min(90, current["confidence_floor"] + 4)
        if new_floor != current["confidence_floor"]:
            changes.append(f"conf_floor {current['confidence_floor']}→{new_floor} (WR={wr:.0f}%)")
        new_p["confidence_floor"] = new_floor
    # Sterk periode: senk gulvet litt for å fange flere gode setups.
    elif wr >= 65 and wins >= 3:
        new_floor = max(60, current["confidence_floor"] - 3)
        if new_floor != current["confidence_floor"]:
            changes.append(f"conf_floor {current['confidence_floor']}→{new_floor} (WR={wr:.0f}%)")
        new_p["confidence_floor"] = new_floor

    # ── 2. TP-multiplikator offset (basert på gjennomsnittlig R) ─────────────
    if len(r_vals) >= 3:
        if avg_r < 0.4:  # Treffer SL for tidlig → la vinnerne løpe lenger
            new_tp_off = min(1.5, current["tp_mult_offset"] + 0.3)
            if round(new_tp_off, 2) != round(current["tp_mult_offset"], 2):
                changes.append(f"tp_offset {current['tp_mult_offset']:.1f}→{new_tp_off:.1f} (avgR={avg_r:.2f})")
            new_p["tp_mult_offset"] = new_tp_off
        elif avg_r >= 1.8:  # Vinnere er allerede sterke → trekk litt tilbake
            new_tp_off = max(-0.3, current["tp_mult_offset"] - 0.1)
            new_p["tp_mult_offset"] = new_tp_off

        # ── 3. SL-multiplikator offset (stram inn ved konsekvent dårlig R) ────
        if avg_r < 0.25 and pnl_sum < -0.5:
            new_sl_off = max(-0.4, current["sl_mult_offset"] - 0.2)
            if round(new_sl_off, 2) != round(current["sl_mult_offset"], 2):
                changes.append(f"sl_offset {current['sl_mult_offset']:.1f}→{new_sl_off:.1f} (avgR={avg_r:.2f})")
            new_p["sl_mult_offset"] = new_sl_off
        elif avg_r >= 1.5 and current["sl_mult_offset"] < 0:
            # Etter god periode: gjenopprett SL mot normal
            new_sl_off = min(0.0, current["sl_mult_offset"] + 0.1)
            new_p["sl_mult_offset"] = new_sl_off

    new_p["last_review"]        = time.time()
    new_p["last_change_summary"] = " | ".join(changes) if changes else "ingen endringer"
    save_adaptive(new_p)

    # ── 4. Missed entries backlog-analyse ────────────────────────────────────
    missed = list(getattr(state.performance, "missed_entries", []))[:40]
    if missed:
        from collections import Counter
        block_reasons = Counter(m["reason"].split(":")[0] for m in missed)
        top_blocker, top_count = block_reasons.most_common(1)[0]
        missed_pct = top_count / len(missed) * 100
        # Hvis squeeze_guard blokkerer >40% av missed og vi er i sterk trend → notér
        if top_blocker == "squeeze_guard" and missed_pct > 40:
            changes.append(f"NB: squeeze_guard blokkerte {top_count}/{len(missed)} signaler")
        # Hvis conf_floor blokkerte >35% → hintér at gulvet kanskje er for høyt
        if top_blocker == "conf_floor" and missed_pct > 35:
            changes.append(f"NB: conf_floor blokkerte {top_count}/{len(missed)} signaler — vurder å senke")

    summary = f"4h-review ({len(recent)} trades, WR {wr:.0f}%, PnL {pnl_sum:+.2f}$, avgR {avg_r:.2f})"
    if missed:
        summary += f" | {len(missed)} missede entries"
    if changes:
        summary += " → Justeringer: " + " | ".join(changes)
    else:
        summary += " → Parametre uendret"
    return summary


def _closed_trade_stats(history: list, n: int = 12) -> tuple[int, float, float]:
    closed = [t for t in history if t.get("pnl") is not None]
    sample = closed[-n:] if len(closed) >= n else closed
    if not sample:
        return 0, 0.0, 0.0
    wins = sum(1 for t in sample if float(t.get("pnl") or 0) > 0)
    wr = wins / len(sample) * 100
    pnl_sum = sum(float(t.get("pnl") or 0) for t in sample)
    return len(sample), wr, pnl_sum


def _coach_target_tactics(state: SharedState) -> tuple[str, str, str]:
    history = state.performance.trade_history or []
    n, recent_wr, recent_pnl = _closed_trade_stats(history, n=12)

    adx = float(state.market.adx or 0.0)
    trend = str(state.market.trend or "NEUTRAL")
    rsi = float(state.indicator.rsi or 50.0)
    btc_change24 = float(getattr(state.market, "btc_change24", 0.0) or 0.0)
    strat_regime = str(getattr(state.strategy, "regime", "unknown") or "unknown")
    strat_edge = str(getattr(state.strategy, "edge", "none") or "none")
    strat_tactic = str(getattr(state.strategy, "tactic", "WAIT") or "WAIT")
    mtf_aligned = bool(getattr(state.strategy, "mtf_aligned", False))
    supertrend = str(getattr(state.market, "supertrend", "NEUTRAL") or "NEUTRAL")
    vwap = float(getattr(state.indicator, "vwap", 0.0) or 0.0)
    price = float(getattr(state, "price", 0.0) or 0.0)

    profile = "auto"
    sideways_mode = "auto"
    reason = f"Coach: holder auto (ADX {adx:.1f}, trend {trend}, rsi {rsi:.0f})"

    bull_continuation = (
        trend == "BULL"
        and adx >= 20
        and btc_change24 >= 0.025
        and rsi <= 62
        and strat_edge in ("liquidity_hunt", "momentum")
        and strat_tactic in ("LONG", "SCALP_LONG")
        and mtf_aligned
        and recent_pnl > -0.5
    )
    bullish_chop_continuation = (
        trend == "BULL"
        and supertrend == "UP"
        and adx >= 13
        and 46 <= rsi <= 64
        and price >= vwap * 0.998 if vwap > 0 else True
        and strat_tactic in ("LONG", "SCALP_LONG")
        and strat_edge in ("liquidity_hunt", "momentum", "none")
        and recent_pnl > -1.0
    )

    if bull_continuation:
        profile = "aggressive"
        sideways_mode = "trend"
        reason = (
            f"Coach: BTC +{btc_change24 * 100:.1f}% i bull-regime (ADX {adx:.1f}) "
            f"med {strat_edge} → aggressive/trend"
        )
    elif bullish_chop_continuation:
        profile = "aggressive"
        sideways_mode = "auto"
        reason = (
            f"Coach: bullish BTC-squeeze (ADX {adx:.1f}, RSI {rsi:.0f}) "
            f"med {strat_tactic}/{strat_edge} → aggressive/auto"
        )
    elif adx >= 25 and trend == "BULL" and recent_wr >= 50:
        profile = "aggressive"
        sideways_mode = "trend"
        reason = f"Coach: momentum BULL + god WR ({recent_wr:.0f}%) → aggressive/trend"
    elif adx >= 25 and trend == "BEAR":
        profile = "defensive"
        sideways_mode = "trend"
        reason = "Coach: bearish momentum → defensive/trend"
    elif adx < 18:
        profile = "defensive"
        sideways_mode = "pause" if recent_wr < 45 else "grid"
        reason = f"Coach: chop-regime ADX {adx:.1f} → {profile}/{sideways_mode}"
    elif strat_regime in ("ranging", "accumulation") and adx < 22:
        profile = "defensive"
        sideways_mode = "grid" if recent_pnl >= 0 else "pause"
        reason = f"Coach: range/akkumulering og svak trend → {profile}/{sideways_mode}"

    if n >= 6 and recent_wr < 35:
        profile = "defensive"
        sideways_mode = "pause"
        reason = f"Coach: svak sisteperiode (WR {recent_wr:.0f}%) → defensive/pause"

    return profile, sideways_mode, reason


def _apply_coach_tactics(state: SharedState, last_change_ts: float, force: bool = False) -> tuple[float, str]:
    cfg = load_config()
    curr_profile = str(cfg.get("profile", "auto"))
    curr_sideways = str(cfg.get("sideways_mode", "auto"))
    auto_tuning = bool(cfg.get("auto_tuning", True))

    prefs = _best_combo_preferences(state, _load_brain())
    pref_cfg = dict(cfg)
    pref_cfg.update({
        "equity_band": prefs.get("equity_band", ""),
        "preferred_regime": prefs.get("preferred_regime", ""),
        "preferred_edge": prefs.get("preferred_edge", ""),
        "preferred_action": prefs.get("preferred_action", ""),
        "preferred_setup": prefs.get("preferred_setup", ""),
        "indicator_bias": prefs.get("indicator_bias", ""),
    })

    # Del preferansene direkte i runtime-state for coordinator (robust mot config race).
    with state._lock:
        state.coach_prefs = {
            "equity_band": prefs.get("equity_band", ""),
            "preferred_regime": prefs.get("preferred_regime", ""),
            "preferred_edge": prefs.get("preferred_edge", ""),
            "preferred_action": prefs.get("preferred_action", ""),
            "preferred_setup": prefs.get("preferred_setup", ""),
            "indicator_bias": prefs.get("indicator_bias", ""),
        }

    save_config(pref_cfg)

    # Manuell alpha-lås: ikke la coach overskrive brukerens alpha-oppsett.
    if curr_profile == "alpha":
        return last_change_ts, (
            f"Coach: alpha-lås aktiv (beholder alpha-konfig) | "
            f"Beste kombo {prefs.get('preferred_setup', 'ukjent')} | "
            f"indikatorer={prefs.get('indicator_bias', 'ukjent')} | band={prefs.get('equity_band', 'ukjent')}"
        )

    if not auto_tuning:
        return last_change_ts, "Coach: auto_tuning er av"

    target_profile, target_sideways, coach_reason = _coach_target_tactics(state)
    if curr_profile == target_profile and curr_sideways == target_sideways:
        return last_change_ts, f"Coach: ingen endring ({curr_profile}/{curr_sideways})"

    now = time.time()
    if not force and last_change_ts > 0 and (now - last_change_ts) < COACH_MIN_INTERVAL:
        wait_s = int(COACH_MIN_INTERVAL - (now - last_change_ts))
        return last_change_ts, f"Coach: holder taktikk (cooldown {wait_s}s)"

    # Behold preferansefelter som nettopp ble skrevet, ellers kan de bli overskrevet.
    new_cfg = dict(pref_cfg)
    new_cfg["profile"] = target_profile
    new_cfg["sideways_mode"] = target_sideways
    save_config(new_cfg)

    return now, f"Coach oppdaterte tactics: {curr_profile}/{curr_sideways} → {target_profile}/{target_sideways} | {coach_reason}"


def _build_report(state: SharedState, brain: dict, cycle: int, coach_note: str) -> tuple[str, list[str]]:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines: list[str] = [f"🧭 <b>Kaptein-rapport #{cycle}</b>  {now}"]
    lines.append("─" * 32)

    lines += _analyse_regime_opportunity(state)
    lines.append("")

    leader_lines = _analyse_coin_leaders(state=state)
    if leader_lines:
        lines += leader_lines
        lines.append("")

    history = state.performance.trade_history or []
    lines += _analyse_recent_trades(history)
    lines.append("")

    brain_lines = _analyse_brain(brain)
    if brain_lines:
        lines += brain_lines
    else:
        lines.append("📖 Brain: Ikke nok data ennå (min 3 trades per setup)")

    prefs = _best_combo_preferences(state, brain)
    if prefs.get("preferred_setup"):
        lines.append(
            f"⭐ <b>Beste kombo nå:</b> {prefs['preferred_setup']} | "
            f"indikatorer={prefs['indicator_bias']} | band={prefs['equity_band']}"
        )

    lines.append("")
    lines.append(f"🧠 <b>Coach:</b> {coach_note}")
    lines.append("")

    lines.append("─" * 32)
    adx = state.market.adx
    trend = state.market.trend
    rsi = state.indicator.rsi
    change = state.market.btc_change24 * 100

    if adx > 22 and trend == "BULL" and change > 1.5:
        reco = "🎯 <b>Kaptein sier:</b> GRØNT MARKED – øk konfidens på LONG setups. Ikke gå glipp av momentum."
        tags = ["BULLISH_MOMENTUM"]
    elif adx > 22 and trend == "BEAR":
        reco = "🎯 <b>Kaptein sier:</b> Nedtrend med momentum – defensiv modus. SHORT kun ved høy konfidans."
        tags = ["BEARISH_MOMENTUM"]
    elif adx < 18 and 40 <= rsi <= 60:
        reco = "🎯 <b>Kaptein sier:</b> Chop-marked – vent på breakout eller ekstreme RSI-nivåer."
        tags = ["AVOID_CHOP"]
    elif adx < 18 and rsi <= 38:
        reco = "🎯 <b>Kaptein sier:</b> Sideveis + oversold – mean-reversion LONG er favoritt."
        tags = ["REVERSION_LONG"]
    elif adx < 18 and rsi >= 62:
        reco = "🎯 <b>Kaptein sier:</b> Sideveis + overkjøpt – mean-reversion SHORT er favoritt."
        tags = ["REVERSION_SHORT"]
    else:
        reco = "🎯 <b>Kaptein sier:</b> Overgangsmarked – vær tålmodig, vent på klarere signal."
        tags = ["WAIT"]

    lines.append(reco)
    return "\n".join(lines), tags


def run(state: SharedState) -> None:
    print("[PatternAgent] Starter kaptein-agent (intervall: 60 min)")
    cycle = 0
    prev_regime = ""
    last_report_ts = 0.0
    last_coach_change_ts = 0.0
    last_4h_review_ts = 0.0

    while state.is_running:
        if state.market.updated == 0.0 or state.indicator.updated == 0.0:
            time.sleep(10)
            continue

        now = time.time()
        elapsed = now - last_report_ts
        curr_regime = _detect_regime_change(prev_regime, state)
        regime_changed = bool(curr_regime) and prev_regime != ""

        trigger_hour = elapsed >= SLEEP_SECS
        trigger_regime = regime_changed and elapsed >= 300

        if not (trigger_hour or trigger_regime):
            time.sleep(15)
            continue

        # ── 4h adaptive gjennomgang ────────────────────────────────────────
        if (time.time() - last_4h_review_ts) >= REVIEW_INTERVAL:
            review_note = _4h_review(state)
            last_4h_review_ts = time.time()
            print(f"  🔁 {review_note}")

        cycle += 1
        brain = _load_brain()
        last_coach_change_ts, coach_note = _apply_coach_tactics(
            state,
            last_coach_change_ts,
            force=trigger_regime,
        )
        report, tags = _build_report(state, brain, cycle, coach_note)

        if "Coach oppdaterte tactics" in coach_note:
            tags.append("COACH_TACTIC_CHANGE")

        if trigger_regime:
            report += f"\n\n🔀 <b>Regime-endring!</b> {prev_regime} → {curr_regime}"

        cfg = load_config()
        _append_log(
            {
                "ts": now,
                "time": datetime.now(timezone.utc).isoformat(),
                "cycle": cycle,
                "tags": tags,
                "regime": curr_regime or prev_regime,
                "adx": state.market.adx,
                "trend": state.market.trend,
                "rsi": state.indicator.rsi,
                "btc_24h": round(state.market.btc_change24 * 100, 2),
                "pnl": state.performance.total_pnl,
                "wr": round(state.performance.win_rate, 1),
                "profile": cfg.get("profile", "auto"),
                "sideways_mode": cfg.get("sideways_mode", "auto"),
                "coach_note": coach_note,
                "report": report,
            }
        )

        _telegram(report)

        print(f"\n{'=' * 55}")
        print(f"[PatternAgent] Syklus #{cycle}")
        for line in report.split("\n"):
            clean = re.sub(r"<[^>]+>", "", line)
            if clean.strip():
                print(f"  {clean}")
        print(f"{'=' * 55}\n")

        if curr_regime:
            prev_regime = curr_regime

        last_report_ts = now

    print("[PatternAgent] Stoppet.")
