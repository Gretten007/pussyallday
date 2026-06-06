from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd
import yfinance as yf

from regime_detection import RegimeDetectionEngine


@dataclass
class RegimeStrategyConfig:
    rsi_period: int = 14
    sma_fast: int = 20
    sma_slow: int = 50
    bb_period: int = 20
    bb_std: float = 2.0
    allocation_bull: float = 0.80
    allocation_neutral: float = 0.50
    allocation_defensive: float = 0.20
    tight_stop_loss_pct: float = 1.0


class RegimeStrategyEngine:
    """Generate regime-aware strategy signals based on requested rule set."""

    def __init__(self, config: RegimeStrategyConfig | None = None) -> None:
        self.config = config or RegimeStrategyConfig()

    def build_signals(self, ohlcv: pd.DataFrame, regime_labels: pd.DataFrame) -> pd.DataFrame:
        if ohlcv.empty:
            raise ValueError("ohlcv is empty")
        if regime_labels.empty:
            raise ValueError("regime labels are empty")

        if isinstance(ohlcv.columns, pd.MultiIndex):
            ohlcv.columns = [c[0] for c in ohlcv.columns]

        df = pd.DataFrame(index=ohlcv.index)
        close = ohlcv["Close"].astype(float)

        df["close"] = close
        df["regime"] = regime_labels.reindex(df.index)["regime"].ffill().fillna("Neutral")
        df["rsi"] = self._rsi(close, self.config.rsi_period)
        df["sma20"] = close.rolling(self.config.sma_fast).mean()
        df["sma50"] = close.rolling(self.config.sma_slow).mean()

        bb_mid = close.rolling(self.config.bb_period).mean()
        bb_std = close.rolling(self.config.bb_period).std()
        df["bb_mid"] = bb_mid
        df["bb_upper"] = bb_mid + self.config.bb_std * bb_std
        df["bb_lower"] = bb_mid - self.config.bb_std * bb_std

        # Outputs
        df["strategy_name"] = "WAIT"
        df["allocation"] = 0.0
        df["position_target"] = 0.0
        df["entry_reason"] = ""
        df["exit_reason"] = ""
        df["stop_loss_pct"] = np.nan

        current_pos = 0.0
        current_strategy = "WAIT"

        for i, idx in enumerate(df.index):
            row = df.loc[idx]
            regime = str(row["regime"])
            close_px = float(row["close"])
            rsi = float(row["rsi"]) if pd.notna(row["rsi"]) else np.nan
            sma20 = float(row["sma20"]) if pd.notna(row["sma20"]) else np.nan
            sma50 = float(row["sma50"]) if pd.notna(row["sma50"]) else np.nan
            bb_mid_v = float(row["bb_mid"]) if pd.notna(row["bb_mid"]) else np.nan
            bb_up = float(row["bb_upper"]) if pd.notna(row["bb_upper"]) else np.nan
            bb_low = float(row["bb_lower"]) if pd.notna(row["bb_lower"]) else np.nan

            strategy = "WAIT"
            allocation = 0.0
            target = current_pos
            entry_reason = ""
            exit_reason = ""
            stop_loss_pct = np.nan

            # 1) Bull Run: momentum + trend-following
            if regime == "Bull Run":
                strategy = "BULL_MOMENTUM"
                allocation = self.config.allocation_bull
                stop_loss_pct = 2.0

                if current_pos <= 0 and pd.notna(rsi) and pd.notna(sma50) and rsi > 50 and close_px > sma50:
                    target = 1.0
                    entry_reason = "Bull entry: RSI>50 and price>SMA50"

                if current_pos > 0 and ((pd.notna(rsi) and rsi < 40) or (pd.notna(sma20) and close_px < sma20)):
                    target = 0.0
                    exit_reason = "Bull exit: RSI<40 or price<SMA20"

            # 2) Neutral: mean reversion using Bollinger bands
            elif regime == "Neutral":
                strategy = "NEUTRAL_MEAN_REVERSION"
                allocation = self.config.allocation_neutral
                stop_loss_pct = 1.5

                if pd.notna(bb_low) and close_px < bb_low:
                    target = 1.0
                    entry_reason = "Neutral entry long: close<lower Bollinger"
                elif pd.notna(bb_up) and close_px > bb_up:
                    target = -1.0
                    entry_reason = "Neutral entry short: close>upper Bollinger"

                if current_pos > 0 and pd.notna(bb_mid_v) and close_px >= bb_mid_v:
                    target = 0.0
                    exit_reason = "Neutral exit long: close reached mid Bollinger"
                elif current_pos < 0 and pd.notna(bb_mid_v) and close_px <= bb_mid_v:
                    target = 0.0
                    exit_reason = "Neutral exit short: close reached mid Bollinger"

            # 3) Bear Market / High Vol Crash: defensive, short-term, tight stops
            else:
                strategy = "DEFENSIVE_SHORT_TERM"
                allocation = self.config.allocation_defensive
                stop_loss_pct = self.config.tight_stop_loss_pct

                # Keep trade duration short by requiring fresh trigger.
                prev_close = float(df.iloc[i - 1]["close"]) if i > 0 else close_px
                intraday_rebound = (close_px / prev_close - 1.0) > 0.01
                intraday_drop = (close_px / prev_close - 1.0) < -0.01

                if intraday_drop and pd.notna(rsi) and rsi < 45:
                    target = 1.0
                    entry_reason = "Defensive scalp long after sharp drop"
                elif intraday_rebound and pd.notna(rsi) and rsi > 55:
                    target = -1.0
                    entry_reason = "Defensive scalp short after sharp rebound"
                else:
                    target = 0.0
                    if current_pos != 0:
                        exit_reason = "Defensive flat: no fresh short-term trigger"

            df.at[idx, "strategy_name"] = strategy
            df.at[idx, "allocation"] = allocation
            df.at[idx, "position_target"] = target
            df.at[idx, "entry_reason"] = entry_reason
            df.at[idx, "exit_reason"] = exit_reason
            df.at[idx, "stop_loss_pct"] = stop_loss_pct

            current_pos = target
            current_strategy = strategy

        df["position_target"] = df["position_target"].fillna(0.0)
        df["allocation"] = df["allocation"].fillna(0.0)
        df["asset_return"] = close.pct_change().fillna(0.0)
        df["strategy_return"] = (
            df["position_target"].shift(1).fillna(0.0)
            * df["allocation"].shift(1).fillna(0.0)
            * df["asset_return"]
        )

        return df

    @staticmethod
    def _rsi(close: pd.Series, period: int) -> pd.Series:
        delta = close.diff()
        gain = delta.clip(lower=0)
        loss = -delta.clip(upper=0)

        avg_gain = gain.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
        avg_loss = loss.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()

        rs = avg_gain / avg_loss.replace(0, np.nan)
        rsi = 100 - (100 / (1 + rs))
        return rsi.fillna(50.0)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Generate regime-specific strategy signals")
    parser.add_argument("--start", default="2020-01-01", help="Start date YYYY-MM-DD")
    parser.add_argument("--end", default=None, help="End date YYYY-MM-DD")
    parser.add_argument("--symbol", default="BTC-USD", help="Asset symbol for strategy simulation")
    parser.add_argument("--out", default="logs/regime_strategy_signals.csv", help="Output CSV path")
    return parser.parse_args()


def main() -> None:
    args = _parse_args()

    regime_engine = RegimeDetectionEngine()
    labels = regime_engine.run_pipeline(start=args.start, end=args.end, retrain=False, persist_model=True)
    labels = labels.set_index(pd.to_datetime(labels["date"]))

    ohlcv = yf.download(
        args.symbol,
        start=args.start,
        end=args.end,
        interval="1d",
        auto_adjust=False,
        progress=False,
    )

    strat_engine = RegimeStrategyEngine()
    out = strat_engine.build_signals(ohlcv=ohlcv, regime_labels=labels)

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out.to_csv(out_path, index=True)

    print(f"Saved strategy signals to: {out_path}")
    print(f"Rows: {len(out)}")


if __name__ == "__main__":
    main()
