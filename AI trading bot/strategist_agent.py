"""
strategist_agent.py – Markedsstrateg & Økonom (Agent 6)

Analyserer markedsstruktur og microstructure i sanntid:
  - Wyckoff-regime: accumulation / markup / distribution / markdown
  - Order book imbalanse (kjøpsmur / salgsmur) via Bybit API
  - Volum-anomalier og surge-deteksjon
    - Multi-timeframe alignment (4h + 1h)
  - Edge-deteksjon: momentum, reversal, breakout, liquidity_hunt
  - Risikokalibrator: dynamisk risiko-score 1-10
  - Optimal leverage og taktikk basert på samlet bilde

Oppdaterer state.strategy hvert 60. sekund.
Resultatet brukes av coordinator og supervisor for posisjonssizing.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import NamedTuple

import requests

sys.path.insert(0, str(Path(__file__).parent.parent))
from state import SharedState

INTERVAL_SECONDS = 60
REQUEST_TIMEOUT = 8
BYBIT_URL = "https://api.bybit.com"


# ──────────────────────────────────────────────────────── helpers

def _klines(symbol: str, interval: str, limit: int = 50) -> list[dict]:
    """Henter OHLCV-data fra Bybit. Returnerer liste av dicts (nyeste sist)."""
    try:
        resp = requests.get(
            f"{BYBIT_URL}/v5/market/kline",
            params={"category": "linear", "symbol": symbol, "interval": interval, "limit": limit},
            timeout=REQUEST_TIMEOUT,
        )
        data = resp.json()
        raw = data.get("result", {}).get("list", [])
        # API returnerer [time_ms, open, high, low, close, volume], nyeste først
        candles = [
            {
                "t": int(k[0]),
                "o": float(k[1]),
                "h": float(k[2]),
                "l": float(k[3]),
                "c": float(k[4]),
                "v": float(k[5]),
            }
            for k in raw
        ]
        return list(reversed(candles))  # Eldste først
    except Exception:
        return []


def _orderbook(symbol: str, depth: int = 50) -> dict:
    """Henter orderboka fra Bybit. Returnerer rådata."""
    try:
        resp = requests.get(
            f"{BYBIT_URL}/v5/market/orderbook",
            params={"category": "linear", "symbol": symbol, "limit": depth},
            timeout=REQUEST_TIMEOUT,
        )
        return resp.json().get("result", {})
    except Exception:
        return {}


# ──────────────────────────────────────────────────── analyse-klasser

class RegimeAnalyzer:
    """
    Wyckoff-inspirert regime-deteksjon.
    Bruker pris vs VWMA, ATR og Higher Highs/Lower Lows for å klassifisere fasen.
    """

    def analyze(self, candles_15m: list[dict], state: SharedState) -> tuple[str, str]:
        """
        Returnerer (regime, reason).
        regime: accumulation | markup | distribution | markdown | ranging
        """
        market = state.market
        price = state.price
        vwma55 = market.vwma55
        adx = market.adx
        atr = market.atr or price * 0.02
        supertrend = market.supertrend

        if not candles_15m or price == 0:
            return "unknown", "Mangler data"

        # Higher High / Lower Low analyse (siste 10 candles)
        lows = [c["l"] for c in candles_15m[-10:]]
        highs = [c["h"] for c in candles_15m[-10:]]
        hh = highs[-1] > max(highs[:-1]) if len(highs) > 1 else False
        ll = lows[-1] < min(lows[:-1]) if len(lows) > 1 else False
        hl = lows[-1] > lows[-2] if len(lows) > 1 else False
        lh = highs[-1] < highs[-2] if len(highs) > 1 else False

        above_vwma = price > vwma55 if vwma55 > 0 else None

        # Regim-logikk
        if adx > 28 and supertrend == "UP" and above_vwma and (hh or hl):
            return "markup", f"ADX={adx:.0f} ST=UP HH={hh} HL={hl} → Markup-fase"

        if adx > 28 and supertrend == "DOWN" and not above_vwma and (ll or lh):
            return "markdown", f"ADX={adx:.0f} ST=DOWN LL={ll} LH={lh} → Markdown-fase"

        if adx < 20 and above_vwma:
            return "accumulation", f"ADX={adx:.0f} lav, pris over VWMA → Akkumulering"

        if adx < 20 and not above_vwma:
            return "distribution", f"ADX={adx:.0f} lav, pris under VWMA → Distribusjon"

        return "ranging", f"ADX={adx:.0f} – sidelengs marked"


class OrderBookAnalyzer:
    """
    Analyserer orderboka for kjøps-/salgsmurer og imbalanse.
    Identifiserer store nivåer som markedet respekterer.
    """

    def analyze(self, ob: dict, price: float) -> tuple[str, str, list[str]]:
        """
        Returnerer (imbalance, wall_side, notes).
        imbalance: BUY_HEAVY | SELL_HEAVY | NEUTRAL
        wall_side: BUY_WALL | SELL_WALL | NONE
        """
        bids = ob.get("b", [])  # [[price, qty], ...]
        asks = ob.get("a", [])
        notes = []

        if not bids or not asks or price == 0:
            return "NEUTRAL", "NONE", notes

        # Total volum i topp 25 nivåer
        bid_vol = sum(float(b[1]) for b in bids[:25])
        ask_vol = sum(float(a[1]) for a in asks[:25])
        total = bid_vol + ask_vol
        if total == 0:
            return "NEUTRAL", "NONE", notes

        bid_pct = bid_vol / total
        ask_pct = ask_vol / total

        imbalance = "NEUTRAL"
        if bid_pct > 0.62:
            imbalance = "BUY_HEAVY"
            notes.append(f"OB: {bid_pct*100:.0f}% kjøpsside")
        elif ask_pct > 0.62:
            imbalance = "SELL_HEAVY"
            notes.append(f"OB: {ask_pct*100:.0f}% salgsside")

        # Stor mur (>4x gjennomsnitt på et nivå)
        avg_bid_size = bid_vol / max(len(bids[:25]), 1)
        avg_ask_size = ask_vol / max(len(asks[:25]), 1)

        wall_side = "NONE"
        for b in bids[:10]:
            if float(b[1]) > avg_bid_size * 4:
                wall_side = "BUY_WALL"
                notes.append(f"Stor kjøpsmur @ ${float(b[0]):.0f}")
                break
        for a in asks[:10]:
            if float(a[1]) > avg_ask_size * 4:
                wall_side = "SELL_WALL"
                notes.append(f"Stor salgsmur @ ${float(a[0]):.0f}")
                break

        return imbalance, wall_side, notes


class VolumeAnalyzer:
    """Oppdager volum-anomalier: surge, dry-up, divergens."""

    def analyze(self, candles: list[dict]) -> tuple[bool, str, str]:
        """
        Returnerer (surge, direction, reason).
        surge: True om siste candle har >2x gjennomsnittsvolum
        direction: UP | DOWN | FLAT
        """
        if len(candles) < 10:
            return False, "FLAT", "Ikke nok candles"

        volumes = [c["v"] for c in candles[-20:]]
        avg_vol = sum(volumes[:-1]) / max(len(volumes) - 1, 1)
        last_vol = volumes[-1]
        last_candle = candles[-1]
        bullish_candle = last_candle["c"] > last_candle["o"]

        surge = last_vol > avg_vol * 2.0
        direction = "UP" if bullish_candle else "DOWN"

        if surge:
            reason = f"Volum-surge {last_vol/avg_vol:.1f}x snitt → {'Kjøp' if bullish_candle else 'Salg'}press"
        else:
            reason = f"Normalt volum ({last_vol/avg_vol:.1f}x snitt)"

        return surge, direction if surge else "FLAT", reason


class MTFAnalyzer:
    """Multi-timeframe: sjekker om 4h og 1h peker i samme retning."""

    def analyze(self, candles_4h: list[dict], candles_1h: list[dict]) -> tuple[bool, str]:
        """Returnerer (aligned, reason)."""
        if len(candles_4h) < 5 or len(candles_1h) < 5:
            return False, "Ikke nok data"

        # Enkel EMA-diff for å bestemme bias per TF
        def _ema(data: list[float], period: int) -> float:
            k = 2 / (period + 1)
            e = data[0]
            for v in data[1:]:
                e = v * k + e * (1 - k)
            return e

        closes_4h = [c["c"] for c in candles_4h]
        closes_1h = [c["c"] for c in candles_1h]

        ema9_4h = _ema(closes_4h, 9)
        ema21_4h = _ema(closes_4h, 21)
        ema9_1h = _ema(closes_1h, 9)
        ema21_1h = _ema(closes_1h, 21)

        bull_4h = ema9_4h > ema21_4h
        bull_1h = ema9_1h > ema21_1h

        aligned = bull_4h == bull_1h
        reason = f"4h={'BULL' if bull_4h else 'BEAR'} 1h={'BULL' if bull_1h else 'BEAR'} → {'Aligned' if aligned else 'Divergent'}"
        return aligned, reason


class EdgeDetector:
    """
    Klassifiserer handelsmuligheten:
      momentum  – sterk trend med volum
      breakout  – BB squeeze brutt med volum
      reversal  – RSI-ekstrem med volum-surge mot trend
      liquidity_hunt – pris drar mot stor mur, snur
      none      – ingen klar edge
    """

    def detect(
        self,
        regime: str,
        volume_surge: bool,
        vol_dir: str,
        ob_imbalance: str,
        wall_side: str,
        state: SharedState,
    ) -> tuple[str, str, str]:
        """Returnerer (edge, tactic, reason)."""
        market = state.market
        ind = state.indicator
        price = state.price

        # Breakout fra BB-squeeze
        if market.bb_squeeze is False and market.bb_width > 0:
            prev_squeeze = getattr(state, "_prev_squeeze", False)
            if prev_squeeze:
                if regime in ("markup", "accumulation"):
                    return "breakout", "LONG", f"BB-utbrudd oppover, ATR={market.atr:.0f}"
                else:
                    return "breakout", "SHORT", f"BB-utbrudd nedover, ATR={market.atr:.0f}"
        state._prev_squeeze = market.bb_squeeze

        # Momentum – sterk trend + volum bekrefter
        if regime == "markup" and volume_surge and vol_dir == "UP":
            return "momentum", "LONG", "Markup + volum-surge oppover"
        if regime == "markdown" and volume_surge and vol_dir == "DOWN":
            return "momentum", "SHORT", "Markdown + volum-surge nedover"

        # Reversal – RSI-ekstrem + volum mot trend
        if ind.rsi < 22 and volume_surge and vol_dir == "UP":
            return "reversal", "LONG", f"Ekstremt oversold RSI={ind.rsi:.0f} + kjøpsvolum"
        if ind.rsi > 78 and volume_surge and vol_dir == "DOWN":
            return "reversal", "SHORT", f"Ekstremt overbought RSI={ind.rsi:.0f} + salgsvolum"

        # VWAP Rubberband (Gummistrikk-effekt / Mean Reversion)
        # PER KOMPIS 1: Deaktivert inntil N=50 kvantitativ edge er bevist.
        vwap_rubberband_enabled = False
        vwap = getattr(ind, "vwap", 0.0)
        if vwap_rubberband_enabled and vwap > 0 and price > 0:
            dev_pct = (price - vwap) / vwap
            if dev_pct < -0.018 and ob_imbalance == "BUY_HEAVY":
                return "vwap_reversion", "LONG", f"Pris {-dev_pct*100:.2f}% under VWAP + Kjøpspress → Gummistrikk LONG"
            if dev_pct > 0.018 and ob_imbalance == "SELL_HEAVY":
                return "vwap_reversion", "SHORT", f"Pris {dev_pct*100:.2f}% over VWAP + Salgspress → Gummistrikk SHORT"

        # Liquidity hunt (stor mur + OB imbalanse mot muren)
        if wall_side == "SELL_WALL" and ob_imbalance == "BUY_HEAVY":
            return "liquidity_hunt", "LONG", "Kjøpsimbalanse mot salgsmur – mulig squeeze oppover"
        if wall_side == "BUY_WALL" and ob_imbalance == "SELL_HEAVY":
            return "liquidity_hunt", "SHORT", "Salgsimbalanse mot kjøpsmur – mulig squeeze nedover"

        # Regime-basert standard
        if regime in ("markup", "accumulation"):
            return "none", "LONG", f"Regime={regime}, ingen spesiell edge"
        if regime in ("markdown", "distribution"):
            return "none", "SHORT", f"Regime={regime}, ingen spesiell edge"

        return "none", "WAIT", "Ingen klar edge oppdaget"


class RiskCalibrator:
    """
    Beregner en risiko-score 1-10.
    1 = svært lav risiko (ideell for store posisjoner)
    10 = ekstremt høy risiko (bør holde seg unna)
    """

    def score(self, state: SharedState, edge: str, regime: str) -> tuple[int, list[str]]:
        risk = 0
        factors = []
        market = state.market
        ind = state.indicator
        onchain = state.onchain

        # Funding extremes
        if abs(onchain.funding_zscore) > 2.5:
            risk += 2; factors.append(f"Ekstrem funding Z={onchain.funding_zscore:.1f}")
        elif abs(onchain.funding_zscore) > 1.5:
            risk += 1; factors.append(f"Høy funding Z={onchain.funding_zscore:.1f}")

        # Greed/Fear extremes
        fg = market.fear_greed
        if fg >= 85:
            risk += 2; factors.append(f"Extreme Greed ({fg}) – topp-fare")
        elif fg >= 70:
            risk += 1; factors.append(f"Greed ({fg})")
        elif fg <= 10:
            risk += 1; factors.append(f"Extreme Fear ({fg}) – pandemi-salg")

        # RSI extremes
        if ind.rsi > 80 or ind.rsi < 18:
            risk += 2; factors.append(f"RSI-ekstremt ({ind.rsi:.0f})")
        elif ind.rsi > 72 or ind.rsi < 25:
            risk += 1; factors.append(f"RSI-anstrengt ({ind.rsi:.0f})")

        # Regime
        if regime in ("distribution", "markdown"):
            risk += 1; factors.append(f"Regime={regime}")
        if regime == "unknown":
            risk += 2; factors.append("Ukjent regime")

        # Edge bonus (lav risiko for klare edges)
        if edge in ("breakout", "momentum"):
            risk = max(1, risk - 1); factors.append(f"Edge={edge} (rabatt)")

        # Clamp 1-10
        return max(1, min(10, risk + 1)), factors


class OptimalLeverageCalc:
    """Kelly-inspirert leverage-kalkulator."""

    def calc(self, risk_score: int, edge: str, regime: str, confidence: int) -> int:
        # Base: inverst av risiko
        base = max(1, 10 - risk_score)  # Risiko 1→9, Risiko 10→1

        # PER KOMPIS 1: Ingen multiplikatorer før N=50 forward test er bevist
        edge_mult = {
            "vwap_reversion": 1.0,
            "breakout": 1.0,
            "momentum": 1.0,
            "reversal": 1.0,
            "liquidity_hunt": 1.0,
            "none": 1.0,
        }.get(edge, 1.0)

        # Confidence-skalering
        conf_mult = 1.0

        lev = round(base * edge_mult * conf_mult)
        return max(1, min(8, lev))


# ────────────────────────────────────────────────── hoved-løkke

def run(state: SharedState, symbol: str = "BTCUSDT") -> None:
    print("[Strateg] Starter – Markedsstrateg & Økonom (Wyckoff + OB + MTF)...")

    regime_analyzer = RegimeAnalyzer()
    ob_analyzer = OrderBookAnalyzer()
    vol_analyzer = VolumeAnalyzer()
    mtf_analyzer = MTFAnalyzer()
    edge_detector = EdgeDetector()
    risk_calc = RiskCalibrator()
    lev_calc = OptimalLeverageCalc()

    while state.is_running:
        try:
            sym = state.symbol or symbol

            # 1. Hent markedsdata
            candles_1h = _klines(sym, "60", limit=80)
            candles_4h = _klines(sym, "240", limit=60)
            ob          = _orderbook(sym, depth=50)

            # 2. Analyser regime
            regime, regime_reason = regime_analyzer.analyze(candles_1h, state)

            # 3. Orderboka
            imbalance, wall_side, ob_notes = ob_analyzer.analyze(ob, state.price)

            # 4. Volum
            volume_surge, vol_dir, vol_reason = vol_analyzer.analyze(candles_1h)

            # 5. Multi-timeframe
            mtf_aligned, mtf_reason = mtf_analyzer.analyze(candles_4h, candles_1h)

            # 6. Edge
            edge, tactic, edge_reason = edge_detector.detect(
                regime, volume_surge, vol_dir, imbalance, wall_side, state
            )

            # 7. Confidence (enkel sammenslåing)
            conf_factors = 0
            if mtf_aligned:                conf_factors += 2
            if volume_surge:               conf_factors += 2
            if imbalance != "NEUTRAL":     conf_factors += 1
            if edge != "none":             conf_factors += 2
            if regime in ("markup", "markdown"):  conf_factors += 2
            confidence = min(100, conf_factors * 10)

            # 8. Risiko
            risk_score, risk_factors = risk_calc.score(state, edge, regime)

            # 9. Optimal leverage
            opt_lev = lev_calc.calc(risk_score, edge, regime, confidence)

            # Bygg samlet begrunnelse
            all_notes = [regime_reason, vol_reason, mtf_reason, edge_reason] + ob_notes
            reason_str = " | ".join(n for n in all_notes if n)
            if risk_factors:
                reason_str += " | Risiko: " + ", ".join(risk_factors)

            state.set_strategy(
                regime=regime,
                edge=edge,
                tactic=tactic,
                confidence=confidence,
                risk_score=risk_score,
                ob_imbalance=imbalance,
                wall_side=wall_side,
                volume_surge=volume_surge,
                mtf_aligned=mtf_aligned,
                optimal_leverage=opt_lev,
                reason=reason_str,
                updated=time.time(),
            )

            print(
                f"[Strateg] Regime={regime} Edge={edge} Tactic={tactic} "
                f"Conf={confidence}% Risk={risk_score}/10 OptLev={opt_lev}x"
            )

        except Exception as e:
            print(f"[Strateg] Feil: {e}")
            from agent_health import heartbeat
            heartbeat("strategist", "ERROR", {"error": str(e)})

        else:
            from agent_health import heartbeat
            heartbeat("strategist", "OK")

        time.sleep(INTERVAL_SECONDS)
