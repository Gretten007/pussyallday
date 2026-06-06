"""
funding_fade_bot.py – Selvstendig Funding-Fade-strategi

Strategi:
  Funding-rate er det GRATIS EDGE de fleste ignorerer.
  Når longs betaler shorts for mye (høy positiv funding) → markedet er for bullish
  → short fade: selg rallyen.
  Når shorts betaler longs for mye (høy negativ funding) → markedet er for bearish
  → long fade: kjøp dippet.

Trigger-nivåer (z-score av siste 100 funding-perioder):
  Z > +1.8  → SHORT (longs overopphetet, shortselgere tjener funding)
  Z < -1.8  → LONG  (shorts overopphetet, long-holdere tjener funding)

Exit:
  TP: funding normaliserer (Z < 0.5 abs) ELLER fast TP-prosent (default 1.5%)
  SL: fast SL-prosent (default 1.2%)

Kjør:
    python funding_fade_bot.py --symbol HYPEUSDT
    python funding_fade_bot.py --symbol HYPEUSDT --live
    python funding_fade_bot.py --symbol BTCUSDT --live --risk-pct 0.05

NB: DRY-RUN som standard (--live for ekte penger).
"""
from __future__ import annotations

import argparse
import json
import time
import statistics
from dataclasses import dataclass, field
from typing import Optional

import requests

from bybit_client import BybitClient

# ── Bybit public API ────────────────────────────────────────────────────────
BYBIT_TICKER = "https://api.bybit.com/v5/market/tickers"
BYBIT_FUNDING = "https://api.bybit.com/v5/market/funding/history"

# Hyperliquid (brukes som backup + for HYPE-funding)
HL_URL = "https://api.hyperliquid.xyz/info"


# ── State ────────────────────────────────────────────────────────────────────
@dataclass
class Position:
    side: str         # "Buy" | "Sell"
    entry_price: float
    qty: float
    sl_price: float
    tp_price: float
    order_id: str = ""
    opened_at: float = field(default_factory=time.time)


# ── Funding-henting ──────────────────────────────────────────────────────────
def get_funding_rate_bybit(symbol: str) -> float:
    """Henter siste funding rate fra Bybit (linear perpetuals)."""
    try:
        resp = requests.get(
            BYBIT_TICKER,
            params={"category": "linear", "symbol": symbol},
            timeout=8,
        )
        ticker = resp.json().get("result", {}).get("list", [{}])[0]
        return float(ticker.get("fundingRate", 0.0))
    except Exception:
        return 0.0


def get_funding_rate_hl(coin: str) -> float:
    """Henter funding rate fra Hyperliquid (fallback for HYPE)."""
    try:
        resp = requests.post(HL_URL, json={"type": "metaAndAssetCtxs"}, timeout=8)
        data = resp.json()
        meta = data[0].get("universe", [])
        ctxs = data[1]
        idx = next((i for i, m in enumerate(meta) if m.get("name") == coin), None)
        if idx is not None:
            return float(ctxs[idx].get("funding", 0.0))
    except Exception:
        pass
    return 0.0


def get_price(client: BybitClient, symbol: str) -> float:
    """Henter siste pris fra Bybit."""
    try:
        resp = requests.get(
            BYBIT_TICKER,
            params={"category": "linear", "symbol": symbol},
            timeout=8,
        )
        ticker = resp.json().get("result", {}).get("list", [{}])[0]
        return float(ticker.get("lastPrice", 0.0))
    except Exception:
        return 0.0


def get_equity(client: BybitClient) -> float:
    """Henter USDT equity fra UNIFIED wallet."""
    try:
        data = client.get_balance()
        coins = data.get("result", {}).get("list", [{}])[0].get("coin", [])
        for c in coins:
            if c.get("coin") == "USDT":
                return float(c.get("walletBalance", 0.0))
    except Exception:
        pass
    return 0.0


# ── Z-score ──────────────────────────────────────────────────────────────────
def calc_zscore(history: list[float]) -> float:
    if len(history) < 10:
        return 0.0
    mean = statistics.mean(history)
    std  = statistics.pstdev(history)
    return (history[-1] - mean) / std if std > 1e-12 else 0.0


# ── Posisjon-kalkulator ──────────────────────────────────────────────────────
def calc_qty(equity: float, risk_pct: float, price: float, leverage: int) -> float:
    """Beregner kontrakter basert på equity × risk_pct som margin."""
    margin_usd   = equity * risk_pct
    notional_usd = margin_usd * leverage
    qty = round(notional_usd / price, 4)
    return max(qty, 0.001)


