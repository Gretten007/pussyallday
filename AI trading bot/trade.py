"""
trade.py – enkel CLI for å verifisere Bybit-tilkobling og plassere testnet-ordre.

Bruk:
    python trade.py --balance
    python trade.py --positions
    python trade.py --history
    python trade.py --order BTCUSDT Buy 0.001 --leverage 3 --sl 2.0 --tp 4.0
    python trade.py --close-all
    python trade.py --live --balance          (kun etter at testnet er verifisert)
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from bybit_client import BybitClient


def _client(live: bool) -> BybitClient:
    testnet = not live
    if live and os.getenv("BYBIT_LIVE", "false").lower() != "true":
        print(
            "FEIL: Sett BYBIT_LIVE=true i .env-filen din for å bruke live-modus.",
            file=sys.stderr,
        )
        sys.exit(1)
    return BybitClient.from_env(testnet=testnet)


def _print(data: dict) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def _margin_to_qty(margin_usdt: float, leverage: int, price: float) -> str:
    """Konverterer USDT-margin til base-asset quantity."""
    qty = (margin_usdt * leverage) / price
    return f"{qty:.4f}"


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Bybit testnet CLI")
    mode = p.add_argument_group("Modus")
    mode.add_argument(
        "--live",
        action="store_true",
        default=False,
        help="Bruk live-børs i stedet for testnet. Krever BYBIT_LIVE=true i .env.",
    )

    cmds = p.add_argument_group("Kommandoer")
    cmds.add_argument("--balance", action="store_true", help="Vis UNIFIED wallet-saldo")
    cmds.add_argument("--positions", action="store_true", help="Vis åpne posisjoner")
    cmds.add_argument("--history", action="store_true", help="Vis siste 5 ordre")
    cmds.add_argument(
        "--order",
        nargs=3,
        metavar=("SYMBOL", "SIDE", "QTY"),
        help="Plasser ordre. Eks: BTCUSDT Buy 0.001",
    )
    cmds.add_argument(
        "--margin",
        type=float,
        metavar="USDT",
        help="Bruk USDT-margin i stedet for qty (krever --price og --leverage)",
    )
    cmds.add_argument("--price", type=float, help="Inngangspris for margin-beregning")
    cmds.add_argument("--leverage", type=int, default=1, help="Leverage (default: 1)")
    cmds.add_argument("--sl", type=float, help="Stop loss i prosent fra inngangspris")
    cmds.add_argument("--tp", type=float, help="Take profit i prosent fra inngangspris")
    cmds.add_argument("--close-all", action="store_true", help="Lukk alle åpne posisjoner")
    cmds.add_argument("--spot-balance", action="store_true", help="Vis spot-coins med verdi")
    cmds.add_argument(
        "--spot-sell",
        nargs=2,
        metavar=("COIN", "QTY"),
        help="Selg spot-coin til USDT. Eks: --spot-sell HYPE 1.5",
    )
    return p.parse_args()


def _sl_tp_prices(
    side: str, entry_price: float, sl_pct: float | None, tp_pct: float | None
) -> tuple[str | None, str | None]:
    """Beregn absolutt SL- og TP-pris fra prosentverdi og retning."""
    if not entry_price:
        return None, None
    sl = None
    tp = None
    if sl_pct:
        if side == "Buy":
            sl = f"{entry_price * (1 - sl_pct / 100):.2f}"
        else:
            sl = f"{entry_price * (1 + sl_pct / 100):.2f}"
    if tp_pct:
        if side == "Buy":
            tp = f"{entry_price * (1 + tp_pct / 100):.2f}"
        else:
            tp = f"{entry_price * (1 - tp_pct / 100):.2f}"
    return sl, tp


def main() -> None:
    args = parse_args()
    client = _client(live=args.live)
    mode_label = "LIVE" if args.live else "TESTNET"
    print(f"[{mode_label}] Tilkoblet {client._base_url}\n")

    if args.balance:
        _print(client.get_balance())

    elif args.positions:
        _print(client.get_positions())

    elif args.history:
        _print(client.get_order_history())

    elif args.close_all:
        if args.live:
            confirm = input("Lukke ALLE live-posisjoner? Skriv 'confirm': ").strip()
            if confirm != "confirm":
                print("Avbrutt.")
                return
        results = client.close_all_positions()
        _print({"closed": results})

    elif args.order:
        symbol, side, qty_arg = args.order
        side = side.capitalize()

        # Beregn qty fra margin hvis --margin er gitt
        if args.margin:
            if not args.price:
                print(
                    "FEIL: --price er påkrevd når du bruker --margin.",
                    file=sys.stderr,
                )
                sys.exit(1)
            qty = _margin_to_qty(args.margin, args.leverage, args.price)
            print(f"Beregnet qty: {qty} ({args.margin} USDT × {args.leverage}x ÷ {args.price})")
        else:
            qty = qty_arg

        # SL/TP-priser
        sl_price, tp_price = _sl_tp_prices(
            side=side,
            entry_price=args.price or 0,
            sl_pct=args.sl,
            tp_pct=args.tp,
        )

        # Vis ordresammendrag
        print("--- ORDRE SAMMENDRAG ---")
        print(f"  Symbol  : {symbol}")
        print(f"  Side    : {side}")
        print(f"  Qty     : {qty}")
        print(f"  Leverage: {args.leverage}x")
        print(f"  SL      : {sl_price or 'ikke satt'}")
        print(f"  TP      : {tp_price or 'ikke satt'}")
        print(f"  Modus   : {mode_label}")
        print("------------------------")

        if not sl_price:
            print("ADVARSEL: Ingen stop loss satt. Ordren avvises av sikkerhetshensyn.")
            sys.exit(1)

        if args.leverage > 5:
            print(f"ADVARSEL: Leverage {args.leverage}x er høyt. Fortsetter likevel.")

        if args.live:
            confirm = input("Bekreft live-ordre ved å skrive 'confirm': ").strip()
            if confirm != "confirm":
                print("Avbrutt.")
                return

        # Sett leverage, deretter plasser ordre
        client.set_leverage(symbol=symbol, leverage=args.leverage)
        result = client.place_order(
            symbol=symbol,
            side=side,
            qty=qty,
            stop_loss=sl_price,
            take_profit=tp_price,
        )
        _print(result)

    elif args.spot_balance:
        coins = client.get_spot_balance()
        print(f"{'Coin':<8} {'Antall':>16} {'USD-verdi':>14}")
        print("-" * 42)
        for c in coins:
            print(f"{c['coin']:<8} {float(c['walletBalance']):>16.6f} {float(c['usdValue'] or 0):>13.2f}$")

    elif args.spot_sell:
        coin, qty = args.spot_sell
        symbol = f"{coin.upper()}USDT"
        print(f"--- SPOT SALG ---")
        print(f"  Coin   : {coin.upper()}")
        print(f"  Symbol : {symbol}")
        print(f"  Qty    : {qty}")
        print(f"  Modus  : {mode_label}")
        print("-----------------")
        if args.live:
            confirm = input("Bekreft live spot-salg ved å skrive 'confirm': ").strip()
            if confirm != "confirm":
                print("Avbrutt.")
                return
        result = client.spot_sell(coin=coin, qty=qty)
        _print(result)

    else:
        print("Ingen kommando valgt. Kjør med --help for oversikt.")


if __name__ == "__main__":
    main()
