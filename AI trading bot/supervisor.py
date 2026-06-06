"""
supervisor.py – Starter alle agenter og styrer posisjonshåndtering.

Bruk:
    python supervisor.py --symbol HYPEUSDT --qty 0.045
    python supervisor.py --symbol HYPEUSDT --qty 0.045 --live

Agenter (daemon-tråder):
    market_agent   → 1h trend, EMA55/200, ATR, Supertrend, BB
    indicator_agent → 1h RSI, StochRSI, MACD, OBV, VWAP
    onchain_agent  → Hyperliquid funding rate + OI
    coordinator    → scorer signaler → LONG / SHORT / GRID / PAUSE

Supervisoren leser coordinator-beslutning hvert 30s og åpner/lukker posisjoner.
"""
from __future__ import annotations
# pyright: reportMissingImports=false

import argparse
import atexit
import ctypes
from collections import deque
from decimal import Decimal, ROUND_DOWN, ROUND_UP
import json
import os
import re
import signal
import sys
import threading
import time
import traceback
from pathlib import Path

import requests
from dotenv import load_dotenv

# ── Last .env fra same mappe som denne filen ──────────────────────────────
load_dotenv(Path(__file__).parent / ".env")

# Tving UTF-8 i konsolloutput for å unngå cp1252-krasj ved emoji/symboler.
try:
    _stdout_reconfigure = getattr(sys.stdout, "reconfigure", None)
    if callable(_stdout_reconfigure):
        _stdout_reconfigure(encoding="utf-8", errors="replace")
    _stderr_reconfigure = getattr(sys.stderr, "reconfigure", None)
    if callable(_stderr_reconfigure):
        _stderr_reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

sys.path.insert(0, str(Path(__file__).parent))

import coordinator
import indicator_agent
import market_agent
import onchain_agent
import news_agent
import strategist_agent
import regime_agent
import pattern_agent
import alpha_scout_agent
import rally_watch_agent
import exit_scout_agent
from agent_health import AgentHealth
from bybit_client import BybitClient
from policy_v3 import IMMUTABLE_SECTION_5A, TIER1_UNIVERSE
from runtime_config import load_config
from state import SharedState


# ------------------------------------------------------------------ helpers

def _telegram(msg: str) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "")
    if not token or not chat_id:
        return
    try:
        requests.get(
            f"https://api.telegram.org/bot{token}/sendMessage",
            params={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"},
            timeout=5,
        )
    except Exception:
        pass


def _fetch_altseason_index() -> int:
    """Scraper Altcoin Season Index fra blockchaincenter.net. Returnerer 0-100."""
    try:
        resp = requests.get(
            "https://www.blockchaincenter.net/altcoin-season-index/",
            timeout=10,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        # HTML bruker <!-- --> kommentarer rundt tallet
        m = re.search(r'Altcoin\s+Season\s*\((?:<!--\s*-->)?(\d+)(?:<!--\s*-->)?\)', resp.text)
        if m:
            return int(m.group(1))
    except Exception:
        pass
    return 0


def _start(fn, *args, name: str) -> threading.Thread:
    t = threading.Thread(target=fn, args=args, daemon=True, name=name)
    t.start()
    return t


def _runtime_profile_for_symbol(symbol: str | None = None) -> str:
    """Velg effektiv runtime-profil, med optional per-symbol override."""
    cfg = load_config()
    base = str(cfg.get("profile", "auto") or "auto").lower()
    if base not in ("auto", "defensive", "aggressive", "alpha"):
        base = "auto"

    # Fallback for release-drift: robust per-coin profil selv om config overskrives av sideprosesser.
    fallback_profiles = {
        "HYPEUSDT": "alpha",
        "ZECUSDT": "alpha",
        "TONUSDT": "aggressive",
        "SUIUSDT": "aggressive",
        "BTCUSDT": "aggressive",
        "ETHUSDT": "aggressive",
        "SOLUSDT": "aggressive",
        "DOGEUSDT": "aggressive",
        "AVAXUSDT": "auto",
        "XLMUSDT": "auto",
    }

    sym = str(symbol or "").upper().strip()
    overrides = cfg.get("symbol_profiles", {})
    if sym and isinstance(overrides, dict):
        ov = str(overrides.get(sym, "") or "").lower().strip()
        if ov in ("auto", "defensive", "aggressive", "alpha"):
            return ov
    if sym:
        fallback = str(fallback_profiles.get(sym, "") or "").lower().strip()
        if fallback in ("auto", "defensive", "aggressive", "alpha"):
            return fallback
    return base


def _refresh_account_snapshot(client: BybitClient, args, state: SharedState) -> None:
    if args.live:
        bal_resp = client.get_balance()
        balance_row = bal_resp.get("result", {}).get("list", [{}])[0]
        account_equity = float(balance_row.get("totalEquity", "0") or "0")
        margin_balance = float(balance_row.get("totalMarginBalance", "0") or "0")
        available_balance = float(balance_row.get("totalAvailableBalance", margin_balance) or "0")
        spot_value = max(account_equity - margin_balance, 0.0)

        # equity brukes internt som faktisk trading-kapital, ikke total kontoverdi.
        state.performance.equity = available_balance
        state.performance.available_balance = available_balance
        state.performance.margin_balance = margin_balance
        state.performance.account_equity = account_equity
        state.performance.spot_value = spot_value
    else:
        paper_start = float(getattr(args, "paper_start", PAPER_START_EQUITY_DEFAULT) or PAPER_START_EQUITY_DEFAULT)
        simulated_equity = paper_start + state.performance.total_pnl + float(state.performance.active_position_pnl or 0.0)
        state.performance.equity = simulated_equity
        state.performance.available_balance = simulated_equity
        state.performance.margin_balance = simulated_equity
        state.performance.account_equity = simulated_equity
        state.performance.spot_value = 0.0
    # Paper track: paper-start + realisert/åpen PnL (synlig på dashboard uansett modus)
    paper_start = float(getattr(args, "paper_start", PAPER_START_EQUITY_DEFAULT) or PAPER_START_EQUITY_DEFAULT)
    state.performance.paper_equity = paper_start + state.performance.total_pnl + float(state.performance.active_position_pnl or 0.0)


def _drawdown_reference_equity(args, state: SharedState) -> float:
    if args.live:
        return float(state.performance.margin_balance or state.performance.account_equity or state.performance.equity or 0.0)
    return float(state.performance.equity or 0.0)


def _step_precision(step: str) -> int:
    normalized = step.rstrip("0")
    if "." not in normalized:
        return 0
    return len(normalized.split(".", 1)[1])


def _round_to_step(value: Decimal, step: Decimal, rounding) -> Decimal:
    if step <= 0:
        return value
    units = (value / step).quantize(Decimal("1"), rounding=rounding)
    return units * step


def _prepare_live_qty(
    client: BybitClient,
    args,
    state: SharedState,
    desired_qty: float,
    leverage: int,
) -> tuple[float, dict[str, float | int | str]]:
    current_symbol = state.symbol or args.symbol  # Bruk rotert symbol hvis tilgjengelig
    instrument = client.get_instrument_info(symbol=current_symbol, category=args.category)
    lot = instrument.get("lotSizeFilter", {})
    min_qty = Decimal(lot.get("minOrderQty", "0.001"))
    qty_step = Decimal(lot.get("qtyStep", "0.001"))
    min_notional = Decimal(lot.get("minNotionalValue", "5"))
    hard_min_notional = Decimal(str(IMMUTABLE_SECTION_5A["min_trade_notional"]))
    # Legg inn liten buffer for å unngå avvisning på eksakt 5 USDT-grense.
    min_notional_target = max(min_notional, hard_min_notional) * Decimal("1.02")
    price = Decimal(str(max(state.price, 0.0)))
    if price <= 0:
        raise RuntimeError("Pris mangler for qty-normalisering")

    desired = Decimal(str(desired_qty))
    desired = _round_to_step(desired, qty_step, ROUND_DOWN)
    min_by_notional = _round_to_step(min_notional_target / price, qty_step, ROUND_UP)
    required_min_qty = max(min_qty, min_by_notional)
    # Garanti: notional må være >= min_notional etter avrunding
    while required_min_qty * price < min_notional_target:
        required_min_qty += qty_step

    aggressive_override = "Aggressiv override" in str(state.decision.reason)
    # Bruk args.qty som gulv: om position-sizeren regner for lite, men brukeren
    # eksplisitt ga en qty over Bybit-minimum, bruk den heller enn å kaste feil.
    user_qty = Decimal(str(args.qty)) if args.qty else Decimal("0")
    user_qty_rounded = _round_to_step(user_qty, qty_step, ROUND_DOWN)
    if desired < required_min_qty and user_qty_rounded >= required_min_qty:
        desired = user_qty_rounded
        aggressive_override = True  # tillat videre uten feil
    final_qty = desired if desired >= required_min_qty else required_min_qty
    required_margin = (final_qty * price) / Decimal(str(max(leverage, 1)))
    available_balance = Decimal(str(max(state.performance.available_balance, 0.0)))

    if final_qty > desired and not aggressive_override:
        # Sjekk om kontoen faktisk rekker minimumsordren – i så fall bump stille
        if required_margin > available_balance:
            raise RuntimeError(
                f"Ikke nok margin for minimumsordre {final_qty} {current_symbol} "
                f"(trenger ${float(required_margin):.2f}, har ${float(available_balance):.2f})"
            )
        # Nok balanse – bruk minimum uten feil (log kun)
        import logging as _log
        _log.getLogger(__name__).warning(
            f"Qty bumped til minimum: {desired} → {final_qty} {current_symbol}"
        )
    elif required_margin > available_balance:
        raise RuntimeError(
            f"Ikke nok tilgjengelig margin for minimumsordre {final_qty} {current_symbol} ved {leverage}x"
        )

    precision = _step_precision(lot.get("qtyStep", "0.001"))
    final_qty_f = float(final_qty)
    meta = {
        "min_qty": float(min_qty),
        "qty_step": float(qty_step),
        "min_notional": float(min_notional),
        "min_notional_target": float(min_notional_target),
        "required_min_qty": final_qty_f,
        "required_margin": float(required_margin),
        "precision": precision,
    }
    return final_qty_f, meta


# ------------------------------------------------------------------ main

# ─── Enkelt-instans-vakt (Kaptein) ──────────────────────────────────────────
_LOCK_FILE: Path = Path(__file__).parent / "supervisor.lock"  # overstyres per symbol under arg-parsing

# Immutable risikorammer for liten konto (kan ikke overstyres av runtime-tuning).
CORE_UNIVERSE = set(TIER1_UNIVERSE)
RISK_PER_TRADE_HARD = float(IMMUTABLE_SECTION_5A["base_risk_pct"])
MAX_RISK_PCT_HARD = float(IMMUTABLE_SECTION_5A["risk_pct_max"])
MAX_LEVERAGE_HARD = int(IMMUTABLE_SECTION_5A["max_leverage"])
DAILY_DD_LIMIT_HARD = float(IMMUTABLE_SECTION_5A["daily_dd_pause"])
WEEKLY_DD_LIMIT_HARD = float(IMMUTABLE_SECTION_5A["weekly_dd_pause"])
DAILY_PAUSE_SECONDS = 24 * 3600
WEEKLY_PAUSE_SECONDS = 7 * 24 * 3600
MIN_PROFIT_EXIT_USD_BASE = 3.0
MIN_PROFIT_EXIT_USD_HIGH_CONF = 5.0
MIN_PROFIT_EXIT_CONF_THRESHOLD = 90
MIN_LOCKED_PROFIT_USD = 1.0  # Hard floor: ta aldri ut gevinst under $1
MAX_TRADES_PER_DAY = 10
PAPER_START_EQUITY_DEFAULT = 200.0
WAKE_ROUND_INTERVAL_SECONDS = 3600


def _pid_alive(pid: int) -> bool:
    """Returnerer True hvis PID-et tilhører en kjørende supervisor.py-prosess."""
    try:
        if pid <= 0:
            return False
    except Exception:
        return False

    # Robust liveness-sjekk: query process + les exitkode (259 = STILL_ACTIVE).
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    SYNCHRONIZE = 0x00100000
    STILL_ACTIVE = 259
    kernel32 = ctypes.windll.kernel32

    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, int(pid))
    if not handle:
        # Konservativt valg: ukjent tilgang behandles som "alive" for å unngå duplikater.
        return True

    try:
        exit_code = ctypes.c_ulong(0)
        ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
        if not ok:
            return True
        return int(exit_code.value) == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _acquire_lock() -> None:
    # Atomisk lock forhindrer race condition når flere terminals starter samtidig.
    for _ in range(3):
        try:
            fd = os.open(str(_LOCK_FILE), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(str(os.getpid()))
            atexit.register(_release_lock)
            return
        except FileExistsError:
            existing_pid: int | None = None
            try:
                existing_pid = int(_LOCK_FILE.read_text().strip())
                if _pid_alive(existing_pid):
                    print(f"\n⛔  SUPERVISOR KJØRER ALLEREDE (PID {existing_pid}).")
                    print(f"   Kun én instans tillatt. Stopp den først:")
                    print(f"   Stop-Process -Id {existing_pid} -Force\n")
                    sys.exit(1)
            except (ValueError, OSError):
                existing_pid = None

            # Bare fjern lock når vi med høy sikkerhet vet at eier-PID er død.
            if existing_pid is None:
                print("\n⛔  Fant ugyldig lockfil og avbryter for å unngå duplikat-instans.")
                print(f"   Slett manuelt: {_LOCK_FILE}\n")
                sys.exit(1)

            try:
                os.kill(existing_pid, 0)
                owner_alive = True
            except ProcessLookupError:
                owner_alive = False
            except Exception:
                owner_alive = True

            if owner_alive:
                print(f"\n⛔  SUPERVISOR-LOCK er i bruk av PID {existing_pid}.")
                print("   Stopper oppstart for å unngå parallelle instanser.\n")
                sys.exit(1)

            try:
                _LOCK_FILE.unlink(missing_ok=True)
            except Exception:
                print("\n⛔  Klarte ikke å fjerne stale lockfil.")
                print(f"   Slett manuelt: {_LOCK_FILE}\n")
                sys.exit(1)

    print("\n⛔  Klarte ikke å etablere supervisor-lock etter flere forsøk.")
    print("   Lukk duplikate instanser og prøv igjen.\n")
    sys.exit(1)


def _release_lock() -> None:
    try:
        if not _LOCK_FILE.exists():
            return
        owner_pid = int(_LOCK_FILE.read_text().strip())
        if owner_pid != os.getpid():
            return
        _LOCK_FILE.unlink(missing_ok=True)
    except Exception:
        pass


def _kill_duplicate_supervisors(symbol: str) -> None:
    """Behold trygg lock-basert enkeltinstans; ingen aggressiv auto-kill ved oppstart."""
    return


def _collapse_supervisor_parent() -> None:
    """Hvis vi er child av en annen supervisor.py, terminer parent for ren enkelt-instans."""
    return


def _min_profit_exit_usd(state: SharedState) -> float:
    try:
        base = max(0.0, float(os.getenv("MIN_PROFIT_EXIT_USD_BASE", str(MIN_PROFIT_EXIT_USD_BASE)) or MIN_PROFIT_EXIT_USD_BASE))
    except Exception:
        base = MIN_PROFIT_EXIT_USD_BASE
    try:
        high = max(base, float(os.getenv("MIN_PROFIT_EXIT_USD_HIGH_CONF", str(MIN_PROFIT_EXIT_USD_HIGH_CONF)) or MIN_PROFIT_EXIT_USD_HIGH_CONF))
    except Exception:
        high = MIN_PROFIT_EXIT_USD_HIGH_CONF
    try:
        threshold = int(os.getenv("MIN_PROFIT_EXIT_CONF_THRESHOLD", str(MIN_PROFIT_EXIT_CONF_THRESHOLD)) or MIN_PROFIT_EXIT_CONF_THRESHOLD)
    except Exception:
        threshold = MIN_PROFIT_EXIT_CONF_THRESHOLD

    decision_conf = int(getattr(state.decision, "confidence", 0) or 0)
    exit_conf = int(getattr(getattr(state, "exit_scout", object()), "confidence", 0) or 0)
    eff_conf = max(decision_conf, exit_conf)

    # Skaler gevinstterskel etter kontostørrelse slik at små kontoer får
    # aktivert gevinstsikring tidligere (unngår å gi tilbake tidlig MFE).
    # Full terskel beholdes fra ca. 500 USDT og oppover.
    equity_ref = float(
        getattr(state.performance, "margin_balance", 0.0)
        or getattr(state.performance, "account_equity", 0.0)
        or getattr(state.performance, "equity", 0.0)
        or 0.0
    )
    if equity_ref > 0:
        scale = max(0.35, min(1.0, equity_ref / 500.0))
        base = base * scale
        high = high * scale

    # Hard minimum for gevinstsikring: unngå å låse mikrosmå gevinster.
    try:
        min_locked_profit = max(0.0, float(os.getenv("MIN_LOCKED_PROFIT_USD", str(MIN_LOCKED_PROFIT_USD)) or MIN_LOCKED_PROFIT_USD))
    except Exception:
        min_locked_profit = MIN_LOCKED_PROFIT_USD
    base = max(base, min_locked_profit)
    high = max(high, min_locked_profit)

    return high if eff_conf >= threshold else base


def _lightning_profit_exit_usd() -> float:
    try:
        return max(0.0, float(os.getenv("LIGHTNING_MIN_PROFIT_EXIT_USD", "5") or 5.0))
    except Exception:
        return 5.0


def _early_profit_lock_usd() -> float:
    try:
        return max(0.0, float(os.getenv("EARLY_PROFIT_LOCK_USD", str(MIN_LOCKED_PROFIT_USD)) or MIN_LOCKED_PROFIT_USD))
    except Exception:
        return MIN_LOCKED_PROFIT_USD


def _daily_open_trade_count(state: SharedState) -> int:
    today = time.strftime("%Y-%m-%d")
    with state._lock:
        history = list(getattr(state.performance, "trade_history", []) or [])
    return sum(
        1 for t in history
        if str(t.get("type", "")).startswith("Open")
        and str(t.get("time", "")).startswith(today)
    )


def _run_hourly_wake_round(state: SharedState, health: AgentHealth, now_ts: float) -> None:
    """Kjor en lett vekkerunde en gang i timen for å bekrefte at alle bot-agenter svarer."""
    try:
        status, problems = health.check_all()
        summary = health.summary()
        total = len(summary)
        okish = sum(1 for info in summary.values() if str(info.get("status", "")).upper() == "OK")
        missing = sum(1 for info in summary.values() if str(info.get("status", "")).upper() in ("MISSING", "KORRUPT"))

        state.agent_health = {
            "status": status,
            "problems": problems,
            "wake_round": {
                "ts": now_ts,
                "total_agents": total,
                "ok_agents": okish,
                "missing_agents": missing,
            },
        }

        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now_ts))
        if status == "OK":
            print(f"  [WAKE-ROUND] {stamp} | OK {okish}/{total} agenter svarte")
        elif status == "DEGRADED":
            print(f"  [WAKE-ROUND] {stamp} | DEGRADED ({', '.join(problems)})")
        else:
            print(f"  [WAKE-ROUND] {stamp} | PAUSE ({', '.join(problems)})")
    except Exception as e:
        print(f"  [WAKE-ROUND] Feil under timevekkerunde: {e}")


