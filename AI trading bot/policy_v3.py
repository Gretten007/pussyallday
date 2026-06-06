from __future__ import annotations

from dataclasses import dataclass

SYSTEM_PROMPT_V3 = """TRADING BOT SYSTEM PROMPT v3 -- single source of truth\nLast updated: 2026-05-24\nReplaces: all prior prompt fragments (v1, v2, ad-hoc additions)\n"""

TIER1_UNIVERSE: tuple[str, ...] = (
    "BTCUSDT",
    "ETHUSDT",
    "SOLUSDT",
    "TONUSDT",
    "XLMUSDT",
    "HYPEUSDT",
    "ZECUSDT",
    "LIQUIDUSDT",
    "DOGEUSDT",
    "SUIUSDT",
    "AVAXUSDT",
)
TIER2_OBSERVE: tuple[str, ...] = ("SHIBUSDT", "PEPEUSDT", "NEARUSDT", "ARBUSDT", "OPUSDT", "APTUSDT")
TIER3_BLOCKED: tuple[str, ...] = ("ENAUSDT", "JUPUSDT", "WIFUSDT", "BONKUSDT")

IMMUTABLE_SECTION_5A: dict[str, float | int] = {
    "base_risk_pct": 0.12,
    "risk_pct_max": 0.18,
    "max_leverage": 6,
    "max_concurrent": 2,
    "daily_dd_pause": 0.0525,
    "weekly_dd_pause": 0.126,
    "min_trade_notional": 20.0,
}

REGIME_ADX_TREND = 25.0
REGIME_ADX_RANGE = 20.0
REGIME_ATR_DEAD_PCT = 10.0
REGIME_ATR_RANGE_LOW_PCT = 25.0
REGIME_ATR_RANGE_HIGH_PCT = 75.0
REGIME_PARABOLIC_RET_30D = 0.60
REGIME_PARABOLIC_RSI = 78.0
REGIME_SQUEEZE_FUNDING_ABS = 0.0005
REGIME_SQUEEZE_OI_DELTA = 0.20

HYSTERESIS_N_DEFAULT = 3
HYSTERESIS_N_PARABOLIC = 2

SETUP_RISK_MULTIPLIERS: dict[str, float] = {
    "A+": 2.5,
    "A": 1.5,
    "B": 1.0,
    "SKIP": 0.0,
}

REFUSAL_LOG = "audit.log"

IMMUTABLE_TUNING_KEYS: tuple[str, ...] = (
    "base_risk_pct",
    "risk_pct_max",
    "max_leverage",
    "max_concurrent",
    "daily_dd_pause",
    "weekly_dd_pause",
    "min_trade_notional",
    "universe",
    "hysteresis",
    "hysteresis_n",
    "adx_threshold",
    "atr_percentile",
    "rsi_threshold",
    "funding_threshold",
    "oi_threshold",
)


@dataclass(frozen=True)
class RegimeSnapshot:
    regime: str
    setup_quality: str
    risk_multiplier: float
    strategy: str
    adx: float
    atr_percentile: float
    rsi: float
    ret_30d: float
    funding_rate: float
    oi_delta_24h: float
