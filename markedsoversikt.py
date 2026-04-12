#!/usr/bin/env python3
"""
Markedsoversikt 2026 – Fancy terminal-dashboard
Kjør: python markedsoversikt.py
Trenger: pip install rich
"""

import time
import math
import random
from datetime import datetime

try:
    from rich.console import Console
    from rich.table import Table
    from rich.panel import Panel
    from rich.layout import Layout
    from rich.text import Text
    from rich.live import Live
    from rich import box
except ImportError:
    import subprocess, sys
    print("Installerer rich...")
    subprocess.check_call([sys.executable, "-m", "pip", "install", "rich"])
    from rich.console import Console
    from rich.table import Table
    from rich.panel import Panel
    from rich.layout import Layout
    from rich.text import Text
    from rich.live import Live
    from rich import box

console = Console()


# ── Simulert markedsdata ──
class Market:
    def __init__(self, name, price, currency, volatility=0.003):
        self.name = name
        self.price = price
        self.open = price
        self.currency = currency
        self.vol = volatility
        self.history = [price]

    def tick(self):
        change = self.price * random.gauss(0, self.vol)
        self.price = max(0.01, self.price + change)
        self.history.append(self.price)
        if len(self.history) > 40:
            self.history.pop(0)

    @property
    def change_pct(self):
        return (self.price - self.open) / self.open * 100

    @property
    def sparkline(self):
        bars = "▁▂▃▄▅▆▇█"
        h = self.history[-20:]
        lo, hi = min(h), max(h)
        span = hi - lo or 1
        return "".join(bars[int((v - lo) / span * 7)] for v in h)


MARKETS = [
    Market("EQNR.OL",  298.40, "NOK", 0.004),
    Market("OSEBX",   1432.60, "pts", 0.003),
    Market("BTC/USD", 91240.0, "USD", 0.008),
    Market("ETH/USD",  3812.0, "USD", 0.007),
    Market("S&P 500",  5321.0, "pts", 0.002),
    Market("GULL",     2341.0, "USD", 0.002),
    Market("BRENT",      87.4, "USD", 0.005),
    Market("USD/NOK",   10.71, "NOK", 0.002),
]

NYHETER = [
    ("🔴 KRITISK",  "Ukjent ubåt i Nordsjøen – NATO aktiverer protokoll 7"),
    ("🟡 ADVARSEL", "Russisk troppebevegelse ved finsk grense"),
    ("🟢 INFO",     "EQNR signerer 10-år LNG-kontrakt med Japan – NOK 87 mrd"),
    ("🔵 INTEL",    "Kinesisk hangarskip krysser Sør-Kinahavet"),
    ("🟡 ADVARSEL", "Dronesverm observert over Svalbard – opprinnelse ukjent"),
    ("🟢 INFO",     "Norsk BNP vokser 2.8% i Q1 2026 – slår forventningene"),
    ("🔴 KRITISK",  "Cyberangrep mot Stortingets infrastruktur – pågår"),
    ("🔵 INTEL",    "NSA erklærer RSA-2048 utdatert – ny kvantestandard"),
    ("🟡 ADVARSEL", "EUR/USD faller mot paritet for første gang siden 2022"),
    ("🟢 INFO",     "Norsk batteriteknologi lover 10x tetthet – børssensasjon"),
]

AI_MELDINGER = [
    "Russland-NATO spenning: HØYT (87 av 100)",
    "Sannsynlighet for eskalering neste 72t: 23%",
    "Brent crude: oppadgående trend bekreftet",
    "Norsk sokkel: produksjon +3.2% vs Q4-2025",
    "Viktigste risiko: AI-drevne cyberangrep",
    "Norges posisjon: STABIL med forhøyet vaktsomhet",
    "Kina-Taiwan: militær aktivitet +18% siste måned",
    "Anbefaling: diversifiser mot gull og NOK",
]


