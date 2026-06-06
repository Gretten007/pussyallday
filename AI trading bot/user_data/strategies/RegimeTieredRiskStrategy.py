from __future__ import annotations

from datetime import datetime
import os
from typing import Any

import numpy as np
import pandas as pd
from pandas import DataFrame

from freqtrade.persistence import Trade
from freqtrade.strategy import IStrategy, informative


class RegimeTieredRiskStrategy(IStrategy):
    """
    Freqtrade wrapper for the 7-regime taxonomy.

    Mapping:
    - 4h regime decides direction and risk tier.
    - 1h is the entry layer.
    - confirm_trade_entry acts as a refusal-list gate.
    - custom_stake_amount scales size by regime and setup quality.

    Funding/OI are optional. If you do not provide them, SQUEEZE_RISK stays
    a no-trade regime instead of being guessed from price alone.
    """

    INTERFACE_VERSION = 3

    timeframe = "1h"
    informative_timeframe = "4h"
    can_short = True
    process_only_new_candles = True
    startup_candle_count = 1000

    minimal_roi = {
        "0": 0.06,
        "60": 0.03,
        "180": 0.0,
    }
    stoploss = -0.10
    use_custom_stoploss = True
    use_exit_signal = True
    exit_profit_only = False
    ignore_roi_if_entry_signal = False
    entry_profile = str(os.getenv("FT_ENTRY_PROFILE", "lunet") or "lunet").strip().lower()
    focus_mode = str(os.getenv("FT_FOCUS_MODE", "zec_hype") or "zec_hype").strip().lower()
    preferred_pairs = {
        "ZECUSDT",
        "HYPEUSDT",
        "ZEC/USDT:USDT",
        "HYPE/USDT:USDT",
    }

    tier_risk_scale = {
        "A+": 1.00,
        "A": 0.70,
        "B": 0.40,
        "SKIP": 0.00,
    }

    regime_bias = {
        "TREND_UP": "LONG",
        "TREND_DOWN": "SHORT",
        "RANGE_QUIET": "BOTH",
        "RANGE_VOLATILE": "BOTH",
        "SQUEEZE_RISK": "BOTH",
        "PARABOLIC": "LONG",
        "DEAD": "NONE",
        "UNKNOWN": "NONE",
    }

    regime_stake_scale = {
        "TREND_UP": 1.00,
        "TREND_DOWN": 1.00,
        "RANGE_QUIET": 0.65,
        "RANGE_VOLATILE": 0.55,
        "SQUEEZE_RISK": 0.40,
        "PARABOLIC": 0.30,
        "DEAD": 0.00,
        "UNKNOWN": 0.00,
    }

    regime_stoploss = {
        "TREND_UP": -0.035,
        "TREND_DOWN": -0.035,
        "RANGE_QUIET": -0.025,
        "RANGE_VOLATILE": -0.030,
        "SQUEEZE_RISK": -0.020,
        "PARABOLIC": -0.015,
        "DEAD": -0.010,
        "UNKNOWN": -0.010,
    }

    adx_trend = 25.0
    adx_range = 20.0
    atr_dead_pct = 10.0
    atr_range_low_pct = 25.0
    atr_range_high_pct = 75.0
    parabolic_ret_30d = 0.60
    parabolic_rsi = 78.0
    squeeze_funding_abs = 0.0005
    squeeze_oi_delta = 0.20
    hysteresis_n_default = 3
    hysteresis_n_parabolic = 2

    protections = [
        {"method": "CooldownPeriod", "stop_duration_candles": 3},
        {
            "method": "StoplossGuard",
            "lookback_period_candles": 72,
            "trade_limit": 4,
            "stop_duration_candles": 18,
            "only_per_pair": False,
        },
    ]

    def _normalize_pair(self, pair: str) -> str:
        return str(pair or "").upper().replace("/", "").replace(":", "")

    def _is_preferred_pair(self, pair: str) -> bool:
        norm = self._normalize_pair(pair)
        for item in self.preferred_pairs:
            if self._normalize_pair(item) == norm:
                return True
        return False

    def _is_allowed_pair(self, pair: str) -> bool:
        if self.focus_mode != "zec_hype":
            return True
        return self._is_preferred_pair(pair)

    def _entry_thresholds(self, pair: str) -> dict[str, float]:
        preferred = self._is_preferred_pair(pair)
        profile = self.entry_profile if self.entry_profile in {"balanced", "lunet"} else "balanced"

        if profile == "lunet":
            if preferred:
                return {
                    "long_rsi_min": 48.0,
                    "short_rsi_max": 52.0,
                    "vol_mult": 0.95,
                    "range_vol_mult": 1.02,
                    "bb_long": 0.30,
                    "bb_short": 0.70,
                }
            return {
                "long_rsi_min": 50.0,
                "short_rsi_max": 50.0,
                "vol_mult": 1.00,
                "range_vol_mult": 1.08,
                "bb_long": 0.34,
                "bb_short": 0.66,
            }

        # balanced
        if preferred:
            return {
                "long_rsi_min": 50.0,
                "short_rsi_max": 50.0,
                "vol_mult": 1.00,
                "range_vol_mult": 1.08,
                "bb_long": 0.33,
                "bb_short": 0.67,
            }
        return {
            "long_rsi_min": 52.0,
            "short_rsi_max": 48.0,
            "vol_mult": 1.05,
            "range_vol_mult": 1.12,
            "bb_long": 0.36,
            "bb_short": 0.64,
        }

    def _ema(self, series: pd.Series, period: int) -> pd.Series:
        return series.ewm(span=period, adjust=False).mean()

    def _rsi(self, close: pd.Series, period: int = 14) -> pd.Series:
        delta = close.diff()
        gain = delta.clip(lower=0.0)
        loss = -delta.clip(upper=0.0)
        avg_gain = gain.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
        avg_loss = loss.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
        rs = avg_gain / avg_loss.replace(0.0, np.nan)
        out = 100.0 - (100.0 / (1.0 + rs))
        return out.fillna(50.0)

    def _atr(self, dataframe: DataFrame, period: int = 14) -> pd.Series:
        high = dataframe["high"]
        low = dataframe["low"]
        close = dataframe["close"]
        tr = pd.concat(
            [
                high - low,
                (high - close.shift(1)).abs(),
                (low - close.shift(1)).abs(),
            ],
            axis=1,
        ).max(axis=1)
        return tr.ewm(alpha=1 / period, adjust=False, min_periods=period).mean().bfill()

    def _adx(self, dataframe: DataFrame, period: int = 14) -> pd.Series:
        high = dataframe["high"]
        low = dataframe["low"]
        close = dataframe["close"]

        up = high.diff()
        down = -low.diff()
        plus_dm = up.where((up > down) & (up > 0), 0.0)
        minus_dm = down.where((down > up) & (down > 0), 0.0)

        tr = pd.concat(
            [
                high - low,
                (high - close.shift(1)).abs(),
                (low - close.shift(1)).abs(),
            ],
            axis=1,
        ).max(axis=1)

        atr = tr.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
        plus_di = 100.0 * plus_dm.ewm(alpha=1 / period, adjust=False, min_periods=period).mean() / atr.replace(0.0, np.nan)
        minus_di = 100.0 * minus_dm.ewm(alpha=1 / period, adjust=False, min_periods=period).mean() / atr.replace(0.0, np.nan)
        dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0.0, np.nan)
        return dx.ewm(alpha=1 / period, adjust=False, min_periods=period).mean().fillna(0.0)

    def _atr_percentile(self, atr: pd.Series, lookback: int = 180) -> pd.Series:
        def _last_rank(values: np.ndarray) -> float:
            if len(values) == 0:
                return 0.0
            current = values[-1]
            return float(np.sum(values <= current) / len(values) * 100.0)

        return atr.rolling(lookback, min_periods=20).apply(_last_rank, raw=True).fillna(0.0)

    def _bollinger(self, close: pd.Series, period: int = 20, dev: float = 2.0) -> tuple[pd.Series, pd.Series, pd.Series]:
        mid = close.rolling(period, min_periods=period).mean()
        std = close.rolling(period, min_periods=period).std(ddof=0)
        upper = mid + dev * std
        lower = mid - dev * std
        return lower, mid, upper

    def _streak(self, values: pd.Series) -> pd.Series:
        streaks: list[int] = []
        last = None
        streak = 0
        for value in values.tolist():
            if value == last:
                streak += 1
            else:
                last = value
                streak = 1
            streaks.append(streak)
        return pd.Series(streaks, index=values.index, dtype=float)

    def _raw_regime_row(self, row: pd.Series) -> str:
        ret_30d = float(row.get("ret_30d", 0.0) or 0.0)
        rsi = float(row.get("rsi", 50.0) or 50.0)
        adx = float(row.get("adx", 0.0) or 0.0)
        ema50 = float(row.get("ema50", 0.0) or 0.0)
        ema200 = float(row.get("ema200", 0.0) or 0.0)
        atr_pct = float(row.get("atr_pct", 0.0) or 0.0)
        funding_rate = float(row.get("funding_rate", 0.0) or 0.0)
        oi_delta_24h = float(row.get("oi_delta_24h", 0.0) or 0.0)

        if ret_30d > self.parabolic_ret_30d and rsi > self.parabolic_rsi:
            return "PARABOLIC"
        if abs(funding_rate) > self.squeeze_funding_abs and oi_delta_24h > self.squeeze_oi_delta:
            return "SQUEEZE_RISK"
        if atr_pct < self.atr_dead_pct:
            return "DEAD"
        if adx >= self.adx_trend and ema50 >= ema200:
            return "TREND_UP"
        if adx >= self.adx_trend and ema50 < ema200:
            return "TREND_DOWN"
        if adx < self.adx_range:
            return "RANGE_QUIET" if atr_pct < self.atr_range_high_pct else "RANGE_VOLATILE"
        return "UNKNOWN"

    def _confirm_regime(self, raw: pd.Series) -> pd.Series:
        active = "UNKNOWN"
        history: list[str] = []
        buf: list[str] = []
        for regime in raw.fillna("UNKNOWN").tolist():
            buf.append(regime)
            if len(buf) > 8:
                buf.pop(0)
            needed = self.hysteresis_n_parabolic if regime == "PARABOLIC" else self.hysteresis_n_default
            if len(buf) >= needed and all(v == regime for v in buf[-needed:]):
                active = regime
            history.append(active)
        return pd.Series(history, index=raw.index)

    def _latest_context(self, pair: str) -> dict[str, Any]:
        if self.dp is None:
            return {}
        dataframe, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
        if dataframe is None or dataframe.empty:
            return {}
        row = dataframe.iloc[-1]
        return {
            "regime": str(row.get("regime_4h", "UNKNOWN") or "UNKNOWN"),
            "setup_quality": str(row.get("setup_quality_4h", "SKIP") or "SKIP"),
            "risk_mult": float(row.get("risk_mult_4h", 0.0) or 0.0),
            "trade_bias": str(row.get("trade_bias_4h", "NONE") or "NONE"),
            "funding_rate": float(row.get("funding_rate_4h", 0.0) or 0.0),
            "oi_delta_24h": float(row.get("oi_delta_24h_4h", 0.0) or 0.0),
        }

    @informative("4h")
    def populate_indicators_4h(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["ema50"] = self._ema(dataframe["close"], 50)
        dataframe["ema200"] = self._ema(dataframe["close"], 200)
        dataframe["adx"] = self._adx(dataframe, 14)
        dataframe["atr"] = self._atr(dataframe, 14)
        dataframe["atr_pct"] = self._atr_percentile(dataframe["atr"], 180)
        dataframe["rsi"] = self._rsi(dataframe["close"], 14)
        dataframe["ret_30d"] = dataframe["close"].pct_change(180).fillna(0.0)

        dataframe["raw_regime"] = dataframe.apply(self._raw_regime_row, axis=1)
        dataframe["regime"] = self._confirm_regime(dataframe["raw_regime"])

        streak = self._streak(dataframe["regime"])
        dataframe["setup_quality"] = "B"
        dataframe.loc[dataframe["regime"].isin(["UNKNOWN", "DEAD"]), "setup_quality"] = "SKIP"
        dataframe.loc[
            (dataframe["regime"] == "SQUEEZE_RISK")
            | ((streak >= 6) & (dataframe["adx"] > 30) & (dataframe["atr_pct"] > 50)),
            "setup_quality",
        ] = "A+"
        dataframe.loc[(dataframe["setup_quality"] == "B") & (streak >= 3), "setup_quality"] = "A"

        dataframe["risk_mult"] = dataframe["setup_quality"].map({"A+": 2.5, "A": 1.5, "B": 1.0, "SKIP": 0.0}).fillna(0.0)

        squeeze_short = (dataframe["funding_rate"] > 0) | (dataframe["oi_delta_24h"] > 0)
        squeeze_long = (dataframe["funding_rate"] < 0) | (dataframe["oi_delta_24h"] < 0)
        dataframe["trade_bias"] = np.select(
            [
                dataframe["regime"] == "TREND_UP",
                dataframe["regime"] == "TREND_DOWN",
                dataframe["regime"] == "RANGE_QUIET",
                dataframe["regime"] == "RANGE_VOLATILE",
                (dataframe["regime"] == "SQUEEZE_RISK") & squeeze_short,
                (dataframe["regime"] == "SQUEEZE_RISK") & squeeze_long,
                dataframe["regime"] == "PARABOLIC",
            ],
            ["LONG", "SHORT", "BOTH", "BOTH", "SHORT", "LONG", "LONG"],
            default="NONE",
        )

        return dataframe

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["ema9"] = self._ema(dataframe["close"], 9)
        dataframe["ema21"] = self._ema(dataframe["close"], 21)
        dataframe["ema50"] = self._ema(dataframe["close"], 50)
        dataframe["rsi"] = self._rsi(dataframe["close"], 14)
        dataframe["adx"] = self._adx(dataframe, 14)
        dataframe["atr"] = self._atr(dataframe, 14)
        dataframe["vol_sma"] = dataframe["volume"].rolling(20, min_periods=20).mean()
        bb_lower, bb_mid, bb_upper = self._bollinger(dataframe["close"], 20, 2.0)
        dataframe["bb_lower"] = bb_lower
        dataframe["bb_mid"] = bb_mid
        dataframe["bb_upper"] = bb_upper
        dataframe["bb_pos"] = (dataframe["close"] - bb_lower) / (bb_upper - bb_lower)
        dataframe["bb_width"] = (bb_upper - bb_lower) / bb_mid.replace(0.0, np.nan)
        dataframe["vwap_proxy"] = (dataframe["close"] * dataframe["volume"]).rolling(20, min_periods=20).sum() / dataframe["volume"].rolling(20, min_periods=20).sum().replace(0.0, np.nan)
        dataframe["trend_score"] = (
            np.where(dataframe["ema9"] > dataframe["ema21"], 1, 0)
            + np.where(dataframe["close"] > dataframe["ema21"], 1, 0)
            + np.where(dataframe["rsi"] > 50, 1, 0)
        )

        for col in (
            "regime_4h",
            "setup_quality_4h",
            "risk_mult_4h",
            "trade_bias_4h",
            "adx_4h",
            "atr_pct_4h",
            "rsi_4h",
            "ret_30d_4h",
            "ema50_4h",
            "ema200_4h",
            "funding_rate_4h",
            "oi_delta_24h_4h",
        ):
            if col not in dataframe.columns:
                if col == "regime_4h":
                    dataframe[col] = "UNKNOWN"
                elif col == "setup_quality_4h":
                    dataframe[col] = "SKIP"
                elif col == "trade_bias_4h":
                    dataframe[col] = "NONE"
                else:
                    dataframe[col] = 0.0

        return dataframe

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        pair = str(metadata.get("pair", "") or "")
        if not self._is_allowed_pair(pair):
            dataframe["enter_long"] = 0
            dataframe["enter_short"] = 0
            dataframe["enter_tag"] = None
            return dataframe

        t = self._entry_thresholds(pair)

        dataframe["enter_long"] = 0
        dataframe["enter_short"] = 0
        dataframe["enter_tag"] = None

        base_long = (
            dataframe["setup_quality_4h"].isin(["A+", "A", "B"]) &
            dataframe["trade_bias_4h"].isin(["LONG", "BOTH"]) &
            (dataframe["close"] > dataframe["ema21"]) &
            (dataframe["ema9"] > dataframe["ema21"]) &
            (dataframe["rsi"] > t["long_rsi_min"]) &
            (dataframe["volume"] > dataframe["vol_sma"] * t["vol_mult"])
        )

        base_short = (
            dataframe["setup_quality_4h"].isin(["A+", "A", "B"]) &
            dataframe["trade_bias_4h"].isin(["SHORT", "BOTH"]) &
            (dataframe["close"] < dataframe["ema21"]) &
            (dataframe["ema9"] < dataframe["ema21"]) &
            (dataframe["rsi"] < t["short_rsi_max"]) &
            (dataframe["volume"] > dataframe["vol_sma"] * t["vol_mult"])
        )

        trend_up_long = (
            (dataframe["regime_4h"] == "TREND_UP") &
            base_long &
            (dataframe["adx_4h"] >= self.adx_trend) &
            (dataframe["ema50_4h"] >= dataframe["ema200_4h"]) &
            (dataframe["bb_pos"] > t["bb_long"]) &
            (dataframe["trend_score"] >= 2)
        )

        trend_down_short = (
            (dataframe["regime_4h"] == "TREND_DOWN") &
            base_short &
            (dataframe["adx_4h"] >= self.adx_trend) &
            (dataframe["ema50_4h"] < dataframe["ema200_4h"]) &
            (dataframe["bb_pos"] < t["bb_short"]) &
            (dataframe["trend_score"] <= 1)
        )

        range_quiet_long = (
            (dataframe["regime_4h"] == "RANGE_QUIET") &
            (dataframe["close"] <= dataframe["bb_lower"] * 1.01) &
            (dataframe["rsi"] <= 35) &
            (dataframe["adx_4h"] < self.adx_range) &
            (dataframe["atr_pct_4h"] <= self.atr_range_low_pct) &
            (dataframe["volume"] > dataframe["vol_sma"])
        )

        range_quiet_short = (
            (dataframe["regime_4h"] == "RANGE_QUIET") &
            (dataframe["close"] >= dataframe["bb_upper"] * 0.99) &
            (dataframe["rsi"] >= 65) &
            (dataframe["adx_4h"] < self.adx_range) &
            (dataframe["atr_pct_4h"] <= self.atr_range_low_pct) &
            (dataframe["volume"] > dataframe["vol_sma"])
        )

        range_volatile_long = (
            (dataframe["regime_4h"] == "RANGE_VOLATILE") &
            (dataframe["close"] > dataframe["bb_upper"]) &
            (dataframe["rsi"] > 55) &
            (dataframe["volume"] > dataframe["vol_sma"] * t["range_vol_mult"])
        )

        range_volatile_short = (
            (dataframe["regime_4h"] == "RANGE_VOLATILE") &
            (dataframe["close"] < dataframe["bb_lower"]) &
            (dataframe["rsi"] < 45) &
            (dataframe["volume"] > dataframe["vol_sma"] * t["range_vol_mult"])
        )

        squeeze_short = (
            (dataframe["regime_4h"] == "SQUEEZE_RISK") &
            ((dataframe["funding_rate_4h"] > self.squeeze_funding_abs) | (dataframe["oi_delta_24h_4h"] > self.squeeze_oi_delta)) &
            (dataframe["close"] < dataframe["ema21"]) &
            (dataframe["rsi"] < 60)
        )

        squeeze_long = (
            (dataframe["regime_4h"] == "SQUEEZE_RISK") &
            ((dataframe["funding_rate_4h"] < -self.squeeze_funding_abs) | (dataframe["oi_delta_24h_4h"] < -self.squeeze_oi_delta)) &
            (dataframe["close"] > dataframe["ema21"]) &
            (dataframe["rsi"] > 40)
        )

        parabolic_long = (
            (dataframe["regime_4h"] == "PARABOLIC") &
            (dataframe["ret_30d_4h"] > self.parabolic_ret_30d) &
            (dataframe["rsi_4h"] > self.parabolic_rsi) &
            (dataframe["close"] > dataframe["vwap_proxy"]) &
            (dataframe["close"] < dataframe["ema9"]) &
            (dataframe["rsi"] >= 40) &
            (dataframe["rsi"] <= 60)
        )

        long_mask = trend_up_long | range_quiet_long | range_volatile_long | squeeze_long | parabolic_long
        short_mask = trend_down_short | range_quiet_short | range_volatile_short | squeeze_short

        dataframe.loc[long_mask, "enter_long"] = 1
        dataframe.loc[short_mask, "enter_short"] = 1

        dataframe.loc[trend_up_long, "enter_tag"] = "TREND_UP:A"
        dataframe.loc[trend_down_short, "enter_tag"] = "TREND_DOWN:A"
        dataframe.loc[range_quiet_long, "enter_tag"] = "RANGE_QUIET:B"
        dataframe.loc[range_quiet_short, "enter_tag"] = "RANGE_QUIET:B"
        dataframe.loc[range_volatile_long, "enter_tag"] = "RANGE_VOLATILE:B"
        dataframe.loc[range_volatile_short, "enter_tag"] = "RANGE_VOLATILE:B"
        dataframe.loc[squeeze_short, "enter_tag"] = "SQUEEZE_RISK:A"
        dataframe.loc[squeeze_long, "enter_tag"] = "SQUEEZE_RISK:A"
        dataframe.loc[parabolic_long, "enter_tag"] = "PARABOLIC:A+"

        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["exit_long"] = 0
        dataframe["exit_short"] = 0
        dataframe["exit_tag"] = None

        exit_long = (
            dataframe["regime_4h"].isin(["TREND_DOWN", "DEAD", "UNKNOWN"]) |
            ((dataframe["regime_4h"] == "TREND_UP") & (dataframe["rsi"] < 45) & (dataframe["close"] < dataframe["ema21"])) |
            ((dataframe["regime_4h"] == "PARABOLIC") & (dataframe["rsi"] > 78) & (dataframe["close"] > dataframe["bb_upper"]))
        )

        exit_short = (
            dataframe["regime_4h"].isin(["TREND_UP", "DEAD", "UNKNOWN"]) |
            ((dataframe["regime_4h"] == "TREND_DOWN") & (dataframe["rsi"] > 55) & (dataframe["close"] > dataframe["ema21"]))
        )

        dataframe.loc[exit_long, "exit_long"] = 1
        dataframe.loc[exit_short, "exit_short"] = 1
        dataframe.loc[exit_long, "exit_tag"] = "regime_exit_long"
        dataframe.loc[exit_short, "exit_tag"] = "regime_exit_short"
        return dataframe

    def custom_stake_amount(
        self,
        pair: str,
        current_time: datetime,
        current_rate: float,
        proposed_stake: float,
        min_stake: float | None,
        max_stake: float,
        leverage: float,
        entry_tag: str | None,
        side: str,
        **kwargs: Any,
    ) -> float:
        if not self._is_allowed_pair(pair):
            return 0.0

        ctx = self._latest_context(pair)
        if not ctx:
            return 0.0

        regime = ctx.get("regime", "UNKNOWN")
        setup_quality = ctx.get("setup_quality", "SKIP")
        trade_bias = ctx.get("trade_bias", "NONE")
        if setup_quality == "SKIP" or regime in {"DEAD", "UNKNOWN"}:
            return 0.0

        side = side.upper()
        if trade_bias not in {"BOTH", side}:
            return 0.0

        stake_scale = self.tier_risk_scale.get(setup_quality, 0.0) * self.regime_stake_scale.get(regime, 0.0)
        if stake_scale <= 0:
            return 0.0

        stake = float(proposed_stake) * stake_scale
        stake = min(stake, float(max_stake))
        if min_stake is not None and stake < float(min_stake):
            return 0.0
        return max(0.0, stake)

    def custom_stoploss(
        self,
        pair: str,
        trade: Trade,
        current_time: datetime,
        current_rate: float,
        current_profit: float,
        after_fill: bool,
        **kwargs: Any,
    ) -> float:
        ctx = self._latest_context(pair)
        if not ctx:
            return self.stoploss

        regime = ctx.get("regime", "UNKNOWN")
        base_sl = self.regime_stoploss.get(regime, self.stoploss)

        if current_profit > 0.03 and regime in {"TREND_UP", "TREND_DOWN"}:
            return max(base_sl, -0.020)
        if current_profit > 0.05 and regime == "PARABOLIC":
            return max(base_sl, -0.012)
        return base_sl

    def confirm_trade_entry(
        self,
        pair: str,
        order_type: str,
        amount: float,
        rate: float,
        time_in_force: str,
        current_time: datetime,
        entry_tag: str | None,
        side: str,
        **kwargs: Any,
    ) -> bool:
        if not self._is_allowed_pair(pair):
            return False

        ctx = self._latest_context(pair)
        if not ctx:
            return False

        regime = ctx.get("regime", "UNKNOWN")
        setup_quality = ctx.get("setup_quality", "SKIP")
        trade_bias = ctx.get("trade_bias", "NONE")

        if regime in {"DEAD", "UNKNOWN"}:
            return False
        if setup_quality == "SKIP":
            return False

        side = side.upper()
        if trade_bias == "NONE":
            return False
        if trade_bias != "BOTH" and trade_bias != side:
            return False

        # Refusal-list gate: in balanced mode, non-preferred pairs need stronger quality.
        preferred = self._is_preferred_pair(pair)
        if self.entry_profile != "lunet":
            if (not preferred) and setup_quality == "B":
                return False
        else:
            # Lunet mode: still reject weak non-preferred entries.
            if (not preferred) and setup_quality not in {"A+", "A"}:
                return False

        if regime == "SQUEEZE_RISK":
            funding_rate = abs(float(ctx.get("funding_rate", 0.0) or 0.0))
            oi_delta = abs(float(ctx.get("oi_delta_24h", 0.0) or 0.0))
            if funding_rate == 0.0 and oi_delta == 0.0:
                return False

        return True

    def custom_exit(
        self,
        pair: str,
        trade: Trade,
        current_time: datetime,
        current_rate: float,
        current_profit: float,
        **kwargs: Any,
    ) -> str | None:
        ctx = self._latest_context(pair)
        if not ctx:
            return None

        regime = ctx.get("regime", "UNKNOWN")
        if trade.is_short and regime in {"TREND_UP", "DEAD", "UNKNOWN"}:
            return "regime_flip_short"
        if not trade.is_short and regime in {"TREND_DOWN", "DEAD", "UNKNOWN"}:
            return "regime_flip_long"

        if not trade.is_short and regime == "PARABOLIC" and current_profit > 0.05:
            return "parabolic_take_profit"
        if trade.is_short and regime == "SQUEEZE_RISK" and current_profit > 0.04:
            return "squeeze_capture"

        return None