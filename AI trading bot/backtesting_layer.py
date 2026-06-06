from __future__ import annotations

import argparse
import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import yfinance as yf

from regime_detection import RegimeDetectionConfig, RegimeDetectionEngine


LOGGER = logging.getLogger("backtesting_layer")


def _setup_logging(log_file: str = "trading_bot.log") -> None:
    if any(isinstance(h, logging.FileHandler) and h.baseFilename.endswith(log_file) for h in LOGGER.handlers):
        return
    LOGGER.setLevel(logging.INFO)
    handler = logging.FileHandler(log_file, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(name)s | %(message)s"))
    LOGGER.addHandler(handler)


@dataclass
class BacktestingConfig:
    trade_symbol: str = "BTC-USD"
    in_sample_months: int = 3
    out_sample_months: int = 1
    monte_carlo_runs: int = 1000
    sensitivity_range: float = 0.20
    allocation_bull: float = 0.80
    allocation_neutral: float = 0.50
    allocation_defensive: float = 0.20
    report_dir: str = "logs/backtests"
    random_state: int = 42


@dataclass
class BacktestMetrics:
    sharpe_ratio: float
    max_drawdown_pct: float
    win_rate_pct: float
    profit_factor: float
    total_return_pct: float


class BacktestingLayer:
    def __init__(
        self,
        config: BacktestingConfig | None = None,
        regime_config: RegimeDetectionConfig | None = None,
    ) -> None:
        _setup_logging()
        self.config = config or BacktestingConfig()
        self.regime_engine = RegimeDetectionEngine(regime_config)
        self.base_dir = Path(__file__).resolve().parent
        self.rng = np.random.default_rng(self.config.random_state)

    def run(self, start: str, end: str | None = None) -> dict[str, Any]:
        full_df = self._build_regime_return_frame(start=start, end=end, retrain=True)

        walk_forward = self.walk_forward_analysis(start=start, end=end)
        trade_returns = walk_forward["oos_series"].dropna().astype(float).tolist() if not walk_forward["oos_series"].empty else []

        monte_carlo = self.monte_carlo_simulation(trade_returns)
        sensitivity = self.sensitivity_analysis(full_df)
        stress = self.stress_tests()

        report = {
            "config": asdict(self.config),
            "walk_forward": {
                "fold_count": len(walk_forward["folds"]),
                "metrics": asdict(walk_forward["metrics"]),
                "folds": walk_forward["folds"],
            },
            "monte_carlo": monte_carlo,
            "sensitivity": sensitivity,
            "stress_tests": stress,
        }

        self._save_report(report)
        return report

    def walk_forward_analysis(self, start: str, end: str | None = None) -> dict[str, Any]:
        end_ts = pd.Timestamp(end) if end else pd.Timestamp.utcnow().normalize()
        start_ts = pd.Timestamp(start)

        folds: list[dict[str, Any]] = []
        oos_returns_all: list[pd.Series] = []

        cursor = start_ts
        while True:
            ins_start = cursor
            ins_end = ins_start + pd.DateOffset(months=self.config.in_sample_months) - pd.Timedelta(days=1)
            oos_start = ins_end + pd.Timedelta(days=1)
            oos_end = oos_start + pd.DateOffset(months=self.config.out_sample_months) - pd.Timedelta(days=1)

            if oos_end > end_ts:
                break

            try:
                fold_df = self._build_fold_frame(ins_start, oos_end, ins_end, oos_start)
            except Exception as exc:
                LOGGER.warning("Skipping fold %s -> %s due to error: %s", ins_start.date(), oos_end.date(), exc)
                cursor = cursor + pd.DateOffset(months=self.config.out_sample_months)
                continue

            if fold_df.empty:
                cursor = cursor + pd.DateOffset(months=self.config.out_sample_months)
                continue

            metrics = self._compute_metrics(fold_df["strategy_return"])
            folds.append(
                {
                    "in_sample_start": str(ins_start.date()),
                    "in_sample_end": str(ins_end.date()),
                    "out_sample_start": str(oos_start.date()),
                    "out_sample_end": str(oos_end.date()),
                    "metrics": asdict(metrics),
                    "observations": int(len(fold_df)),
                }
            )
            oos_returns_all.append(fold_df["strategy_return"])
            cursor = cursor + pd.DateOffset(months=self.config.out_sample_months)

        if oos_returns_all:
            oos_series = pd.concat(oos_returns_all).sort_index()
            agg_metrics = self._compute_metrics(oos_series)
        else:
            oos_series = pd.Series(dtype=float)
            agg_metrics = BacktestMetrics(0.0, 0.0, 0.0, 0.0, 0.0)

        return {
            "folds": folds,
            "oos_series": oos_series,
            "metrics": agg_metrics,
        }

    def monte_carlo_simulation(self, trade_returns: list[float]) -> dict[str, Any]:
        if not trade_returns:
            return {
                "runs": self.config.monte_carlo_runs,
                "message": "No closed trades found for Monte Carlo",
                "final_return_pct": 0.0,
                "p5_max_drawdown_pct": 0.0,
                "p50_max_drawdown_pct": 0.0,
                "p95_max_drawdown_pct": 0.0,
                "ruin_probability_pct": 0.0,
            }

        max_drawdowns = []
        arr = np.array(trade_returns, dtype=float)

        for _ in range(self.config.monte_carlo_runs):
            shuffled = self.rng.permutation(arr)
            equity = np.cumprod(1.0 + shuffled)
            running_peak = np.maximum.accumulate(equity)
            drawdown = equity / running_peak - 1.0
            max_drawdowns.append(float(drawdown.min()))

        max_dd_arr = np.array(max_drawdowns)
        final_return = float(np.prod(1.0 + arr) - 1.0)
        ruin_prob = float(np.mean(max_dd_arr <= -0.30) * 100.0)

        return {
            "runs": self.config.monte_carlo_runs,
            "final_return_pct": round(final_return * 100.0, 2),
            "p5_max_drawdown_pct": round(float(np.percentile(max_dd_arr, 5) * 100.0), 2),
            "p50_max_drawdown_pct": round(float(np.percentile(max_dd_arr, 50) * 100.0), 2),
            "p95_max_drawdown_pct": round(float(np.percentile(max_dd_arr, 95) * 100.0), 2),
            "ruin_probability_pct": round(ruin_prob, 2),
        }

    def sensitivity_analysis(self, full_df: pd.DataFrame) -> dict[str, Any]:
        base = {
            "allocation_bull": self.config.allocation_bull,
            "allocation_neutral": self.config.allocation_neutral,
            "allocation_defensive": self.config.allocation_defensive,
        }

        factors = [1.0 - self.config.sensitivity_range, 1.0, 1.0 + self.config.sensitivity_range]
        rows: list[dict[str, Any]] = []

        for param in base:
            for factor in factors:
                test_alloc = base.copy()
                test_alloc[param] = float(np.clip(base[param] * factor, 0.0, 1.0))
                strategy_returns = self._strategy_returns_from_regime(full_df, test_alloc)
                metrics = self._compute_metrics(strategy_returns)
                rows.append(
                    {
                        "parameter": param,
                        "factor": round(float(factor), 2),
                        "value": round(float(test_alloc[param]), 4),
                        "metrics": asdict(metrics),
                    }
                )

        return {
            "range_pct": round(self.config.sensitivity_range * 100.0, 1),
            "results": rows,
        }

    def stress_tests(self) -> dict[str, Any]:
        periods = {
            "2020_crash": ("2020-02-15", "2020-05-31"),
            "2022_bear_market": ("2022-01-01", "2022-12-31"),
        }

        out: dict[str, Any] = {}
        for name, (start, end) in periods.items():
            try:
                df = self._build_regime_return_frame(start=start, end=end, retrain=True)
                metrics = self._compute_metrics(df["strategy_return"])
                out[name] = {
                    "start": start,
                    "end": end,
                    "observations": int(len(df)),
                    "metrics": asdict(metrics),
                }
            except Exception as exc:
                out[name] = {
                    "start": start,
                    "end": end,
                    "error": str(exc),
                }
        return out

    def _build_fold_frame(
        self,
        start: pd.Timestamp,
        end: pd.Timestamp,
        ins_end: pd.Timestamp,
        oos_start: pd.Timestamp,
    ) -> pd.DataFrame:
        market_data = self.regime_engine.fetch_market_data(str(start.date()), str((end + pd.Timedelta(days=1)).date()))
        features = self.regime_engine.build_feature_matrix(market_data)

        train_mask = features.index <= ins_end
        oos_mask = features.index >= oos_start
        train_features = features.loc[train_mask]
        oos_features = features.loc[oos_mask]

        if len(train_features) < 40 or oos_features.empty:
            return pd.DataFrame()

        self.regime_engine.train(train_features)
        pred = self.regime_engine.predict(oos_features, apply_stability_filter=True)

        asset_returns = self._fetch_trade_returns(self.config.trade_symbol, oos_features.index.min(), oos_features.index.max())
        merged = pred.join(asset_returns, how="inner")
        if merged.empty:
            return pd.DataFrame()

        merged["strategy_return"] = self._strategy_returns_from_regime(merged)
        return merged[["regime", "asset_return", "strategy_return"]]

    def _build_regime_return_frame(self, start: str, end: str | None, retrain: bool) -> pd.DataFrame:
        labels = self.regime_engine.run_pipeline(start=start, end=end, retrain=retrain, persist_model=True)
        labels = labels.set_index(pd.to_datetime(labels["date"]))

        asset_returns = self._fetch_trade_returns(
            self.config.trade_symbol,
            labels.index.min(),
            labels.index.max(),
        )
        merged = labels.join(asset_returns, how="inner")
        if merged.empty:
            raise RuntimeError("No aligned rows between regime labels and trade symbol returns")

        merged["strategy_return"] = self._strategy_returns_from_regime(merged)
        return merged

    def _fetch_trade_returns(self, symbol: str, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
        df = yf.download(
            symbol,
            start=str(start.date()),
            end=str((end + pd.Timedelta(days=1)).date()),
            interval="1d",
            auto_adjust=False,
            progress=False,
        )
        if df is None or df.empty:
            raise RuntimeError(f"No market data for traded symbol {symbol}")

        if isinstance(df.columns, pd.MultiIndex):
            df.columns = [c[0] for c in df.columns]

        close = df["Close"].astype(float)
        returns = close.pct_change().replace([np.inf, -np.inf], np.nan).dropna()
        out = pd.DataFrame(index=returns.index)
        out["asset_return"] = returns
        return out

    def _strategy_returns_from_regime(
        self,
        df: pd.DataFrame,
        allocation_overrides: dict[str, float] | None = None,
    ) -> pd.Series:
        alloc = {
            "bull": self.config.allocation_bull,
            "neutral": self.config.allocation_neutral,
            "defensive": self.config.allocation_defensive,
        }
        if allocation_overrides:
            alloc["bull"] = allocation_overrides.get("allocation_bull", alloc["bull"])
            alloc["neutral"] = allocation_overrides.get("allocation_neutral", alloc["neutral"])
            alloc["defensive"] = allocation_overrides.get("allocation_defensive", alloc["defensive"])

        regime_to_alloc = {
            "Bull Run": alloc["bull"],
            "Neutral": alloc["neutral"],
            "Bear Market": alloc["defensive"],
            "High Vol Crash": alloc["defensive"],
        }

        exposure = df["regime"].map(regime_to_alloc).fillna(alloc["neutral"]).astype(float)
        shifted_exposure = exposure.shift(1).fillna(alloc["defensive"])
        return shifted_exposure * df["asset_return"].astype(float)

    @staticmethod
    def _compute_metrics(strategy_returns: pd.Series) -> BacktestMetrics:
        if strategy_returns.empty:
            return BacktestMetrics(0.0, 0.0, 0.0, 0.0, 0.0)

        r = strategy_returns.dropna().astype(float)
        if r.empty:
            return BacktestMetrics(0.0, 0.0, 0.0, 0.0, 0.0)

        mean_ret = float(r.mean())
        std_ret = float(r.std(ddof=0))
        sharpe = (mean_ret / std_ret * np.sqrt(252.0)) if std_ret > 0 else 0.0

        equity = (1.0 + r).cumprod()
        running_peak = equity.cummax()
        drawdown = equity / running_peak - 1.0
        max_drawdown = float(drawdown.min() * 100.0)

        wins = r[r > 0]
        losses = r[r < 0]
        win_rate = float((len(wins) / len(r)) * 100.0) if len(r) > 0 else 0.0
        gross_profit = float(wins.sum())
        gross_loss = float(losses.sum())
        profit_factor = (gross_profit / abs(gross_loss)) if gross_loss < 0 else float("inf")

        total_return = float((equity.iloc[-1] - 1.0) * 100.0)

        return BacktestMetrics(
            sharpe_ratio=round(sharpe, 4),
            max_drawdown_pct=round(max_drawdown, 2),
            win_rate_pct=round(win_rate, 2),
            profit_factor=round(float(profit_factor), 4) if np.isfinite(profit_factor) else 9999.0,
            total_return_pct=round(total_return, 2),
        )

    def _save_report(self, report: dict[str, Any]) -> None:
        out_dir = self.base_dir / self.config.report_dir
        out_dir.mkdir(parents=True, exist_ok=True)

        report_path = out_dir / "backtesting_report.json"
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

        # Save compact fold metrics table for fast inspection.
        folds = report.get("walk_forward", {}).get("folds", [])
        if folds:
            rows = []
            for fold in folds:
                row = {
                    "in_sample_start": fold.get("in_sample_start"),
                    "in_sample_end": fold.get("in_sample_end"),
                    "out_sample_start": fold.get("out_sample_start"),
                    "out_sample_end": fold.get("out_sample_end"),
                    "observations": fold.get("observations"),
                }
                row.update(fold.get("metrics", {}))
                rows.append(row)

            pd.DataFrame(rows).to_csv(out_dir / "walk_forward_folds.csv", index=False)

        LOGGER.info("Backtesting report saved to %s", report_path)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run walk-forward and robustness backtesting layer")
    parser.add_argument("--start", default="2018-01-01", help="Start date YYYY-MM-DD")
    parser.add_argument("--end", default=None, help="End date YYYY-MM-DD")
    parser.add_argument("--symbol", default="BTC-USD", help="Traded symbol for return simulation")
    return parser.parse_args()


def main() -> None:
    args = _parse_args()
    config = BacktestingConfig(trade_symbol=args.symbol)
    layer = BacktestingLayer(config=config)
    report = layer.run(start=args.start, end=args.end)

    wf = report["walk_forward"]
    print("Backtesting complete")
    print(f"Walk-forward folds: {wf['fold_count']}")
    print(f"Walk-forward Sharpe: {wf['metrics']['sharpe_ratio']}")
    print(f"Walk-forward Max DD: {wf['metrics']['max_drawdown_pct']}%")


if __name__ == "__main__":
    main()
