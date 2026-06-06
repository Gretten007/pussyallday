from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen

PROJECT_DIR = Path(__file__).parent
LOG_DIR = PROJECT_DIR / "logs"
RUNTIME_LOG = LOG_DIR / "auto_improver.log"
STATUS_PATH = LOG_DIR / "auto_improver_status.json"
CONFIG_PATH = PROJECT_DIR / "dashboard_config.json"
READINESS_PATH = LOG_DIR / "live_readiness_status.json"

SYMBOL = "HYPEUSDT"
RISK_PCT = "0.06"


def _log(msg: str) -> None:
    LOG_DIR.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{stamp}] {msg}"
    print(line, flush=True)
    try:
        with RUNTIME_LOG.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def _telegram(msg: str) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return
    try:
        params = urlencode({"chat_id": chat_id, "text": msg})
        with urlopen(f"https://api.telegram.org/bot{token}/sendMessage?{params}", timeout=6):
            pass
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


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def _runtime_alive(symbol: str) -> tuple[bool, str]:
    lock = PROJECT_DIR / f"supervisor_{symbol}.lock"
    if not lock.exists():
        return False, "Mangler lock-fil"

    try:
        pid = int(lock.read_text(encoding="utf-8").strip().splitlines()[0])
    except Exception:
        return False, "Ugyldig lock-PID"

    if _pid_alive(pid):
        return True, f"lock_pid={pid}"

    # Fallback: lock kan være stale selv om supervisor faktisk kjører.
    cmd = (
        "Get-WmiObject Win32_Process -ErrorAction SilentlyContinue "
        "| Where-Object { $_.Name -eq 'python.exe' -and $_.CommandLine -match 'supervisor\\.py' -and $_.CommandLine -match 'HYPEUSDT' } "
        "| Measure-Object | Select-Object -ExpandProperty Count"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", cmd],
            cwd=str(PROJECT_DIR),
            capture_output=True,
            text=True,
            timeout=20,
        )
        count = int((proc.stdout or "0").strip() or "0")
        if count > 0:
            return True, f"stale_lock_pid={pid}, process_count={count}"
    except Exception:
        pass

    return False, f"dead_lock_pid={pid}"


def _run_python(script: str) -> tuple[bool, str]:
    cmd = [sys.executable, str(PROJECT_DIR / script)]
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(PROJECT_DIR),
            capture_output=True,
            text=True,
            timeout=180,
            env=env,
        )
    except Exception as e:
        return False, f"{script} exception: {e}"

    tail = (proc.stdout or "")[-900:]
    if proc.returncode != 0:
        err_tail = (proc.stderr or "")[-300:]
        return False, f"{script} rc={proc.returncode} out={tail} err={err_tail}"
    return True, tail


def _start_runtime(symbol: str, risk_pct: str) -> tuple[bool, str]:
    cmd = [
        "powershell",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(PROJECT_DIR / "start_runtime_single.ps1"),
        "-Symbol",
        symbol,
        "-RiskPct",
        risk_pct,
        "-Live",
        "-EnsureDashboard",
    ]
    try:
        proc = subprocess.run(cmd, cwd=str(PROJECT_DIR), capture_output=True, text=True, timeout=180)
    except Exception as e:
        return False, f"start exception: {e}"

    out_tail = ((proc.stdout or "") + "\n" + (proc.stderr or ""))[-1200:]
    return proc.returncode == 0, out_tail


def _decide_profile(readiness: dict, current_profile: str) -> tuple[str, str]:
    metrics = readiness.get("metrics", {}) if isinstance(readiness, dict) else {}

    closed = int(metrics.get("closed_trades", 0) or 0)
    win_rate = float(metrics.get("win_rate", 0.0) or 0.0)
    total_pnl = float(metrics.get("total_pnl", 0.0) or 0.0)
    avg_capture = float(metrics.get("avg_capture_ratio", 0.0) or 0.0)
    dd_proxy = float(metrics.get("drawdown_proxy", 0.0) or 0.0)

    if dd_proxy > 20 or total_pnl < -10:
        return "defensive", "Høy drawdown/PnL-stress"
    if closed >= 8 and win_rate >= 0.55 and avg_capture >= 0.45:
        return "alpha", "Sterke læringsmetrikker"
    if closed >= 5 and win_rate >= 0.48:
        return "aggressive", "Middels robusthet, men klar bedring"

    # Før nok datagrunnlag: behold alpha med mindre tallene er tydelig svake.
    if closed < 5 and total_pnl > -5:
        return current_profile or "alpha", "For lite data, holder profil stabil"

    return "aggressive", "Standard forbedringsmodus"


