"""
agent_health.py – Heartbeat-system og watchdog for alle agenter.

Hver agent kaller heartbeat() på slutten av sin syklus.
Coordinator bruker AgentHealth.check_all() for å avgjøre systemstatus.

Status:
    OK       → alle kritiske agenter leverer
    DEGRADED → kun valgfrie agenter mangler (trade med strengere terskel)
    PAUSE    → minst én kritisk agent stille >120s → stopp trading
"""
from __future__ import annotations

import json
import time
from pathlib import Path

HEARTBEAT_DIR = Path(__file__).parent / "heartbeats"
HEARTBEAT_DIR.mkdir(exist_ok=True)

MAX_HEARTBEAT_AGE = 120  # sekunder

# Kritiske agenter: hvis disse dør → PAUSE trading
CRITICAL_AGENTS = {"market", "indicator", "strategist"}
# Valgfrie agenter: kan mangle uten at trading stoppes (men confidence reduseres)
OPTIONAL_AGENTS = {"news", "onchain", "alpha_scout"}

ALL_AGENTS = CRITICAL_AGENTS | OPTIONAL_AGENTS


def heartbeat(agent_name: str, status: str = "OK", extra: dict | None = None) -> None:
    """Skriv heartbeat til disk. Kalles på slutten av hver agent-syklus."""
    data = {
        "agent": agent_name,
        "timestamp": time.time(),
        "status": status,
        "extra": extra or {},
    }
    try:
        (HEARTBEAT_DIR / f"{agent_name}.json").write_text(json.dumps(data))
    except Exception:
        pass  # Disk-feil skal ikke krasje agenten


class AgentHealth:
    """Watchdog som leses av coordinator hvert 30s."""

    def __init__(self) -> None:
        self._last_warn: dict[str, float] = {}

    def check_all(self) -> tuple[str, list[str]]:
        """
        Returnerer (system_status, problem_list).
        system_status: 'OK' | 'DEGRADED' | 'PAUSE'
        problem_list:  liste med agent-navn som er stille eller i feil
        """
        stale: list[str] = []
        errored: list[str] = []
        now = time.time()

        for agent in ALL_AGENTS:
            hb_file = HEARTBEAT_DIR / f"{agent}.json"
            if not hb_file.exists():
                stale.append(agent)
                continue
            try:
                data = json.loads(hb_file.read_text())
                age = now - data["timestamp"]
                if age > MAX_HEARTBEAT_AGE:
                    stale.append(f"{agent}({age:.0f}s stille)")
                elif data["status"] == "ERROR":
                    err_msg = data.get("extra", {}).get("error", "?")[:40]
                    errored.append(f"{agent}:FEIL({err_msg})")
            except Exception:
                stale.append(f"{agent}(korrupt)")

        problems = stale + errored
        if not problems:
            return "OK", []

        # Sjekk om noen kritiske agenter er berørt
        for p in problems:
            agent_base = p.split("(")[0].split(":")[0]
            if agent_base in CRITICAL_AGENTS:
                self._warn_throttled(
                    f"crit_{agent_base}",
                    f"🚨 KRITISK agent nede: {p} — pauser trading",
                )
                return "PAUSE", problems

        # Bare valgfrie agenter nede → kjør degraded
        self._warn_throttled(
            "degraded",
            f"⚠ Degraded modus (mangler: {', '.join(problems)}) — strengere terskler",
        )
        return "DEGRADED", problems

    def summary(self) -> dict:
        """Returnerer status-dict til dashboard/bot_state.json."""
        now = time.time()
        agents_info: dict[str, dict] = {}
        for agent in ALL_AGENTS:
            hb_file = HEARTBEAT_DIR / f"{agent}.json"
            if not hb_file.exists():
                agents_info[agent] = {"status": "MISSING", "age_s": None}
                continue
            try:
                data = json.loads(hb_file.read_text())
                age = round(now - data["timestamp"], 1)
                agents_info[agent] = {
                    "status": data.get("status", "?"),
                    "age_s": age,
                    "extra": data.get("extra", {}),
                }
            except Exception:
                agents_info[agent] = {"status": "KORRUPT", "age_s": None}
        return agents_info

    def _warn_throttled(self, key: str, msg: str, interval: int = 60) -> None:
        """Logger advarsel maksimalt én gang per interval sekunder."""
        now = time.time()
        if now - self._last_warn.get(key, 0) > interval:
            print(f"[AgentHealth] {msg}")
            self._last_warn[key] = now
