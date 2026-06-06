from __future__ import annotations

import argparse
import contextlib
import io
import logging
import pickle
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import yfinance as yf
from sklearn.mixture import GaussianMixture
from sklearn.preprocessing import StandardScaler

try:
    from hmmlearn.hmm import GMMHMM  # type: ignore

    HMMLEARN_AVAILABLE = True
except Exception:
    GMMHMM = None  # type: ignore
    HMMLEARN_AVAILABLE = False


LOGGER = logging.getLogger("regime_detection")


def _setup_logging(log_file: str = "trading_bot.log") -> None:
    """Attach a file handler once so this module logs to the common bot log."""
    if any(isinstance(h, logging.FileHandler) and h.baseFilename.endswith(log_file) for h in LOGGER.handlers):
        return
    LOGGER.setLevel(logging.INFO)
    handler = logging.FileHandler(log_file, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(name)s | %(message)s"))
    LOGGER.addHandler(handler)


@dataclass
class RegimeDetectionConfig:
    symbols: tuple[str, ...] = ("SPY", "BTC-USD", "GLD")
    n_states: int = 4
    n_mix: int = 2
    lookback_vol_days: int = 20
    atr_period: int = 14
    min_stable_days: int = 3
    random_state: int = 42
    n_iter: int = 300
    model_path: str = "models/regime_hmm.pkl"


class _ApproximateGMMHMM:
    """
    Fallback for environments where hmmlearn cannot be installed.

    Uses GaussianMixture emissions plus an estimated transition matrix, then
    applies forward smoothing to produce HMM-like state probabilities.
    """

    def __init__(self, n_components: int, random_state: int = 42, n_iter: int = 300) -> None:
        self.n_components = n_components
        self.random_state = random_state
        self.n_iter = n_iter
        self.gmm = GaussianMixture(
            n_components=n_components,
            covariance_type="diag",
            max_iter=n_iter,
            random_state=random_state,
            reg_covar=1e-6,
        )
        self.transmat_: np.ndarray | None = None

    def fit(self, X: np.ndarray) -> "_ApproximateGMMHMM":
        self.gmm.fit(X)
        states = self.gmm.predict(X)
        counts = np.ones((self.n_components, self.n_components), dtype=float)
        for i in range(1, len(states)):
            counts[int(states[i - 1]), int(states[i])] += 1.0
        self.transmat_ = counts / counts.sum(axis=1, keepdims=True)
        return self

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        emission = self.gmm.predict_proba(X)
        if self.transmat_ is None:
            return emission

        smoothed = np.zeros_like(emission)
        smoothed[0] = emission[0]
        smoothed[0] = smoothed[0] / np.sum(smoothed[0])

        for i in range(1, len(emission)):
            prior = smoothed[i - 1] @ self.transmat_
            post = emission[i] * prior
            denom = np.sum(post)
            if denom <= 0:
                smoothed[i] = emission[i]
            else:
                smoothed[i] = post / denom

        return smoothed

    def predict(self, X: np.ndarray) -> np.ndarray:
        return np.argmax(self.predict_proba(X), axis=1)


class RegimeDetectionEngine:
    """
    HMM-driven regime detector using Yahoo Finance OHLCV data.

    Regimes:
      - High Vol Crash
      - Bear Market
      - Neutral
      - Bull Run
    """

    def __init__(self, config: RegimeDetectionConfig | None = None) -> None:
        _setup_logging()
        self.config = config or RegimeDetectionConfig()
        self.base_dir = Path(__file__).resolve().parent
        self.cache_dir = self.base_dir / "data" / "regime_cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.model: Any = None
        self.scaler = StandardScaler()
        self.feature_columns: list[str] = []
        self.state_to_regime: dict[int, str] = {}

    def _resolve_path(self, path: str | Path) -> Path:
        p = Path(path)
        if p.is_absolute():
            return p
        return self.base_dir / p

    def _cache_file_for_symbol(self, symbol: str) -> Path:
        safe = symbol.replace("-", "_").replace("/", "_")
        return self.cache_dir / f"{safe}.csv"

    def _normalize_ohlcv(self, df: pd.DataFrame, symbol: str) -> pd.DataFrame:
        if df is None or df.empty:
            raise RuntimeError(f"No Yahoo data returned for {symbol}")

        if isinstance(df.columns, pd.MultiIndex):
            df.columns = [c[0] for c in df.columns]

        required = {"Open", "High", "Low", "Close", "Volume"}
        if not required.issubset(set(df.columns)):
            raise RuntimeError(f"Missing expected OHLCV columns for {symbol}. Got: {list(df.columns)}")

        normalized = df[["Open", "High", "Low", "Close", "Volume"]].copy()
        normalized = normalized.replace([np.inf, -np.inf], np.nan).dropna()
        return normalized

    def _save_symbol_cache(self, symbol: str, df: pd.DataFrame) -> None:
        cache_file = self._cache_file_for_symbol(symbol)
        try:
            df.to_csv(cache_file)
        except Exception as exc:
            LOGGER.warning("Could not write cache for %s: %s", symbol, exc)

    def _load_symbol_cache(self, symbol: str) -> pd.DataFrame | None:
        cache_file = self._cache_file_for_symbol(symbol)
        if not cache_file.exists():
            return None
        try:
            cached = pd.read_csv(cache_file, index_col=0, parse_dates=True)
            return self._normalize_ohlcv(cached, symbol)
        except Exception as exc:
            LOGGER.warning("Could not read cache for %s: %s", symbol, exc)
            return None

    def fetch_market_data(self, start: str, end: str | None = None) -> dict[str, pd.DataFrame]:
        """Download OHLCV daily bars from Yahoo Finance for configured symbols."""
        data: dict[str, pd.DataFrame] = {}
        for symbol in self.config.symbols:
            LOGGER.info("Downloading Yahoo data for %s", symbol)
            download_error: str | None = None
            try:
                # yfinance kan skrive warnings/failed-download direkte til stderr.
                # Vi fanger det her og håndterer feil via eksisterende fallback/cache-logikk.
                with contextlib.redirect_stderr(io.StringIO()):
                    df = yf.download(
                        symbol,
                        start=start,
                        end=end,
                        interval="1d",
                        auto_adjust=False,
                        progress=False,
                    )
            except Exception as exc:
                df = None
                download_error = str(exc)

            if df is not None and not df.empty:
                try:
                    normalized = self._normalize_ohlcv(df, symbol)
                    data[symbol] = normalized
                    self._save_symbol_cache(symbol, normalized)
                    continue
                except Exception as exc:
                    download_error = str(exc)

            cached = self._load_symbol_cache(symbol)
            if cached is not None and not cached.empty:
                LOGGER.warning(
                    "Yahoo data unavailable for %s (%s). Using cached series with %d rows.",
                    symbol,
                    download_error or "empty response",
                    len(cached),
                )
                data[symbol] = cached
                continue

            LOGGER.warning(
                "Yahoo data unavailable for %s (%s) and no cache found. Skipping symbol for this run.",
                symbol,
                download_error or "empty response",
            )

        if not data:
            raise RuntimeError("Yahoo download failed for all symbols and no cache is available")

        return data

    def build_feature_matrix(self, market_data: dict[str, pd.DataFrame]) -> pd.DataFrame:
        """Build multi-asset feature matrix with returns, realized vol, ATR and volume signal."""
        feature_frames: list[pd.DataFrame] = []

        for symbol, df in market_data.items():
            prefix = symbol.replace("-", "_")
            f = self._symbol_features(df, prefix)
            feature_frames.append(f)

        merged = pd.concat(feature_frames, axis=1, join="inner")
        merged = merged.replace([np.inf, -np.inf], np.nan).dropna().copy()

        if merged.empty:
            raise RuntimeError("Feature matrix is empty after alignment and NaN filtering")

        self.feature_columns = list(merged.columns)
        return merged

    def train(self, features: pd.DataFrame) -> None:
        """Fit scaler + GMMHMM model and infer state->regime mapping."""
        if features.empty:
            raise ValueError("Cannot train with empty feature matrix")

        # Hold feature-set synced with current training data (important after fallback/retrain).
        self.feature_columns = list(features.columns)
        X = self.scaler.fit_transform(features.values)

        if HMMLEARN_AVAILABLE:
            self.model = GMMHMM(
                n_components=self.config.n_states,
                n_mix=self.config.n_mix,
                covariance_type="diag",
                n_iter=self.config.n_iter,
                random_state=self.config.random_state,
                min_covar=1e-4,
                verbose=False,
            )
            LOGGER.info("Using hmmlearn GMMHMM")
        else:
            self.model = _ApproximateGMMHMM(
                n_components=self.config.n_states,
                random_state=self.config.random_state,
                n_iter=self.config.n_iter,
            )
            LOGGER.warning("hmmlearn unavailable; using approximate GaussianMixture+Markov fallback")

        self.model.fit(X)

        hidden_states = self.model.predict(X)
        self.state_to_regime = self._infer_state_regimes(features, hidden_states)
        LOGGER.info("HMM trained. State mapping: %s", self.state_to_regime)

    def predict(self, features: pd.DataFrame, apply_stability_filter: bool = True) -> pd.DataFrame:
        """Predict regime labels and confidence for each row in features."""
        if self.model is None:
            raise RuntimeError("Model not loaded or trained")
        if not self.feature_columns:
            raise RuntimeError("Feature columns are not set")

        missing = [c for c in self.feature_columns if c not in features.columns]
        if missing:
            raise RuntimeError(f"Missing feature columns at prediction time: {missing}")

        X = self.scaler.transform(features[self.feature_columns].values)
        hidden_states = self.model.predict(X)
        probs = self.model.predict_proba(X)

        raw_labels = [self.state_to_regime.get(int(s), "Neutral") for s in hidden_states]
        confidences = [float(np.max(p) * 100.0) for p in probs]

        result = pd.DataFrame(
            {
                "regime_raw": raw_labels,
                "confidence_pct": np.round(confidences, 2),
                "hidden_state": hidden_states,
            },
            index=features.index,
        )

        if apply_stability_filter:
            result["regime"] = self._apply_stability_filter(raw_labels, self.config.min_stable_days)
        else:
            result["regime"] = result["regime_raw"]

        return result

    def run_pipeline(
        self,
        start: str,
        end: str | None = None,
        retrain: bool = False,
        persist_model: bool = True,
    ) -> pd.DataFrame:
        """End-to-end helper: fetch data, build features, train/load model, predict regimes."""
        market = self.fetch_market_data(start=start, end=end)
        features = self.build_feature_matrix(market)
        model_path = self._resolve_path(self.config.model_path)

        if retrain or not model_path.exists():
            self.train(features)
            if persist_model:
                self.save_model(model_path)
        else:
            try:
                self.load_model(model_path)
            except Exception as exc:
                LOGGER.warning("Model load failed (%s). Retraining on fresh features.", exc)
                self.train(features)
                if persist_model:
                    self.save_model(model_path)

        try:
            result = self.predict(features, apply_stability_filter=True)
        except Exception as exc:
            LOGGER.warning("Prediction failed (%s). Retraining model with current feature set.", exc)
            self.train(features)
            if persist_model:
                self.save_model(model_path)
            result = self.predict(features, apply_stability_filter=True)
        out = result.copy()
        out["date"] = out.index
        return out[["date", "regime", "regime_raw", "confidence_pct", "hidden_state"]]

    def save_model(self, path: str | Path) -> None:
        """Persist model/scaler/metadata to disk for reuse between runs."""
        if self.model is None:
            raise RuntimeError("Cannot save model before training")

        target = self._resolve_path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, Any] = {
            "config": self.config,
            "model": self.model,
            "scaler": self.scaler,
            "feature_columns": self.feature_columns,
            "state_to_regime": self.state_to_regime,
        }
        with target.open("wb") as f:
            pickle.dump(payload, f)
        LOGGER.info("Saved regime model to %s", target)

    def load_model(self, path: str | Path) -> None:
        """Load model/scaler/metadata from disk."""
        source = self._resolve_path(path)
        if not source.exists():
            raise FileNotFoundError(f"Model file not found: {source}")

        with source.open("rb") as f:
            payload = pickle.load(f)

        self.model = payload["model"]
        self.scaler = payload["scaler"]
        self.feature_columns = payload["feature_columns"]
        self.state_to_regime = payload["state_to_regime"]
        LOGGER.info("Loaded regime model from %s", source)

    def latest_regime(self, prediction_df: pd.DataFrame) -> dict[str, Any]:
        """Return latest row as a plain dict for easy integration with other modules."""
        if prediction_df.empty:
            raise ValueError("Prediction dataframe is empty")

        row = prediction_df.iloc[-1]
        return {
            "date": str(row["date"]),
            "regime": str(row["regime"]),
            "regime_raw": str(row["regime_raw"]),
            "confidence_pct": float(row["confidence_pct"]),
            "hidden_state": int(row["hidden_state"]),
        }

    def _symbol_features(self, df: pd.DataFrame, prefix: str) -> pd.DataFrame:
        close = df["Close"].astype(float)
        high = df["High"].astype(float)
        low = df["Low"].astype(float)
        volume = df["Volume"].astype(float)

        log_ret = np.log(close / close.shift(1))
        rv20 = log_ret.rolling(self.config.lookback_vol_days).std() * np.sqrt(252.0)

        prev_close = close.shift(1)
        tr = pd.concat(
            [
                (high - low),
                (high - prev_close).abs(),
                (low - prev_close).abs(),
            ],
            axis=1,
        ).max(axis=1)
        atr = tr.rolling(self.config.atr_period).mean()
        atr_pct = atr / close

        vol_log = np.log1p(volume)
        vol_mean = vol_log.rolling(self.config.lookback_vol_days).mean()
        vol_std = vol_log.rolling(self.config.lookback_vol_days).std()
        vol_z = (vol_log - vol_mean) / vol_std.replace(0, np.nan)

        feat = pd.DataFrame(index=df.index)
        feat[f"{prefix}_log_ret"] = log_ret
        feat[f"{prefix}_rv20"] = rv20
        feat[f"{prefix}_atr_pct"] = atr_pct
        feat[f"{prefix}_vol_z"] = vol_z
        return feat

    def _infer_state_regimes(self, features: pd.DataFrame, states: np.ndarray) -> dict[int, str]:
        """
        Map HMM state IDs to semantic labels using average return/vol profile.
        """
        if len(states) != len(features):
            raise ValueError("State vector length does not match features")

        tmp = features.copy()
        tmp["__state"] = states

        ret_cols = [c for c in features.columns if c.endswith("_log_ret")]
        vol_cols = [c for c in features.columns if c.endswith("_rv20")]

        # Build robust per-state metrics manually to stay stable across pandas versions.
        rows = []
        for state in sorted(set(states.tolist())):
            subset = tmp[tmp["__state"] == state]
            rows.append(
                {
                    "state": int(state),
                    "mean_ret": float(subset[ret_cols].mean().mean()),
                    "mean_vol": float(subset[vol_cols].mean().mean()),
                }
            )
        state_df = pd.DataFrame(rows)

        remaining = set(state_df["state"].tolist())
        mapping: dict[int, str] = {}

        crash_state = int(state_df.sort_values(["mean_vol", "mean_ret"], ascending=[False, True]).iloc[0]["state"])
        mapping[crash_state] = "High Vol Crash"
        remaining.discard(crash_state)

        if remaining:
            rem_df = state_df[state_df["state"].isin(remaining)]
            bull_state = int(rem_df.sort_values("mean_ret", ascending=False).iloc[0]["state"])
            mapping[bull_state] = "Bull Run"
            remaining.discard(bull_state)

        if remaining:
            rem_df = state_df[state_df["state"].isin(remaining)]
            bear_state = int(rem_df.sort_values("mean_ret", ascending=True).iloc[0]["state"])
            mapping[bear_state] = "Bear Market"
            remaining.discard(bear_state)

        for state in remaining:
            mapping[int(state)] = "Neutral"

        return mapping

    @staticmethod
    def _apply_stability_filter(labels: list[str], min_days: int) -> list[str]:
        """
        Require the same new label for min_days observations before switching from current regime.
        """
        if not labels:
            return []

        stable = [labels[0]]
        current = labels[0]
        pending_label = None
        pending_count = 0

        for candidate in labels[1:]:
            if candidate == current:
                pending_label = None
                pending_count = 0
                stable.append(current)
                continue

            if pending_label != candidate:
                pending_label = candidate
                pending_count = 1
            else:
                pending_count += 1

            if pending_count >= min_days:
                current = candidate
                pending_label = None
                pending_count = 0

            stable.append(current)

        return stable


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run HMM regime detection for SPY/BTC-USD/GLD")
    parser.add_argument("--start", default="2018-01-01", help="Start date (YYYY-MM-DD)")
    parser.add_argument("--end", default=None, help="End date (YYYY-MM-DD)")
    parser.add_argument("--retrain", action="store_true", help="Force model retraining")
    parser.add_argument("--out", default="logs/regime_labels.csv", help="CSV output path")
    return parser.parse_args()


def main() -> None:
    args = _parse_args()
    engine = RegimeDetectionEngine()

    try:
        result = engine.run_pipeline(start=args.start, end=args.end, retrain=args.retrain, persist_model=True)
    except Exception as exc:
        LOGGER.exception("Regime pipeline failed: %s", exc)
        raise

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    result.to_csv(out_path, index=False)

    latest = engine.latest_regime(result)
    print(f"Saved: {out_path}")
    print(
        "Latest regime: "
        f"{latest['regime']} "
        f"(raw={latest['regime_raw']}, conf={latest['confidence_pct']:.1f}%, state={latest['hidden_state']})"
    )


if __name__ == "__main__":
    main()
