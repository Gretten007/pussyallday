"""
alpha_review.py — 4-timers alpha-review agent for GridGrim.

Kjøres automatisk (eller manuelt: python alpha_review.py) og analyserer:
  1. brain.json: finn tapende setup-kombinasjoner → legg til i BLOCKED_SETUPS
  2. trade_history: finn mønstre (posisjonslengde, exit-timing, PnL/R)
  3. Premature exits: tell TIME_CAPPED og signal-reversals
  4. Alpha-søk: finn uutnyttede vinnende setups som ikke trigges
  5. Skriv rapport til alpha_review_latest.json og printer summary

Kjøres automatisk hvert 4. time fra supervisor hvis satt opp med:
  --auto-review  (legges til i supervisor-argumenter)
"""
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BASE = Path(__file__).parent
BRAIN_FILE  = BASE / "brain.json"
REPORT_FILE = BASE / "alpha_review_latest.json"

# Terskler som avgjør om et setup blokkeres
MIN_TRADES_TO_JUDGE = 4      # Minst N trades for å vurdere
MAX_WIN_RATE_TO_BLOCK = 0.28  # Blokkér hvis WR < 28%
MAX_PNL_TO_BLOCK = -0.50     # Blokkér hvis total PnL < -$0.50

# Alpha-terskler
MIN_WIN_RATE_ALPHA = 0.55    # WR > 55% = interessant alpha
MIN_PNL_ALPHA = 0.50          # Total PnL > $0.50 = interessant


