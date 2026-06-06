"""
onchain_agent.py – Henter on-chain data fra Hyperliquid API.

Hvert 60s:
  - Funding rate for HYPE
  - Open Interest (og endring)

Signal-regler:
  funding > +0.01%/8h  → longs overopphetet → BEARISH
  funding < -0.01%/8h  → shorts betaler   → BULLISH
  OI stiger med pris   → trend bekreftet  → BULLISH
  OI stiger mot pris   → reversal-advarsel → BEARISH
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).parent.parent))
from state import SharedState

HYPERLIQUID_URL = "https://api.hyperliquid.xyz/info"


def run(state: SharedState, coin: str = "HYPE") -> None:
    print("[OnchainAgent] Starter (Hyperliquid – funding rate, open interest)...")
    funding_history: list[float] = []
    
    while state.is_running:
        try:
            resp = requests.post(
                HYPERLIQUID_URL,
                json={"type": "metaAndAssetCtxs"},
                timeout=10,
            )
            resp.raise_for_status()
            data = resp.json()

            meta_list = data[0].get("universe", [])
            ctx_list = data[1]

            idx = next((i for i, m in enumerate(meta_list) if m.get("name") == coin), None)
            if idx is None or idx >= len(ctx_list):
                time.sleep(60)
                continue

            ctx = ctx_list[idx]
            funding = float(ctx.get("funding", 0.0))
            oi = float(ctx.get("openInterest", 0.0))
            prev_oi = state.onchain.open_interest
            price = state.price
            
            # --- Z-Score logikk ---
            funding_history.append(funding)
            if len(funding_history) > 10080:  # 7 dager med 1m data
                funding_history.pop(0)
                
            n = len(funding_history)
            if n > 10:
                mean_f = sum(funding_history) / n
                std_f = (sum((x - mean_f)**2 for x in funding_history) / n) ** 0.5
                z_score = (funding - mean_f) / std_f if std_f > 0 else 0.0
            else:
                z_score = 0.0

            # --- signal logikk ---
            if z_score > 2.0:              # > 2 std.avvik = longs kraftig overopphetet
                signal = "BEARISH"
            elif z_score < -2.0:           # < -2 std.avvik = shorts betaler massivt
                signal = "BULLISH"
            elif prev_oi > 0 and price > 0:
                oi_change = (oi - prev_oi) / prev_oi
                if oi_change > 0.01:       # OI + 1% = trend bekreftet
                    signal = "BULLISH"
                elif oi_change < -0.01:    # OI - 1% = svakere trend
                    signal = "NEUTRAL"
                else:
                    signal = "NEUTRAL"
            else:
                signal = "NEUTRAL"

            state.set_onchain(
                funding_rate=funding,
                funding_zscore=round(z_score, 2),
                open_interest=oi,
                oi_prev=prev_oi,
                signal=signal,
                updated=time.time(),
            )
            print(
                f"[OnchainAgent] Funding={funding:.6f}  Z={z_score:.2f}  OI={oi:,.0f}"
                f"  OI_endring={((oi - prev_oi) / prev_oi * 100) if prev_oi > 0 else 0:.2f}%"
                f"  signal={signal}"
            )

        except Exception as e:
            print(f"[OnchainAgent] Feil: {e}")
            from agent_health import heartbeat
            heartbeat("onchain", "ERROR", {"error": str(e)})

        else:
            from agent_health import heartbeat
            heartbeat("onchain", "OK")

        time.sleep(60)
