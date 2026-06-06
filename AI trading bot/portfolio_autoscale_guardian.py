from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from policy_v3 import TIER1_UNIVERSE

PROJECT_DIR = Path(__file__).parent
LOG_DIR = PROJECT_DIR / "logs"
RUNTIME_LOG = LOG_DIR / "portfolio_autoscale.log"
STATUS_PATH = LOG_DIR / "daily_tactic_status.json"

SUPPORTED_SYMBOLS = {str(symbol).upper() for symbol in TIER1_UNIVERSE}

DEFAULT_SYMBOLS = ["HYPEUSDT", "XLMUSDT", "ZECUSDT", "DOGEUSDT", "TONUSDT"]
DEFAULT_BASE_INSTANCES = 2
DEFAULT_SCALE_INSTANCES = 3
DEFAULT_SCALE_THRESHOLD = 300.0
DEFAULT_RISK_PCT = "0.12"
DEFAULT_PAPER_START = "100"


def _log(msg: str) -> None:
    LOG_DIR.mkdir(exist_ok=True)
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    try:
        with RUNTIME_LOG.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def _read_json(path: Path, default: dict | None = None) -> dict:
    if default is None:
        default = {}
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return dict(default)
    return dict(default)


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


def _run_powershell(command: str, timeout: int = 40) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
        cwd=str(PROJECT_DIR),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def _symbol_running(symbol: str) -> bool:
    lock_path = PROJECT_DIR / f"supervisor_{symbol}.lock"
    try:
        if lock_path.exists():
            first = (lock_path.read_text(encoding="utf-8", errors="ignore").splitlines() or [""])[0].strip()
            lock_pid = int(first) if first.isdigit() else 0
            if _pid_alive(lock_pid):
                return True
    except Exception:
        pass

    cmd = (
        "Get-CimInstance Win32_Process -ErrorAction SilentlyContinue "
        "| Where-Object { $_.Name -eq 'python.exe' -and $_.CommandLine -match 'supervisor\\.py' "
        f"-and $_.CommandLine -match '{symbol}' }} "
        "| Measure-Object | Select-Object -ExpandProperty Count"
    )
    try:
        proc = _run_powershell(cmd, timeout=25)
        return int((proc.stdout or "0").strip() or "0") > 0
    except Exception:
        return False


def _running_supervisor_symbols(symbols: list[str], live_only: bool = False) -> set[str]:
    cmd = (
        "Get-CimInstance Win32_Process -ErrorAction SilentlyContinue "
        "| Where-Object { $_.Name -eq 'python.exe' -and $_.CommandLine -match 'supervisor\\.py' } "
        "| Select-Object -ExpandProperty CommandLine"
    )
    try:
        proc = _run_powershell(cmd, timeout=30)
    except Exception:
        return set()

    all_running: set[str] = set()
    for line in (proc.stdout or "").splitlines():
        if live_only and "--live" not in line:
            continue
        m = re.search(r"--symbol\s+([A-Za-z0-9]+)", line, flags=re.IGNORECASE)
        if m:
            all_running.add(m.group(1).strip().upper())

    wanted = {s.upper() for s in symbols}
    return all_running & wanted


def _estimate_equity(symbols: list[str], running_symbols: set[str]) -> float:
    total = 0.0
    for symbol in symbols:
        if symbol not in running_symbols:
            continue
        state_path = PROJECT_DIR / f"bot_state_{symbol}.json"
        data = _read_json(state_path, {})
        perf = data.get("performance", {}) if isinstance(data, dict) else {}
        mode = str(data.get("mode", "") or "")
        if mode.startswith("DRY"):
            total += float(perf.get("paper_equity", 0.0) or 0.0)
    return total


