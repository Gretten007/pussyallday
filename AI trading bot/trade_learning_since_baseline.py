from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

BASE_DIR = Path(__file__).parent
LOGS_DIR = BASE_DIR / "logs"
SUMMARY_PATH = LOGS_DIR / "trade_learning_summary.json"
BASELINE_PATH = LOGS_DIR / "trade_learning_baseline.json"
DELTA_REPORT_PATH = LOGS_DIR / "trade_learning_since_baseline.txt"


def _read_json(path: Path, default: dict | None = None) -> dict:
    if default is None:
        default = {}
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return dict(default)
    return dict(default)


def _snapshot_from_summary(summary: dict) -> dict:
    overall = summary.get("overall", {}) if isinstance(summary, dict) else {}
    return {
        "ts": time.time(),
        "trades": int(overall.get("trades", 0) or 0),
        "wins": int(overall.get("wins", 0) or 0),
        "losses": int(overall.get("losses", 0) or 0),
        "total_pnl": float(overall.get("total_pnl", 0.0) or 0.0),
    }


def _fmt(v: float) -> str:
    return f"{v:+.4f}"


def _write_report(lines: list[str]) -> None:
    LOGS_DIR.mkdir(exist_ok=True)
    DELTA_REPORT_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> None:
    p = argparse.ArgumentParser(description="Delta learning report since baseline")
    p.add_argument("--reset-now", action="store_true", help="Set baseline to current summary")
    args = p.parse_args()

    summary = _read_json(SUMMARY_PATH, {})
    if not summary:
        print("Ingen trade_learning_summary.json funnet ennå.")
        return

    current = _snapshot_from_summary(summary)

    if args.reset_now or not BASELINE_PATH.exists():
        BASELINE_PATH.write_text(json.dumps(current, indent=2, ensure_ascii=False), encoding="utf-8")
        lines = [
            "TRADE DELTA FRA NÅ (BASELINE SATT)",
            f"Tidspunkt: {time.strftime('%Y-%m-%d %H:%M:%S')}",
            "",
            f"Trades: {current['trades']}",
            f"Wins/Losses: {current['wins']}/{current['losses']}",
            f"Total PnL: {_fmt(current['total_pnl'])}",
            "",
            "Baseline er satt. Kjør scriptet igjen uten --reset-now for delta siden nå.",
        ]
        _write_report(lines)
        print("\n".join(lines))
        return

    baseline = _read_json(BASELINE_PATH, {})
    delta_trades = current["trades"] - int(baseline.get("trades", 0) or 0)
    delta_wins = current["wins"] - int(baseline.get("wins", 0) or 0)
    delta_losses = current["losses"] - int(baseline.get("losses", 0) or 0)
    delta_pnl = current["total_pnl"] - float(baseline.get("total_pnl", 0.0) or 0.0)

    lines = [
        "TRADE DELTA FRA BASELINE",
        f"Generert: {time.strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        f"Nye trades: {delta_trades}",
        f"Nye wins/losses: {delta_wins}/{delta_losses}",
        f"Delta PnL: {_fmt(delta_pnl)}",
        "",
        "Nå-status totalt:",
        f"Trades: {current['trades']}",
        f"Wins/Losses: {current['wins']}/{current['losses']}",
        f"Total PnL: {_fmt(current['total_pnl'])}",
    ]
    _write_report(lines)
    print("\n".join(lines))


if __name__ == "__main__":
    main()