def _apply_profile(new_profile: str) -> tuple[bool, str]:
    cfg = _read_json(CONFIG_PATH, {})
    old_profile = str(cfg.get("profile", "auto") or "auto")
    if old_profile == new_profile:
        return True, f"uendret ({old_profile})"

    cfg["profile"] = new_profile
    cfg["updated"] = time.time()
    try:
        _write_json(CONFIG_PATH, cfg)
    except Exception as e:
        return False, f"kunne ikke skrive config: {e}"
    return True, f"{old_profile} -> {new_profile}"


def _iteration(interval_sec: int, notify: bool) -> None:
    alive, alive_detail = _runtime_alive(SYMBOL)
    if not alive:
        ok, info = _start_runtime(SYMBOL, RISK_PCT)
        _log(f"AUTO-HEAL runtime: ok={ok} detail={alive_detail} start={info[:200]}")
        if notify:
            _telegram(f"Auto-Improver: runtime restart {'OK' if ok else 'FEIL'} | {alive_detail}")

    ok_gate, gate_out = _run_python("live_readiness_gate.py")
    _log(f"Gate refresh: ok={ok_gate}")
    if not ok_gate:
        _log(f"Gate feilet: {gate_out[:350]}")

    ok_report, report_out = _run_python("trade_learning_report.py")
    _log(f"Learning report refresh: ok={ok_report}")
    if not ok_report:
        _log(f"Report feilet: {report_out[:350]}")

    readiness = _read_json(READINESS_PATH, {})
    status = str(readiness.get("status", "UKJENT") or "UKJENT")
    cfg = _read_json(CONFIG_PATH, {})
    current_profile = str(cfg.get("profile", "auto") or "auto")
    target_profile, reason = _decide_profile(readiness, current_profile)
    ok_prof, prof_msg = _apply_profile(target_profile)

    if ok_prof and ("->" in prof_msg):
        _log(f"Profiljustering: {prof_msg} ({reason})")
        if notify:
            _telegram(f"Auto-Improver: profil justert {prof_msg} | {reason}")

    payload = {
        "timestamp": time.time(),
        "status": status,
        "runtime_alive": alive,
        "runtime_detail": alive_detail,
        "profile": target_profile,
        "profile_reason": reason,
        "profile_result": prof_msg,
        "gate_ok": ok_gate,
        "report_ok": ok_report,
        "interval_sec": interval_sec,
    }
    _write_json(STATUS_PATH, payload)


def main() -> None:
    parser = argparse.ArgumentParser(description="Auto Improver Guardian for trading bot")
    parser.add_argument("--interval", type=int, default=300, help="Sekunder mellom hver runde")
    parser.add_argument("--once", action="store_true", help="Kjør kun én runde")
    parser.add_argument("--no-notify", action="store_true", help="Deaktiver Telegram-varsler")
    args = parser.parse_args()

    interval = max(60, int(args.interval or 300))
    notify = not bool(args.no_notify)

    _log(f"Auto-Improver startet | once={args.once} interval={interval}s notify={notify}")
    if notify:
        _telegram("Auto-Improver Guardian startet")

    if args.once:
        _iteration(interval, notify)
        _log("Auto-Improver ferdig (once)")
        return

    while True:
        try:
            _iteration(interval, notify)
        except Exception as e:
            _log(f"Guardian-feil: {e}")
            if notify:
                _telegram(f"Auto-Improver feil: {e}")
        time.sleep(interval)


if __name__ == "__main__":
    main()
