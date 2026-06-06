#!/usr/bin/env python3
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

PROJECT_DIR = Path(__file__).parent
LOG_DIR = PROJECT_DIR / "logs"
OUT_PATH = PROJECT_DIR / "opus_handoff.md"


def _read_json(path: Path) -> dict:
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {}


def _read_text(path: Path, max_chars: int = 4000) -> str:
    try:
        if path.exists():
            text = path.read_text(encoding="utf-8")
            return text[:max_chars].strip()
    except Exception:
        pass
    return ""


def _fmt_num(value, digits: int = 2) -> str:
    try:
        return f"{float(value):.{digits}f}"
    except Exception:
        return "0.00"


def main() -> int:
    readiness = _read_json(LOG_DIR / "live_readiness_status.json")
    proposed = _read_json(LOG_DIR / "proposed_params.json")
    tuning = _read_json(LOG_DIR / "tuning_guardian_report.json")
    alpha_review = _read_json(PROJECT_DIR / "alpha_review_latest.json")
    config = _read_json(PROJECT_DIR / "dashboard_config.json")
    trade_learning = _read_text(LOG_DIR / "trade_learning_report_latest.txt", max_chars=5000)

    readiness_metrics = readiness.get("metrics", {}) if isinstance(readiness, dict) else {}
    tuning_summary = tuning.get("summary", {}) if isinstance(tuning, dict) else {}
    alpha_brain = alpha_review.get("brain_analyse", {}) if isinstance(alpha_review, dict) else {}

    lines: list[str] = []
    lines.append("# Opus Handoff")
    lines.append("")
    lines.append(f"Generated: {datetime.now(timezone.utc).isoformat()}")
    lines.append("")
    lines.append("## Current Runtime")
    lines.append("")
    lines.append(f"- Profile: {config.get('profile', 'unknown')}")
    lines.append(f"- Preferred setup: {config.get('preferred_setup', '')}")
    lines.append(f"- Sideways mode: {config.get('sideways_mode', '')}")
    lines.append(f"- Readiness status: {readiness.get('status', 'UNKNOWN')}")
    lines.append(f"- Readiness symbol: {readiness.get('symbol', 'UNKNOWN')}")
    lines.append(f"- Closed trades: {readiness_metrics.get('closed_trades', 0)}")
    lines.append(f"- Win rate: {_fmt_num((readiness_metrics.get('win_rate', 0.0) or 0.0) * 100, 1)}%")
    lines.append(f"- Total pnl: {_fmt_num(readiness_metrics.get('total_pnl', 0.0), 2)}")
    lines.append(f"- Avg R: {_fmt_num(readiness_metrics.get('avg_r_multiple', 0.0), 3)}")
    lines.append("")
    lines.append("## Latest Review")
    lines.append("")
    for rec in alpha_review.get("anbefalinger", [])[:6]:
        lines.append(f"- {rec}")
    if not alpha_review.get("anbefalinger"):
        lines.append("- No alpha review recommendations found")
    lines.append("")
    lines.append("## Tuning Guardian")
    lines.append("")
    lines.append(f"- Eligible: {tuning_summary.get('eligible', False)}")
    lines.append(f"- Reason: {tuning_summary.get('reason', '')}")
    proposed_floor = ((proposed.get('proposed') or {}).get('adaptive') or {}).get('confidence_floor', '')
    lines.append(f"- Proposed confidence_floor: {proposed_floor}")
    oos = (tuning_summary.get("oos") or {}).get("metrics", {})
    lines.append(f"- OOS trades: {oos.get('n', 0)}")
    lines.append(f"- OOS avg pnl: {_fmt_num(oos.get('avg_pnl', 0.0), 4)}")
    lines.append(f"- OOS avg R: {_fmt_num(oos.get('avg_r', 0.0), 4)}")
    lines.append("")
    lines.append("## Architecture Notes")
    lines.append("")
    lines.append("- tuning_guardian is propose-only and does not auto-apply")
    lines.append("- categorical setup tuning is disabled to reduce overfitting")
    lines.append("- confidence_floor is enforced in supervisor live entry gating")
    lines.append("- backtesting_layer currently supports run(start, end) and allocation_overrides, but not confidence_floor param_override yet")
    lines.append("")
    lines.append("## Next Best Step")
    lines.append("")
    lines.append("Implement phase-1 adapter: extend backtesting_layer with read-only param_override for confidence_floor, then add identity test before any proposal is accepted.")
    lines.append("")
    if trade_learning:
        lines.append("## Trade Learning")
        lines.append("")
        lines.append("```text")
        lines.append(trade_learning)
        lines.append("```")
        lines.append("")
    lines.append("## Suggested Prompt")
    lines.append("")
    lines.append(
        "Continue from this handoff only. Assume earlier token-heavy discussion is expired. "
        "Focus on phase-1 backtesting_layer param_override for confidence_floor and identity-test design. "
        "Do not suggest auto-deploy; keep propose-only discipline."
    )

    OUT_PATH.write_text("\n".join(lines), encoding="utf-8")
    print(str(OUT_PATH))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
