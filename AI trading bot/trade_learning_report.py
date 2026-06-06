from __future__ import annotations

import json
from collections import Counter
from datetime import datetime
from pathlib import Path

LOG_DIR = Path(__file__).parent / "logs"
JOURNAL_PATH = LOG_DIR / "trade_journal.jsonl"
SUMMARY_PATH = LOG_DIR / "trade_learning_summary.json"
REPORT_PATH = LOG_DIR / "trade_learning_report_latest.txt"
MAX_ROWS = 300


def _load_journal(path: Path, max_rows: int) -> list[dict]:
    if not path.exists():
        return []

    rows: list[dict] = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue

    if max_rows > 0:
        return rows[-max_rows:]
    return rows


def _safe_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except Exception:
        return default


def _top_items(counter: Counter, n: int = 3) -> list[tuple[str, int]]:
    return [(k, v) for k, v in counter.most_common(n) if v > 0]


def build_report(rows: list[dict], summary: dict) -> str:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if not rows:
        return (
            f"TRADE LEARNING RAPPORT\n"
            f"Generert: {now}\n\n"
            "Ingen trades i trade_journal.jsonl enda.\n"
            "Kjor noen trades og kjør rapporten pa nytt.\n"
        )

    pnl_values = [_safe_float(r.get("pnl_usd", 0.0)) for r in rows]
    mfe_values = [_safe_float(r.get("mfe_usd", 0.0)) for r in rows]
    mae_values = [_safe_float(r.get("mae_usd_abs", 0.0)) for r in rows]
    missed_values = [_safe_float(r.get("missed_upside_usd", 0.0)) for r in rows]
    capture_values = [
        _safe_float(r.get("capture_ratio"), -1.0)
        for r in rows
        if r.get("capture_ratio") is not None
    ]

    wins = sum(1 for p in pnl_values if p > 0)
    losses = len(pnl_values) - wins
    total_pnl = sum(pnl_values)
    avg_pnl = total_pnl / len(pnl_values)

    total_mfe = sum(mfe_values)
    total_mae = sum(mae_values)
    total_missed = sum(missed_values)

    strengths = Counter()
    improvements = Counter()

    for r in rows:
        pnl = _safe_float(r.get("pnl_usd", 0.0))
        cap = r.get("capture_ratio")
        cap_f = _safe_float(cap, -1.0) if cap is not None else -1.0
        exit_reason = str(r.get("exit_reason", "UNKNOWN") or "UNKNOWN")
        lesson = str(r.get("lesson", "") or "")

        if pnl > 0:
            strengths[f"Profitabel exit ({exit_reason})"] += 1
        if cap_f >= 0.60:
            strengths["God gevinst-capture (>= 0.60)"] += 1
        if _safe_float(r.get("mae_usd_abs", 0.0)) <= max(1.0, abs(pnl) * 0.5):
            strengths["Kontrollert nedside under trade"] += 1

        if _safe_float(r.get("missed_upside_usd", 0.0)) >= 3.0:
            improvements["Stor ubrukt oppside (>=$3)"] += 1
        if pnl <= 0 and _safe_float(r.get("mfe_usd", 0.0)) > 0:
            improvements["Snudde fra gevinst til tap"] += 1
        if lesson:
            improvements[f"Lesson: {lesson}"] += 1

    top_strengths = _top_items(strengths, 3)
    top_improvements = _top_items(improvements, 3)

    by_symbol = summary.get("by_symbol", {}) if isinstance(summary, dict) else {}
    symbol_lines: list[str] = []
    for sym, data in sorted(by_symbol.items(), key=lambda x: _safe_float(x[1].get("total_pnl", 0.0)), reverse=True)[:5]:
        symbol_lines.append(
            f"- {sym}: pnl={_safe_float(data.get('total_pnl', 0.0)):.2f}, "
            f"trades={int(_safe_float(data.get('trades', 0)))}"
        )

    avg_capture = (sum(capture_values) / len(capture_values)) if capture_values else 0.0
    dd_proxy = max(mae_values) if mae_values else 0.0

    lines = [
        "TRADE LEARNING RAPPORT",
        f"Generert: {now}",
        "",
        "Nokkelstatus (siste journal-vindu)",
        f"- Trades analysert: {len(rows)}",
        f"- Wins/Losses: {wins}/{losses}",
        f"- Total PnL: {total_pnl:.2f}",
        f"- Snitt PnL per trade: {avg_pnl:.2f}",
        f"- Total oppside (MFE): {total_mfe:.2f}",
        f"- Total nedside (MAE abs): {total_mae:.2f}",
        f"- Ubrukt oppside: {total_missed:.2f}",
        f"- Snitt capture-ratio: {avg_capture:.3f}",
        f"- Worst intratrade drawdown-proxy (MAE abs max): {dd_proxy:.2f}",
        "",
        "Top 3 styrker",
    ]

    if top_strengths:
        lines.extend([f"- {name}: {count}" for name, count in top_strengths])
    else:
        lines.append("- Ingen tydelige styrker enda (for lite datagrunnlag).")

    lines.append("")
    lines.append("Top 3 forbedringer")
    if top_improvements:
        lines.extend([f"- {name}: {count}" for name, count in top_improvements])
    else:
        lines.append("- Ingen tydelige forbedringspunkter enda (for lite datagrunnlag).")

    lines.append("")
    lines.append("Per symbol (fra kumulativ summary)")
    if symbol_lines:
        lines.extend(symbol_lines)
    else:
        lines.append("- Ingen symbolsammendrag enda.")

    lines.append("")
    lines.append("Anbefalt neste justering")
    if total_missed > max(5.0, abs(total_pnl) * 0.6):
        lines.append("- Prioriter exit/tailing-optimalisering: vi etterlater mye oppside.")
    elif losses > wins:
        lines.append("- Prioriter entry-kvalitet/filter: losses dominerer i dette vinduet.")
    else:
        lines.append("- Prioriter posisjonsforvaltning for a oke capture ytterligere.")

    return "\n".join(lines) + "\n"


def main() -> None:
    LOG_DIR.mkdir(exist_ok=True)
    rows = _load_journal(JOURNAL_PATH, MAX_ROWS)

    try:
        summary = json.loads(SUMMARY_PATH.read_text(encoding="utf-8")) if SUMMARY_PATH.exists() else {}
    except Exception:
        summary = {}

    report_text = build_report(rows, summary)
    REPORT_PATH.write_text(report_text, encoding="utf-8")
    print(report_text, end="")
    print(f"Rapport lagret: {REPORT_PATH}")


if __name__ == "__main__":
    main()
