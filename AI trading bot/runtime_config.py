from __future__ import annotations

import json
import time
from pathlib import Path

from policy_v3 import IMMUTABLE_TUNING_KEYS, REFUSAL_LOG

CONFIG_PATH = Path(__file__).with_name("dashboard_config.json")
DEFAULT_CONFIG = {
    "profile": "auto",
    "symbol_profiles": {},
    "sideways_mode": "auto",
    "top_candidate_rotation": True,
    "alpha_plus": True,
    "auto_tuning": True,
    "preferred_regime": "",
    "preferred_edge": "",
    "preferred_action": "",
    "preferred_setup": "",
    "indicator_bias": "",
    "equity_band": "",
    "kill_switch": False,
    "r_multiple_logging": False,
    "alt_news_hunt_signal_only": False,
    "devils_advocate_enabled": True,
    "devils_advocate_strictness": 2,
    "updated": 0.0,
}
VALID_PROFILES = {"auto", "defensive", "aggressive", "alpha"}
VALID_SIDEWAYS = {"auto", "grid", "pause", "trend"}


def _audit_refusal(instruction: str, reason: str, source_agent: str) -> None:
    entry = {
        "ts": int(time.time()),
        "instruction": instruction,
        "reason": reason,
        "source_agent": source_agent,
    }
    log_path = CONFIG_PATH.with_name(REFUSAL_LOG)
    try:
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=True) + "\n")
    except OSError:
        pass


def _veto_immutable_updates(raw: dict, source_agent: str) -> dict:
    cleaned = dict(raw)
    for key in list(cleaned.keys()):
        key_l = str(key).lower()
        if any(token in key_l for token in IMMUTABLE_TUNING_KEYS):
            _audit_refusal(
                instruction=f"config_update:{key}",
                reason="Attempted immutable/self-tuning override blocked by RiskGuard",
                source_agent=source_agent,
            )
            cleaned.pop(key, None)
    return cleaned


def _normalize(raw: dict | None) -> dict:
    data = dict(DEFAULT_CONFIG)
    if isinstance(raw, dict):
        data.update(raw)

    profile = str(data.get("profile", "auto")).lower()
    sideways_mode = str(data.get("sideways_mode", "auto")).lower()
    if profile not in VALID_PROFILES:
        profile = "auto"
    if sideways_mode not in VALID_SIDEWAYS:
        sideways_mode = "auto"

    symbol_profiles_raw = data.get("symbol_profiles", {})
    symbol_profiles: dict[str, str] = {}
    if isinstance(symbol_profiles_raw, dict):
        for sym, prof in symbol_profiles_raw.items():
            sym_norm = str(sym or "").upper().strip()
            prof_norm = str(prof or "").lower().strip()
            if not sym_norm:
                continue
            if prof_norm in VALID_PROFILES:
                symbol_profiles[sym_norm] = prof_norm

    return {
        "profile": profile,
        "symbol_profiles": symbol_profiles,
        "sideways_mode": sideways_mode,
        "top_candidate_rotation": bool(data.get("top_candidate_rotation", True)),
        "alpha_plus": bool(data.get("alpha_plus", True)),
        "auto_tuning": bool(data.get("auto_tuning", True)),
        "preferred_regime": str(data.get("preferred_regime", "") or ""),
        "preferred_edge": str(data.get("preferred_edge", "") or ""),
        "preferred_action": str(data.get("preferred_action", "") or ""),
        "preferred_setup": str(data.get("preferred_setup", "") or ""),
        "indicator_bias": str(data.get("indicator_bias", "") or ""),
        "equity_band": str(data.get("equity_band", "") or ""),
        "kill_switch": bool(data.get("kill_switch", False)),
        "r_multiple_logging": bool(data.get("r_multiple_logging", False)),
        "alt_news_hunt_signal_only": bool(data.get("alt_news_hunt_signal_only", False)),
        "devils_advocate_enabled": bool(data.get("devils_advocate_enabled", True)),
        "devils_advocate_strictness": max(1, min(3, int(data.get("devils_advocate_strictness", 2) or 2))),
        "updated": float(data.get("updated") or 0.0),
    }


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        config = dict(DEFAULT_CONFIG)
        config["updated"] = time.time()
        CONFIG_PATH.write_text(json.dumps(config, indent=2), encoding="utf-8")
        return config

    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raw = dict(DEFAULT_CONFIG)

    config = _normalize(raw)
    if raw != config:
        CONFIG_PATH.write_text(json.dumps(config, indent=2), encoding="utf-8")
    return config


def save_config(raw: dict) -> dict:
    guarded = _veto_immutable_updates(raw, source_agent="runtime_config.save_config")
    config = _normalize(guarded)
    config["updated"] = time.time()
    CONFIG_PATH.write_text(json.dumps(config, indent=2), encoding="utf-8")
    return config


# ── Adaptive (4h selvjustering) ──────────────────────────────────────────────
ADAPTIVE_DEFAULTS: dict = {
    "confidence_floor": 65,    # Min konfidans for entry (60–92)
    "sl_mult_offset": 0.0,     # Justeringsoffset på SL-multiplikator (-0.5–+1.0)
    "tp_mult_offset": 0.0,     # Justeringsoffset på TP-multiplikator (-0.5–+2.0)
    "last_review": 0.0,        # Unix-ts for siste 4h-gjennomgang
    "last_change_summary": "", # Tekstlig oppsummering av siste justeringer
}


def load_adaptive() -> dict:
    """Les adaptive-parametere fra dashboard_config.json."""
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        data = dict(ADAPTIVE_DEFAULTS)
        data.update(raw.get("adaptive", {}))
        return data
    except Exception:
        return dict(ADAPTIVE_DEFAULTS)


def save_adaptive(params: dict) -> None:
    """Skriv adaptive-parametere til dashboard_config.json (berører ikke andre felt)."""
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8")) if CONFIG_PATH.exists() else {}
    except Exception:
        raw = {}
    merged = dict(ADAPTIVE_DEFAULTS)
    guarded = _veto_immutable_updates(params, source_agent="runtime_config.save_adaptive")
    merged.update(guarded)
    # Hard grenser – aldri la parametere drifter til usikre ekstremer
    merged["confidence_floor"] = max(60, min(92, int(merged["confidence_floor"])))
    merged["sl_mult_offset"]   = max(-0.5, min(1.0,  float(merged["sl_mult_offset"])))
    merged["tp_mult_offset"]   = max(-0.5, min(2.0,  float(merged["tp_mult_offset"])))
    raw["adaptive"] = merged
    CONFIG_PATH.write_text(json.dumps(raw, indent=2), encoding="utf-8")