def _latest_alpha_scout_candidates() -> list[dict]:
    state_files = sorted(PROJECT_DIR.glob("bot_state_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    for path in state_files:
        data = _read_json(path, {})
        alpha = data.get("alpha_scout", {}) if isinstance(data, dict) else {}
        rows = list(alpha.get("market_candidates", []) or []) if isinstance(alpha, dict) else []
        if rows:
            return rows
    return []


def _prioritize_symbols(symbols: list[str]) -> list[str]:
    requested = [
        str(s or "").upper().strip()
        for s in symbols
        if str(s or "").strip() and str(s or "").upper().strip() in SUPPORTED_SYMBOLS
    ]
    if not requested:
        return []

    rows = _latest_alpha_scout_candidates()
    if not rows:
        return requested

    score_by_symbol: dict[str, float] = {}
    for row in rows:
        symbol = str(row.get("symbol", "") or "").upper().strip()
        if symbol not in requested:
            continue
        try:
            score = float(row.get("score", 0.0) or 0.0)
        except Exception:
            score = 0.0
        bias = str(row.get("bias", "WAIT") or "WAIT").upper().strip()
        # Lett preferanse for klare LONG/SHORT fremfor WAIT/ukjent.
        if bias in ("LONG", "SHORT"):
            score += 1.0
        score_by_symbol[symbol] = max(score_by_symbol.get(symbol, float("-inf")), score)

    original_index = {symbol: idx for idx, symbol in enumerate(requested)}
    return sorted(
        requested,
        key=lambda symbol: (
            -(score_by_symbol.get(symbol, -1.0)),
            original_index.get(symbol, 999),
        ),
    )


def _candidate_snapshot(symbols: list[str]) -> list[dict]:
    rows = _latest_alpha_scout_candidates()
    best_by_symbol: dict[str, dict] = {}
    for row in rows:
        symbol = str(row.get("symbol", "") or "").upper().strip()
        if symbol not in symbols:
            continue
        try:
            score = float(row.get("score", 0.0) or 0.0)
        except Exception:
            score = 0.0
        prev = best_by_symbol.get(symbol)
        if prev is None or score > float(prev.get("score", 0.0) or 0.0):
            best_by_symbol[symbol] = {
                "symbol": symbol,
                "score": score,
                "bias": str(row.get("bias", "WAIT") or "WAIT").upper(),
                "regime_note": str(row.get("regime_note", "") or ""),
                "top50_bonus": float(row.get("top50_bonus", 0.0) or 0.0),
            }

    ranked: list[dict] = []
    for symbol in symbols:
        ranked.append(best_by_symbol.get(symbol, {
            "symbol": symbol,
            "score": -1.0,
            "bias": "WAIT",
            "regime_note": "",
            "top50_bonus": 0.0,
        }))
    ranked.sort(key=lambda item: float(item.get("score", -1.0) or -1.0), reverse=True)
    return ranked


def _start_symbol(symbol: str, risk_pct: str, paper_start: str, live: bool, ensure_dashboard: bool) -> tuple[bool, str]:
    if str(symbol or "").upper().strip() not in SUPPORTED_SYMBOLS:
        return False, f"Symbol {symbol} er utenfor støttet TIER1-universe"

    start_script = PROJECT_DIR / "start_runtime_single.ps1"
    if not start_script.exists():
        return False, f"Manglende startscript: {start_script}"

    cmd = [
        "powershell",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(start_script),
        "-Symbol",
        symbol,
        "-RiskPct",
        str(risk_pct),
    ]
    if live:
        cmd.append("-Live")
    else:
        # CarryPaperState default er allerede true i startscriptet.
        # Unnga a sende PowerShell-bool som streng (kan feile argument-parsing).
        cmd.extend(["-PaperStart", str(paper_start)])
    if ensure_dashboard:
        cmd.append("-EnsureDashboard")

    try:
        creation_flags = 0
        if sys.platform.startswith("win"):
            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        proc = subprocess.Popen(
            cmd,
            cwd=str(PROJECT_DIR),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creation_flags,
        )
        return True, f"start dispatched pid={proc.pid}"
    except Exception as e:
        return False, str(e)


def _stop_symbol(symbol: str) -> None:
    cmd = (
        "Get-CimInstance Win32_Process -ErrorAction SilentlyContinue "
        "| Where-Object { $_.Name -eq 'python.exe' -and $_.CommandLine -match 'supervisor\\.py' "
        f"-and $_.CommandLine -match '{symbol}' }} "
        "| ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
    )
    try:
        _run_powershell(cmd, timeout=20)
    except Exception:
        pass

    lock_path = PROJECT_DIR / f"supervisor_{symbol}.lock"
    try:
        if lock_path.exists():
            lock_path.unlink()
    except Exception:
        pass


def _iteration(
    symbols: list[str],
    base_instances: int,
    scale_instances: int,
    scale_threshold: float,
    risk_pct: str,
    paper_start: str,
    live: bool,
) -> None:
    running = _running_supervisor_symbols(symbols, live_only=live)
    managed_running = [s for s in symbols if s in running]

    eq_est = _estimate_equity(symbols, running)
    target_count = scale_instances if eq_est >= scale_threshold else base_instances
    target_count = max(1, min(target_count, len(symbols)))
    target_symbols: list[str] = []

    # Live: behold eksisterende managed symboler for a unnga unodig churn,
    # men kun innenfor prioritert univers. Fyll deretter med dagens beste kandidater.
    if live:
        for sym in managed_running:
            if sym in symbols and sym not in target_symbols:
                target_symbols.append(sym)
            if len(target_symbols) >= target_count:
                break

    for sym in symbols:
        if sym not in target_symbols:
            target_symbols.append(sym)
        if len(target_symbols) >= target_count:
            break

    _log(
        f"Equity-est={eq_est:.2f} target_count={target_count} "
        f"running={managed_running} target={target_symbols}"
    )

    candidates = _candidate_snapshot(symbols)
    reason_map = {str(item.get("symbol", "")).upper(): item for item in candidates}
    target_explanations: list[dict] = []
    for sym in target_symbols:
        snap = reason_map.get(sym, {})
        if live and sym in managed_running:
            selection_reason = "kept_running_live"
        else:
            selection_reason = "ranked_candidate"
        target_explanations.append(
            {
                "symbol": sym,
                "selection_reason": selection_reason,
                "score": float(snap.get("score", -1.0) or -1.0),
                "bias": str(snap.get("bias", "WAIT") or "WAIT"),
                "regime_note": str(snap.get("regime_note", "") or ""),
            }
        )

    try:
        _write_json(
            STATUS_PATH,
            {
                "timestamp": time.time(),
                "timestamp_iso": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                "mode": "LIVE" if live else "DRY",
                "universe": symbols,
                "target_count": target_count,
                "equity_estimate": round(eq_est, 4),
                "running_symbols": managed_running,
                "target_symbols": target_symbols,
                "target_explanations": target_explanations,
                "candidate_snapshot": candidates[:12],
            },
        )
    except Exception as e:
        _log(f"Status write failed: {e}")

    ensure_dashboard = True
    for sym in target_symbols:
        if sym in running:
            ensure_dashboard = False
            continue
        ok, info = _start_symbol(sym, risk_pct, paper_start, live, ensure_dashboard)
        _log(f"Start {sym}: ok={ok} info={info}")
        ensure_dashboard = False

    for sym in managed_running:
        if sym not in target_symbols:
            _stop_symbol(sym)
            _log(f"Stopped extra symbol {sym} (target_count={target_count})")


def main() -> None:
    p = argparse.ArgumentParser(description="Portfolio autoscale guardian (2 -> 3 instances)")
    p.add_argument("--symbols", default=",".join(DEFAULT_SYMBOLS), help="Komma-separert symbolprioritet")
    p.add_argument("--base-instances", type=int, default=DEFAULT_BASE_INSTANCES)
    p.add_argument("--scale-instances", type=int, default=DEFAULT_SCALE_INSTANCES)
    p.add_argument("--scale-threshold", type=float, default=DEFAULT_SCALE_THRESHOLD)
    p.add_argument("--risk-pct", default=DEFAULT_RISK_PCT)
    p.add_argument("--paper-start", default=DEFAULT_PAPER_START)
    p.add_argument("--interval", type=int, default=180)
    p.add_argument("--live", action="store_true")
    p.add_argument("--once", action="store_true")
    args = p.parse_args()

    symbols = [s.strip().upper() for s in str(args.symbols).split(",") if s.strip()]
    if not symbols:
        symbols = list(DEFAULT_SYMBOLS)
    symbols = _prioritize_symbols(symbols)

    _log(
        "Portfolio autoscale startet | "
        f"symbols={symbols} base={args.base_instances} scale={args.scale_instances} "
        f"threshold={args.scale_threshold} risk_pct={args.risk_pct} paper_start={args.paper_start} "
        f"live={args.live} once={args.once}"
    )

    if args.once:
        _iteration(
            symbols,
            max(1, int(args.base_instances)),
            max(1, int(args.scale_instances)),
            float(args.scale_threshold),
            str(args.risk_pct),
            str(args.paper_start),
            bool(args.live),
        )
        _log("Portfolio autoscale ferdig (once)")
        return

    interval = max(60, int(args.interval or 180))
    while True:
        try:
            _iteration(
                symbols,
                max(1, int(args.base_instances)),
                max(1, int(args.scale_instances)),
                float(args.scale_threshold),
                str(args.risk_pct),
                str(args.paper_start),
                bool(args.live),
            )
        except Exception as e:
            _log(f"Guardian-feil: {e}")
        time.sleep(interval)


if __name__ == "__main__":
    main()
