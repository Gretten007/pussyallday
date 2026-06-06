"""
grid_bot.py – automatisk grid-trading bot for Bybit spot.

Dry-run som standard – ingen ekte ordre. Legg til --live for ekte trading.

Bruk:
    python grid_bot.py --symbol HYPEUSDT --low 30 --high 55 --levels 10 --qty 0.5
    python grid_bot.py --symbol HYPEUSDT --low 30 --high 55 --levels 10 --qty 0.5 --live
    python grid_bot.py --symbol BTCUSDT  --low 80000 --high 100000 --levels 10 --qty 0.0005 --live

Stopp med Ctrl+C – kansellerer alle åpne ordre automatisk ved avslutning.
"""
from __future__ import annotations

import argparse
import signal
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import os

import requests
from dotenv import load_dotenv

from bybit_client import BybitClient

load_dotenv()


# ------------------------------------------------------------------ telegram

def send_telegram(msg: str) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "")
    if not token or not chat_id:
        return
    try:
        requests.get(
            f"https://api.telegram.org/bot{token}/sendMessage",
            params={"chat_id": chat_id, "text": msg},
            timeout=5,
        )
    except Exception:
        pass


DB_PATH = Path(__file__).parent / "grid_trades.db"
POLL_INTERVAL = 10  # sekunder mellom pris-sjekk
BYBIT_KLINE_URL = "https://api.bybit.com/v5/market/kline"


# ------------------------------------------------------------------ database