def make_market_table():
    t = Table(
        title="📈  MARKEDER · LIVE",
        box=box.SIMPLE_HEAD,
        border_style="bright_green",
        header_style="bold bright_cyan",
        expand=True,
    )
    t.add_column("Instrument", style="bold white",    min_width=12)
    t.add_column("Kurs",       justify="right",       min_width=12)
    t.add_column("Endring",    justify="right",       min_width=10)
    t.add_column("Trend",                             min_width=22)
    t.add_column("Valuta",     style="dim",           min_width=4)

    for m in MARKETS:
        chg = m.change_pct
        chg_str = Text(
            f"+{chg:.2f}%  ▲" if chg >= 0 else f"{chg:.2f}%  ▼",
            style="bold green" if chg >= 0 else "bold red",
        )
        spark = Text(m.sparkline, style="bright_green" if chg >= 0 else "bright_red")
        t.add_row(m.name, f"{m.price:,.2f}", chg_str, spark, m.currency)

    return t


def make_news_panel(tick_n):
    start = (tick_n // 3) % len(NYHETER)
    shown = (NYHETER + NYHETER)[start : start + 5]
    lines = "\n".join(f"{badge}  {msg}" for badge, msg in shown)
    return Panel(lines, title="[bold red]🔴 HENDELSESLOGG[/]", border_style="red", padding=(0, 1))


def make_ai_panel(tick_n):
    msg = AI_MELDINGER[(tick_n // 5) % len(AI_MELDINGER)]
    content = Text()
    content.append("[AI] ", style="bold bright_cyan")
    content.append(msg + "\n\n", style="bright_white")
    content.append("Sist oppdatert: ", style="dim")
    content.append(datetime.now().strftime("%H:%M:%S"), style="bright_yellow")
    return Panel(content, title="[bold cyan]🤖 AI SITUASJONSANALYSE[/]", border_style="cyan")


def make_header():
    now = datetime.now()
    header = Text(justify="center")
    header.append("⬡  KOMMANDOSENTER 2026  ⬡\n", style="bold bright_green")
    header.append(
        f"  {now.strftime('%A %d. %B %Y').upper()}  ·  {now.strftime('%H:%M:%S')}  ",
        style="bright_cyan",
    )
    return Panel(header, border_style="bright_green", box=box.DOUBLE)


def make_threat_bar(tick_n):
    threat = 38 + int(math.sin(tick_n * 0.15) * 12)
    filled = threat // 5
    color = "red" if threat > 60 else ("yellow" if threat > 40 else "green")
    t = Text()
    t.append("TRUSSELNIVÅ NATO  ", style="bold white")
    t.append("█" * filled,       style=f"bold {color}")
    t.append("░" * (20 - filled), style="dim")
    t.append(f"  {threat}%",     style=f"bold {color}")
    return Panel(t, border_style=color, padding=(0, 1))


def render(tick_n):
    layout = Layout()
    layout.split_column(
        Layout(make_header(),           name="header", size=5),
        Layout(name="body",             ratio=1),
        Layout(make_threat_bar(tick_n), name="footer", size=3),
    )
    layout["body"].split_row(
        Layout(make_market_table(),    name="markets", ratio=3),
        Layout(name="right",           ratio=2),
    )
    layout["right"].split_column(
        Layout(make_news_panel(tick_n), name="news", ratio=3),
        Layout(make_ai_panel(tick_n),   name="ai",   ratio=2),
    )
    return layout


def main():
    console.clear()
    tick = 0
    try:
        with Live(render(tick), refresh_per_second=1, screen=True, console=console) as live:
            while True:
                time.sleep(1)
                for m in MARKETS:
                    m.tick()
                tick += 1
                live.update(render(tick))
    except KeyboardInterrupt:
        console.clear()
        console.print(
            Panel(
                "[bold bright_green]Kommandosenter avsluttet. Ha en god dag! 🛸[/]",
                border_style="green",
            )
        )


if __name__ == "__main__":
    main()