def _update_supervisor_runtime_health(state: SharedState, now_ts: float, loop_gap_s: float) -> None:
    current = dict(getattr(state, "agent_health", {}) or {})
    runtime = dict(current.get("runtime", {}) or {})
    runtime.update(
        {
            "pid": os.getpid(),
            "last_loop_ts": now_ts,
            "loop_gap_s": round(loop_gap_s, 2),
            "stale": bool(loop_gap_s > 75),
        }
    )
    current["runtime"] = runtime
    if not current.get("status"):
        current["status"] = "OK"
    if "problems" not in current:
        current["problems"] = []
    state.agent_health = current


# ─────────────────────────────────────────────────────────────────────────────

def main() -> None:
    p = argparse.ArgumentParser(description="GridGrim Supervisor")
    p.add_argument("--symbol", default="BTCUSDT")
    p.add_argument("--qty", type=float, default=0.045, help="Fallback fast qty (ignoreres om --risk-pct > 0)")
    # Små kontoer trenger større margin-andel for at PnL skal bli meningsfull.
    p.add_argument("--risk-pct", type=float, default=0.06, dest="risk_pct",
                   help="Andel av total kapital å sette inn per trade som margin (standard 6%% alpha)")
    p.add_argument("--max-risk-pct", type=float, default=0.20, dest="max_risk_pct",
                   help="Absolutt tak på margin-andel per trade (standard 65%% alpha)")
    p.add_argument("--max-drawdown-pct", type=float, default=0.15, dest="max_drawdown_pct",
                   help="Stopp bot helt hvis equity faller mer enn X%% fra startkapital (standard 15%%)")
    p.add_argument("--category", default="linear")
    p.add_argument("--live", action="store_true", default=False, help="Kjør med ekte ordre")
    p.add_argument("--paper-start", type=float, default=PAPER_START_EQUITY_DEFAULT, dest="paper_start",
                   help="Startkapital i DRY-RUN (standard 200)")
    p.add_argument("--carry-paper-state", action="store_true", default=False,
                   help="Behold tidligere DRY-RUN tradehistorikk/PnL i stedet for ren ny sesjon")
    args = p.parse_args()

    # Immutable guards: avvis ikke, men håndhev med tydelig logging.
    if args.symbol.upper() not in CORE_UNIVERSE:
        print(f"[IMMUTABLE] Symbol {args.symbol.upper()} er utenfor core-universe {sorted(CORE_UNIVERSE)} -> fallback BTCUSDT")
        args.symbol = "BTCUSDT"
    if abs(args.risk_pct - RISK_PER_TRADE_HARD) > 1e-9:
        print(f"[IMMUTABLE] Overstyrer --risk-pct {args.risk_pct:.4f} -> {RISK_PER_TRADE_HARD:.4f}")
    if abs(args.max_risk_pct - MAX_RISK_PCT_HARD) > 1e-9:
        print(f"[IMMUTABLE] Overstyrer --max-risk-pct {args.max_risk_pct:.4f} -> {MAX_RISK_PCT_HARD:.4f}")
    if abs(args.max_drawdown_pct - DAILY_DD_LIMIT_HARD) > 1e-9:
        print(f"[IMMUTABLE] Overstyrer --max-drawdown-pct {args.max_drawdown_pct:.4f} -> {DAILY_DD_LIMIT_HARD:.4f}")
    args.risk_pct = RISK_PER_TRADE_HARD
    args.max_risk_pct = MAX_RISK_PCT_HARD
    args.max_drawdown_pct = DAILY_DD_LIMIT_HARD

    global _LOCK_FILE
    _LOCK_FILE = Path(__file__).parent / f"supervisor_{args.symbol.upper()}.lock"  # per-symbol
    _collapse_supervisor_parent()
    _acquire_lock()  # ⛔ Blokkér duplikat-instanser for samme symbol
    _kill_duplicate_supervisors(args.symbol.upper())

    mode = "LIVE ⚡" if args.live else "DRY-RUN"
    print(f"\n{'='*62}")
    print(f"  GridGrim SUPERVISOR  [{mode}]")
    print(f"  Symbol: {args.symbol}   Qty: {args.qty}")
    print(f"{'='*62}\n")

    state = SharedState()
    state.mode = mode
    state.symbol = args.symbol
    
    _STATE_FILE_INIT = f"bot_state_{args.symbol.upper()}.json"
    _state_src = Path(_STATE_FILE_INIT) if Path(_STATE_FILE_INIT).exists() else Path("bot_state.json")
    if _state_src.exists():
        try:
            old_data = json.loads(_state_src.read_text())
            old_perf = old_data.get("performance", {})
            same_mode = old_data.get("mode") == mode
            same_symbol = str(old_data.get("symbol", "")).upper() == args.symbol.upper()
            if same_mode and same_symbol:
                matching_history = [
                    trade for trade in old_perf.get("trade_history", [])
                    if str(trade.get("symbol", "")).upper() == args.symbol.upper()
                ]
                state.performance.trade_history = matching_history
                state.performance.start_equity = float(old_perf.get("start_equity", 0.0) or 0.0)
                state.performance.dd_start_equity_ref = float(old_perf.get("dd_start_equity_ref", 0.0) or 0.0)
                state.performance.weekly_ref_equity = float(old_perf.get("weekly_ref_equity", 0.0) or 0.0)
                state.performance.weekly_ref_ts = float(old_perf.get("weekly_ref_ts", 0.0) or 0.0)
                if matching_history:
                    closed_trades = [trade for trade in matching_history if trade.get("pnl") is not None]
                    total_pnl = sum(float(trade.get("pnl", 0.0) or 0.0) for trade in closed_trades)
                    win_trades = sum(1 for trade in closed_trades if float(trade.get("pnl", 0.0) or 0.0) > 0)
                    loss_trades = sum(1 for trade in closed_trades if float(trade.get("pnl", 0.0) or 0.0) <= 0)
                    total_trades = len(closed_trades)
                    state.performance.total_trades = total_trades
                    state.performance.win_trades = win_trades
                    state.performance.loss_trades = loss_trades
                    state.performance.total_pnl = total_pnl
                    state.performance.win_rate = (win_trades / total_trades) * 100 if total_trades > 0 else 0.0
                    state.performance.equity_snapshots = old_perf.get("equity_snapshots", [])
                else:
                    state.performance.total_trades = 0
                    state.performance.win_trades = 0
                    state.performance.loss_trades = 0
                    state.performance.total_pnl = 0.0
                    state.performance.win_rate = 0.0
                    state.performance.equity_snapshots = []
            if not args.live and args.carry_paper_state:
                state.performance.equity = float(old_perf.get("equity", PAPER_START_EQUITY_DEFAULT))
                state.performance.available_balance = state.performance.equity
                state.performance.margin_balance = state.performance.equity
                state.performance.account_equity = float(old_perf.get("account_equity", state.performance.equity))
                state.performance.spot_value = float(old_perf.get("spot_value", 0.0))
        except Exception as e:
            print(f"Skippet last av gammel bot_state: {e}")
    if not args.live and not args.carry_paper_state:
        # Ren papirsesjon per default: start på paper_start uten gammel PnL/historikk.
        state.performance.total_trades = 0
        state.performance.win_trades = 0
        state.performance.loss_trades = 0
        state.performance.total_pnl = 0.0
        state.performance.win_rate = 0.0
        state.performance.trade_history = []
        state.performance.equity_snapshots = []
        state.performance.equity = float(args.paper_start)
        state.performance.available_balance = float(args.paper_start)
        state.performance.margin_balance = float(args.paper_start)
        state.performance.account_equity = float(args.paper_start)
        state.performance.spot_value = 0.0
        state.performance.paper_equity = float(args.paper_start)
        state.performance.start_equity = float(args.paper_start)
        state.performance.dd_start_equity_ref = float(args.paper_start)
        state.performance.weekly_ref_equity = float(args.paper_start)
        state.performance.weekly_ref_ts = time.time()
        print(f"[DRY] Ny papirsesjon startet med ${args.paper_start:.2f}")
    # Sett sesjon-start (alltid fra nå – brukes til 24t PnL-tracking)
    state.performance.session_start_time = time.time()
    state.performance.session_start_pnl  = state.performance.total_pnl

    client = BybitClient.from_env(testnet=not args.live)

    # Start agenter
    _start(market_agent.run,      state, args.symbol, args.category, name="MarketAgent")
    _start(indicator_agent.run,   state, args.symbol, args.category, name="IndicatorAgent")
    _start(onchain_agent.run,     state,                              name="OnchainAgent")
    _start(news_agent.run,        state,                              name="NewsAgent")
    _start(regime_agent.run,      state, args.symbol, args.category,  name="RegimeAgent")
    _start(strategist_agent.run,  state, args.symbol,                 name="Strategist")
    _start(coordinator.run,       state,                              name="Coordinator")
    _start(pattern_agent.run,     state,                              name="PatternAgent")
    _start(alpha_scout_agent.run, state,                              name="AlphaScout")
    _start(rally_watch_agent.run, state,                              name="RallyWatch")
    _start(exit_scout_agent.run,  state,                              name="ExitScout")

    _telegram(
        f"🚀 <b>GridGrim Supervisor startet</b>\n"
        f"Modus: {mode}\n"
        f"Symbol: {args.symbol}  Qty: {args.qty}"
    )

    _STATE_FILE_SYMBOL = f"bot_state_{args.symbol.upper()}.json"

    def _write_state_file() -> None:
        try:
            snapshot = state.snapshot()
            snapshot["mode"] = "LIVE ⚡" if args.live else "DRY-RUN"
            snapshot["updated"] = time.time()
            snapshot["tactics"] = load_config()

            scout_rows = list(getattr(getattr(state, "alpha_scout", None), "market_candidates", []) or [])
            if not scout_rows:
                try:
                    state_files = sorted(Path(__file__).parent.glob("bot_state_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
                    for state_path in state_files:
                        if state_path.name == _STATE_FILE_SYMBOL:
                            continue
                        state_data = json.loads(state_path.read_text(encoding="utf-8"))
                        scout_rows = list(((state_data.get("alpha_scout") or {}).get("market_candidates") or []))
                        if scout_rows:
                            break
                except Exception:
                    scout_rows = []
            if scout_rows:
                watch_rows = []
                for row in scout_rows:
                    sym = str(row.get("symbol", "") or "").upper().strip()
                    if sym not in CORE_UNIVERSE:
                        continue
                    watch_rows.append(
                        {
                            "symbol": sym,
                            "bias": str(row.get("bias", "WAIT") or "WAIT").upper(),
                            "score": round(float(row.get("score", 0.0) or 0.0), 2),
                            "change24_pct": round(float(row.get("change24_pct", 0.0) or 0.0), 2),
                            "turnover24h": round(float(row.get("turnover24h", 0.0) or 0.0), 2),
                            "active": sym == str(getattr(state, "symbol", "") or "").upper(),
                        }
                    )
                    if len(watch_rows) >= 5:
                        break
                if watch_rows:
                    snapshot["watchlist"] = {
                        "top_candidates": watch_rows,
                        "next_symbol": str(getattr(state, "next_symbol", "") or "").upper(),
                        "next_action": str(getattr(state, "next_symbol_action", "") or "").upper(),
                        "next_score": int(getattr(state, "next_symbol_score", 0) or 0),
                    }
            
            # ── Dashboard-Fiks: Aktiver Whale Sniper / Funding-kortet i UI ──
            if hasattr(state.onchain, "funding_rate") and state.onchain.funding_rate:
                snapshot["funding_fade"] = {
                    "price": state.price,
                    "funding_rate": state.onchain.funding_rate,
                    "z_score": state.onchain.funding_zscore
                }
            
            # Skriv til symbol-spesifikk fil
            tmp_path = f"{_STATE_FILE_SYMBOL}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(snapshot, f, indent=2)
            os.replace(tmp_path, _STATE_FILE_SYMBOL)

            # Skriv til bot_state.json hvis denne boten har aktiv posisjon
            # (slik at dashboard alltid viser aktiv trade)
            has_pos = (
                snapshot.get("performance", {}).get("active_position_side", "NONE") not in ("NONE", None, "")
                and float(snapshot.get("performance", {}).get("active_position_qty", 0) or 0) > 0
            )
            if has_pos:
                tmp_main = "bot_state.json.tmp"
                with open(tmp_main, "w", encoding="utf-8") as f:
                    json.dump(snapshot, f, indent=2)
                os.replace(tmp_main, "bot_state.json")
        except Exception:
            pass

    # Graceful shutdown
    def _shutdown(sig, frame):
        print("\n\n  Avslutter supervisor...")
        if args.live and current_position["side"] != "NONE":
            closed_side = current_position["side"]
            try:
                _close_position(client, args, state, current_position, exit_reason="SHUTDOWN")
                print(f"  Lukket {closed_side}-posisjon.")
            except Exception as e:
                print(f"  Feil ved lukking: {e}")
        _write_state_file()
        state.stop()
        _telegram(f"🛑 GridGrim Supervisor stoppet ({args.symbol})")
        sys.exit(0)

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    # Start dashboard-dump med en gang sa UI-et far sanntidsstatus under oppvarming.
    def _dump_state():
        while state.is_running:
            _write_state_file()
            time.sleep(2)

    threading.Thread(target=_dump_state, daemon=True, name="DashboardDumper").start()

    try:
        _refresh_account_snapshot(client, args, state)
    except Exception as e:
        print(f"  Kunne ikke hente startsaldo: {e}")

    # Kort oppvarming: pris-feed hentes uansett direkte i hovedløkken.
    warmup_seconds = max(0, int(os.getenv("SUPERVISOR_WARMUP_SECONDS", "5") or 5))
    if warmup_seconds > 0:
        print(f"  Venter {warmup_seconds}s på agentenes første datahenting...\n")
    for i in range(warmup_seconds, 0, -5):
        if not state.is_running:
            break
        print(f"  [{i}s igjen]")
        time.sleep(5)

    # Sporer nåværende åpen posisjon
    current_position: dict = {
        "side": "NONE",
        "qty": 0.0,
        "entry": 0.0,
        "initial_sl_price": 0.0,
        "tp_price": 0.0,
        "opened_at": 0.0,
        "entry_reason": "",
        "is_lightning": False,
    }

    # Ved restart i LIVE: borse-posisjon er sannheten, ikke tom lokal dict.
    if args.live:
        try:
            _recon_sym = state.symbol or args.symbol
            _resp = client.get_positions(category=args.category, symbol=_recon_sym)
            _rows = list((_resp.get("result", {}) or {}).get("list", []) or [])
            _open = None
            for _r in _rows:
                try:
                    if float(_r.get("size", "0") or "0") > 0:
                        _open = _r
                        break
                except Exception:
                    continue
            if _open is not None:
                _side_raw = str(_open.get("side", "") or "").upper()
                _side = "LONG" if _side_raw == "BUY" else ("SHORT" if _side_raw == "SELL" else "NONE")
                _qty = float(_open.get("size", "0") or "0")
                _entry = float(_open.get("avgPrice", "0") or "0")
                if _side in ("LONG", "SHORT") and _qty > 0 and _entry > 0:
                    current_position["side"] = _side
                    current_position["qty"] = _qty
                    current_position["entry"] = _entry
                    current_position["initial_sl_price"] = float(_open.get("stopLoss", "0") or "0")
                    current_position["tp_price"] = float(_open.get("takeProfit", "0") or "0")
                    current_position["opened_at"] = time.time()
                    current_position["entry_reason"] = "RECONCILED_FROM_EXCHANGE"
                    current_position["is_lightning"] = False
                    print(
                        f"  🔄 Reconciled LIVE-posisjon fra børs: {_side} qty={_qty} entry={_entry:.6f}"
                    )
        except Exception as _recon_e:
            print(f"  [WARN] Reconcile ved oppstart feilet: {_recon_e}")

    # ── Hoved-løkke ──────────────────────────────────────────────────────────
    _altseason_last_fetch = 0
    _alpha_review_last = 0   # 4-timers alpha-review
    _wake_round_last = 0.0
    _btc_dom_history: deque[tuple[float, float]] = deque(maxlen=500)
    _wake_health = AgentHealth()
    daily_pause_until = 0.0
    weekly_pause_until = 0.0
    weekly_ref_equity = float(getattr(state.performance, "weekly_ref_equity", 0.0) or 0.0)
    weekly_ref_ts = float(getattr(state.performance, "weekly_ref_ts", 0.0) or 0.0) or time.time()
    _last_loop_tick = time.time()
    while state.is_running:
        try:
            _loop_now = time.time()
            _update_supervisor_runtime_health(state, _loop_now, _loop_now - _last_loop_tick)
            _last_loop_tick = _loop_now
            # Hent priser fra Bybit MAINNET spot (ikke testnet)
            try:
                _spot_url = "https://api.bybit.com/v5/market/tickers"
                spot_all = requests.get(_spot_url, params={"category": "spot"}, timeout=6).json()
                rows = list(spot_all.get("result", {}).get("list", []) or [])
                row_by_symbol = {
                    str(r.get("symbol", "") or "").upper(): r
                    for r in rows
                    if isinstance(r, dict)
                }

                # Fallback: i enkelte miljøer returnerer bulk-kallet tom liste.
                if not row_by_symbol:
                    for _sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT", "QNTUSDT"):
                        try:
                            _resp = requests.get(
                                _spot_url,
                                params={"category": "spot", "symbol": _sym},
                                timeout=5,
                            ).json()
                            _row = (_resp.get("result", {}).get("list", [{}]) or [{}])[0]
                            if isinstance(_row, dict) and _row.get("symbol"):
                                row_by_symbol[str(_row.get("symbol", "")).upper()] = _row
                        except Exception:
                            continue

                def _safe_float(v, default=0.0):
                    try:
                        return float(v)
                    except Exception:
                        return float(default)

                btc_row = row_by_symbol.get("BTCUSDT")
                if btc_row:
                    btc_price = _safe_float(btc_row.get("lastPrice"), state.market.btc_price)
                    if btc_price > 0:
                        state.market.btc_price = btc_price
                    state.market.btc_change24 = _safe_float(btc_row.get("price24hPcnt"), state.market.btc_change24)

                eth_row = row_by_symbol.get("ETHUSDT")
                if eth_row:
                    eth_price = _safe_float(eth_row.get("lastPrice"), state.market.eth_price)
                    if eth_price > 0:
                        state.market.eth_price = eth_price
                    state.market.eth_change24 = _safe_float(eth_row.get("price24hPcnt"), state.market.eth_change24)

                sol_row = row_by_symbol.get("SOLUSDT")
                if sol_row:
                    sol_price = _safe_float(sol_row.get("lastPrice"), state.market.sol_price)
                    if sol_price > 0:
                        state.market.sol_price = sol_price
                    state.market.sol_change24 = _safe_float(sol_row.get("price24hPcnt"), state.market.sol_change24)

                qnt_row = row_by_symbol.get("QNTUSDT")
                if qnt_row:
                    qnt_price = _safe_float(qnt_row.get("lastPrice"), state.market.qnt_price)
                    if qnt_price > 0:
                        state.market.qnt_price = qnt_price
                    state.market.qnt_change24 = _safe_float(qnt_row.get("price24hPcnt"), state.market.qnt_change24)
            except Exception:
                pass

            # Altcoin Season Index + Fear & Greed + BTC Dominance + ETH/BTC – oppdater hvert 10. minutt
            now_ts = time.time()
            if now_ts - _wake_round_last >= WAKE_ROUND_INTERVAL_SECONDS:
                _run_hourly_wake_round(state, _wake_health, now_ts)
                _wake_round_last = now_ts

            if now_ts - _altseason_last_fetch >= 600:
                # ── 4-timers alpha-review ──────────────────────────────────
                if now_ts - _alpha_review_last >= 4 * 3600:
                    try:
                        from alpha_review import run_review, print_report
                        report = run_review()
                        print("\n  🔍 [ALPHA REVIEW]")
                        for rec in report.get("anbefalinger", []):
                            print(f"     {rec}")
                        _alpha_review_last = now_ts
                    except Exception as _ar_e:
                        print(f"  [alpha_review] Feil: {_ar_e}")

                idx = _fetch_altseason_index()
                if idx > 0:
                    state.market.altseason_index = idx
                    _altseason_last_fetch = now_ts

                # Fear & Greed Index
                try:
                    fng = requests.get("https://api.alternative.me/fng/?limit=1", timeout=5).json()
                    fng_data = fng.get("data", [{}])[0]
                    state.market.fear_greed = int(fng_data.get("value", 0))
                    state.market.fear_greed_label = fng_data.get("value_classification", "")
                except Exception:
                    pass

                # BTC Dominance + Total Market Cap (CoinGecko)
                try:
                    cg = requests.get("https://api.coingecko.com/api/v3/global", timeout=5).json()
                    cg_data = cg.get("data", {})
                    btc_dom = float(cg_data.get("market_cap_percentage", {}).get("btc", 0))
                    state.market.btc_dominance = btc_dom
                    state.market.total_market_cap = float(cg_data.get("total_market_cap", {}).get("usd", 0))

                    _btc_dom_history.append((now_ts, btc_dom))
                    baseline = None
                    cutoff = now_ts - 86400
                    for ts_h, val_h in _btc_dom_history:
                        if ts_h <= cutoff:
                            baseline = val_h
                        else:
                            break
                    if baseline is not None:
                        state.market.btc_dominance_change24 = btc_dom - baseline
                except Exception:
                    pass

            # ETH/BTC ratio – oppdater hver runde (30s)
            try:
                ethbtc_t = requests.get(_spot_url, params={"category": "spot", "symbol": "ETHBTC"}, timeout=5).json()
                state.market.eth_btc = float(ethbtc_t.get("result", {}).get("list", [{}])[0].get("lastPrice", "0"))
                state.market.eth_btc_change24 = float(ethbtc_t.get("result", {}).get("list", [{}])[0].get("price24hPcnt", "0"))
            except Exception:
                pass

            try:
                _refresh_account_snapshot(client, args, state)

                # Drawdown i live skal maales mot margin balance, ikke ledig saldo.
                drawdown_equity = _drawdown_reference_equity(args, state)

                # Oppdater start_equity for kill-switch første gang.
                if state.performance.start_equity == 0.0 and drawdown_equity > 0:
                    state.performance.start_equity = drawdown_equity
                if state.performance.dd_start_equity_ref == 0.0 and state.performance.start_equity > 0:
                    state.performance.dd_start_equity_ref = state.performance.start_equity
                if weekly_ref_equity <= 0.0 and drawdown_equity > 0:
                    weekly_ref_equity = drawdown_equity

                now_dd = time.time()
                if now_dd - weekly_ref_ts >= WEEKLY_PAUSE_SECONDS:
                    weekly_ref_ts = now_dd
                    if drawdown_equity > 0:
                        weekly_ref_equity = drawdown_equity

                state.performance.weekly_ref_equity = weekly_ref_equity
                state.performance.weekly_ref_ts = weekly_ref_ts

                # Max Drawdown-pauser (immutable): daglig 24h pause, ukentlig 7d pause.
                if state.performance.start_equity > 0:
                    drawdown = (state.performance.start_equity - drawdown_equity) / state.performance.start_equity
                    weekly_dd = 0.0
                    if weekly_ref_equity > 0:
                        weekly_dd = (weekly_ref_equity - drawdown_equity) / weekly_ref_equity

                    if weekly_dd >= WEEKLY_DD_LIMIT_HARD:
                        weekly_pause_until = max(weekly_pause_until, now_dd + WEEKLY_PAUSE_SECONDS)
                        print(f"\n⛔ WEEKLY DD LIMIT nådd ({weekly_dd*100:.2f}% >= {WEEKLY_DD_LIMIT_HARD*100:.0f}%). Pause 7d + human review.")
                    elif drawdown >= args.max_drawdown_pct:
                        daily_pause_until = max(daily_pause_until, now_dd + DAILY_PAUSE_SECONDS)
                        print(f"\n⏸ DAILY DD LIMIT nådd ({drawdown*100:.2f}% >= {args.max_drawdown_pct*100:.0f}%). Pause 24h.")
            except Exception:
                pass

            # Oppdater posisjon-state for dashbordet før vi tar snapshot
            side = current_position["side"]
            qty = current_position["qty"] if side != "NONE" else 0.0
            entry = current_position["entry"] if side != "NONE" else 0.0
            
            # Oppdater MFE og MAE
            if side != "NONE" and state.price > 0:
                mfe_p = current_position.get("mfe_price", entry)
                mae_p = current_position.get("mae_price", entry)
                if mfe_p <= 0 or mae_p <= 0:
                    current_position["mfe_price"] = state.price
                    current_position["mae_price"] = state.price
                else:
                    if side == "LONG":
                        current_position["mfe_price"] = max(mfe_p, state.price)
                        current_position["mae_price"] = min(mae_p, state.price)
                    elif side == "SHORT":
                        current_position["mfe_price"] = min(mfe_p, state.price)
                        current_position["mae_price"] = max(mae_p, state.price)

            state.performance.active_position_side = side
            state.performance.active_position_qty = qty
            state.performance.active_position_entry = entry
            state.performance.leverage = getattr(state.decision, 'leverage', 3)
            state.performance.active_position_entry_reason = str(current_position.get("entry_reason", "") or "")
            state.performance.active_position_is_lightning = bool(current_position.get("is_lightning", False))

            if side == "LONG":
                state.performance.active_position_pnl = (state.price - entry) * qty
            elif side == "SHORT":
                state.performance.active_position_pnl = (entry - state.price) * qty
            else:
                state.performance.active_position_pnl = 0.0
            dec    = state.decision
            market = state.market
            ind    = state.indicator
            onchain = state.onchain
            price  = state.price

            # Immutable pause-regler: kan ikke overstyres av strategi.
            now_pause = time.time()
            active_pause_until = max(daily_pause_until, weekly_pause_until)
            if active_pause_until > now_pause:
                remain = int(active_pause_until - now_pause)
                pause_reason = "WEEKLY_DD_PAUSE" if weekly_pause_until >= daily_pause_until else "DAILY_DD_PAUSE"
                dec = type(dec)(action="PAUSE", confidence=0, reason=f"{pause_reason}: {remain}s gjenstår")

            ts = time.strftime("%H:%M:%S")
            print(
                f"\n[{ts}]  Pris=${price:.2f}  Beslutning={dec.action}  Pos={current_position['side']}"
                f"\n  Trend={market.trend}  ST={market.supertrend}  RSI={ind.rsi}"
                f"  Funding={onchain.funding_rate:.6f}"
                f"\n  Grunn: {dec.reason}"
            )

            # ── Langvarig squeeze: foreslå BTC-rotasjon hvis DOGE har stagnert ───────
            _rot_profile = load_config().get("profile", "auto")
            if (
                _rot_profile == "alpha"
                and current_position["side"] == "NONE"
                and getattr(state.market, "bb_squeeze", False)
                and state.symbol != "BTCUSDT"
                and not getattr(state, "next_symbol", "")
            ):
                _sq_start = getattr(state, "_squeeze_start", 0)
                if _sq_start == 0:
                    setattr(state, "_squeeze_start", time.time())
                elif (time.time() - _sq_start) > 7200:   # 2 timer i squeeze
                    print(
                        f"  🔁 Squeeze-rotasjon: {state.symbol} har vært i BB Squeeze i "
                        f"{(time.time()-_sq_start)/3600:.1f}t — foreslår BTC."
                    )
                    state.next_symbol = "BTCUSDT"
                    state.next_symbol_score = 7
                    state.next_symbol_action = "LONG"
            elif not getattr(state.market, "bb_squeeze", False):
                setattr(state, "_squeeze_start", 0)  # Reset timer når squeeze brytes

            # ── Symbol-rotasjon: bytt til beste kandidat fra PatternAgent ─────────
            if (
                current_position["side"] == "NONE"
                and getattr(state, "next_symbol", "")
                and state.next_symbol != state.symbol
                and getattr(state, "next_symbol_score", 0) >= 7
            ):
                old_sym = state.symbol
                new_sym = state.next_symbol
                if new_sym.upper() not in CORE_UNIVERSE:
                    print(f"[IMMUTABLE] Rotasjon blokkert: {new_sym} utenfor core-universe {sorted(CORE_UNIVERSE)}")
                    state.next_symbol = ""
                    state.next_symbol_score = 0
                    time.sleep(30)
                    continue
                new_act = getattr(state, "next_symbol_action", "")
                new_score = getattr(state, "next_symbol_score", 0)
                # ── Sjekk at vi har råd til minimumsordren på nytt symbol ──
                try:
                    _new_instr = client.get_instrument_info(symbol=new_sym, category=args.category)
                    _new_min_qty = Decimal(str(_new_instr.get("lotSizeFilter", {}).get("minOrderQty", "0.001")))
                    _new_min_notional = Decimal(str(_new_instr.get("lotSizeFilter", {}).get("minNotionalValue", "5")))
                    _new_ticker = client.get_ticker(symbol=new_sym, category=args.category)
                    _ticker_row = (_new_ticker.get("result", {}) or {}).get("list", [])
                    _ticker_row = _ticker_row[0] if _ticker_row else {}
                    _px_raw = (
                        _ticker_row.get("lastPrice")
                        or _ticker_row.get("markPrice")
                        or _ticker_row.get("indexPrice")
                        or "0"
                    )
                    _new_price = Decimal(str(_px_raw))
                    _avail = Decimal(str(state.performance.available_balance or 0))
                    if _new_price <= 0:
                        raise ValueError(f"Kunne ikke hente pris for {new_sym}")
                    # Minimumsmargin = notional / leverage (bruker 4x som konservativt anslag)
                    _needed = max(_new_min_qty * _new_price, _new_min_notional) / Decimal("4")
                    if _avail < _needed:
                        print(f"\n⛔ ROTASJON BLOKKERT: {new_sym} krever ~${float(_needed):.2f} margin, kun ${float(_avail):.2f} tilgjengelig. Beholder {old_sym}.")
                        state.next_symbol = ""
                        state.next_symbol_score = 0
                        time.sleep(30)
                        continue
                except Exception as _e:
                    print(f"[Rotasjon] Balance-sjekk feil: {_e} — blokkerer rotasjon til {new_sym}")
                    state.next_symbol = ""
                    state.next_symbol_score = 0
                    time.sleep(30)
                    continue
                state.symbol = new_sym
                state.next_symbol = ""
                state.next_symbol_score = 0
                # Reset market/indicator: gammel data gjelder ikke nytt symbol
                state.market = type(state.market)()
                state.indicator = type(state.indicator)()
                state.price = 0.0
                # Oppdater state-filen til nytt symbol
                _STATE_FILE_SYMBOL = f"bot_state_{new_sym.upper()}.json"
                print(f"\n🔀 SYMBOL-ROTASJON: {old_sym} → {new_sym}  (score={new_score}, {new_act})")
                _telegram(f"🔀 <b>Symbol-rotasjon:</b> {old_sym} → <b>{new_sym}</b> | Score {new_score} | {new_act}")
                # Gi market- og indicator-agentene 60s til å hente ny data
                time.sleep(60)
                continue

            # ── Bekreftelsesfilter (Støy) & Trade Cooldown ────────────────
            _entry_events = [
                t for t in (getattr(state.performance, "trade_history", []) or [])
                if str((t.get("type") if isinstance(t, dict) else getattr(t, "type", "")) or "").startswith("Open ")
            ]
            _has_opened_before = len(_entry_events) > 0
            _early_entry_enabled = str(os.getenv("SUPERVISOR_EARLY_ENTRY_ENABLE", "1")).strip().lower() in ("1", "true", "yes", "on")
            _early_entry_min_conf = max(50, min(95, int(os.getenv("SUPERVISOR_EARLY_ENTRY_MIN_CONF", "72") or 72)))
            _early_entry_bootstrap = (
                _early_entry_enabled
                and not _has_opened_before
                and current_position["side"] == "NONE"
                and dec.action in ("LONG", "SHORT")
                and int(getattr(dec, "confidence", 0) or 0) >= _early_entry_min_conf
            )

            if dec.action in ("LONG", "SHORT") and current_position["side"] != dec.action:
                conf_count = getattr(state, "_conf_count", 0) + 1
                setattr(state, "_conf_count", conf_count)
                _dec_conf_early = int(getattr(dec, "confidence", 0) or 0)
                if conf_count < 2 and _dec_conf_early < 78 and not _early_entry_bootstrap:
                    # Høy konfidens (>=78%) hopper over bekreftelsesrunde — raskere entry
                    print(f"  ⏳ Venter på bekreftelse for {dec.action} ({conf_count}/2)...")
                    time.sleep(15)
                    continue
                # Trade Cooldown: kortere ved full agent-enighet i alpha
                last_close_time = getattr(state, "_last_close_time", 0)
                time_since_close = time.time() - last_close_time
                _rt_profile = load_config().get("profile", "auto")
                _dec_conf   = getattr(dec, "confidence", 0)
                _strat_tac  = getattr(getattr(state, "strategy", None), "tactic", "WAIT")
                if _rt_profile == "alpha" and _dec_conf >= 65 and _strat_tac == "LONG":
                    cooldown_sec = 120   # Full alignment: 2 min
                elif _rt_profile == "alpha":
                    cooldown_sec = 150   # Alpha base: 2.5 min (ned fra 5 min)
                else:
                    cooldown_sec = 360   # Standard: 6 min (ned fra 10 min)
                if current_position["side"] == "NONE" and last_close_time > 0 and time_since_close < cooldown_sec:
                    remaining = int(cooldown_sec - time_since_close)
                    _label = "⚡ Smart (full alignment)" if cooldown_sec == 120 else "⚡ Alpha"
                    print(f"  ⏸️ Trade Cooldown [{_label}]: {remaining}s igjen. Venter.")
                    setattr(state, "_conf_count", 0)
                    time.sleep(30)
                    continue
            elif current_position["side"] == dec.action:
                setattr(state, "_conf_count", 0)

            hold_sideways, hold_reason = _sideways_hold_override(state, current_position)
            if hold_sideways and dec.action != current_position["side"]:
                print(f"  ⏸️ Range hold: {hold_reason}")

            def _log_missed(action: str, reason: str) -> None:
                """Logger en blokkert entry til missed_entries (maks 100)."""
                entry = {
                    "time": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "symbol": state.symbol,
                    "action": action,
                    "confidence": int(getattr(dec, "confidence", 0) or 0),
                    "price": float(getattr(state.market, "price", 0) or 0),
                    "reason": reason,
                    "adx": round(float(getattr(state.market, "adx", 0) or 0), 1),
                    "regime": getattr(state.strategy, "regime", "?"),
                    "edge": getattr(state.strategy, "edge", "?"),
                }
                with state._lock:
                    state.performance.missed_entries.insert(0, entry)
                    state.performance.missed_entries = state.performance.missed_entries[:100]

            # ── LONG regime-guard: ikke gå LONG mot trenden ───────────────────────
            if (
                dec.action == "LONG"
                and current_position["side"] == "NONE"
                and (market.trend == "BEAR" or market.supertrend == "DOWN")
            ):
                print(
                    f"  🚫 Regime-guard: LONG blokkert — trend={market.trend} ST={market.supertrend}"
                )
                _log_missed("LONG", f"regime_guard: trend={market.trend} ST={market.supertrend}")
                dec = type(dec)(action="PAUSE", confidence=dec.confidence, reason="regime bearish")

            # ── ADX-gulv: ingen nye posisjoner ved ADX < 12 (kuttet fra 15 pga Dynamic ROI) ──────────
            if (
                dec.action in ("LONG", "SHORT")
                and current_position["side"] == "NONE"
                and market.adx < 12
            ):
                print(f"  📉 ADX-gulv: posisjon blokkert — ADX={market.adx:.1f} < 12 (choppy)")
                _log_missed(dec.action, f"adx_floor: ADX={market.adx:.1f}")
                dec = type(dec)(action="PAUSE", confidence=dec.confidence, reason=f"ADX {market.adx:.1f} < 12")

            # ── Squeeze-entry-guard: ikke åpne ny posisjon i BB Squeeze ─────────────
            _sq_profile = load_config().get("profile", "auto")
            _in_squeeze = getattr(state.market, "bb_squeeze", False)
            _squeeze_dec_conf = int(getattr(state.decision, "confidence", 0) or 0)
            _squeeze_macd = (getattr(state.indicator, "macd_hist", 0) or 0) > 0  # was: macd_histogram (bug fix)
            _squeeze_dir_ok = (
                (dec.action == "LONG" and state.market.trend == "BULL" and state.market.supertrend == "UP" and _squeeze_macd)
                or (dec.action == "SHORT" and state.market.trend == "BEAR" and state.market.supertrend == "DOWN" and not _squeeze_macd)
            )
            _squeeze_early_override = _early_entry_bootstrap and _squeeze_dir_ok and _squeeze_dec_conf >= max(72, _early_entry_min_conf)
            _squeeze_block = (
                _in_squeeze
                and current_position["side"] == "NONE"
                and not _squeeze_early_override
                and not (_squeeze_dec_conf >= 72 and _squeeze_macd)
            )
            if _squeeze_block:
                print(
                    f"  🗜️ Squeeze-guard: blokkerer ny entry (BB Squeeze, conf={_squeeze_dec_conf}% MACD={'+'if _squeeze_macd else '-'})"
                    f" — venter på breakout eller sterkere signal."
                )
                if dec.action in ("LONG", "SHORT"):
                    _log_missed(dec.action, f"squeeze_guard: conf={_squeeze_dec_conf}% macd={'+'if _squeeze_macd else '-'}")

            # ── Adaptivt konfidens-gulv (4h selvjustering) ────────────────────────
            _adapt_floor = int(load_config().get("adaptive", {}).get("confidence_floor", 65) or 65)
            _profile_for_floor = str(
                getattr(getattr(state, "tactics", object()), "profile", "")
                or load_config().get("profile", "auto")
            ).lower()
            _effective_floor = min(_adapt_floor, 60) if _profile_for_floor in ("alpha", "aggressive") else _adapt_floor
            _cur_conf    = int(getattr(dec, "confidence", 0) or 0)
            _floor_block = (
                dec.action in ("LONG", "SHORT")
                and current_position["side"] != dec.action
                and _cur_conf < _effective_floor
                and not _early_entry_bootstrap
            )
            if _floor_block:
                print(f"  🎯 4h-adapt: konf {_cur_conf}% < gulv {_effective_floor}% — venter på sterkere signal")
                _log_missed(dec.action, f"conf_floor: {_cur_conf}%<{_effective_floor}%")

            # ── Brain-guard: blokker dokumentert tapende setup-kombinasjoner ──────
            # Mønster fra brain.json: WR <20% med negativ PnL over 3+ trades
            _BLOCKED_SETUPS = {
                ("distribution", "none", "SHORT"),    # WR 17%, PnL -1.77
                ("accumulation", "breakout", "LONG"),  # WR 0%,  PnL -0.70
                ("accumulation", "none", "LONG"),      # WR 44%, PnL -4.60 (55 trades)
            }
            _b_regime = getattr(state.strategy, "regime", "").lower()
            _b_edge   = getattr(state.strategy, "edge",   "").lower()
            _b_action = dec.action
            _brain_override_min_conf = max(60, min(95, int(os.getenv("BRAIN_GUARD_OVERRIDE_MIN_CONF", "78") or 78)))
            _res_gap = float(getattr(market, "resistance_gap_pct", 99.0) or 99.0)
            _brain_long_override = (
                _b_regime == "accumulation"
                and _b_edge == "none"
                and _b_action == "LONG"
                and current_position["side"] == "NONE"
                and market.trend == "BULL"
                and market.supertrend == "UP"
                and str(getattr(state.indicator, "signal", "")).upper() == "LONG"
                and int(getattr(dec, "confidence", 0) or 0) >= _brain_override_min_conf
                and _res_gap <= 1.8
            )
            _brain_block = (
                (_b_regime, _b_edge, _b_action) in _BLOCKED_SETUPS
                and current_position["side"] == "NONE"
                and not _brain_long_override
            )
            if _brain_long_override:
                print(
                    "  🧠 Brain-guard override: accumulation|none|LONG tillatt "
                    f"(conf={int(getattr(dec, 'confidence', 0) or 0)}%, res_gap={_res_gap:.2f}%)"
                )
            if _brain_block:
                print(f"  🧠 Brain-guard: {_b_regime}|{_b_edge}|{_b_action} blokkert (historisk tapende setup)")
                _log_missed(dec.action, f"brain_guard: {_b_regime}|{_b_edge}|{_b_action}")

            # ── Daglig trade-tak: unngå overtrading/støytrades ───────────────────
            daily_trade_cap = max(1, int(float(os.getenv("MAX_TRADES_PER_DAY", str(MAX_TRADES_PER_DAY)) or MAX_TRADES_PER_DAY)))
            daily_open_count = _daily_open_trade_count(state)
            _daily_trade_cap_reached = (
                dec.action in ("LONG", "SHORT")
                and current_position["side"] == "NONE"
                and daily_open_count >= daily_trade_cap
            )
            if _daily_trade_cap_reached:
                print(f"  🧮 Trade-cap: {daily_open_count}/{daily_trade_cap} entries i dag — pauser nye entries.")
                _log_missed(dec.action, f"daily_trade_cap: {daily_open_count}/{daily_trade_cap}")

            # ── LONG ──────────────────────────────────────────────────────────────
            if dec.action == "LONG" and current_position["side"] != "LONG":
                if not hold_sideways and not _squeeze_block and not _floor_block and not _brain_block and not _daily_trade_cap_reached:
                    if current_position["side"] == "SHORT":
                        hold_reversal, hold_reversal_reason = _reversal_hold_override(state, current_position, "LONG")
                        if hold_reversal:
                            print(f"  ⏸️ Reversal-hold: {hold_reversal_reason}")
                        else:
                            _close_position(client, args, state, current_position, exit_reason="REVERSAL_LONG")
                    dyn_qty, dyn_lev = _calc_position_params(args, state)
                    dyn_lev = min(dyn_lev, MAX_LEVERAGE_HARD)
                    _open_position(
                        client, args, state, side="Buy",
                        leverage=dyn_lev, current_position=current_position,
                        dyn_qty=dyn_qty
                    )

            # ── SHORT ─────────────────────────────────────────────────────────────
            elif dec.action == "SHORT" and current_position["side"] != "SHORT":
                if not hold_sideways and not _floor_block and not _brain_block and not _daily_trade_cap_reached:
                    if current_position["side"] == "LONG":
                        hold_reversal, hold_reversal_reason = _reversal_hold_override(state, current_position, "SHORT")
                        if hold_reversal:
                            print(f"  ⏸️ Reversal-hold: {hold_reversal_reason}")
                        else:
                            _close_position(client, args, state, current_position, exit_reason="REVERSAL_SHORT")
                    dyn_qty, dyn_lev = _calc_position_params(args, state)
                    dyn_lev = min(dyn_lev, MAX_LEVERAGE_HARD)
                    _open_position(
                        client, args, state, side="Sell",
                        leverage=dyn_lev, current_position=current_position,
                        dyn_qty=dyn_qty
                    )

            # ── GRID / PAUSE → Beholder posisjon (la TS/SL/TP styre)
            elif dec.action in ("GRID", "PAUSE") and current_position["side"] != "NONE":
                print(f"  Venter (→ {dec.action}) | {current_position['side']} styres av SL/TP/Trailers")
            elif dec.action == "STOP":
                print("  STOP-signal mottatt. Lukker alt.")
                if current_position["side"] != "NONE":
                    _close_position(client, args, state, current_position, exit_reason="BOT_STOP")
                _telegram("🛑 GridGrim STOPP-signal – alle posisjoner lukket.")
                state.stop()
                break

            # ── DRY SL/TP Simulering ──────────────────────────────────────────────
            if not args.live and current_position["side"] != "NONE":
                _dry_check_sl_tp(state, current_position, args, client)

            # ── Posisjonsstopp (smart: la vinnere løpe i sterk trend) ─────────────────
            if current_position["side"] != "NONE":
                top_exit, top_reason = _top_sell_watch_exit(state, current_position)
                if top_exit:
                    print(f"  🔔 {top_reason} — lukker LONG for gevinstsikring nær topp.")
                    _close_position(client, args, state, current_position, exit_reason="TOPSELL_WARN")

            if current_position["side"] != "NONE":
                exit_scout = getattr(state, "exit_scout", None)
                if exit_scout and bool(getattr(exit_scout, "should_exit", False)):
                    print(f"  🧠 ExitScout: {getattr(exit_scout, 'reason', 'exit-signal')} — forsøker exit.")
                    _close_position(client, args, state, current_position, exit_reason="EXIT_SCOUT")

            if current_position["side"] != "NONE":
                nfi_exit, nfi_reason = _nfi_soft_profit_exit(state, current_position)
                if nfi_exit:
                    print(f"  🧩 {nfi_reason} — låser gevinst etter retrace.")
                    _close_position(client, args, state, current_position, exit_reason="NFI_SOFT_RETRACE")

            if current_position["side"] != "NONE":
                _ts_profile = _runtime_profile_for_symbol(current_sym)
                _pos_age_min = (time.time() - current_position.get("opened_at", time.time())) / 60
                _atr_now = float(getattr(state.market, "atr", 0.0) or 0.0)
                _qty_now = float(current_position.get("qty", 0.0) or 0.0)
                _entry_now = float(current_position.get("entry", 0.0) or 0.0)
                _price_now = float(getattr(state, "price", 0.0) or 0.0)
                if current_position["side"] == "LONG":
                    _pnl_usd_now = (_price_now - _entry_now) * _qty_now
                else:
                    _pnl_usd_now = (_entry_now - _price_now) * _qty_now

                # I sterk trend: la posisjonen leve lenger (opptil 6 timer)
                _ts_dec_conf  = int(getattr(state.decision, "confidence", 0) or 0)
                _ts_macd_pos  = (getattr(state.indicator, "macd_hist", 0) or 0) > 0
                _ts_bull      = state.market.trend == "BULL" and state.market.supertrend == "UP"
                _strong_trend = _ts_bull and _ts_macd_pos and _ts_dec_conf >= 75

                if _ts_profile in ("alpha", "aggressive") and _strong_trend:
                    _pos_limit_min = 480   # 8 timer i sterk trend
                elif _ts_profile in ("alpha", "aggressive"):
                    _pos_limit_min = 300   # 5 timer ellers
                else:
                    _pos_limit_min = 60

                # Volatilitetsvinnere får mer tid i trend for å unngå tidlig gevinstkutt.
                if current_sym in ("ZECUSDT", "HYPEUSDT"):
                    if _strong_trend:
                        _pos_limit_min = max(_pos_limit_min, 720)
                    else:
                        _pos_limit_min = max(_pos_limit_min, 180)

                if _pos_age_min > _pos_limit_min:
                    _macd_hist = float(getattr(state.indicator, "macd_hist", 0.0) or 0.0)
                    _min_profit_now = _min_profit_exit_usd(state)
                    _near_flat_loss = max(_min_profit_now * 0.35, _atr_now * _qty_now * 0.55, 0.25)
                    _still_constructive = False
                    if current_position["side"] == "LONG":
                        _still_constructive = (
                            state.market.trend == "BULL"
                            and state.market.supertrend == "UP"
                            and _macd_hist >= 0
                        )
                    else:
                        _still_constructive = (
                            state.market.trend == "BEAR"
                            and state.market.supertrend == "DOWN"
                            and _macd_hist <= 0
                        )

                    _allow_time_grace = _still_constructive and _pnl_usd_now >= -_near_flat_loss
                    if _allow_time_grace:
                        if current_sym in ("ZECUSDT", "HYPEUSDT"):
                            _time_grace_min = 120
                        elif _ts_profile in ("alpha", "aggressive"):
                            _time_grace_min = 60
                        else:
                            _time_grace_min = 20
                        _hard_limit_min = _pos_limit_min + _time_grace_min
                        if _pos_age_min <= _hard_limit_min:
                            print(
                                f"  ⏱️ Time-cap grace: holder {current_position['side']} videre "
                                f"({_pos_age_min:.0f}/{_hard_limit_min} min) | pnl ${_pnl_usd_now:.2f}"
                            )
                        else:
                            print(
                                f"  ⏱️ Hard tidsstopp: {current_position['side']}-posisjon åpen i "
                                f"{_pos_age_min:.0f} min (>{_hard_limit_min}) — stenger."
                            )
                            _close_position(client, args, state, current_position, exit_reason="TIME_CAPPED")
                    else:
                        print(
                            f"  ⏱️ Tidsstopp: {current_position['side']}-posisjon åpen i "
                            f"{_pos_age_min:.0f} min (>{_pos_limit_min}) — stenger."
                        )
                        _close_position(client, args, state, current_position, exit_reason="TIME_CAPPED")

            # ── TRAILING STOP (Manage Open Position) ──────────────────────────────
            if current_position["side"] != "NONE":
                _manage_trailing_stop(client, args, state, current_position)

            # Lagre tidsserier for equity
            now = time.time()
            if not state.performance.equity_snapshots or now - state.performance.equity_snapshots[-1].get("time", 0) >= 60:
                state.performance.equity_snapshots.append({"time": now, "equity": state.performance.equity})
                cutoff = now - (25 * 3600)
                state.performance.equity_snapshots = [s for s in state.performance.equity_snapshots if s.get("time", 0) > cutoff]

            time.sleep(30)
        except Exception as error:
            _err_now = time.time()
            _cur_health = dict(getattr(state, "agent_health", {}) or {})
            _runtime = dict(_cur_health.get("runtime", {}) or {})
            _runtime["last_exception_ts"] = _err_now
            _runtime["last_exception"] = str(error)[:200]
            _cur_health["runtime"] = _runtime
            state.agent_health = _cur_health
            print(f"  [HOVEDLØKKE-FEIL] {error}")
            traceback.print_exc()
            time.sleep(5)


# ------------------------------------------------------------------ position management

def _manage_trailing_stop(client: BybitClient, args, state: SharedState, current_position: dict) -> None:
    current_sym = state.symbol or args.symbol  # Følg symbol-rotasjon
    try:
        if not args.live:
            if current_position["side"] == "NONE": return
            pos = {
                "size": str(current_position["qty"]),
                "avgPrice": str(current_position["entry"]),
                "side": "Buy" if current_position["side"] == "LONG" else "Sell",
                "stopLoss": str(current_position.get("initial_sl_price", 0))
            }
            pos_list = [pos]
        else:
            resp = client.get_positions(category=args.category, symbol=current_sym)
            pos_list = resp.get("result", {}).get("list", [])
        if not pos_list or float(pos_list[0].get("size", "0")) == 0:
            if current_position["side"] != "NONE":
                # Stengt på børs (SL/TP)
                print(f"  [LIVE] Posisjon stengt på børs (SL/TP). Oppdaterer lokalt state.")
                _close_position(client, args, state, current_position, exit_reason="CLOSED_BY_EXCHANGE")
                _refresh_account_snapshot(client, args, state)
            current_position["side"] = "NONE"
            current_position["qty"] = 0.0
            current_position["entry"] = 0.0
            current_position["initial_sl_price"] = 0.0
            current_position["tp_price"] = 0.0
            current_position["opened_at"] = 0.0
            return
            
        pos = pos_list[0]
        size = float(pos.get("size", "0"))
        entry = float(pos.get("avgPrice", "0"))
        price = state.price
        atr = state.market.atr or price * 0.03
        side = pos.get("side")
        current_sl = float(pos.get("stopLoss", "0") or "0")
        
        # Initial risk (R) er satt til 1.5 ATR under åpning
        r_dist = 1.5 * atr
        
        # ── Tidsavhengig "Dynamic ROI" (Freqtrade / NostalgiaForInfinity inspirert)
        opened_at = float(current_position.get("opened_at", 0.0) or 0.0)
        pos_age_minutes = 0.0
        if opened_at > 0:
            pos_age_minutes = (time.time() - opened_at) / 60.0
            
        # Krav til R for trailing. Alpha lar vinnere puste lenger for mer convex payoff.
        _trail_profile = _runtime_profile_for_symbol(current_sym)
        if _trail_profile in ("alpha", "aggressive"):
            req_be = 1.4
            req_half = 2.3
            req_full = 3.5
            if pos_age_minutes > 45:
                req_be = 1.0
                req_half = 1.8
                req_full = 2.8
            elif pos_age_minutes > 30:
                req_be = 1.2
                req_half = 2.0
                req_full = 3.0
        else:
            req_be = 1.0     # Break-even krav
            req_half = 1.5   # Sikre 0.5R krav
            req_full = 2.0   # Sikre 1.0R krav

            if pos_age_minutes > 25:
                req_be = 0.3
                req_half = 0.8
                req_full = 1.5
            elif pos_age_minutes > 15:
                req_be = 0.6
                req_half = 1.0
                req_full = 1.7
            elif pos_age_minutes > 8:
                req_be = 0.8
                req_half = 1.2
                req_full = 1.9

        # ── ATR CHANDELIER TRAILING STOP (Kompis 1 Godkjent) ───────────────────
        # Bruker ATR-volatilitet som referanse for hvor mye posisjonen "puster",
        # fremfor en statisk gardintrapp som blir ristet ut av støy.
        if side == "Buy":
            profit_r = (price - entry) / r_dist if r_dist > 0 else 0
            
            mfe_p = current_position.get("mfe_price", entry)
            if price > mfe_p:
                current_position["mfe_price"] = price
                mfe_p = price
                
            new_sl_target = current_sl
            
            # Tidlig gevinst-beskyttelse: hvis traden har vist tydelig pluss,
            # ikke la den returnere helt til tapsrommet.
            current_pnl_usd = (price - entry) * size
            mfe_usd = (mfe_p - entry) * size
            min_profit_guard = _min_profit_exit_usd(state)
            early_lock_usd = _early_profit_lock_usd()

            if profit_r >= req_be:
                # Alltid dekk fees (minimum trailing)
                min_sl = entry + (0.05 * r_dist)
                
                # Alpha lar vinnere puste mer enn standard trailing.
                atr_distance = (2.0 if _trail_profile == "alpha" else 1.5) * atr
                chandelier_sl = mfe_p - atr_distance
                
                new_sl_target = max(chandelier_sl, min_sl)

                # Profit-lock i R-enheter: lar trenden løpe, men sikrer gevinstgulv.
                lock_r = 0.0
                if profit_r >= 5.0:
                    lock_r = 2.0
                elif profit_r >= 3.5:
                    lock_r = 1.2
                elif profit_r >= 2.0:
                    lock_r = 0.6
                if lock_r > 0:
                    new_sl_target = max(new_sl_target, entry + (lock_r * r_dist))

            # Før full trailing-kriterie: flytt SL til lett pluss når MFE allerede er sterk.
            if mfe_usd >= min_profit_guard and current_pnl_usd > 0 and profit_r >= 0.25:
                new_sl_target = max(new_sl_target, entry + (0.03 * r_dist))
                
                # Stram inn proporsjonalt med ekstra stor profitt
                if profit_r >= 3.0:
                    new_sl_target = max(new_sl_target, mfe_p - (0.5 * atr))
                elif profit_r >= 2.0:
                    new_sl_target = max(new_sl_target, mfe_p - (0.8 * atr))
                elif profit_r >= req_full:
                    new_sl_target = max(new_sl_target, mfe_p - (1.0 * atr))

            # Enkel tommelfingerregel: når trade faktisk er >= +X USD,
            # lås minst +X USD via stop-loss.
            if early_lock_usd > 0 and size > 0 and mfe_usd >= early_lock_usd and current_pnl_usd >= early_lock_usd:
                lock_price = entry + (early_lock_usd / size)
                new_sl_target = max(new_sl_target, lock_price)
                
            if new_sl_target > current_sl or current_sl == 0:
                new_sl = round(new_sl_target, 4)
                if current_sl == 0 or new_sl > current_sl:
                    _update_stop_loss(client, args, new_sl, current_position, symbol=current_sym)

        elif side == "Sell":
            profit_r = (entry - price) / r_dist if r_dist > 0 else 0
            
            mfe_p = current_position.get("mfe_price", entry)
            if price < mfe_p or mfe_p == entry:
                current_position["mfe_price"] = price
                mfe_p = price
                
            new_sl_target = current_sl
            
            # Tidlig gevinst-beskyttelse: hvis traden har vist tydelig pluss,
            # ikke la den returnere helt til tapsrommet.
            current_pnl_usd = (entry - price) * size
            mfe_usd = (entry - mfe_p) * size
            min_profit_guard = _min_profit_exit_usd(state)
            early_lock_usd = _early_profit_lock_usd()

            if profit_r >= req_be:
                # Alltid dekk fees (minimum trailing)
                max_sl = entry - (0.05 * r_dist)
                
                # Alpha lar vinnere puste mer enn standard trailing.
                atr_distance = (2.0 if _trail_profile == "alpha" else 1.5) * atr
                chandelier_sl = mfe_p + atr_distance
                
                new_sl_target = min(chandelier_sl, max_sl)

                # Profit-lock i R-enheter: lar trenden løpe, men sikrer gevinstgulv.
                lock_r = 0.0
                if profit_r >= 5.0:
                    lock_r = 2.0
                elif profit_r >= 3.5:
                    lock_r = 1.2
                elif profit_r >= 2.0:
                    lock_r = 0.6
                if lock_r > 0:
                    new_sl_target = min(new_sl_target, entry - (lock_r * r_dist))

            # Før full trailing-kriterie: flytt SL til lett pluss når MFE allerede er sterk.
            if mfe_usd >= min_profit_guard and current_pnl_usd > 0 and profit_r >= 0.25:
                new_sl_target = min(new_sl_target, entry - (0.03 * r_dist))
                
                # Stram inn proporsjonalt med ekstra stor profitt
                if profit_r >= 3.0:
                    new_sl_target = min(new_sl_target, mfe_p + (0.5 * atr))
                elif profit_r >= 2.0:
                    new_sl_target = min(new_sl_target, mfe_p + (0.8 * atr))
                elif profit_r >= req_full:
                    new_sl_target = min(new_sl_target, mfe_p + (1.0 * atr))

            # Enkel tommelfingerregel: når trade faktisk er >= +X USD,
            # lås minst +X USD via stop-loss.
            if early_lock_usd > 0 and size > 0 and mfe_usd >= early_lock_usd and current_pnl_usd >= early_lock_usd:
                lock_price = entry - (early_lock_usd / size)
                new_sl_target = min(new_sl_target, lock_price)
                
            if new_sl_target < current_sl or current_sl == 0:
                new_sl = round(new_sl_target, 4)
                if current_sl == 0 or new_sl < current_sl:
                    _update_stop_loss(client, args, new_sl, current_position, symbol=current_sym)

    except Exception as e:
        print(f"  Feil i Trailing Stop logikk: {e}")

def _update_stop_loss(client: BybitClient, args, new_sl: float, current_position: dict, symbol: str | None = None) -> None:
    current_position["initial_sl_price"] = new_sl
    if not args.live:
        print(f"  [DRY TS] Flytter Trailing Stop til ${new_sl:.4f}")
        return
    sym = symbol or args.symbol
    print(f"  [LIVE TS] Flytter Trailing Stop til ${new_sl:.4f}")
    try:
        client.set_trading_stop(
            symbol=sym,
            category=args.category,
            stop_loss=f"{new_sl:.4f}"
        )
    except Exception as e:
        print(f"  [Feil] Kunne ikke oppdatere Trailing Stop: {e}")


def _sideways_hold_override(state: SharedState, current_position: dict) -> tuple[bool, str]:
    side = current_position.get("side", "NONE")
    if side == "NONE":
        return False, ""

    opened_at = float(current_position.get("opened_at", 0.0) or 0.0)
    if opened_at <= 0:
        return False, ""

    held_seconds = time.time() - opened_at
    if held_seconds >= 12 * 60:
        return False, ""

    market = state.market
    ind = state.indicator
    strategy = state.strategy
    decision = state.decision
    price = state.price
    entry = float(current_position.get("entry", 0.0) or 0.0)
    atr = market.atr or (price * 0.03)

    if market.adx >= 18.5:
        return False, ""
    if not (market.bb_squeeze or getattr(strategy, "regime", "unknown") in ("accumulation", "ranging")):
        return False, ""

    strong_opposite = (
        decision.action in ("LONG", "SHORT")
        and decision.action != side
        and int(getattr(decision, "confidence", 0) or 0) >= 85
    )
    if strong_opposite:
        return False, ""

    if side == "LONG":
        long_ok = (
            market.trend == "BULL"
            and market.supertrend == "UP"
            and price >= (entry - 0.65 * atr)
            and ind.rsi <= 62
        )
        if long_ok and decision.action in ("PAUSE", "GRID", "SHORT"):
            return True, f"Holder LONG i sideveis marked ({held_seconds/60:.0f}/12 min): bull-range er fortsatt intakt"

    if side == "SHORT":
        short_ok = (
            price <= (entry + 0.65 * atr)
            and ind.rsi >= 38
            and (
                getattr(state.news, "sentiment", "NEUTRAL") == "BEARISH"
                or getattr(state.news, "polymarket_bias", "NEUTRAL") == "BEARISH"
            )
        )
        if short_ok and decision.action in ("PAUSE", "GRID", "LONG"):
            return True, f"Holder SHORT i sideveis marked ({held_seconds/60:.0f}/12 min): bearish range er fortsatt intakt"

    return False, ""


def _reversal_hold_override(state: SharedState, current_position: dict, next_action: str) -> tuple[bool, str]:
    """Hold vinnende eller naer-flat posisjon litt lenger for a unnga stoy-flips."""
    side = str(current_position.get("side", "NONE") or "NONE")
    if side not in ("LONG", "SHORT"):
        return False, ""
    if next_action not in ("LONG", "SHORT") or next_action == side:
        return False, ""

    entry = float(current_position.get("entry", 0.0) or 0.0)
    qty = float(current_position.get("qty", 0.0) or 0.0)
    opened_at = float(current_position.get("opened_at", 0.0) or 0.0)
    price = float(getattr(state, "price", 0.0) or 0.0)
    if entry <= 0 or qty <= 0 or opened_at <= 0 or price <= 0:
        return False, ""

    held_min = (time.time() - opened_at) / 60.0
    if held_min >= 140:
        return False, ""

    if side == "LONG":
        pnl_usd = (price - entry) * qty
    else:
        pnl_usd = (entry - price) * qty

    decision = state.decision
    flip_conf = int(getattr(decision, "confidence", 0) or 0)
    # Høy konfidens flip far passere.
    if flip_conf >= 90:
        return False, ""

    market = state.market
    ind = state.indicator
    atr = float(getattr(market, "atr", 0.0) or 0.0)
    ema_bias = str(getattr(ind, "ema_5m_bias", "NEUTRAL") or "NEUTRAL")
    mtf_long_tailwind = int(bool(getattr(ind, "golden_cross_12h", False))) + int(bool(getattr(ind, "golden_cross_1d", False)))
    mtf_short_tailwind = int(bool(getattr(ind, "death_cross_12h", False))) + int(bool(getattr(ind, "death_cross_1d", False)))
    strong_long = (
        market.trend == "BULL"
        and market.supertrend == "UP"
        and float(getattr(ind, "macd_hist", 0.0) or 0.0) >= 0.0
        and ema_bias != "BEAR"
    )
    strong_short = (
        market.trend == "BEAR"
        and market.supertrend == "DOWN"
        and float(getattr(ind, "macd_hist", 0.0) or 0.0) <= 0.0
        and ema_bias != "BULL"
    )

    min_profit_hold = max(1.0, _min_profit_exit_usd(state))
    noise_loss_usd = max(0.25, atr * qty * 0.55)
    allow_noise_hold = held_min <= 90 and flip_conf < 82 and pnl_usd >= -noise_loss_usd

    if side == "LONG" and strong_long and pnl_usd >= min_profit_hold:
        return True, f"Holder LONG: gevinst ${pnl_usd:.2f}, trend fortsatt sterk (flip_conf={flip_conf}%)"
    if side == "SHORT" and strong_short and pnl_usd >= min_profit_hold:
        return True, f"Holder SHORT: gevinst ${pnl_usd:.2f}, trend fortsatt sterk (flip_conf={flip_conf}%)"

    if side == "LONG" and strong_long and mtf_long_tailwind >= 1 and allow_noise_hold:
        return True, (
            f"Holder LONG gjennom stoy-flip: pnl ${pnl_usd:.2f}, "
            f"tailwind={mtf_long_tailwind}, flip_conf={flip_conf}%"
        )
    if side == "SHORT" and strong_short and mtf_short_tailwind >= 1 and allow_noise_hold:
        return True, (
            f"Holder SHORT gjennom stoy-flip: pnl ${pnl_usd:.2f}, "
            f"tailwind={mtf_short_tailwind}, flip_conf={flip_conf}%"
        )
    return False, ""


def _nfi_soft_profit_exit(state: SharedState, current_position: dict) -> tuple[bool, str]:
    """Mild NFI-inspirert exit: kun ved gevinst + tydelig retrace + momentum-svekkelse."""
    side = str(current_position.get("side", "NONE") or "NONE")
    if side not in ("LONG", "SHORT"):
        return False, ""

    entry = float(current_position.get("entry", 0.0) or 0.0)
    qty = float(current_position.get("qty", 0.0) or 0.0)
    price = float(getattr(state, "price", 0.0) or 0.0)
    opened_at = float(current_position.get("opened_at", 0.0) or 0.0)
    mfe_price = float(current_position.get("mfe_price", entry) or entry)
    if entry <= 0 or qty <= 0 or price <= 0 or opened_at <= 0 or mfe_price <= 0:
        return False, ""

    held_min = (time.time() - opened_at) / 60.0
    if held_min < 12.0:
        return False, ""

    symbol = str(getattr(state, "symbol", "") or "").upper()
    profile = _runtime_profile_for_symbol(symbol)

    if side == "LONG":
        current_profit = (price - entry) / entry
        max_profit = (mfe_price - entry) / entry
    else:
        current_profit = (entry - price) / entry
        max_profit = (entry - mfe_price) / entry

    drawdown_from_peak = max_profit - current_profit
    if current_profit <= 0 or max_profit <= 0 or drawdown_from_peak <= 0:
        return False, ""

    # Ikke ta gevinst for tidlig: krev både minimum USD-gevinst og minimum profit-ratio.
    pnl_usd = abs(price - entry) * qty
    min_usd = _min_profit_exit_usd(state)
    if pnl_usd < min_usd:
        return False, ""

    # Alpha skal puste mer; normal får litt raskere gevinstlås.
    if profile in ("alpha", "aggressive"):
        min_profit_ratio = 0.022 if held_min < 80 else 0.016
        min_drawdown_ratio = 0.010 if held_min < 120 else 0.008
    else:
        min_profit_ratio = 0.018 if held_min < 80 else 0.013
        min_drawdown_ratio = 0.008 if held_min < 120 else 0.006

    if current_profit < min_profit_ratio or drawdown_from_peak < min_drawdown_ratio:
        return False, ""

    ind = state.indicator
    market = state.market
    decision = state.decision
    macd_hist = float(getattr(ind, "macd_hist", 0.0) or 0.0)
    rsi = float(getattr(ind, "rsi", 50.0) or 50.0)
    dec_action = str(getattr(decision, "action", "PAUSE") or "PAUSE")
    dec_conf = int(getattr(decision, "confidence", 0) or 0)

    # Ikke overstyr sterke trendforhold med høy konfidens.
    if side == "LONG":
        strong_trend = (
            getattr(market, "trend", "") == "BULL"
            and getattr(market, "supertrend", "") == "UP"
            and macd_hist > 0
            and dec_conf >= 78
        )
        weak_momentum = (macd_hist <= 0 and rsi < 58) or dec_action in ("PAUSE", "SHORT")
    else:
        strong_trend = (
            getattr(market, "trend", "") == "BEAR"
            and getattr(market, "supertrend", "") == "DOWN"
            and macd_hist < 0
            and dec_conf >= 78
        )
        weak_momentum = (macd_hist >= 0 and rsi > 42) or dec_action in ("PAUSE", "LONG")

    if strong_trend or not weak_momentum:
        return False, ""

    reason = (
        f"NFI-soft {side}: pnl ${pnl_usd:.2f}, profit {current_profit*100:.2f}%, "
        f"retrace {drawdown_from_peak*100:.2f}% fra topp"
    )
    return True, reason


def _top_sell_watch_exit(state: SharedState, current_position: dict) -> tuple[bool, str]:
    """Tidlig gevinstsikring nar "små-pil"-reversering varsles etter lokalt toppnivå."""
    if current_position.get("side") != "LONG":
        return False, ""

    symbol = str(getattr(state, "symbol", "") or "").upper()
    price = float(getattr(state, "price", 0.0) or 0.0)
    entry = float(current_position.get("entry", 0.0) or 0.0)
    qty = float(current_position.get("qty", 0.0) or 0.0)
    mfe = float(current_position.get("mfe_price", entry) or entry)
    opened_at = float(current_position.get("opened_at", 0.0) or 0.0)
    is_lightning = bool(current_position.get("is_lightning", False))
    if price <= 0 or entry <= 0 or qty <= 0 or mfe <= 0 or opened_at <= 0:
        return False, ""

    held_minutes = (time.time() - opened_at) / 60.0
    if held_minutes < (3 if is_lightning else 6):
        return False, ""

    pnl_usd = (price - entry) * qty
    min_profit_target = _min_profit_exit_usd(state)
    if is_lightning:
        min_profit_target = max(min_profit_target, _lightning_profit_exit_usd())
    if pnl_usd < min_profit_target:
        return False, ""

    pullback_pct = ((mfe - price) / mfe) * 100 if mfe > 0 else 0.0
    atr = float(getattr(state.market, "atr", 0.0) or 0.0)
    pullback_atr = ((mfe - price) / atr) if atr > 0 else 0.0

    # ZEC/HYPE reagerer fortere; bruk litt lavere terskel for retrace.
    retrace_pct_min = 0.12 if is_lightning else (0.18 if symbol in ("ZECUSDT", "HYPEUSDT") else 0.25)
    retrace_atr_min = 0.22 if is_lightning else 0.35
    retrace_ok = pullback_pct >= retrace_pct_min or pullback_atr >= retrace_atr_min
    if not retrace_ok:
        return False, ""

    ind = state.indicator
    decision = state.decision

    warning_score = 0
    flags: list[str] = []

    if getattr(ind, "signal", "NEUTRAL") == "SHORT":
        warning_score += 2
        flags.append("Ind:SHORT")
    elif getattr(ind, "signal", "NEUTRAL") == "NEUTRAL" and getattr(ind, "ema_5m_bias", "NEUTRAL") == "BEAR":
        warning_score += 1
        flags.append("EMA5m:BEAR")

    if getattr(ind, "cvd_divergence", "NONE") == "BEAR_DIV":
        warning_score += 1
        flags.append("CVD:BEAR_DIV")
    elif getattr(ind, "obv_trend", "NEUTRAL") == "DOWN":
        warning_score += 1
        flags.append("OBV:DOWN")

    if float(getattr(ind, "rsi", 50.0) or 50.0) >= 62 and float(getattr(ind, "macd_hist", 0.0) or 0.0) <= 0:
        warning_score += 1
        flags.append("RSI/MACD:TopFade")

    if getattr(decision, "action", "PAUSE") in ("PAUSE", "SHORT"):
        warning_score += 1
        flags.append(f"Decision:{getattr(decision, 'action', 'PAUSE')}")
    elif is_lightning and getattr(decision, "action", "PAUSE") == "GRID":
        warning_score += 1
        flags.append("Decision:GRID")

    ema9 = float(getattr(ind, "ema9_5m", 0.0) or 0.0)
    if ema9 > 0 and price < ema9:
        warning_score += 1
        flags.append("Price<EMA9")

    needed = 1 if is_lightning else (2 if symbol in ("ZECUSDT", "HYPEUSDT") else 3)
    if warning_score < needed:
        return False, ""

    reason = (
        f"TopSellWatch{'⚡' if is_lightning else ''}: varslet topp-reversal ({warning_score}/{needed}) | "
        f"pullback {pullback_pct:.2f}% ({pullback_atr:.2f} ATR) | "
        + ", ".join(flags[:4])
    )
    return True, reason


def _allocation_policy(state: SharedState, symbol: str) -> tuple[str, str]:
    market = state.market
    strategy = state.strategy
    news = state.news

    is_btc = symbol == "BTCUSDT"
    regime = getattr(strategy, "regime", "unknown")
    tactic = getattr(strategy, "tactic", "WAIT")
    strat_conf = int(getattr(strategy, "confidence", 0) or 0)
    risk_score = int(getattr(strategy, "risk_score", 5) or 5)
    edge = str(getattr(strategy, "edge", "none") or "none")
    mtf_aligned = bool(getattr(strategy, "mtf_aligned", False))
    news_sentiment = str(getattr(news, "sentiment", "NEUTRAL") or "NEUTRAL")
    news_targets = str(getattr(news, "suggested_symbol", "BTCUSDT") or "BTCUSDT") == symbol

    alt_breaking_momentum = (
        not is_btc
        and news.breaking
        and news_sentiment == "BULLISH"
        and news_targets
        and market.btc_trend == "BULL"
        and market.trend == "BULL"
        and market.supertrend == "UP"
        and market.adx >= 18
        and regime in ("markup", "accumulation")
        and tactic in ("LONG", "SCALP_LONG")
        and edge in ("liquidity_hunt", "momentum")
        and mtf_aligned
        and strat_conf >= 45
    )
    alt_trend_momentum = (
        not is_btc
        and not (news.breaking and news_sentiment == "BEARISH")
        and market.btc_trend == "BULL"
        and market.trend == "BULL"
        and market.supertrend == "UP"
        and market.altseason_index >= 55
        and market.eth_btc_change24 > 0
        and market.adx >= 20
        and regime in ("markup", "accumulation")
        and tactic in ("LONG", "SCALP_LONG")
        and edge in ("liquidity_hunt", "momentum")
        and mtf_aligned
        and strat_conf >= 50
    )

    if alt_breaking_momentum:
        return "ALT_MOMENTUM", "Breaking news + momentum støtter kontrollert altcoin-angrep"
    if alt_trend_momentum:
        return "ALT_MOMENTUM", "Bulltrend + momentum støtter offensiv altcoin-allokering"

    if (
        (news.breaking and news_sentiment != "BULLISH")
        or risk_score >= 7
        or regime in ("distribution", "markdown")
        or market.btc_trend == "BEAR"
    ):
        return "DEFENSIVE", "Makro/news/risk tilsier defensiv kapitalbruk"

    alt_allowed = (
        market.btc_trend == "BULL"
        and market.trend == "BULL"
        and market.supertrend == "UP"
        and market.altseason_index >= 65
        and market.eth_btc_change24 > 0.01
        and regime in ("markup", "accumulation")
        and tactic in ("LONG", "SCALP_LONG")
        and strat_conf >= 40
    )
    if alt_allowed:
        return "ALT_ALLOWED", "Bullregime støtter kontrollert altcoin-risiko"

    btc_heavy = (
        market.btc_trend == "BULL"
        and market.supertrend == "UP"
        and regime in ("markup", "accumulation", "ranging")
        and strat_conf >= 20
    )
    if btc_heavy:
        return "BTC_HEAVY", "BTC favoriseres, men markedet er ikke sterkt nok for alts"

    if is_btc:
        return "BTC_ONLY", "Uklart regime – hold risikoen i BTC fremfor alts"
    return "BTC_ONLY", "Altcoin blokkert uten klart bullregime"


def _apply_allocation_mode(
    allocation_mode: str,
    symbol: str,
    base_leverage: int,
    conviction: float,
) -> tuple[int, float]:
    is_btc = symbol == "BTCUSDT"

    try:
        from runtime_config import load_config as _lc
        _profile = _lc().get("profile", "auto")
    except Exception:
        _profile = "auto"

    if allocation_mode == "DEFENSIVE":
        leverage_cap = 2 if is_btc else 1
        conviction_cap = 0.45 if is_btc else 0.08
    elif allocation_mode == "ALT_MOMENTUM":
        leverage_cap = 5 if is_btc else 5
        conviction_cap = 1.00 if is_btc else 0.85
    elif allocation_mode == "BTC_ONLY":
        leverage_cap = 4 if is_btc else 1
        conviction_cap = 0.90 if is_btc else 0.05
    elif allocation_mode == "BTC_HEAVY":
        leverage_cap = 5 if is_btc else 2
        conviction_cap = 1.05 if is_btc else 0.20
    else:  # ALT_ALLOWED
        leverage_cap = 5 if is_btc else 4
        conviction_cap = 0.95 if is_btc else 0.70

    # Alpha: tillat høyere altcoin-eksponering når bruker ønsker aggressiv modus.
    if _profile == "alpha" and not is_btc:
        if allocation_mode == "DEFENSIVE":
            leverage_cap = max(leverage_cap, 4)
            conviction_cap = max(conviction_cap, 0.30)
        elif allocation_mode == "BTC_ONLY":
            leverage_cap = max(leverage_cap, 2)
            conviction_cap = max(conviction_cap, 0.15)
        elif allocation_mode == "BTC_HEAVY":
            leverage_cap = max(leverage_cap, 4)
            conviction_cap = max(conviction_cap, 0.35)
        elif allocation_mode == "ALT_ALLOWED":
            leverage_cap = max(leverage_cap, 8)
            conviction_cap = max(conviction_cap, 1.20)
        elif allocation_mode == "ALT_MOMENTUM":
            leverage_cap = max(leverage_cap, 10)
            conviction_cap = max(conviction_cap, 1.40)

    leverage = min(base_leverage, leverage_cap)
    conviction = min(conviction, conviction_cap)
    return leverage, conviction
    
import csv
from datetime import datetime

def _compute_r_multiple(side: str, entry_price: float, exit_price: float, initial_sl_price: float) -> float | None:
    """Compute trade result in R units. Returns None if risk distance is invalid."""
    risk_per_unit = abs(entry_price - initial_sl_price)
    if risk_per_unit <= 0:
        return None

    side_up = side.upper()
    if side_up in ("LONG", "BUY"):
        return (exit_price - entry_price) / risk_per_unit
    if side_up in ("SHORT", "SELL"):
        return (entry_price - exit_price) / risk_per_unit
    return None


def log_trade_csv(
    side: str,
    entry: float,
    exit_p: float,
    qty: float,
    pnl: float,
    symbol: str,
    is_live: bool,
    r_multiple: float | None = None,
):
    """Logg hver stengt trade ryddig i en CSV-fil."""
    log_dir = Path(__file__).parent / "logs"
    log_dir.mkdir(exist_ok=True)
    fpath = log_dir / f"trades_{datetime.now().strftime('%Y%m%d')}.csv"
    new_file = not fpath.exists()
    try:
        with open(fpath, "a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new_file:
                w.writerow(["Tid", "Modus", "Symbol", "Retning", "Entry", "Exit", "Antall", "PnL_USDT", "R_Multiple"])
            mode_str = "LIVE" if is_live else "DRY"
            t_str = datetime.now().strftime("%H:%M:%S")
            w.writerow([t_str, mode_str, symbol, side, f"{entry:.4f}", f"{exit_p:.4f}", f"{qty:.4f}", f"{pnl:.2f}", f"{r_multiple:.3f}" if r_multiple is not None else ""])
    except Exception:
        pass


def _build_trade_postmortem(
    pnl: float,
    mfe_usd: float,
    mae_usd: float,
    duration_sec: float,
    exit_reason: str,
    r_multiple: float | None,
) -> dict:
    mfe_positive = max(0.0, float(mfe_usd or 0.0))
    mae_abs = abs(min(0.0, float(mae_usd or 0.0)))
    pnl_value = float(pnl or 0.0)
    capture_ratio = (pnl_value / mfe_positive) if mfe_positive > 0 else None
    missed_upside_usd = max(0.0, mfe_positive - max(0.0, pnl_value))

    lesson = ""
    if pnl_value <= 0 and mfe_positive > 0:
        lesson = "Snudde fra gevinst til tap: vurder strammere trailing etter første momentum-peak"
    elif pnl_value > 0 and capture_ratio is not None and capture_ratio < 0.35:
        lesson = "Lav capture mot MFE: vurder delvis gevinstsikring og tregere full exit"
    elif mae_abs > max(2.0, abs(pnl_value) * 1.5):
        lesson = "Stor nedside underveis: vurder strammere risikofilter ved entry"
    elif exit_reason in ("TIME_CAPPED", "REVERSAL_LONG", "REVERSAL_SHORT") and missed_upside_usd > 0:
        lesson = "Mulig tidlig exit: vurder trendfilter før diskresjonær lukking"

    return {
        "capture_ratio": round(capture_ratio, 4) if capture_ratio is not None else None,
        "missed_upside_usd": round(missed_upside_usd, 4),
        "mfe_usd": round(mfe_positive, 4),
        "mae_usd_abs": round(mae_abs, 4),
        "duration_sec": round(float(duration_sec or 0.0), 1),
        "r_multiple": round(r_multiple, 4) if r_multiple is not None else None,
        "lesson": lesson,
    }


def _append_trade_journal(record: dict) -> None:
    """Append-only journal: mister ikke historikk ved restart eller kodeendringer."""
    log_dir = Path(__file__).parent / "logs"
    log_dir.mkdir(exist_ok=True)
    fpath = log_dir / "trade_journal.jsonl"
    try:
        with open(fpath, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception as e:
        print(f"  [ERROR] Klarte ikke skrive trade_journal.jsonl: {repr(e)}")


def _append_trade_outcome_csv(record: dict) -> None:
    """Skriv en lettlest resultatlogg per trade (VINN/TAP + PnL USD/%)."""
    log_dir = Path(__file__).parent / "logs"
    log_dir.mkdir(exist_ok=True)
    fpath = log_dir / "trade_outcomes.csv"
    new_file = not fpath.exists()

    try:
        with open(fpath, "a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new_file:
                w.writerow(
                    [
                        "timestamp",
                        "mode",
                        "symbol",
                        "side",
                        "outcome",
                        "pnl_usd",
                        "pnl_pct_notional",
                        "entry_price",
                        "exit_price",
                        "qty",
                        "exit_reason",
                        "duration_sec",
                        "mfe_usd",
                        "mae_usd_abs",
                        "capture_ratio",
                        "lesson",
                    ]
                )

            w.writerow(
                [
                    record.get("timestamp", ""),
                    record.get("mode", ""),
                    record.get("symbol", ""),
                    record.get("side", ""),
                    record.get("outcome", ""),
                    record.get("pnl_usd", 0.0),
                    record.get("pnl_pct_notional", 0.0),
                    record.get("entry_price", 0.0),
                    record.get("exit_price", 0.0),
                    record.get("qty", 0.0),
                    record.get("exit_reason", ""),
                    record.get("duration_sec", 0.0),
                    record.get("mfe_usd", 0.0),
                    record.get("mae_usd_abs", 0.0),
                    record.get("capture_ratio", None),
                    record.get("lesson", ""),
                ]
            )
    except Exception as e:
        print(f"  [ERROR] Klarte ikke skrive trade_outcomes.csv: {repr(e)}")


def _update_trade_learning_summary(record: dict) -> None:
    """Kumulativ læringsfil for oppside/nedside og exit-kvalitet over tid."""
    log_dir = Path(__file__).parent / "logs"
    log_dir.mkdir(exist_ok=True)
    fpath = log_dir / "trade_learning_summary.json"

    try:
        summary = json.loads(fpath.read_text(encoding="utf-8")) if fpath.exists() else {}
    except Exception:
        summary = {}

    overall = summary.setdefault(
        "overall",
        {
            "trades": 0,
            "wins": 0,
            "losses": 0,
            "total_pnl": 0.0,
            "total_mfe_usd": 0.0,
            "total_mae_usd_abs": 0.0,
            "total_missed_upside_usd": 0.0,
            "best_trade_usd": -1e18,
            "worst_trade_usd": 1e18,
        },
    )
    by_symbol = summary.setdefault("by_symbol", {})
    by_exit_reason = summary.setdefault("by_exit_reason", {})

    symbol = str(record.get("symbol", "UNKNOWN") or "UNKNOWN")
    exit_reason = str(record.get("exit_reason", "UNKNOWN") or "UNKNOWN")
    pnl = float(record.get("pnl_usd", 0.0) or 0.0)
    mfe_usd = float(record.get("mfe_usd", 0.0) or 0.0)
    mae_abs = float(record.get("mae_usd_abs", 0.0) or 0.0)
    missed = float(record.get("missed_upside_usd", 0.0) or 0.0)

    def _acc(bucket: dict) -> None:
        bucket["trades"] = int(bucket.get("trades", 0)) + 1
        bucket["wins"] = int(bucket.get("wins", 0)) + (1 if pnl > 0 else 0)
        bucket["losses"] = int(bucket.get("losses", 0)) + (1 if pnl <= 0 else 0)
        bucket["total_pnl"] = round(float(bucket.get("total_pnl", 0.0)) + pnl, 6)
        bucket["total_mfe_usd"] = round(float(bucket.get("total_mfe_usd", 0.0)) + mfe_usd, 6)
        bucket["total_mae_usd_abs"] = round(float(bucket.get("total_mae_usd_abs", 0.0)) + mae_abs, 6)
        bucket["total_missed_upside_usd"] = round(float(bucket.get("total_missed_upside_usd", 0.0)) + missed, 6)
        bucket["best_trade_usd"] = max(float(bucket.get("best_trade_usd", -1e18)), pnl)
        bucket["worst_trade_usd"] = min(float(bucket.get("worst_trade_usd", 1e18)), pnl)

    _acc(overall)
    _acc(by_symbol.setdefault(symbol, {}))
    _acc(by_exit_reason.setdefault(exit_reason, {}))

    summary["last_updated"] = time.time()
    try:
        fpath.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        print(f"  [ERROR] Klarte ikke skrive trade_learning_summary.json: {repr(e)}")


def _update_brain(state: SharedState, pnl: float) -> None:
    """Oppdater brain.json med resultatet av siste avsluttede trade."""
    # Ignorer stoytrades: mindre enn $1 i netto-PnL teller ikke i laeringen.
    if abs(float(pnl)) < 1.0:
        return

    brain_path = Path(__file__).parent / "brain.json"
    try:
        brain: dict = json.loads(brain_path.read_text(encoding="utf-8")) if brain_path.exists() else {}
    except Exception:
        brain = {}
    regime = getattr(state.strategy, "regime", "unknown")
    edge = getattr(state.strategy, "edge", "none")
    tactic = getattr(state.strategy, "tactic", "WAIT")
    key = f"{regime}|{edge}|{tactic}"
    entry = brain.setdefault(key, {"wins": 0, "losses": 0, "total_pnl": 0.0})
    if pnl > 0:
        entry["wins"] += 1
    else:
        entry["losses"] += 1
    entry["total_pnl"] = round(entry["total_pnl"] + pnl, 6)
    try:
        brain_path.write_text(json.dumps(brain, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _close_position(client: BybitClient, args, state: SharedState, current_position: dict, exit_reason: str = "UNKNOWN") -> None:
    current_sym = state.symbol or args.symbol  # Følg symbol-rotasjon
    # Beregn virtuell PNL uansett mod
    exit_price = state.price
    entry_price = current_position.get("entry", 0.0)
    qty = current_position.get("qty", 0.0)
    notional = abs(float(entry_price or 0.0) * float(qty or 0.0))
    side = current_position.get("side", "NONE")
    initial_sl_price = float(current_position.get("initial_sl_price", 0.0) or 0.0)
    cfg = load_config()
    r_multiple_logging_enabled = bool(cfg.get("r_multiple_logging", False))
    duration = time.time() - current_position.get("opened_at", time.time())
    
    # Trekk ut MFE / MAE
    mfe_price = current_position.get("mfe_price", entry_price)
    mae_price = current_position.get("mae_price", entry_price)

    pnl = 0.0
    if side == "LONG":
        pnl = (exit_price - entry_price) * qty
        mfe_usd = (mfe_price - entry_price) * qty
        mae_usd = (mae_price - entry_price) * qty
    elif side == "SHORT":
        pnl = (entry_price - exit_price) * qty
        mfe_usd = (entry_price - mfe_price) * qty
        mae_usd = (entry_price - mae_price) * qty
    else:
        mfe_usd = 0.0
        mae_usd = 0.0

    # Hard guard: ta ikke diskresjonær gevinst under $1.
    # Stop-loss, shutdown og risikostopp skal fortsatt kunne lukke.
    small_profit_block_reasons = {
        "REVERSAL_LONG",
        "REVERSAL_SHORT",
        "TIME_CAPPED",
        "DRY_TP",
        "EXIT_SCOUT",
    }
    if (
        side in ("LONG", "SHORT")
        and pnl > 0
        and pnl < _min_profit_exit_usd(state)
        and exit_reason in small_profit_block_reasons
    ):
        min_profit_target = _min_profit_exit_usd(state)
        print(
            f"  [HOLD] Hopper over {exit_reason}: ureal. gevinst ${pnl:.2f} < ${min_profit_target:.2f}"
        )
        return
        
    if side != "NONE":
        r_multiple = None
        if r_multiple_logging_enabled:
            r_multiple = _compute_r_multiple(side, float(entry_price), float(exit_price), initial_sl_price)

        # Skriv til CSV
        try:
            log_path = "logs/trade_log.csv"
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            file_exists = os.path.isfile(log_path)
            with open(log_path, mode='a', newline='', encoding='utf-8') as f:
                writer = csv.writer(f)
                if not file_exists:
                    writer.writerow(["timestamp", "symbol", "side", "qty", "exposure", "entry_price", "exit_price", "pnl", "mfe_usd", "mae_usd", "exit_reason", "duration_sec"])
                writer.writerow([
                    time.strftime("%Y-%m-%d %H:%M:%S"),
                    current_sym,
                    side,
                    qty,
                    round(current_position.get("exposure", 0.0), 3),
                    entry_price,
                    exit_price,
                    pnl,
                    mfe_usd,
                    mae_usd,
                    exit_reason,
                    round(duration, 1)
                ])
        except Exception as e:
                print(f"  [ERROR] Klarte ikke skrive til trade_log.csv: {repr(e)}")

        postmortem = _build_trade_postmortem(
            pnl=pnl,
            mfe_usd=mfe_usd,
            mae_usd=mae_usd,
            duration_sec=duration,
            exit_reason=exit_reason,
            r_multiple=r_multiple,
        )

        trade_record = {
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "mode": "LIVE" if args.live else "DRY",
            "symbol": current_sym,
            "side": side,
            "outcome": "WIN" if pnl > 0 else "LOSS" if pnl < 0 else "FLAT",
            "qty": round(float(qty or 0.0), 8),
            "entry_price": round(float(entry_price or 0.0), 8),
            "exit_price": round(float(exit_price or 0.0), 8),
            "pnl_usd": round(float(pnl or 0.0), 8),
            "pnl_pct_notional": round(((float(pnl or 0.0) / notional) * 100.0), 6) if notional > 0 else 0.0,
            "exit_reason": exit_reason,
            "entry_reason": str(current_position.get("entry_reason", "") or "")[:240],
            "regime": str(getattr(state.strategy, "regime", "unknown") or "unknown"),
            "edge": str(getattr(state.strategy, "edge", "none") or "none"),
            "tactic": str(getattr(state.strategy, "tactic", "WAIT") or "WAIT"),
            "decision_action": str(getattr(state.decision, "action", "PAUSE") or "PAUSE"),
            "decision_confidence": int(getattr(state.decision, "confidence", 0) or 0),
            "adx": round(float(getattr(state.market, "adx", 0.0) or 0.0), 3),
            "rsi": round(float(getattr(state.indicator, "rsi", 0.0) or 0.0), 3),
            "mfe_usd": postmortem["mfe_usd"],
            "mae_usd_abs": postmortem["mae_usd_abs"],
            "capture_ratio": postmortem["capture_ratio"],
            "missed_upside_usd": postmortem["missed_upside_usd"],
            "duration_sec": postmortem["duration_sec"],
            "r_multiple": postmortem["r_multiple"],
            "lesson": postmortem["lesson"],
        }
        _append_trade_journal(trade_record)
        _append_trade_outcome_csv(trade_record)
        _update_trade_learning_summary(trade_record)

        # Oppdater global statistikk (beskyttet med lås internt hvis vi la det til, men vi oppdaterer state direkte her)
        with state._lock:
            state.performance.total_trades += 1
            state.performance.total_pnl += pnl
            if pnl > 0:
                state.performance.win_trades += 1
            else:
                state.performance.loss_trades += 1
            
            if state.performance.total_trades > 0:
                state.performance.win_rate = (state.performance.win_trades / state.performance.total_trades) * 100
                
            t_str = time.strftime("%Y-%m-%d, %H:%M:%S")
            state.performance.trade_history.insert(0, {
                "time": t_str,
                "symbol": current_sym,
                "type": f"Close {side}",
                "outcome": "WIN" if pnl > 0 else "LOSS" if pnl < 0 else "FLAT",
                "price": exit_price,
                "qty": qty,
                "pnl": pnl,
                "pnl_pct_notional": round(((float(pnl or 0.0) / notional) * 100.0), 6) if notional > 0 else 0.0,
                "initial_sl_price": initial_sl_price,
                "r_multiple": round(r_multiple, 3) if r_multiple is not None else None,
                # Agent-attribution: hvem bidro til denne traden?
                "attribution": {
                    "confidence": state.decision.confidence,
                    "regime": getattr(state.strategy, "regime", "unknown"),
                    "edge": getattr(state.strategy, "edge", "none"),
                    "adx": round(state.market.adx, 1),
                    "rsi": round(state.indicator.rsi, 1),
                    "mtf_aligned": getattr(state.strategy, "mtf_aligned", False),
                    "volume_surge": getattr(state.strategy, "volume_surge", False),
                    "breaking_news": state.news.breaking,
                    "decision_reason": state.decision.reason[:80],
                }
            })
            # Hold mer lokal historikk for rask visning, men journal beholdes permanent i logs/.
            state.performance.trade_history = state.performance.trade_history[:300]
            # Oppdater paper_equity og lær av denne traden
            state.performance.paper_equity = float(getattr(args, "paper_start", PAPER_START_EQUITY_DEFAULT) or PAPER_START_EQUITY_DEFAULT) + state.performance.total_pnl
            state.performance.active_position_side = "NONE"
            state.performance.active_position_qty = 0.0
            state.performance.active_position_entry = 0.0
            state.performance.active_position_pnl = 0.0
            state.performance.active_position_entry_reason = ""
            state.performance.active_position_is_lightning = False
        _update_brain(state, pnl)

        print(f"  [PNL] Pos={side} lukket. Entry=${entry_price:.2f}, Exit=${exit_price:.2f}. PnL=${pnl:.2f}")
        if r_multiple_logging_enabled and r_multiple is not None:
            print(f"  [R] R-multiple={r_multiple:.3f}")
            log_trade_csv(side, entry_price, exit_price, qty, pnl, current_sym, args.live, r_multiple=r_multiple)
        else:
            log_trade_csv(side, entry_price, exit_price, qty, pnl, current_sym, args.live)

    if not args.live:
        print("  [DRY] Vil lukke posisjon.")
        setattr(state, "_last_close_time", time.time())
        current_position["side"] = "NONE"
        current_position["qty"] = 0.0
        current_position["entry"] = 0.0
        current_position["initial_sl_price"] = 0.0
        current_position["tp_price"] = 0.0
        current_position["opened_at"] = 0.0
        current_position["entry_reason"] = ""
        current_position["is_lightning"] = False
        return
    try:
        client.close_all_positions(category=args.category, symbol=current_sym)
        print("  Posisjon lukket pa ByBit.")
        setattr(state, "_last_close_time", time.time())
        current_position["side"] = "NONE"
        current_position["qty"] = 0.0
        current_position["entry"] = 0.0
        current_position["initial_sl_price"] = 0.0
        current_position["tp_price"] = 0.0
        current_position["opened_at"] = 0.0
        current_position["entry_reason"] = ""
        current_position["is_lightning"] = False
    except Exception as e:
        print(f"  Feil ved lukking: {e}")


def _dry_check_sl_tp(
    state: "SharedState",
    current_position: dict,
    args,
    client: "BybitClient",
) -> None:
    """Simuler SL- og TP-treff i DRY-modus. Stenger posisjonen hvis pris
    har krysset SL eller TP siden siste loop-iterasjon."""
    side  = current_position["side"]
    price = state.price
    sl    = float(current_position.get("initial_sl_price", 0) or 0)
    tp    = float(current_position.get("tp_price", 0) or 0)

    if sl <= 0 and tp <= 0:
        return

    hit: str | None = None
    if side == "LONG":
        if sl > 0 and price <= sl:
            hit = "SL"
        elif tp > 0 and price >= tp:
            hit = "TP"
    elif side == "SHORT":
        if sl > 0 and price >= sl:
            hit = "SL"
        elif tp > 0 and price <= tp:
            hit = "TP"

    if hit:
        trigger_price = sl if hit == "SL" else tp
        label = "Stop Loss" if hit == "SL" else "Take Profit"
        print(f"  [DRY {hit}] Pris=${price:.2f} passerte {label} @ ${trigger_price:.2f} → lukker posisjon")
        _close_position(client, args, state, current_position, exit_reason=f"DRY_{hit}")


def _calc_position_params(args, state: SharedState) -> tuple[float, int]:
    """
    Equity-basert posisjonsstørrelse. Hardkodet default per kompis 1 sitt krav.
    """
    DEFAULT_RISK_PER_TRADE = 0.01

    symbol   = state.symbol.upper()
    news     = state.news
    market   = state.market
    ind      = state.indicator
    price    = state.price
    equity   = state.performance.equity

    if price <= 0:
        return args.qty, 1   # fallback

    # Bruk equity-basert sizing om vi har data, ellers fast qty fallback
    if equity <= 0:
        equity = 100.0

    # ── Auto-Compounding (Snøball-effekt) ──────────────────────────────────
    base_qty = args.qty
    if equity > 0 and base_qty > 0:
        # Bruk start_equity som referanse (satt ved oppstart). Fallback 101 kun i dry-mode.
        _ref_eq = state.performance.start_equity if state.performance.start_equity > 0 else 101.0
        profit_ratio = equity / _ref_eq
        if profit_ratio > 1.05: # Hvis vi er 5%+ i pluss, spinn i gang snøballen
            base_qty = round(args.qty * profit_ratio, 3) 
            print(f"  🏔️ AUTO-COMPOUNDING AKTIV: Equity opp, justerer basestørrelse {args.qty} -> {base_qty}")
    
    base_leverage  = getattr(state.decision, "leverage", 3)
    is_btc         = symbol == "BTCUSDT"
    is_breaking    = news.breaking
    news_targets   = news.suggested_symbol == symbol
    allocation_mode, allocation_note = _allocation_policy(state, symbol)

    altseason = market.altseason_index
    btc_trend = market.btc_trend
    adx       = market.adx
    rsi       = ind.rsi
    gc        = getattr(ind, "golden_cross", False)
    dc        = getattr(ind, "death_cross", False)

    # ── Leverage ──────────────────────────────────────────────────────────────
    dec_action = state.decision.action   # "LONG" eller "SHORT" på dette tidspunktet

    # ── On-Chain Whale Sniper (Funding Override) ───────────────────────────
    # Hvalene styrer markedet. Vi leser funding-rate Z-score:
    funding_z = getattr(state.onchain, "funding_zscore", 0.0)
    if is_btc and dec_action in ("LONG", "SHORT"):
        # Extremer -> øk 'base_leverage'.
        if funding_z > 2.0 and dec_action == "SHORT":
            base_leverage = min(base_leverage + 2, 10)
            print(f"  🐋 WHALE SNIPER: Markedsaktørene er over-long (Grådige). Edge for SHORT.")
        elif funding_z < -2.0 and dec_action == "LONG":
            base_leverage = min(base_leverage + 2, 10)
            print(f"  🐋 WHALE SNIPER: Markedet er over-shortet. Edge for LONG (Squeeze).")
            
    if is_breaking and news_targets and news.suggested_leverage > 0:
        leverage = max(base_leverage, min(10, news.suggested_leverage))
    elif is_btc and dec_action == "SHORT":
        # SHORT-spesifikk leverage: høy RSI = bedre signal, ikke straff
        if dc:
            leverage = min(base_leverage + 1, 6)   # Death Cross = ta mer
        elif rsi > 70:
            leverage = min(base_leverage + 1, 5)   # Overbought = godt short-entry
        else:
            leverage = min(base_leverage, 5)
    elif is_btc:
        if rsi > 78:
            leverage = min(base_leverage, 2)
        elif gc:
            leverage = min(base_leverage + 1, 6)   # Golden Cross = litt mer fart
        else:
            leverage = min(base_leverage, 5)
    elif dc:
        leverage = 1                              # Death Cross = minimal eksponering
    elif btc_trend == "BEAR":
        leverage = 2
    elif altseason >= 65:
        leverage = min(base_leverage, 4)
    elif gc:
        leverage = min(base_leverage + 1, 5)
    else:
        leverage = min(base_leverage, 3)

    # ── Conviction-multiplikator ───────────────────────────────────────────────
    if is_btc and dec_action == "SHORT":
        # SHORT: overbought RSI og bearish struktur øker conviction (motsatt av long)
        funding_z = getattr(state.onchain, "funding_zscore", 0)
        bear_div  = getattr(ind, "cvd_divergence", "NONE") == "BEAR_DIV"
        if dc:
            conviction = 1.40           # Death Cross + short = høy conviction
        elif rsi > 78 and funding_z > 1.0:
            conviction = 1.30           # Extreme overbought + longs i fare = topp-setup
        elif rsi > 70:
            conviction = 1.10           # Overbought = godt short-entry
        elif bear_div:
            conviction = 1.05           # CVD-divergens = skjult salg
        else:
            conviction = 0.85           # Standard short

    elif is_btc:
        if rsi > 78:
            conviction = 0.50
        elif rsi > 70:
            conviction = 0.75
        elif gc and adx >= 30:
            conviction = 1.20   # Golden Cross + sterk trend = alpha-bet
        elif adx >= 30:
            conviction = 1.00
        else:
            conviction = 0.85

    elif is_breaking and news_targets:
        conviction = 0.70   # Sterk news-alpha uavhengig av BTC

    elif dc:
        conviction = 0.06   # Death Cross – svært defensiv

    elif btc_trend == "BEAR":
        conviction = 0.08   # Alts faller 2-3x BTC – minimal eksponering

    elif btc_trend == "BULL":
        if altseason >= 75:
            conviction = 0.60 if not gc else 0.70
        elif altseason >= 50:
            conviction = 0.40 if not gc else 0.50
        else:
            conviction = 0.20

    else:  # NEUTRAL
        conviction = 0.12

    leverage, conviction = _apply_allocation_mode(allocation_mode, symbol, leverage, conviction)

    # ── Alpha override: ignorer DEFENSIVE-cap for alts i alpha-modus ────────────
    try:
        from runtime_config import load_config as _lc
        _profile = _lc().get("profile", "auto")
    except Exception:
        _profile = "auto"
    if _profile == "alpha" and allocation_mode == "DEFENSIVE" and not is_btc:
        conviction = max(conviction, 1.0)   # Nøytral – ikke strafe, la risk_pct styre
        leverage   = max(leverage, 4)
        print(f"  🦁 ALPHA: Ignorerer DEFENSIVE-cap – conviction={conviction:.2f}, lev≥4")

    if "profit_ratio" in locals() and profit_ratio > 1.05:
        allocation_note += f" | 🏔️ Auto-Compound: {base_qty} (v/ {(profit_ratio-1)*100:.1f}% pnl)"
        # Oppdater posisjonsstørrelse via conviction:
        conviction *= profit_ratio

    state.set_decision(allocation_mode=allocation_mode, allocation_note=allocation_note)

    # ── Alpha Lock (Long) ──────────────────────────────────────────────────────
    # Om alt peker samme vei: Golden Cross + Breaking News + Volum + CVD → doble innsatsen
    strategy  = state.strategy
    ind       = state.indicator
    cvd_ok    = getattr(ind, "cvd_trend", "NEUTRAL") == "UP" and \
                getattr(ind, "cvd_divergence", "NONE") != "BEAR_DIV"
    ema_ok    = getattr(ind, "ema_5m_bias", "NEUTRAL") != "BEAR"  # ikke mot trenden
    alpha_lock = (
        gc and is_breaking and news_targets
        and getattr(strategy, "volume_surge", False)
        and getattr(strategy, "mtf_aligned", False)
        and cvd_ok
        and ema_ok
        and state.decision.confidence >= 60
    )
    if allocation_mode != "ALT_ALLOWED" and not is_btc:
        alpha_lock = False
    if alpha_lock:
        conviction = min(conviction * 2.0, args.max_risk_pct / args.risk_pct)
        print(f"  🔥 ALPHA LOCK! Conviction={conviction:.2f}x  (GC+News+Volum+MTF+CVD)")

    # ── Short Alpha Lock ────────────────────────────────────────────────────────
    # Alle bjørne-signaler peker likt: Death/Bear CVD + funding overbelastet + ema ned
    short_cvd_ok   = getattr(ind, "cvd_trend", "NEUTRAL") == "DOWN" or \
                     getattr(ind, "cvd_divergence", "NONE") == "BEAR_DIV"
    short_ema_ok   = getattr(ind, "ema_5m_bias", "NEUTRAL") == "BEAR"
    short_fund_ok  = getattr(state.onchain, "funding_zscore", 0) > 1.0
    short_alpha_lock = (
        is_btc
        and dec_action == "SHORT"
        and short_cvd_ok
        and short_ema_ok
        and short_fund_ok
        and rsi > 65
        and state.decision.confidence >= 60
    )
    if short_alpha_lock:
        conviction = min(conviction * 1.8, args.max_risk_pct / args.risk_pct)
        print(f"  🩸 SHORT ALPHA LOCK! Conviction={conviction:.2f}x  (CVD↓+EMA↓+Funding+RSI={rsi:.0f})")

    # ── High-Conviction Expansion ─────────────────────────────────────────────
    # Når BTC-setupet er tydelig bekreftet, skal størrelse faktisk reflektere det.
    confidence = int(getattr(state.decision, "confidence", 0) or 0)
    edge = str(getattr(strategy, "edge", "none") or "none")
    mtf_aligned = bool(getattr(strategy, "mtf_aligned", False))
    ema_bias = str(getattr(ind, "ema_5m_bias", "NEUTRAL") or "NEUTRAL")
    fund_z = float(getattr(state.onchain, "funding_zscore", 0) or 0)
    decision_reason = str(getattr(state.decision, "reason", "") or "")

    bull_conviction_setup = (
        is_btc
        and dec_action == "LONG"
        and confidence >= 80
        and market.trend == "BULL"
        and market.supertrend == "UP"
        and market.btc_trend == "BULL"
        and adx >= 20
        and rsi <= 68
        and edge in ("liquidity_hunt", "momentum")
        and mtf_aligned
        and ema_bias != "BEAR"
    )
    bear_conviction_setup = (
        is_btc
        and dec_action == "SHORT"
        and confidence >= 75
        and adx >= 18
        and ema_bias == "BEAR"
        and edge in ("liquidity_hunt", "momentum", "reversal")
        and mtf_aligned
        and (fund_z > 1.0 or rsi >= 68 or dc)
    )

    if bull_conviction_setup:
        leverage = min(max(leverage, base_leverage + 2), 8)
        conviction = max(conviction, 1.45)
        if confidence >= 90:
            leverage = min(max(leverage, base_leverage + 3), 9)
            conviction = max(conviction, 1.65)
        print(
            f"  🚀 HIGH-CONV LONG! Conf={confidence}% Edge={edge} → lev {leverage}x / conv {conviction:.2f}x"
        )
    elif bear_conviction_setup:
        leverage = min(max(leverage, base_leverage + 2), 7)
        conviction = max(conviction, 1.30)
        if confidence >= 90:
            leverage = min(max(leverage, base_leverage + 3), 8)
            conviction = max(conviction, 1.50)
        print(
            f"  🧨 HIGH-CONV SHORT! Conf={confidence}% Edge={edge} → lev {leverage}x / conv {conviction:.2f}x"
        )
    else:
        alt_conviction_setup = (
            not is_btc
            and dec_action == "LONG"
            and confidence >= 78
            and allocation_mode in ("ALT_ALLOWED", "ALT_MOMENTUM")
            and market.btc_trend == "BULL"
            and market.trend == "BULL"
            and market.supertrend == "UP"
            and adx >= 18
            and edge in ("liquidity_hunt", "momentum")
            and mtf_aligned
            and ema_bias != "BEAR"
        )
        if alt_conviction_setup:
            leverage = min(max(leverage, base_leverage + 1), 5)
            conviction = max(conviction, 0.85)
            if is_breaking and news_targets:
                leverage = min(max(leverage, base_leverage + 2), 6)
                conviction = max(conviction, 1.00)
            print(
                f"  ALT MOMENTUM! Conf={confidence}% Edge={edge} -> lev {leverage}x / conv {conviction:.2f}x"
            )

        # ZEC/HYPE: bruk HOT-tag fra coordinator for litt ekstra trykk nar setup er klart.
        volatility_hot = (
            not is_btc
            and dec_action == "LONG"
            and symbol in ("ZECUSDT", "HYPEUSDT")
            and "VolatilityHOT:" in decision_reason
            and confidence >= 74
        )
        if volatility_hot:
            leverage = min(max(leverage, base_leverage + 2), 6)
            conviction = max(conviction, 1.10)
            print(
                f"  ⚡ VOLATILITY HOT! {symbol} -> lev {leverage}x / conv {conviction:.2f}x"
            )

    # ── Breaking-risk boost: øk risiko når breaking-sentiment matcher retning ───
    breaking_sentiment = str(getattr(news, "sentiment", "NEUTRAL") or "NEUTRAL").upper()
    breaking_match = (
        is_breaking
        and news_targets
        and ((dec_action == "LONG" and breaking_sentiment == "BULLISH")
             or (dec_action == "SHORT" and breaking_sentiment == "BEARISH"))
    )
    if breaking_match:
        leverage = min(leverage + 1, 10)
        risk_cap_mult = args.max_risk_pct / args.risk_pct if args.risk_pct > 0 else 1.0
        conviction = min(max(conviction, 1.00) * 1.20, risk_cap_mult)
        print(
            f"  🚨 BREAKING MATCH! {breaking_sentiment} {symbol} {dec_action} -> lev {leverage}x / conv {conviction:.2f}x"
        )

    # ── Beregn qty ─────────────────────────────────────────────────────────────
    # ── Win/Loss Kelly-filter (Dynamisk Posisjonsstørrelse) ────────────────────
    closed_trades = [t for t in state.performance.trade_history if "Close" in t.get("type", "")]
    if len(closed_trades) >= 3:
        recent = closed_trades[-3:]
        losses = sum(1 for t in recent if t.get("pnl") is not None and t["pnl"] < 0)
        wins = sum(1 for t in recent if t.get("pnl") is not None and t["pnl"] > 0)
        
        if losses == 3:
            conviction *= 0.50
            print("  🛡️ Kelly-Filter: 3 tap på rad! Halverer innsatsen.")
        elif losses == 2 and market.adx < 18:
            conviction *= 0.70
            print("  🛡️ Kelly-Filter: 2 tap i chop-marked. Reduserer innsatsen 30%.")
        elif wins >= 2 and market.adx >= 20:
            conviction *= 1.30
            leverage = min(leverage + 1, 10)
            print("  🔥 Kelly-Filter: Vinnerrekke i trend! Øker innsatsen og giring.")

    risk_pct     = args.risk_pct         # e.g. 0.10
    max_risk_pct = args.max_risk_pct     # e.g. 0.30
    margin_frac  = min(risk_pct * conviction, max_risk_pct)

    # Små kontoer i alpha trenger høyere kapitalutnyttelse for at PnL skal monne.
    if _profile == "alpha" and equity <= 25:
        if confidence >= 85:
            small_account_floor = 0.60
        elif confidence >= 75:
            small_account_floor = 0.50
        elif confidence >= 65:
            small_account_floor = 0.40
        else:
            small_account_floor = 0.30
        small_account_floor = min(small_account_floor, max_risk_pct)
        if margin_frac < small_account_floor:
            margin_frac = small_account_floor
            print(
                f"  💰 SMALL-ACCOUNT BOOST: hever margin til {margin_frac*100:.1f}% (equity=${equity:.2f}, conf={confidence}%)"
            )

    aggressive_override = symbol == "BTCUSDT" and "Aggressiv override" in str(state.decision.reason)
    if aggressive_override:
        leverage = max(leverage, 10)
        margin_frac = max(margin_frac, 0.50)

    margin_usd   = equity * margin_frac
    notional_usd = margin_usd * leverage

    # Hard sikkerhetsbrems: notional skal ikke kunne løpe fra konto-storrelsen.
    # Hindrer historisk oversizing (f.eks. for stor BTC-posisjon pa liten konto).
    try:
        notional_cap_mult = max(1.0, float(os.getenv("MAX_NOTIONAL_EQUITY_MULT", "3.0") or 3.0))
    except Exception:
        notional_cap_mult = 3.0
    if is_btc and equity <= 500:
        notional_cap_mult = min(notional_cap_mult, 1.5)
    max_notional_usd = max(5.0, equity * notional_cap_mult)
    if notional_usd > max_notional_usd:
        notional_usd = max_notional_usd
        margin_usd = notional_usd / max(float(leverage), 1.0)
        print(
            f"  🧱 NOTIONAL-CAP: Skalerte ned til ${notional_usd:.2f}"
            f" (maks {notional_cap_mult:.2f}x equity=${equity:.2f})"
        )

    lightning_override_active = (
        not is_btc
        and dec_action == "LONG"
        and symbol in ("ZECUSDT", "HYPEUSDT")
        and "LightningOverride:" in decision_reason
    )
    try:
        lightning_min_notional_usd = max(0.0, float(os.getenv("LIGHTNING_MIN_NOTIONAL_USD", "3")))
    except Exception:
        lightning_min_notional_usd = 3.0
    if lightning_override_active and notional_usd < lightning_min_notional_usd:
        notional_usd = lightning_min_notional_usd
        margin_usd = notional_usd / max(float(leverage), 1.0)
        print(
            f"  ⚡ LIGHTNING SIZE FLOOR: hever {symbol} til ${lightning_min_notional_usd:.2f} notional"
        )

    qty          = notional_usd / price

    # Minimumsvern – aldri under 0.001 kontrakter
    qty = max(round(qty, 4), 0.001)

    # ── Alpha degen qty-gulv + alignment boost FØR margin-cap ─────────────────
    # Disse settes FØR hard-cappen slik at cappen alltid er siste ord.
    if _profile == "alpha" and args.qty and float(args.qty) > qty:
        qty = float(args.qty)
        print(f"  🎯 ALPHA QTY FLOOR: {qty} kontrakter (user-spesifisert minimum)")

    if _profile == "alpha" and args.qty:
        _a_tactic = getattr(getattr(state, "strategy", None), "tactic", "WAIT")
        _a_trend  = getattr(getattr(state, "market",   None), "trend", "NONE")
        _a_st     = getattr(getattr(state, "market",   None), "supertrend", "DOWN")
        _a_macd   = getattr(getattr(state, "indicator",None), "macd_histogram", 0.0) or 0.0
        _align_score = sum([
            _a_tactic == "LONG" and dec_action == "LONG",
            _a_trend  == "BULL",
            _a_st     == "UP",
            float(_a_macd) > 0,
        ])
        if _align_score >= 3:
            scaled_qty = round(float(args.qty) * 1.5, 1)
            if scaled_qty > qty:
                qty = scaled_qty
                print(f"  🚀 ALPHA ALIGNMENT BOOST (score={_align_score}/4): Agenter samstemte → qty={qty} (+50%)")

    # ── HARD CAP: aldri bruk mer enn 90% av tilgjengelig margin ─────────────
    # Dette er det eneste harde kapital-taket – beregner faktisk margin-kost.
    # Kjøres ETTER alpha-gulv/boost slik at den alltid kan overstyre.
    avail_margin = float(getattr(state.performance, "available_balance", equity) or equity)
    max_margin_usd = avail_margin * 0.90
    needed_margin = (qty * price) / leverage if leverage > 0 else qty * price
    if needed_margin > max_margin_usd and max_margin_usd > 0 and price > 0:
        qty = round((max_margin_usd * leverage) / price, 3)
        qty = max(qty, 0.001)
        print(
            f"  🛡️ MARGIN-CAP: Skalerte ned til {qty} kontrakter"
            f" (maks 90% av ${avail_margin:.2f} tilgjengelig margin)"
        )

    MAX_LEVERAGE = getattr(state.decision, "leverage", 3) + 2
    leverage = min(leverage, MAX_LEVERAGE)

    print(
        f"  🧭 Allokering: {allocation_mode} – {allocation_note}\n"
        f"  📐 Størrelse: {margin_frac*100:.1f}% av ${equity:.0f}"
        f" → margin=${margin_usd:.2f}"
        f" × {leverage}x = ${notional_usd:.2f} notional → {qty} kontrakter"
        + (" 🔥ALPHA LOCK" if alpha_lock else "")
    )
    return qty, leverage


def _open_position(
    client: BybitClient,
    args,
    state: SharedState,
    side: str,
    leverage: int,
    current_position: dict,
    dyn_qty: float | None = None,
) -> None:
    current_sym = state.symbol or args.symbol  # Følg symbol-rotasjon
    market = state.market
    dec    = state.decision
    price  = state.price

    atr = market.atr or price * 0.03
    # Adaptiv ATR-multiplikator: høy volatilitet = bredere stops, lav = tighter
    # (kompis 2: fast 1.5/3.0 er suboptimalt – tilpass til markedsvolatilitet)
    atr_pct = atr / price if price > 0 else 0.02
    if atr_pct > 0.025:          # Høy vol (>2.5%): romsligere
        sl_mult, tp_mult = 2.0, 4.0
    elif atr_pct < 0.010:        # Lav vol (<1.0%): tighter
        sl_mult, tp_mult = 1.2, 2.4
    else:                        # Normal
        sl_mult, tp_mult = 1.5, 3.0

    # Adaptive justeringer fra 4h-selvgjennomgang
    _adap     = load_config().get("adaptive", {})
    sl_mult   = max(0.8, sl_mult + float(_adap.get("sl_mult_offset", 0.0)))
    tp_mult   = max(1.5, tp_mult + float(_adap.get("tp_mult_offset", 0.0)))

    # Alpha convex-mode: tolerer flere små tap for større upside på vinnere.
    _open_profile = _runtime_profile_for_symbol(current_sym)
    _dec_conf = int(getattr(state.decision, "confidence", 0) or 0)
    if _open_profile == "alpha":
        if _dec_conf >= 85 and market.trend == "BULL" and market.supertrend == "UP":
            tp_mult *= 1.85
            sl_mult *= 0.95
        else:
            tp_mult *= 1.45
    elif _open_profile == "aggressive":
        if _dec_conf >= 85 and market.trend == "BULL" and market.supertrend == "UP":
            tp_mult *= 1.60
            sl_mult *= 0.98
        else:
            tp_mult *= 1.30

    if side == "Buy":
        sl = round(price - sl_mult * atr, 4)
        tp = round(price + tp_mult * atr, 4)
        action_label = "LONG"
        emoji = "📈"
    else:
        sl = round(price + sl_mult * atr, 4)
        tp = round(price - tp_mult * atr, 4)
        action_label = "SHORT"
        emoji = "📉"
    print(f"  ATR={atr:.4f} ({atr_pct*100:.2f}% av pris) → SL={sl_mult}x / TP={tp_mult}x")

    tp_pct = (abs(tp - price) / price * 100.0) if price > 0 else 0.0
    fee_floor_tp_pct = 0.25
    if tp_pct < fee_floor_tp_pct:
        print(
            f"  Hopper over ordre: TP {tp_pct:.2f}% er under fee-floor {fee_floor_tp_pct:.2f}%"
        )
        return

    qty = dyn_qty if dyn_qty is not None else round(args.qty * leverage, 4)
    qty_meta: dict[str, float | int | str] | None = None
    entry_reason = str(getattr(dec, "reason", "") or "")
    is_lightning = "LightningOverride:" in entry_reason
    equity = float(getattr(state.performance, "equity", 0) or 0) or 1
    alloc_pct = round((qty * price / leverage) / equity * 100) if equity and price else 0
    print(
        f"  Åpner {action_label} {leverage}x  "
        f"Qty={qty} (margin≈{alloc_pct}% av equity)  SL={sl:.2f}  TP={tp:.2f}"
    )

    opened = False

    if args.live:
        try:
            qty, qty_meta = _prepare_live_qty(client, args, state, qty, leverage)
            qty_precision = int(qty_meta.get("precision", 3)) if qty_meta else 3
            qty_text = f"{qty:.{qty_precision}f}"
            client.set_leverage(current_sym, leverage, args.category)

            min_qty = float(qty_meta.get("min_qty", qty)) if qty_meta else qty
            # DCA kun hvis HVER del fortsatt oppfyller Bybit-minimum.
            min_effective_qty = float(qty_meta.get("required_min_qty", min_qty)) if qty_meta else min_qty
            can_dca = qty >= (min_effective_qty * 3)
            chunks = 3 if can_dca else 1
            if not can_dca and qty_meta:
                print(
                    f"  Bybit-minimum krever enkel ordre: qty={qty_text}, "
                    f"minste margin ca. ${qty_meta['required_margin']:.2f}"
                )

            if can_dca:
                part_qty = qty / 3
                part_qty_text = f"{part_qty:.{qty_precision}f}"
                qty_parts = [part_qty_text, part_qty_text, part_qty_text]
            else:
                qty_parts = [qty_text]

            executed_qty = 0.0

            for i, order_qty in enumerate(qty_parts):
                client.place_order(
                    symbol=current_sym,
                    side=side,
                    qty=order_qty,
                    order_type="Market",
                    category=args.category,
                    stop_loss=f"{sl:.4f}" if i == 0 else None,
                    take_profit=f"{tp:.4f}" if i == 0 else None,
                )
                executed_qty += float(order_qty)
                if chunks > 1:
                    time.sleep(2)

            qty = executed_qty
            qty_text = f"{qty:.{qty_precision}f}"
                
            current_position["side"] = action_label
            current_position["entry"] = price
            current_position["qty"] = qty
            current_position["exposure"] = (qty * price) / state.performance.equity if getattr(state.performance, "equity", 0) > 0 else leverage
            current_position["initial_sl_price"] = sl
            current_position["tp_price"] = tp
            current_position["opened_at"] = time.time()
            current_position["entry_reason"] = entry_reason[:160]
            current_position["is_lightning"] = is_lightning

            _telegram(
                f"{emoji} <b>{action_label} {leverage}x</b> {current_sym}\n"
                f"Pris: ${price:.2f}   Qty: {qty_text} ({'DCA x3' if chunks > 1 else 'single'})\n"
                f"SL: ${sl:.2f}   TP: ${tp:.2f}\n"
                f"Grunn: {dec.reason}"
            )
            opened = True
        except Exception as e:
            print(f"  Feil ved ordre: {e}")
    else:
        print(f"  [DRY] {action_label} {leverage}x @ ${price:.2f}  SL={sl:.2f}  TP={tp:.2f}")
        current_position["side"] = action_label
        current_position["entry"] = price
        current_position["qty"] = qty
        current_position["exposure"] = (qty * price) / state.performance.equity if getattr(state.performance, "equity", 0) > 0 else leverage
        current_position["initial_sl_price"] = sl
        current_position["tp_price"] = tp
        current_position["opened_at"] = time.time()
        current_position["entry_reason"] = entry_reason[:160]
        current_position["is_lightning"] = is_lightning
        opened = True

    if opened:
        with state._lock:
            t_str = time.strftime("%Y-%m-%d, %H:%M:%S")
            state.performance.trade_history.insert(0, {
                "time": t_str,
                "symbol": current_sym,
                "type": f"Open {action_label}",
                "price": price,
                "qty": qty,
                "pnl": None,
                "initial_sl_price": sl,
                # Agent-attribution: hvem bidro til åpningen?
                "attribution": {
                    "confidence": state.decision.confidence,
                    "regime": getattr(state.strategy, "regime", "unknown"),
                    "edge": getattr(state.strategy, "edge", "none"),
                    "adx": round(state.market.adx, 1),
                    "rsi": round(state.indicator.rsi, 1),
                    "mtf_aligned": getattr(state.strategy, "mtf_aligned", False),
                    "volume_surge": getattr(state.strategy, "volume_surge", False),
                    "breaking_news": state.news.breaking,
                    "decision_reason": state.decision.reason[:80],
                }
            })
            state.performance.trade_history = state.performance.trade_history[:50]


if __name__ == "__main__":
    main()
