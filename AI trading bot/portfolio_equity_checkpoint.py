from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

BASE_DIR = Path(__file__).parent
LOGS_DIR = BASE_DIR / "logs"
BASELINE_PATH = LOGS_DIR / "portfolio_equity_baseline.json"
REPORT_PATH = LOGS_DIR / "portfolio_equity_since_baseline.txt"


def _read_json(path: Path, default: dict | None = None) -> dict:
    if default is None:
        default = {}
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return dict(default)
    return dict(default)


def _collect_equity(symbols: list[str]) -> dict:
    out = {}
    for sym in symbols:
        state_path = BASE_DIR / f"bot_state_{sym}.json"
        if not state_path.exists():
            out[sym] = 0.0
            continue
        data = _read_json(state_path, {})
        perf = data.get("performance", {}) if isinstance(data, dict) else {}
        eq = float(perf.get("paper_equity", perf.get("equity", 0.0)) or 0.0)
        out[sym] = round(eq, 6)
    return out


def _fmt(v: float) -> str:
    return f"{v:+.4f}"


def main() -> None:
    p = argparse.ArgumentParser(description="Portfolio equity checkpoint since baseline")
    p.add_argument("--symbols", default="ZECUSDT,HYPEUSDT,TONUSDT,XLMUSDT")
    p.add_argument("--reset-now", action="store_true")
    args = p.parse_args()

    symbols = [s.strip().upper() for s in str(args.symbols).split(",") if s.strip()]
    LOGS_DIR.mkdir(exist_ok=True)

    current = {
        "ts": time.time(),
        "symbols": symbols,
        "equity_by_symbol": _collect_equity(symbols),
    }
    current["total_equity"] = round(sum(current["equity_by_symbol"].values()), 6)

    if args.reset_now or not BASELINE_PATH.exists():
        BASELINE_PATH.write_text(json.dumps(current, indent=2, ensure_ascii=False), encoding="utf-8")
        lines = [
            "PORTFOLIO BASELINE SATT",
            f"Tidspunkt: {time.strftime('%Y-%m-%d %H:%M:%S')}",
            f"Total equity: {current['total_equity']:.4f}",
            "Per symbol:",
        ]
        for sym in symbols:
            lines.append(f"- {sym}: {current['equity_by_symbol'].get(sym, 0.0):.4f}")
        REPORT_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
        print("\n".join(lines))
        return

    baseline = _read_json(BASELINE_PATH, {})
    base_map = baseline.get("equity_by_symbol", {}) if isinstance(baseline, dict) else {}
    cur_map = current.get("equity_by_symbol", {})

    total_delta = current["total_equity"] - float(baseline.get("total_equity", 0.0) or 0.0)

    lines = [
        "PORTFOLIO ENDRING FRA BASELINE",
        f"Generert: {time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"Total equity nå: {current['total_equity']:.4f}",
        f"Delta siden baseline: {_fmt(total_delta)}",
        "",
        "Per symbol delta:",
    ]

    for sym in symbols:
        cur_v = float(cur_map.get(sym, 0.0) or 0.0)
        base_v = float(base_map.get(sym, 0.0) or 0.0)
        lines.append(f"- {sym}: {cur_v:.4f} ({_fmt(cur_v - base_v)})")

    REPORT_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