# ── Logg-hjelper ─────────────────────────────────────────────────────────────
def log(msg: str) -> None:
    ts = time.strftime("%H:%M:%S")
    print(f"[FundingFade {ts}] {msg}")

def update_bot_state(args: argparse.Namespace, price: float, funding: float, z: float, position: Optional[Position]) -> None:
    """Oppdaterer bot_state.json slik at Funding Fade vises i web dashboardet."""
    try:
        with open("bot_state.json", "r", encoding="utf-8") as f:
            state = json.load(f)
    except Exception:
        state = {}

    pos_info = "NEI"
    pnl = 0.0
    if position:
        if position.side == "Buy":
            pnl = (price - position.entry_price) / position.entry_price * 100 * args.leverage
        else:
            pnl = (position.entry_price - price) / position.entry_price * 100 * args.leverage
        pos_info = f"{position.side} {position.qty} @ {position.entry_price:.2f} (PnL: {pnl:.2f}%)"

    mode_str = "LIVE" if args.live else "DRY-RUN"
    state["funding_fade"] = {
        "status": f"Aktiv ({mode_str})",
        "symbol": args.symbol,
        "price": round(price, 4),
        "funding_rate": f"{funding*100:.4f}%",
        "z_score": round(z, 2),
        "position": pos_info,
        "last_update": time.strftime("%Y-%m-%d %H:%M:%S")
    }

    try:
        with open("bot_state.json", "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
    except Exception as e:
        log(f"Feil ved skriving til bot_state.json: {e}")


# ── Hoved-loop ───────────────────────────────────────────────────────────────
def run(args: argparse.Namespace) -> None:
    client = BybitClient.from_env(testnet=not args.live)
    mode   = "LIVE" if args.live else "DRY-RUN"
    coin   = args.symbol.replace("USDT", "").replace("PERP", "")

    log(f"=== Funding Fade Bot [{mode}] ===")
    log(f"Symbol: {args.symbol}  Leverage: {args.leverage}x  Risk: {args.risk_pct*100:.1f}%")
    log(f"Trigger: |Z| > {args.z_trigger}  TP: {args.tp_pct*100:.1f}%  SL: {args.sl_pct*100:.1f}%")

    # Sett leverage
    if args.live:
        try:
            client.set_leverage(args.symbol, args.leverage)
        except Exception as e:
            log(f"Leverage-feil (kan allerede være satt): {e}")

    funding_history: list[float] = []
    position: Optional[Position] = None
    poll_interval = args.poll_interval  # sekunder mellom sjekk

    while True:
        try:
            # ── Hent data ────────────────────────────────────────────────────
            price = get_price(client, args.symbol)
            if price <= 0:
                time.sleep(poll_interval)
                continue

            # Hent funding – prøv Bybit først, HL som backup for HYPE
            funding = get_funding_rate_bybit(args.symbol)
            if funding == 0.0 and coin == "HYPE":
                funding = get_funding_rate_hl(coin)

            funding_history.append(funding)
            if len(funding_history) > 200:  # siste ~200 funding-perioder
                funding_history.pop(0)

            z = calc_zscore(funding_history)

            log(
                f"Pris={price:.4f}  Funding={funding:.6f} ({funding*100:.4f}%)  "
                f"Z={z:.2f}  Pos={'JA' if position else 'NEI'}"
            )
            update_bot_state(args, price, funding, z, position)

            # ── Sjekk exit ───────────────────────────────────────────────────
            if position:
                hit_sl = (
                    (position.side == "Buy"  and price <= position.sl_price) or
                    (position.side == "Sell" and price >= position.sl_price)
                )
                hit_tp = (
                    (position.side == "Buy"  and price >= position.tp_price) or
                    (position.side == "Sell" and price <= position.tp_price)
                )
                funding_normalized = abs(z) < 0.5

                exit_reason = None
                if hit_sl:
                    exit_reason = f"🔴 STOP LOSS traff ({price:.4f} vs SL {position.sl_price:.4f})"
                elif hit_tp:
                    exit_reason = f"✅ TAKE PROFIT traff ({price:.4f} vs TP {position.tp_price:.4f})"
                elif funding_normalized:
                    exit_reason = f"📉 Funding normalisert (Z={z:.2f})"

                if exit_reason:
                    log(f"EXIT: {exit_reason}")
                    close_side = "Sell" if position.side == "Buy" else "Buy"
                    if args.live:
                        client.place_order(
                            symbol=args.symbol,
                            side=close_side,
                            qty=str(position.qty),
                        )
                    else:
                        pnl_pct = (
                            (price - position.entry_price) / position.entry_price
                            if position.side == "Buy"
                            else (position.entry_price - price) / position.entry_price
                        )
                        log(f"[DRY-RUN] Stenger {position.side} {position.qty} @ {price:.4f}  PnL≈{pnl_pct*100:.2f}%")
                    position = None

            # ── Sjekk entry ──────────────────────────────────────────────────
            elif len(funding_history) >= 15:  # trenger nok historikk først

                if z > args.z_trigger:
                    # FUNDING FADE SHORT – longs betaler for mye
                    equity = get_equity(client)
                    qty    = calc_qty(equity, args.risk_pct, price, args.leverage)
                    sl_p   = round(price * (1 + args.sl_pct), 4)
                    tp_p   = round(price * (1 - args.tp_pct), 4)
                    log(
                        f"🔻 SHORT SIGNAL  Z={z:.2f} > {args.z_trigger}  "
                        f"Funding={funding*100:.4f}%  Qty={qty}  SL={sl_p}  TP={tp_p}"
                    )
                    if args.live:
                        try:
                            resp = client.place_order(
                                symbol=args.symbol,
                                side="Sell",
                                qty=str(qty),
                                stop_loss=str(sl_p),
                                take_profit=str(tp_p),
                            )
                            oid = resp.get("result", {}).get("orderId", "")
                            position = Position("Sell", price, qty, sl_p, tp_p, oid)
                            log(f"✅ Shortet {qty} @ {price:.4f}  orderId={oid}")
                        except Exception as e:
                            log(f"Ordre-feil: {e}")
                    else:
                        position = Position("Sell", price, qty, sl_p, tp_p)
                        log(f"[DRY-RUN] Shortet {qty} @ {price:.4f}  SL={sl_p}  TP={tp_p}")

                elif z < -args.z_trigger:
                    # FUNDING FADE LONG – shorts betaler for mye
                    equity = get_equity(client)
                    qty    = calc_qty(equity, args.risk_pct, price, args.leverage)
                    sl_p   = round(price * (1 - args.sl_pct), 4)
                    tp_p   = round(price * (1 + args.tp_pct), 4)
                    log(
                        f"🔺 LONG SIGNAL  Z={z:.2f} < -{args.z_trigger}  "
                        f"Funding={funding*100:.4f}%  Qty={qty}  SL={sl_p}  TP={tp_p}"
                    )
                    if args.live:
                        try:
                            resp = client.place_order(
                                symbol=args.symbol,
                                side="Buy",
                                qty=str(qty),
                                stop_loss=str(sl_p),
                                take_profit=str(tp_p),
                            )
                            oid = resp.get("result", {}).get("orderId", "")
                            position = Position("Buy", price, qty, sl_p, tp_p, oid)
                            log(f"✅ Longet {qty} @ {price:.4f}  orderId={oid}")
                        except Exception as e:
                            log(f"Ordre-feil: {e}")
                    else:
                        position = Position("Buy", price, qty, sl_p, tp_p)
                        log(f"[DRY-RUN] Longet {qty} @ {price:.4f}  SL={sl_p}  TP={tp_p}")

        except KeyboardInterrupt:
            log("Stoppet av bruker.")
            break
        except Exception as e:
            log(f"Uventet feil: {e}")

        time.sleep(poll_interval)


# ── CLI ───────────────────────────────────────────────────────────────────────
def _parse() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Funding Fade Bot")
    p.add_argument("--symbol",        default="HYPEUSDT",  help="Tradeable symbol, e.g. HYPEUSDT")
    p.add_argument("--live",          action="store_true", help="Bruk live API (ekte penger)")
    p.add_argument("--leverage",      type=int,   default=3,    help="Giring (default: 3)")
    p.add_argument("--risk-pct",      type=float, default=0.05, help="Andel av equity per trade (default: 0.05 = 5%%)")
    p.add_argument("--z-trigger",     type=float, default=1.8,  help="Z-score terskel for entry (default: 1.8)")
    p.add_argument("--tp-pct",        type=float, default=0.015,help="Take profit prosent (default: 1.5%%)")
    p.add_argument("--sl-pct",        type=float, default=0.012,help="Stop loss prosent (default: 1.2%%)")
    p.add_argument("--poll-interval", type=int,   default=60,   help="Sekunder mellom sjekk (default: 60)")
    return p.parse_args()


if __name__ == "__main__":
    run(_parse())
