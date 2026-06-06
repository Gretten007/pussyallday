from __future__ import annotations

import argparse
import json
import statistics
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from runtime_config import load_adaptive

PROJECT_DIR = Path(__file__).parent
LOG_DIR = PROJECT_DIR / "logs"
JOURNAL_PATH = LOG_DIR / "trade_journal.jsonl"
PROPOSED_PATH = LOG_DIR / "proposed_params.json"
REPORT_PATH = LOG_DIR / "tuning_guardian_report.json"


@dataclass
class EvalMetrics:
    n: int
    win_rate: float
    avg_pnl: float
    total_pnl: float
    avg_r: float


@dataclass
class FoldResult:
    train_start: str
    train_end: str
    test_start: str
    test_end: str
    chosen_floor: int
    train_score: float
    test_metrics: EvalMetrics


def _safe_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except Exception:
        return default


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
                row = json.loads(line)
            except json.JSONDecodeError:
                continue

            ts_raw = str(row.get("timestamp", "") or "").strip()
            if not ts_raw:
                continue
            try:
                row["_ts"] = datetime.strptime(ts_raw, "%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue

            row["_confidence"] = int(_safe_float(row.get("decision_confidence", 0), 0))
            row["_pnl"] = _safe_float(row.get("pnl_usd", 0.0), 0.0)
            row["_r"] = _safe_float(row.get("r_multiple", 0.0), 0.0)
            row["_symbol"] = str(row.get("symbol", "") or "").upper().strip()
            row["_action"] = str(row.get("decision_action", "") or "").upper().strip()
            row["_regime"] = str(row.get("regime", "") or "").lower().strip()
            row["_edge"] = str(row.get("edge", "") or "").lower().strip()
            rows.append(row)

    rows.sort(key=lambda r: r["_ts"])
    return rows


def _window(rows: list[dict], start: datetime, end: datetime) -> list[dict]:
    return [r for r in rows if start <= r["_ts"] < end]


def _apply_floor(rows: list[dict], floor: int) -> list[dict]:
    filtered = []
    for r in rows:
        if r["_action"] not in ("LONG", "SHORT"):
            continue
        if r["_confidence"] >= floor:
            filtered.append(r)
    return filtered


def _metrics(rows: list[dict]) -> EvalMetrics:
    if not rows:
        return EvalMetrics(n=0, win_rate=0.0, avg_pnl=0.0, total_pnl=0.0, avg_r=0.0)
    pnls = [float(r["_pnl"]) for r in rows]
    rs = [float(r["_r"]) for r in rows if r.get("r_multiple") is not None]
    wins = sum(1 for p in pnls if p > 0)
    return EvalMetrics(
        n=len(rows),
        win_rate=(wins / len(rows)) if rows else 0.0,
        avg_pnl=(sum(pnls) / len(pnls)) if pnls else 0.0,
        total_pnl=sum(pnls),
        avg_r=(sum(rs) / len(rs)) if rs else 0.0,
    )


def _score(m: EvalMetrics, min_train_trades: int) -> float:
    if m.n < min_train_trades:
        return -1e9
    # Prioriter forventning + robusthet, ikke bare total-PnL.
    return (m.avg_pnl * 10.0) + (m.avg_r * 2.0) + (m.win_rate * 0.5)


def _run_walk_forward(
    rows: list[dict],
    candidate_floors: list[int],
    train_days: int,
    test_days: int,
    min_train_trades: int,
) -> list[FoldResult]:
    if not rows:
        return []

    start = rows[0]["_ts"].replace(hour=0, minute=0, second=0, microsecond=0)
    end = rows[-1]["_ts"]

    folds: list[FoldResult] = []
    cursor = start
    train_delta = timedelta(days=train_days)
    test_delta = timedelta(days=test_days)

    while cursor + train_delta + test_delta <= end + timedelta(seconds=1):
        tr_s = cursor
        tr_e = cursor + train_delta
        te_s = tr_e
        te_e = te_s + test_delta

        train_rows = _window(rows, tr_s, tr_e)
        test_rows = _window(rows, te_s, te_e)

        if not train_rows or not test_rows:
            cursor += test_delta
            continue

        chosen_floor = candidate_floors[0]
        best_train_score = -1e9
        for floor in candidate_floors:
            m_train = _metrics(_apply_floor(train_rows, floor))
            s_train = _score(m_train, min_train_trades=min_train_trades)
            if s_train > best_train_score:
                best_train_score = s_train
                chosen_floor = floor

        m_test = _metrics(_apply_floor(test_rows, chosen_floor))
        folds.append(
            FoldResult(
                train_start=tr_s.isoformat(),
                train_end=tr_e.isoformat(),
                test_start=te_s.isoformat(),
                test_end=te_e.isoformat(),
                chosen_floor=chosen_floor,
                train_score=best_train_score,
                test_metrics=m_test,
            )
        )

        cursor += test_delta

    return folds


def _run_count_fallback(
    rows: list[dict],
    candidate_floors: list[int],
    min_train_trades: int,
) -> list[FoldResult]:
    """Fallback nar tidsfold blir 0: bruk en enkel 70/30 split i kronologisk rekkefolge."""
    if len(rows) < max(8, min_train_trades + 3):
        return []

    split_idx = int(len(rows) * 0.7)
    split_idx = max(min_train_trades, min(split_idx, len(rows) - 3))

    train_rows = rows[:split_idx]
    test_rows = rows[split_idx:]
    if len(test_rows) < 3:
        return []

    chosen_floor = candidate_floors[0]
    best_train_score = -1e9
    for floor in candidate_floors:
        m_train = _metrics(_apply_floor(train_rows, floor))
        s_train = _score(m_train, min_train_trades=min_train_trades)
        if s_train > best_train_score:
            best_train_score = s_train
            chosen_floor = floor

    m_test = _metrics(_apply_floor(test_rows, chosen_floor))
    return [
        FoldResult(
            train_start=train_rows[0]["_ts"].isoformat(),
            train_end=train_rows[-1]["_ts"].isoformat(),
            test_start=test_rows[0]["_ts"].isoformat(),
            test_end=test_rows[-1]["_ts"].isoformat(),
            chosen_floor=chosen_floor,
            train_score=best_train_score,
            test_metrics=m_test,
        )
    ]


def _aggregate_oos(rows: list[dict], folds: list[FoldResult]) -> EvalMetrics:
    chosen_rows: list[dict] = []
    for f in folds:
        te_s = datetime.fromisoformat(f.test_start)
        te_e = datetime.fromisoformat(f.test_end)
        test_rows = _window(rows, te_s, te_e)
        chosen_rows.extend(_apply_floor(test_rows, f.chosen_floor))
    return _metrics(chosen_rows)


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description="Propose-only tuning guardian (walk-forward)")
    ap.add_argument("--symbol", default="HYPEUSDT", help="Symbol å tune på")
    ap.add_argument("--lookback-days", type=int, default=60, help="Historikkvindu i dager")
    ap.add_argument("--train-days", type=int, default=14, help="Train-vindu per fold")
    ap.add_argument("--test-days", type=int, default=7, help="Test-vindu per fold")
    ap.add_argument("--min-trades-oos", type=int, default=30, help="Min OOS trades for forslag")
    ap.add_argument("--min-train-trades", type=int, default=10, help="Min trades i train for kandidatvalg")
    ap.add_argument("--floors", default="60,64,68,72,76,80", help="Kandidater for confidence_floor")
    args = ap.parse_args()

    symbol = str(args.symbol or "HYPEUSDT").upper().strip()
    floors = sorted({int(x.strip()) for x in str(args.floors).split(",") if x.strip()})

    rows = _load_journal(JOURNAL_PATH)
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=max(7, int(args.lookback_days)))
    rows = [r for r in rows if r["_symbol"] == symbol and r["_ts"] >= cutoff]

    current_floor = int(load_adaptive().get("confidence_floor", 65) or 65)

    folds = _run_walk_forward(
        rows,
        candidate_floors=floors,
        train_days=max(3, int(args.train_days)),
        test_days=max(1, int(args.test_days)),
        min_train_trades=max(3, int(args.min_train_trades)),
    )
    if not folds:
        folds = _run_count_fallback(
            rows,
            candidate_floors=floors,
            min_train_trades=max(3, int(args.min_train_trades)),
        )

    baseline_m = _metrics(_apply_floor(rows, current_floor))
    oos_m = _aggregate_oos(rows, folds)

    chosen = [f.chosen_floor for f in folds]
    suggested_floor = int(round(statistics.median(chosen))) if chosen else current_floor

    chosen_oos_rows: list[dict] = []
    for f in folds:
        te_s = datetime.fromisoformat(f.test_start)
        te_e = datetime.fromisoformat(f.test_end)
        chosen_oos_rows.extend(_apply_floor(_window(rows, te_s, te_e), f.chosen_floor))
    improvement_ok = (
        oos_m.n >= max(5, int(args.min_trades_oos))
        and oos_m.avg_pnl > baseline_m.avg_pnl
        and oos_m.avg_r >= max(0.2, baseline_m.avg_r)
    )

    proposal = {
        "generated_ts": time.time(),
        "generated_iso": datetime.now(timezone.utc).isoformat(),
        "mode": "PROPOSE_ONLY",
        "symbol": symbol,
        "window": {
            "lookback_days": int(args.lookback_days),
            "train_days": int(args.train_days),
            "test_days": int(args.test_days),
            "folds": len(folds),
        },
        "baseline": {
            "confidence_floor": current_floor,
            "metrics": baseline_m.__dict__,
        },
        "oos": {
            "metrics": oos_m.__dict__,
            "median_chosen_floor": suggested_floor,
        },
        "eligible": bool(improvement_ok),
        "reason": (
            "OOS forbedring med nok trades"
            if improvement_ok
            else "Ikke nok OOS-evidens eller ingen robust forbedring"
        ),
        "proposed": {
            "adaptive": {"confidence_floor": suggested_floor},
        },
        "guardrails": {
            "immutable_risk_touched": False,
            "auto_apply": False,
            "requires_manual_approval": True,
            "categorical_setup_tuning_disabled": True,
            "note": "Kun kontinuerlige terskler foreslas her; kategoriske setup-valg krever replay-motor",
        },
    }

    report = {
        "summary": proposal,
        "folds": [
            {
                "train_start": f.train_start,
                "train_end": f.train_end,
                "test_start": f.test_start,
                "test_end": f.test_end,
                "chosen_floor": f.chosen_floor,
                "train_score": round(f.train_score, 6),
                "test_metrics": f.test_metrics.__dict__,
            }
            for f in folds
        ],
    }

    _write_json(REPORT_PATH, report)
    _write_json(PROPOSED_PATH, proposal)

    print(json.dumps({
        "symbol": symbol,
        "folds": len(folds),
        "eligible": proposal["eligible"],
        "median_chosen_floor": suggested_floor,
        "oos_n": oos_m.n,
        "oos_avg_pnl": round(oos_m.avg_pnl, 6),
        "oos_avg_r": round(oos_m.avg_r, 6),
        "proposal_file": str(PROPOSED_PATH),
    }, indent=2, ensure_ascii=False))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