def load_brain() -> dict:
    try:
        return json.loads(BRAIN_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def load_state() -> dict:
    """Laster bot_state for aktivt symbol."""
    import glob
    candidates = list(BASE.glob("bot_state_*.json"))
    if not candidates:
        return {}
    best = max(candidates, key=lambda p: p.stat().st_mtime)
    try:
        return json.loads(best.read_text(encoding="utf-8"))
    except Exception:
        return {}


def analyse_brain(brain: dict) -> dict:
    blocked_now = []
    alpha_setups = []
    warnings = []

    for key, stats in brain.items():
        wins   = stats.get("wins", 0)
        losses = stats.get("losses", 0)
        pnl    = float(stats.get("total_pnl", 0))
        total  = wins + losses
        if total < MIN_TRADES_TO_JUDGE:
            continue
        wr = wins / total

        if wr <= MAX_WIN_RATE_TO_BLOCK and pnl <= MAX_PNL_TO_BLOCK:
            blocked_now.append({
                "setup": key,
                "win_rate": round(wr * 100, 1),
                "total_pnl": round(pnl, 4),
                "trades": total,
                "verdict": "BLOKKÉR",
            })

        if wr >= MIN_WIN_RATE_ALPHA and pnl >= MIN_PNL_ALPHA:
            alpha_setups.append({
                "setup": key,
                "win_rate": round(wr * 100, 1),
                "total_pnl": round(pnl, 4),
                "trades": total,
                "verdict": "ALPHA – utnytt mer",
            })

        if 0.28 < wr < 0.45 and total >= 6:
            warnings.append({
                "setup": key,
                "win_rate": round(wr * 100, 1),
                "total_pnl": round(pnl, 4),
                "trades": total,
                "verdict": "ADVARSEL – lav WR, vurder blokkering",
            })

    return {
        "blocked": blocked_now,
        "alpha": alpha_setups,
        "warnings": warnings,
    }


def analyse_trades(state: dict) -> dict:
    perf = state.get("performance", {})
    history = perf.get("trade_history", [])
    if not history:
        return {"note": "Ingen trade_history ennå"}

    now = datetime.now(timezone.utc).timestamp()
    cutoff_4h = now - 4 * 3600

    # Recent trades (siste 4 timer)
    recent = [t for t in history if _ts(t.get("exit_time")) >= cutoff_4h]

    # Premature exits
    time_capped   = [t for t in history if (t.get("exit_reason") or "") == "TIME_CAPPED"]
    reversals     = [t for t in history if "REVERSAL" in (t.get("exit_reason") or "")]

    # PnL-statistikk
    all_pnls = [float(t.get("pnl", 0) or 0) for t in history]
    wins_all = [p for p in all_pnls if p > 0]
    loss_all = [p for p in all_pnls if p < 0]

    avg_win  = sum(wins_all) / len(wins_all)  if wins_all else 0
    avg_loss = sum(loss_all) / len(loss_all)  if loss_all else 0
    r_multiple = abs(avg_win / avg_loss) if avg_loss != 0 else 0

    # Gjennomsnittlig holdetid
    durations = []
    for t in history:
        e = _ts(t.get("entry_time"))
        x = _ts(t.get("exit_time"))
        if e > 0 and x > e:
            durations.append((x - e) / 60)
    avg_hold_min = sum(durations) / len(durations) if durations else 0

    # Premature-rate
    tc_with_profit = [t for t in time_capped if float(t.get("pnl", 0) or 0) > 0]

    return {
        "recent_4h_count": len(recent),
        "recent_4h_pnl": round(sum(float(t.get("pnl", 0) or 0) for t in recent), 4),
        "time_capped_count": len(time_capped),
        "time_capped_profitable": len(tc_with_profit),
        "reversals_count": len(reversals),
        "avg_hold_min": round(avg_hold_min, 1),
        "r_multiple": round(r_multiple, 2),
        "avg_win": round(avg_win, 4),
        "avg_loss": round(avg_loss, 4),
        "total_trades": len(history),
    }


def _ts(s: Any) -> float:
    if not s:
        return 0.0
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def generate_recommendations(brain_analysis: dict, trade_analysis: dict) -> list[str]:
    recs = []

    for b in brain_analysis["blocked"]:
        recs.append(
            f"[BLOKKÉR] setup: {b['setup']} "
            f"(WR={b['win_rate']}%, PnL={b['total_pnl']}, N={b['trades']})"
        )

    for a in brain_analysis["alpha"]:
        recs.append(
            f"[ALPHA] {a['setup']} "
            f"(WR={a['win_rate']}%, PnL=+{a['total_pnl']}, N={a['trades']})"
        )

    for w in brain_analysis["warnings"]:
        recs.append(
            f"[ADVARSEL] Svak setup: {w['setup']} "
            f"(WR={w['win_rate']}%, PnL={w['total_pnl']}, N={w['trades']})"
        )

    tc = trade_analysis.get("time_capped_count", 0)
    tc_p = trade_analysis.get("time_capped_profitable", 0)
    if tc >= 3 and tc_p >= 2:
        recs.append(
            f"[TIDSSTOPP] {tc} exits, herav {tc_p} med positiv PnL -> "
            f"vurder å øke _pos_limit_min for alpha-profil"
        )

    r = trade_analysis.get("r_multiple", 0)
    if 0 < r < 1.2:
        recs.append(
            f"[R-MULT LITEN] {r:.2f} (bor > 1.5) -> TP for tidlig ELLER SL for tett"
        )
    elif r >= 2.0:
        recs.append(f"[OK] Sterk R-multippel: {r:.2f} -- behold navarende SL/TP-niver")

    avg_hold = trade_analysis.get("avg_hold_min", 0)
    if 0 < avg_hold < 20:
        recs.append(
            f"[KORT HOLD] Snitt holdetid {avg_hold:.0f} min er veldig kort -> "
            f"mulig prematur exit fra konfidensfall"
        )

    if not recs:
        recs.append("[OK] Ingen kritiske funn -- strategien ser OK ut akkurat na")

    return recs


def run_review() -> dict:
    brain  = load_brain()
    state  = load_state()

    brain_a  = analyse_brain(brain)
    trade_a  = analyse_trades(state)
    recs     = generate_recommendations(brain_a, trade_a)

    report = {
        "tidspunkt": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "brain_analyse": brain_a,
        "trade_analyse": trade_a,
        "anbefalinger": recs,
    }

    REPORT_FILE.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def print_report(report: dict):
    sep = "=" * 60
    print("\n" + sep)
    print(f"  [ALPHA REVIEW] {report['tidspunkt']}")
    print(sep)

    ta = report["trade_analyse"]
    if "note" not in ta:
        print(f"\n  Trades totalt: {ta.get('total_trades')} | "
              f"Snitt holdetid: {ta.get('avg_hold_min')} min | "
              f"R-multippel: {ta.get('r_multiple')}")
        print(f"  Siste 4t: {ta.get('recent_4h_count')} trades, "
              f"PnL={ta.get('recent_4h_pnl'):+.4f}")
        print(f"  TIME_CAPPED: {ta.get('time_capped_count')} "
              f"(herav {ta.get('time_capped_profitable')} profitabelt avbrutt)")

    print("\n  ANBEFALINGER:")
    for r in report["anbefalinger"]:
        # Strip emojis that break cp1252 on Windows terminals
        safe_r = r.encode("ascii", "replace").decode("ascii")
        print(f"    {safe_r}")

    print(f"\n  Rapport lagret: {REPORT_FILE.name}")
    print("=" * 60 + "\n")


if __name__ == "__main__":
    report = run_review()
    print_report(report)
