from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

LOG_DIR = Path(__file__).parent / "logs"
JOURNAL_PATH = LOG_DIR / "trade_journal.jsonl"
STATUS_JSON_PATH = LOG_DIR / "live_readiness_status.json"
STATUS_TXT_PATH = LOG_DIR / "live_readiness_latest.txt"

MIN_CLOSED_TRADES = 50
MAX_ACCEPTABLE_DRAWDOWN_PROXY = 15.0
MIN_CAPTURE_RATIO = 0.30
MIN_WIN_RATE = 0.50
MIN_PNL_FLOOR = 0.0
MIN_AVG_R_MULTIPLE = 1.0
MAX_BAD_LESSON_RATIO = 0.60


def _safe_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except Exception:
        return default


def _load_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except Exception:
        return {}


def _load_journal(path: Path) -> list[dict]:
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
    return rows


def _latest_state_file(base_dir: Path, target_symbol: str = "") -> Path:
    candidates = sorted(base_dir.glob("bot_state_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not candidates:
        return base_dir / "bot_state.json"

    symbol = str(target_symbol or "").upper().strip()
    if symbol:
        symbol_candidates: list[Path] = []
        for p in candidates:
            state = _load_json(p)
            state_symbol = str(state.get("symbol", "") or "").upper().strip()
            if state_symbol == symbol:
                symbol_candidates.append(p)
        if symbol_candidates:
            candidates = symbol_candidates

    for p in candidates:
        state = _load_json(p)
        mode = str(state.get("mode", "") or "").upper()
        if "LIVE" in mode:
            return p

    return candidates[0]


def _evaluate() -> dict:
    base_dir = Path(__file__).parent
    preferred_symbol = str(os.getenv("READINESS_SYMBOL", "") or "").upper().strip()
    state_path = _latest_state_file(base_dir, preferred_symbol)
    state = _load_json(state_path)
    journal = _load_journal(JOURNAL_PATH)

    health = str((state.get("agent_health") or {}).get("status", "UNKNOWN") or "UNKNOWN").upper()
    mode = str(state.get("mode", "UNKNOWN") or "UNKNOWN")
    symbol = str(state.get("symbol", "UNKNOWN") or "UNKNOWN")

    closed = [
        r for r in journal
        if _safe_float(r.get("pnl_usd"), None) is not None
        and str(r.get("symbol", "") or "").upper() == symbol.upper()
    ]
    n = len(closed)
    wins = sum(1 for r in closed if _safe_float(r.get("pnl_usd", 0.0)) > 0)
    losses = n - wins
    win_rate = (wins / n) if n > 0 else 0.0

    total_pnl = sum(_safe_float(r.get("pnl_usd", 0.0)) for r in closed)
    capture_values = [_safe_float(r.get("capture_ratio"), -1.0) for r in closed if r.get("capture_ratio") is not None]
    avg_capture = (sum(capture_values) / len(capture_values)) if capture_values else 0.0
    r_multiple_values = [_safe_float(r.get("r_multiple"), 0.0) for r in closed if r.get("r_multiple") is not None]
    avg_r_multiple = (sum(r_multiple_values) / len(r_multiple_values)) if r_multiple_values else 0.0

    drawdown_proxy = max((_safe_float(r.get("mae_usd_abs", 0.0)) for r in closed), default=0.0)
    bad_lessons = sum(
        1
        for r in closed
        if any(k in str(r.get("lesson", "")).lower() for k in ("tap", "nedside", "tidlig", "strammere"))
    )
    bad_lesson_ratio = (bad_lessons / n) if n > 0 else 0.0

    checks: list[tuple[str, bool, str]] = []
    checks.append(("Runtime health OK", health == "OK", f"health={health}"))
    checks.append(("Live mode aktiv", "LIVE" in mode.upper(), f"mode={mode}"))
    checks.append(("Nok lukkede trades", n >= MIN_CLOSED_TRADES, f"closed={n}, min={MIN_CLOSED_TRADES}"))
    checks.append(("Win rate ok", win_rate >= MIN_WIN_RATE, f"win_rate={win_rate:.2%}, min={MIN_WIN_RATE:.0%}"))
    checks.append(("PnL ikke for svak", total_pnl >= MIN_PNL_FLOOR, f"total_pnl={total_pnl:.2f}, floor={MIN_PNL_FLOOR:.2f}"))
    checks.append(("R-multiple ok", avg_r_multiple >= MIN_AVG_R_MULTIPLE, f"avg_r={avg_r_multiple:.3f}, min={MIN_AVG_R_MULTIPLE:.3f}"))
    checks.append(("Capture ratio ok", avg_capture >= MIN_CAPTURE_RATIO, f"avg_capture={avg_capture:.3f}, min={MIN_CAPTURE_RATIO:.3f}"))
    checks.append(("Drawdown-proxy ok", drawdown_proxy <= MAX_ACCEPTABLE_DRAWDOWN_PROXY, f"dd_proxy={drawdown_proxy:.2f}, max={MAX_ACCEPTABLE_DRAWDOWN_PROXY:.2f}"))
    checks.append(("Lesson ratio under kontroll", bad_lesson_ratio <= MAX_BAD_LESSON_RATIO, f"bad_lesson_ratio={bad_lesson_ratio:.2%}, max={MAX_BAD_LESSON_RATIO:.0%}"))

    all_green = all(ok for _, ok, _ in checks)
    status = "KLAR_FOR_EKTE_PENGER" if all_green else "IKKE_KLAR_ENDA"

    result = {
        "generated_at": time.time(),
        "generated_at_iso": datetime.now(timezone.utc).isoformat(),
        "status": status,
        "symbol": symbol,
        "state_file": str(state_path),
        "health": health,
        "mode": mode,
        "metrics": {
            "closed_trades": n,
            "wins": wins,
            "losses": losses,
            "win_rate": round(win_rate, 6),
            "total_pnl": round(total_pnl, 6),
            "avg_r_multiple": round(avg_r_multiple, 6),
            "avg_capture_ratio": round(avg_capture, 6),
            "drawdown_proxy": round(drawdown_proxy, 6),
            "bad_lesson_ratio": round(bad_lesson_ratio, 6),
        },
        "checks": [
            {"name": name, "ok": ok, "detail": detail}
            for name, ok, detail in checks
        ],
    }
    return result


def _render_text(result: dict) -> str:
    mode_raw = str(result.get("mode", "") or "")
    mode_safe = mode_raw.encode("ascii", "replace").decode("ascii")
    lines = [
        "LIVE READINESS GATE",
        f"Tid: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"Status: {result.get('status')}",
        f"Symbol: {result.get('symbol')}",
        f"Mode: {mode_safe}",
        f"Health: {result.get('health')}",
        "",
        "Checks:",
    ]
    for c in result.get("checks", []):
        badge = "OK" if c.get("ok") else "FAIL"
        lines.append(f"- [{badge}] {c.get('name')}: {c.get('detail')}")

    m = result.get("metrics", {})
    lines.extend(
        [
            "",
            "Nokkelmetrikker:",
            f"- closed_trades: {m.get('closed_trades')}",
            f"- wins/losses: {m.get('wins')}/{m.get('losses')}",
            f"- win_rate: {float(m.get('win_rate', 0.0)):.2%}",
            f"- total_pnl: {float(m.get('total_pnl', 0.0)):.2f}",
            f"- avg_r_multiple: {float(m.get('avg_r_multiple', 0.0)):.3f}",
            f"- avg_capture_ratio: {float(m.get('avg_capture_ratio', 0.0)):.3f}",
            f"- drawdown_proxy: {float(m.get('drawdown_proxy', 0.0)):.2f}",
            f"- bad_lesson_ratio: {float(m.get('bad_lesson_ratio', 0.0)):.2%}",
            "",
            "Konklusjon:",
        ]
    )

    if result.get("status") == "KLAR_FOR_EKTE_PENGER":
        lines.append("- KLAR: Drift og læringsdata er innenfor gate-kravene.")
    else:
        lines.append("- IKKE KLAR: Fortsett monitor + trades til alle checks er OK.")

    return "\n".join(lines) + "\n"


def main() -> None:
    LOG_DIR.mkdir(exist_ok=True)
    result = _evaluate()
    STATUS_JSON_PATH.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    text = _render_text(result)
    STATUS_TXT_PATH.write_text(text, encoding="utf-8")
    print(text, end="")
    print(f"Status lagret: {STATUS_JSON_PATH}")


if __name__ == "__main__":
    main()