def init_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS trades (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            ts        TEXT,
            symbol    TEXT,
            side      TEXT,
            price     REAL,
            qty       REAL,
            order_id  TEXT,
            dry_run   INTEGER
        )
    """)
    conn.commit()
    return conn


def log_trade(
    conn: sqlite3.Connection,
    symbol: str,
    side: str,
    price: float,
    qty: float,
    order_id: str,
    dry_run: bool,
) -> None:
    conn.execute(
        "INSERT INTO trades (ts, symbol, side, price, qty, order_id, dry_run) VALUES (?,?,?,?,?,?,?)",
        (
            datetime.now(timezone.utc).isoformat(),
            symbol,
            side,
            price,
            qty,
            order_id,
            int(dry_run),
        ),
    )
    conn.commit()


# ------------------------------------------------------------------ grid

def build_grid(low: float, high: float, levels: int) -> list[float]:
    step = (high - low) / levels
    return [round(low + i * step, 6) for i in range(levels + 1)]


def nearest_level(price: float, grid: list[float]) -> float:
    return min(grid, key=lambda g: abs(g - price))


# ------------------------------------------------------------------ RSI

def fetch_rsi(symbol: str, category: str = "linear", period: int = 14) -> float | None:
    """Beregner RSI(period) fra siste time-lys. Returnerer None ved feil."""
    try:
        resp = requests.get(
            BYBIT_KLINE_URL,
            params={
                "category": category,
                "symbol": symbol,
                "interval": "60",
                "limit": str(period + 2),
            },
            timeout=10,
        )
        resp.raise_for_status()
        candles = resp.json().get("result", {}).get("list", [])
        if len(candles) < period + 1:
            return None
        closes = [float(c[4]) for c in reversed(candles)]  # c[4] = close
        gains, losses = [], []
        for i in range(1, len(closes)):
            diff = closes[i] - closes[i - 1]
            gains.append(max(diff, 0.0))
            losses.append(max(-diff, 0.0))
        avg_gain = sum(gains[-period:]) / period
        avg_loss = sum(losses[-period:]) / period
        if avg_loss == 0:
            return 100.0
        rs = avg_gain / avg_loss
        return round(100 - (100 / (1 + rs)), 1)
    except Exception:
        return None


# ------------------------------------------------------------------ bot

class GridBot:
    def __init__(
        self,
        client: BybitClient,
        symbol: str,
        grid: list[float],
        qty: float,
        dry_run: bool,
        conn: sqlite3.Connection,
        category: str = "linear",
        rsi_min: float = 0.0,
        rsi_max: float = 100.0,
        stop_loss_pct: float | None = None,
        take_profit_pct: float | None = None,
    ) -> None:
        self.client = client
        self.symbol = symbol
        self.grid = grid
        self.qty = qty
        self.dry_run = dry_run
        self.conn = conn
        self.category = category
        self.rsi_min = rsi_min
        self.rsi_max = rsi_max
        self.stop_loss_pct = stop_loss_pct
        self.take_profit_pct = take_profit_pct
        self.start_price: float = 0.0
        self.active_orders: dict[float, str] = {}  # price → order_id
        self.last_price: float = 0.0
        self.mode = "DRY-RUN" if dry_run else "LIVE"

    def get_price(self) -> float:
        ticker = self.client.get_ticker(self.symbol, category=self.category)
        return float(ticker["result"]["list"][0]["lastPrice"])

    def place_buy(self, level: float) -> None:
        price_str = f"{level:.6f}"
        qty_str = f"{self.qty:.6f}"
        if self.dry_run:
            order_id = f"dry-buy-{level}"
            print(f"  [DRY]  BUY  {self.qty} {self.symbol} @ {level:.4f}")
        else:
            result = self.client._post(
                "/v5/order/create",
                {
                    "category": self.category,
                    "symbol": self.symbol,
                    "side": "Buy",
                    "orderType": "Limit",
                    "qty": qty_str,
                    "price": price_str,
                    "timeInForce": "GTC",
                },
            )
            order_id = result["result"]["orderId"]
            print(f"  [LIVE] BUY  {self.qty} {self.symbol} @ {level:.4f}  id={order_id}")
        self.active_orders[level] = order_id
        log_trade(self.conn, self.symbol, "BUY", level, self.qty, order_id, self.dry_run)

    def place_sell(self, level: float) -> None:
        price_str = f"{level:.6f}"
        qty_str = f"{self.qty:.6f}"
        if self.dry_run:
            order_id = f"dry-sell-{level}"
            print(f"  [DRY]  SELL {self.qty} {self.symbol} @ {level:.4f}")
        else:
            result = self.client._post(
                "/v5/order/create",
                {
                    "category": self.category,
                    "symbol": self.symbol,
                    "side": "Sell",
                    "orderType": "Limit",
                    "qty": qty_str,
                    "price": price_str,
                    "timeInForce": "GTC",
                },
            )
            order_id = result["result"]["orderId"]
            print(f"  [LIVE] SELL {self.qty} {self.symbol} @ {level:.4f}  id={order_id}")
        self.active_orders[level] = order_id
        log_trade(self.conn, self.symbol, "SELL", level, self.qty, order_id, self.dry_run)

    def cancel_all(self) -> None:
        if self.dry_run:
            print(f"\n  [DRY] Kansellerer {len(self.active_orders)} virtuelle ordre.")
            self.active_orders.clear()
            return
        print(f"\n  Kansellerer {len(self.active_orders)} ordre på {self.symbol}...")
        for level, order_id in list(self.active_orders.items()):
            try:
                self.client.cancel_order(symbol=self.symbol, order_id=order_id)
                print(f"    Kansellert: {order_id}")
            except Exception as e:
                print(f"    Feil ved kansellering {order_id}: {e}")
        self.active_orders.clear()

    def run(self) -> None:
        low = self.grid[0]
        high = self.grid[-1]

        print(f"\n{'='*55}")
        print(f"  GRID BOT  [{self.mode}]  {self.symbol}")
        print(f"  Grid: ${low} – ${high}  ({len(self.grid)-1} nivåer)")
        print(f"  Qty per ordre: {self.qty}")
        print(f"  DB: {DB_PATH}")
        print(f"{'='*55}")
        if self.rsi_min > 0 or self.rsi_max < 100:
            print(f"  RSI-filter: pause utenfor [{self.rsi_min} – {self.rsi_max}]")
        print("  Ctrl+C for å stoppe og kansellere alle ordre.\n")

        # Initial oppsett: legg ut buy-ordre under nåpris, sell over
        try:
            price = self.get_price()
        except Exception as e:
            print(f"Klarte ikke hente pris: {e}")
            return

        self.last_price = price
        self.start_price = price
        rsi = fetch_rsi(self.symbol, self.category)
        rsi_str = f"  RSI(14): {rsi}" if rsi is not None else "  RSI(14): N/A"
        print(f"  Nåpris: ${price:.4f}  {rsi_str}")
        send_telegram(
            f"GridGrim startet [{self.mode}]\n"
            f"Symbol: {self.symbol}\n"
            f"Grid: ${low} – ${high} ({len(self.grid)-1} nivåer)\n"
            f"Nåpris: ${price:.4f}  RSI={rsi}"
        )

        rsi_ok = rsi is None or (self.rsi_min <= rsi <= self.rsi_max)
        if not rsi_ok:
            print(f"  ⏸  RSI={rsi} er utenfor [{self.rsi_min}–{self.rsi_max}] – ingen startordre plassert.")
        else:
            for level in self.grid:
                if level < price:
                    self.place_buy(level)
                elif level > price:
                    self.place_sell(level)

        # Hoved-loop
        while True:
            time.sleep(POLL_INTERVAL)
            try:
                price = self.get_price()
            except Exception as e:
                print(f"  Pris-feil: {e} – prøver igjen...")
                continue

            now = datetime.now(timezone.utc).strftime("%H:%M:%S")

            # RSI-sjekk
            rsi = fetch_rsi(self.symbol, self.category)
            rsi_ok = rsi is None or (self.rsi_min <= rsi <= self.rsi_max)
            rsi_tag = f"RSI={rsi}" if rsi is not None else "RSI=N/A"

            # Bot-nivå stop-loss / take-profit basert på prisendring fra start
            if self.start_price > 0:
                pct_change = (price - self.start_price) / self.start_price * 100
                if self.stop_loss_pct is not None and pct_change <= -self.stop_loss_pct:
                    msg = f"STOP-LOSS utløst! {self.symbol} falt {pct_change:.1f}% (${self.start_price:.4f} → ${price:.4f})"
                    print(f"\n  🛑  {now}  {msg}")
                    print(f"       Kansellerer alle ordre og stopper boten.")
                    send_telegram(f"🛑 {msg}")
                    self.cancel_all()
                    self.conn.close()
                    sys.exit(0)
                if self.take_profit_pct is not None and pct_change >= self.take_profit_pct:
                    msg = f"TAKE-PROFIT nådd! {self.symbol} steg {pct_change:.1f}% (${self.start_price:.4f} → ${price:.4f})"
                    print(f"\n  ✅  {now}  {msg}")
                    print(f"       Kansellerer alle ordre og stopper boten.")
                    send_telegram(f"✅ {msg}")
                    self.cancel_all()
                    self.conn.close()
                    sys.exit(0)

            if not rsi_ok:
                print(f"  ⏸  {now}  {rsi_tag} utenfor [{self.rsi_min}–{self.rsi_max}] – nye ordre pauset.  Aktive: {len(self.active_orders)}")
                self.last_price = price
                continue

            # Sjekk om pris har krysset et grid-nivå
            prev = self.last_price
            for level in self.grid:
                crossed_up = prev < level <= price
                crossed_down = price <= level < prev

                if crossed_up and level in self.active_orders:
                    print(f"  {now}  FILL ↑ SELL @ {level:.4f}  (pris: ${price:.4f})")
                    send_telegram(f"FILL SELL {self.symbol} @ {level:.4f}  (pris: ${price:.4f})")
                    del self.active_orders[level]
                    # Legg ny buy ett nivå under
                    idx = self.grid.index(level)
                    if idx > 0:
                        next_buy = self.grid[idx - 1]
                        if next_buy not in self.active_orders:
                            self.place_buy(next_buy)

                elif crossed_down and level in self.active_orders:
                    print(f"  {now}  FILL ↓ BUY  @ {level:.4f}  (pris: ${price:.4f})")
                    send_telegram(f"FILL BUY  {self.symbol} @ {level:.4f}  (pris: ${price:.4f})")
                    del self.active_orders[level]
                    # Legg ny sell ett nivå over
                    idx = self.grid.index(level)
                    if idx < len(self.grid) - 1:
                        next_sell = self.grid[idx + 1]
                        if next_sell not in self.active_orders:
                            self.place_sell(next_sell)

            # Advarsel om pris går utenfor grid
            if price < low:
                print(f"  ⚠️  {now}  Pris ${price:.4f} er UNDER grid (${low}). Boten kjøper ikke mer.")
            elif price > high:
                print(f"  ⚠️  {now}  Pris ${price:.4f} er OVER grid (${high}). Boten selger ikke mer.")
            else:
                print(f"  {now}  Pris: ${price:.4f}  {rsi_tag}  Aktive ordre: {len(self.active_orders)}")

            self.last_price = price


# ------------------------------------------------------------------ main

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Bybit spot grid-bot")
    p.add_argument("--symbol", required=True, help="Eks: HYPEUSDT, BTCUSDT")
    p.add_argument("--low", type=float, required=True, help="Nedre grid-grense (pris)")
    p.add_argument("--high", type=float, required=True, help="Øvre grid-grense (pris)")
    p.add_argument("--levels", type=int, default=10, help="Antall grid-nivåer (default: 10)")
    p.add_argument("--qty", type=float, default=1.0, help="Mengde per ordre (default: 1.0)")
    p.add_argument(
        "--category",
        default="linear",
        help="Bybit kategori: linear (perpetual) eller spot (default: linear)",
    )
    p.add_argument(
        "--rsi-min",
        type=float,
        default=30.0,
        help="Pause nye ordre når RSI er UNDER denne verdien (default: 30)",
    )
    p.add_argument(
        "--rsi-max",
        type=float,
        default=70.0,
        help="Pause nye ordre når RSI er OVER denne verdien (default: 70)",
    )
    p.add_argument(
        "--no-rsi",
        action="store_true",
        default=False,
        help="Deaktiver RSI-filter helt",
    )
    p.add_argument(
        "--stop-loss",
        type=float,
        default=None,
        help="Stopp boten hvis pris faller X%% fra startpris (eks: 10 = -10%%)",
    )
    p.add_argument(
        "--take-profit",
        type=float,
        default=None,
        help="Stopp boten hvis pris stiger X%% fra startpris (eks: 20 = +20%%)",
    )
    p.add_argument(
        "--live",
        action="store_true",
        default=False,
        help="Kjør med ekte ordre (default: dry-run)",
    )
    return p.parse_args()


def main() -> None:
    args = parse_args()

    client = BybitClient.from_env(testnet=not args.live)
    conn = init_db()
    grid = build_grid(low=args.low, high=args.high, levels=args.levels)

    rsi_min = 0.0 if args.no_rsi else args.rsi_min
    rsi_max = 100.0 if args.no_rsi else args.rsi_max

    bot = GridBot(
        client=client,
        symbol=args.symbol,
        grid=grid,
        qty=args.qty,
        dry_run=not args.live,
        conn=conn,
        category=args.category,
        rsi_min=rsi_min,
        rsi_max=rsi_max,
        stop_loss_pct=args.stop_loss,
        take_profit_pct=args.take_profit,
    )

    # Graceful shutdown
    def shutdown(sig, frame):  # noqa: ANN001
        print("\n\n  Stopper bot...")
        send_telegram(f"GridGrim stoppet manuelt ({args.symbol})")
        bot.cancel_all()
        conn.close()
        print("  Bot stoppet. Ha det bra!")
        sys.exit(0)

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    bot.run()


if __name__ == "__main__":
    main()
