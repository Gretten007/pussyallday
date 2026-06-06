"""
state.py – Trådsikker delt tilstand for alle GridGrim-agenter.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field


@dataclass
class MarketSignal:
    vwma55: float = 0.0
    vwma200: float = 0.0
    adx: float = 0.0
    atr: float = 0.0
    atr_ma50_4h: float = 0.0
    support_4h: float = 0.0
    resistance_4h: float = 0.0
    support_gap_pct: float = 0.0
    resistance_gap_pct: float = 0.0
    bb_width: float = 0.0
    bb_squeeze: bool = False
    supertrend: str = "NEUTRAL"   # UP, DOWN, NEUTRAL
    trend: str = "NEUTRAL"        # BULL, BEAR, NEUTRAL
    btc_trend: str = "NEUTRAL"    # BULL, BEAR, NEUTRAL
    btc_price: float = 0.0
    btc_change24: float = 0.0
    eth_price: float = 0.0
    eth_change24: float = 0.0
    sol_price: float = 0.0
    sol_change24: float = 0.0
    qnt_price: float = 0.0
    qnt_change24: float = 0.0
    altseason_index: int = 0       # 0-100: <25=BTC Season, >75=Alt Season
    fear_greed: int = 0            # 0-100: 0=Extreme Fear, 100=Extreme Greed
    fear_greed_label: str = ""     # "Fear", "Greed", "Extreme Fear", etc.
    btc_dominance: float = 0.0    # BTC market cap %
    btc_dominance_change24: float = 0.0  # Endring i BTC dominance siste 24h (pp)
    eth_btc: float = 0.0          # ETH/BTC ratio
    eth_btc_change24: float = 0.0 # ETH/BTC 24h endring
    total_market_cap: float = 0.0 # Total crypto market cap USD
    updated: float = 0.0


@dataclass
class IndicatorSignal:
    rsi: float = 50.0
    stoch_k: float = 50.0
    stoch_d: float = 50.0
    macd_hist: float = 0.0
    macd_bullish: bool = False
    obv_trend: str = "NEUTRAL"    # UP, DOWN, NEUTRAL
    vwap: float = 0.0
    signal: str = "NEUTRAL"       # LONG, SHORT, NEUTRAL
    golden_cross: bool = False     # EMA50 > EMA200 på 4h (nylig kryss eller aktivt)
    death_cross: bool = False      # EMA50 < EMA200 på 4h
    ema50_4h: float = 0.0
    ema200_4h: float = 0.0
    golden_cross_12h: bool = False
    death_cross_12h: bool = False
    ema50_12h: float = 0.0
    ema200_12h: float = 0.0
    golden_cross_1d: bool = False
    death_cross_1d: bool = False
    ema50_1d: float = 0.0
    ema200_1d: float = 0.0
    # CVD – Cumulative Volume Delta
    cvd_trend: str = "NEUTRAL"     # UP, DOWN, NEUTRAL (CVD stiger/faller vs 10 candles siden)
    cvd_divergence: str = "NONE"   # BULL_DIV (pris↓, CVD↑) | BEAR_DIV (pris↑, CVD↓) | NONE
    cvd_value: float = 0.0         # Råverdi – brukes til trend-sammenligning
    # EMA 9/21 på 5m – momentum-filter
    ema9_5m: float = 0.0
    ema21_5m: float = 0.0
    ema_5m_bias: str = "NEUTRAL"   # BULL | BEAR | NEUTRAL
    updated: float = 0.0


@dataclass
class OnchainSignal:
    funding_rate: float = 0.0
    funding_zscore: float = 0.0
    open_interest: float = 0.0
    oi_prev: float = 0.0
    signal: str = "NEUTRAL"       # BULLISH, BEARISH, NEUTRAL
    updated: float = 0.0


@dataclass
class NewsSignal:
    sentiment: str = "NEUTRAL"    # BULLISH, BEARISH, NEUTRAL
    breaking: bool = False        # True hvis ekstrem og fersk!
    headline: str = "Ingen nyheter"
    source: str = "Aggregert"
    source_count: int = 0
    refresh_seconds: int = 90
    suggested_symbol: str = "BTCUSDT" # Nytt felt for 80/20 rotasjon
    suggested_leverage: int = 0       # 0 betyr "bruk standard"
    polymarket_bias: str = "NEUTRAL"
    polymarket_confidence: int = 0
    polymarket_summary: str = "Ingen Polymarket-signal"
    polymarket_markets: list = field(default_factory=list)
    social_sentiment: str = "NEUTRAL"
    social_confidence: int = 0
    social_source: str = "none"
    social_headline: str = ""
    social_age_seconds: int = 0
    social_impulse_active: bool = False
    social_suggested_action: str = "PAUSE"
    social_leverage_cap: int = 2
    feed_items: list = field(default_factory=list)
    updated: float = 0.0


@dataclass
class StrategySignal:
    """Output fra strategist_agent – markedsstruktur og taktikk."""
    regime: str = "unknown"          # accumulation | markup | distribution | markdown | ranging
    edge: str = "none"               # momentum | reversal | breakout | liquidity_hunt | none
    tactic: str = "WAIT"             # LONG | SHORT | SCALP_LONG | SCALP_SHORT | WAIT
    confidence: int = 0              # 0-100
    risk_score: int = 5              # 1-10 (10 = høy risiko)
    ob_imbalance: str = "NEUTRAL"    # BUY_HEAVY | SELL_HEAVY | NEUTRAL
    wall_side: str = "NONE"          # BUY_WALL | SELL_WALL | NONE
    volume_surge: bool = False
    mtf_aligned: bool = False        # Multi-timeframe alignment
    optimal_leverage: int = 3
    reason: str = "Starter opp…"
    updated: float = 0.0


@dataclass
class Decision:
    action: str = "WAIT"          # GRID, LONG, SHORT, PAUSE, STOP
    leverage: int = 1
    stop_loss_pct: float = 5.0
    take_profit_pct: float = 10.0
    confidence: int = 0           # antall bekreftende signaler (0–6)
    allocation_mode: str = "BTC_ONLY"
    allocation_note: str = "Starter opp – standard BTC-allokering"
    reason: str = "Starter opp – venter på data..."
    updated: float = 0.0


@dataclass
class PerformanceStats:
    total_trades: int = 0
    win_trades: int = 0
    loss_trades: int = 0
    total_pnl: float = 0.0
    win_rate: float = 0.0
    equity: float = 0.0
    account_equity: float = 0.0
    available_balance: float = 0.0
    margin_balance: float = 0.0
    spot_value: float = 0.0
    start_equity: float = 0.0
    dd_start_equity_ref: float = 0.0
    weekly_ref_equity: float = 0.0
    weekly_ref_ts: float = 0.0
    active_position_side: str = "NONE"
    active_position_qty: float = 0.0
    active_position_entry: float = 0.0
    active_position_pnl: float = 0.0
    active_position_entry_reason: str = ""
    active_position_is_lightning: bool = False
    leverage: int = 3
    trade_history: list = field(default_factory=list)
    missed_entries: list = field(default_factory=list)   # Signaler boten blokkerte
    equity_snapshots: list = field(default_factory=list)
    paper_equity: float = 100.0   # Simulert $100 startkapital basert på realisert PnL
    session_start_time: float = 0.0   # Unix-tid da sesjonen startet
    session_start_pnl: float = 0.0    # total_pnl ved oppstart – brukes til 24t-delta
    updated: float = 0.0


@dataclass
class AlphaScoutSignal:
    status: str = "IDLE"            # OK, DEGRADED, ERROR, IDLE
    summary: str = "Ikke kjørt ennå"
    repo_candidates: list = field(default_factory=list)
    trader_candidates: list = field(default_factory=list)
    market_candidates: list = field(default_factory=list)
    source_notes: list = field(default_factory=list)
    last_run: float = 0.0
    next_run: float = 0.0
    updated: float = 0.0


@dataclass
class RallyWatchSignal:
    status: str = "IDLE"            # OK, DEGRADED, ERROR, IDLE
    summary: str = "Ikke kjort enna"
    focus_candidates: list = field(default_factory=list)
    broad_candidates: list = field(default_factory=list)
    scanned_count: int = 0
    last_run: float = 0.0
    next_run: float = 0.0
    updated: float = 0.0


@dataclass
class ExitScoutSignal:
    status: str = "IDLE"            # OK, ERROR, IDLE
    should_exit: bool = False
    confidence: int = 0              # 0-100
    min_profit_target_usd: float = 5.0
    reason: str = "Ingen aktiv exit-vurdering"
    updated: float = 0.0


class SharedState:
    """Trådsikker delt tilstand. Alle agenter leser/skriver via denne."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.mode = "DRY-RUN"
        self.symbol = "BTCUSDT"
        self.next_symbol: str = ""           # Beste kandidat fra PatternAgent
        self.next_symbol_action: str = ""    # LONG eller SHORT
        self.next_symbol_score: int = 0      # Score for bytte-validering
        self.market = MarketSignal()
        self.indicator = IndicatorSignal()
        self.onchain = OnchainSignal()
        self.news = NewsSignal()
        self.decision = Decision()
        self.performance = PerformanceStats()
        self.alpha_scout = AlphaScoutSignal()
        self.rally_watch = RallyWatchSignal()
        self.exit_scout = ExitScoutSignal()
        self.strategy = StrategySignal()
        self.price: float = 0.0
        self.agent_health: dict = {"status": "UNKNOWN", "problems": []}
        self.running: bool = True
        self._prev_squeeze: bool = False   # Brukes av strategist for BB-squeeze transisjon
        self.alt_hunt_cooldown_until: float = 0.0
        self.hunt_intent: dict | None = None

    # ---------------------------------------------------------------- setters

    def set_price(self, price: float) -> None:
        with self._lock:
            self.price = price

    def set_market(self, **kw) -> None:
        with self._lock:
            for k, v in kw.items():
                setattr(self.market, k, v)

    def set_indicator(self, **kw) -> None:
        with self._lock:
            for k, v in kw.items():
                setattr(self.indicator, k, v)

    def set_onchain(self, **kw) -> None:
        with self._lock:
            for k, v in kw.items():
                setattr(self.onchain, k, v)

    def set_news(self, **kw) -> None:
        with self._lock:
            for k, v in kw.items():
                setattr(self.news, k, v)

    def set_decision(self, **kw) -> None:
        with self._lock:
            for k, v in kw.items():
                setattr(self.decision, k, v)

    def set_strategy(self, **kw) -> None:
        with self._lock:
            for k, v in kw.items():
                if k == "_prev_squeeze":
                    self._prev_squeeze = v
                else:
                    setattr(self.strategy, k, v)

    def set_alpha_scout(self, **kw) -> None:
        with self._lock:
            for k, v in kw.items():
                setattr(self.alpha_scout, k, v)

    def set_rally_watch(self, **kw) -> None:
        with self._lock:
            for k, v in kw.items():
                setattr(self.rally_watch, k, v)

    def set_exit_scout(self, **kw) -> None:
        with self._lock:
            for k, v in kw.items():
                setattr(self.exit_scout, k, v)

    # ---------------------------------------------------------------- getters

    def snapshot(self) -> dict:
        """Returnerer en kopi av all tilstand (ingen live-referanser, JSON-vennlig)."""
        import copy
        from dataclasses import asdict
        with self._lock:
            return {
                "mode": self.mode,
                "symbol": self.symbol,
                "price": self.price,
                "market": asdict(self.market),
                "indicator": asdict(self.indicator),
                "onchain": asdict(self.onchain),
                "news": asdict(self.news),
                "decision": asdict(self.decision),
                "performance": asdict(self.performance),
                "alpha_scout": asdict(self.alpha_scout),
                "rally_watch": asdict(self.rally_watch),
                "exit_scout": asdict(self.exit_scout),
                "strategy": asdict(self.strategy),
                "agent_health": getattr(self, "agent_health", {"status": "UNKNOWN", "problems": []})
            }

    def stop(self) -> None:
        with self._lock:
            self.running = False

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self.running
