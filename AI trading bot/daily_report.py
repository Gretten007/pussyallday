"""
Daglig Alpha-Rapport Generator
===============================
Henter ALL tilgjengelig data, kjører agentanalyse, finner alpha-muligheter,
og genererer en prioritert handlingsrapport.

Kjør:  python daily_report.py
Auto:  Legg i Task Scheduler for daglig kl 08:00
"""
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).parent))
from state import MarketSignal, IndicatorSignal, OnchainSignal, NewsSignal
from coordinator import BullAnalyst, BearAdvocate

# ─── KONFIGURASJON ────────────────────────────────────────────────────────────
REPORT_DIR = Path(__file__).parent / "rapporter"
REPORT_DIR.mkdir(exist_ok=True)

SPOT_URL = "https://api.bybit.com/v5/market/tickers"
LINEAR_URL = "https://api.bybit.com/v5/market/tickers"
KLINE_URL = "https://api.bybit.com/v5/market/kline"
FNG_URL = "https://api.alternative.me/fng/"
COINGECKO_URL = "https://api.coingecko.com/api/v3/global"
ALTSEASON_URL = "https://www.blockchaincenter.net/altcoin-season-index/"
ACCOUNT_RATIO_URL = "https://api.bybit.com/v5/market/account-ratio"

# Coins å overvåke for alpha
WATCHLIST = [
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT",
    "AVAXUSDT", "LINKUSDT", "SUIUSDT", "PEPEUSDT", "AAVEUSDT",
    "ADAUSDT", "DOTUSDT", "MATICUSDT", "ARBUSDT", "OPUSDT",
    "NEARUSDT", "ATOMUSDT", "APTUSDT", "INJUSDT", "RENDERUSDT",
]


def _get(url, params=None, timeout=8):
    try:
        r = requests.get(url, params=params, timeout=timeout,
                         headers={"User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        return r.json()
    except Exception as e:
        print(f"    ⚠ API feil: {url.split('/')[-1]} – {e}")
        return {}


def _get_text(url, timeout=15):
    try:
        return requests.get(url, timeout=timeout,
                            headers={"User-Agent": "Mozilla/5.0"}).text
    except Exception:
        return ""


# ─── DATA INNHENTING ─────────────────────────────────────────────────────────

def fetch_spot_tickers():
    """Hent alle spot-priser fra Bybit."""
    data = _get(SPOT_URL, {"category": "spot"})
    return {t["symbol"]: t for t in data.get("result", {}).get("list", [])}


def fetch_perp_data(symbols):
    """Hent perpetual funding, OI og 24h endring – alle i ett kall."""
    data = _get(LINEAR_URL, {"category": "linear"})
    all_tickers = {t["symbol"]: t for t in data.get("result", {}).get("list", [])}
    return {s: all_tickers[s] for s in symbols if s in all_tickers}


def fetch_klines(symbol, interval="D", limit=14):
    """Hent daglige klines for trendanalyse."""
    data = _get(KLINE_URL, {
        "category": "linear", "symbol": symbol,
        "interval": interval, "limit": str(limit)
    })
    return data.get("result", {}).get("list", [])


def fetch_fear_greed(days=14):
    data = _get(FNG_URL, {"limit": str(days)})
    return data.get("data", [])


def fetch_global():
    data = _get(COINGECKO_URL)
    return data.get("data", {})


def fetch_altseason():
    html = _get_text(ALTSEASON_URL)
    m = re.search(r'Altcoin\s+Season\s*\((?:<!--\s*-->)?(\d+)(?:<!--\s*-->)?\)', html)
    return int(m.group(1)) if m else 0


def fetch_long_short(symbols, period="1d", limit=3):
    results = {}
    for sym in symbols:
        data = _get(ACCOUNT_RATIO_URL, {
            "category": "linear", "symbol": sym,
            "period": period, "limit": str(limit)
        })
        results[sym] = data.get("result", {}).get("list", [])
    return results


# ─── ALPHA SCANNER ────────────────────────────────────────────────────────────

def scan_alpha(spot_tickers, perp_data, klines_cache):
    """
    Scanner for alpha-muligheter basert på:
    1. Oversold bounces (RSI-proxy via prisfall)
    2. Funding arbitrage (negativ funding = shorts betaler)
    3. Momentum breakouts (pris over daglig range)
    4. Extreme retail positioning (crowd er feil)
    """
    opportunities = []

    for sym in WATCHLIST:
        spot = spot_tickers.get(sym, {})
        perp = perp_data.get(sym, {})
        if not spot:
            continue

        price = float(spot.get("lastPrice", 0))
        chg24 = float(spot.get("price24hPcnt", 0)) * 100
        hi24 = float(spot.get("highPrice24h", 0))
        lo24 = float(spot.get("lowPrice24h", 0))
        vol = float(spot.get("turnover24h", 0))
        funding = float(perp.get("fundingRate", 0)) * 100 if perp else 0

        coin = sym.replace("USDT", "")
        signals = []
        score = 0

        # 1. Oversold bounce — stort fall = mulig reversal
        if chg24 <= -8:
            score += 3
            signals.append(f"KRASJ {chg24:.1f}% – kontrarianer-bounce?")
        elif chg24 <= -5:
            score += 2
            signals.append(f"Stort fall {chg24:.1f}% – oversold")
        elif chg24 <= -3:
            score += 1
            signals.append(f"Svak {chg24:.1f}%")

        # 2. Funding arbitrage — negativ funding = shorts betaler deg for long
        if funding < -0.02:
            score += 2
            signals.append(f"Negativ funding {funding:.4f}% – long betales")
        elif funding < -0.01:
            score += 1
            signals.append(f"Svakt neg funding {funding:.4f}%")

        # 3. Nær daglig bunn — price near 24h low = support test
        if hi24 > lo24 and lo24 > 0:
            range_pos = (price - lo24) / (hi24 - lo24)
            if range_pos < 0.15:
                score += 2
                signals.append(f"Nær dagbunn ({range_pos*100:.0f}% av range)")
            elif range_pos > 0.85:
                score += 1
                signals.append(f"Nær dagtopp ({range_pos*100:.0f}% av range) – momentum")

        # 4. Volumanomali — høyt volum under fall = akkumulering?
        if vol > 20_000_000 and chg24 < -3:
            score += 1
            signals.append(f"Høyt volum under fall (${vol/1e6:.0f}M)")

        # 5. Daglig trend (fra klines)
        klines = klines_cache.get(sym, [])
        if len(klines) >= 7:
            closes = [float(k[4]) for k in klines[:7]]
            week_change = (closes[0] - closes[-1]) / closes[-1] * 100 if closes[-1] else 0
            if week_change > 10:
                score += 2
                signals.append(f"Uke-momentum +{week_change:.1f}%")
            elif week_change < -15:
                score += 2
                signals.append(f"Uke-krasj {week_change:.1f}% – reversal?")
            elif week_change < -8:
                score += 1
                signals.append(f"Uke-svak {week_change:.1f}%")

        if signals:
            opportunities.append({
                "coin": coin,
                "symbol": sym,
                "price": price,
                "chg24": chg24,
                "funding": funding,
                "vol_m": vol / 1e6,
                "score": score,
                "signals": signals,
            })

    # Sorter etter score (høyest først)
    opportunities.sort(key=lambda x: x["score"], reverse=True)
    return opportunities


# ─── SYKLUS-ANALYSE ──────────────────────────────────────────────────────────

def analyze_cycle(fg_data, altseason, global_data, ethbtc_spot):
    """Bestem hvor vi er i syklusen og hva som er riktig strategi."""
    fg_val = int(fg_data[0]["value"]) if fg_data else 50
    fg_label = fg_data[0].get("value_classification", "Neutral") if fg_data else "Neutral"

    # Fear & Greed trend (siste 7 dager)
    fg_7d = [int(d["value"]) for d in fg_data[:7]] if len(fg_data) >= 7 else [fg_val]
    fg_trend = "STIGENDE" if fg_7d[0] > fg_7d[-1] + 5 else "FALLENDE" if fg_7d[0] < fg_7d[-1] - 5 else "FLAT"

    btc_dom = global_data.get("market_cap_percentage", {}).get("btc", 0)
    eth_dom = global_data.get("market_cap_percentage", {}).get("eth", 0)
    total_mcap = global_data.get("total_market_cap", {}).get("usd", 0)
    mcap_chg = global_data.get("market_cap_change_percentage_24h_usd", 0)

    ethbtc = float(ethbtc_spot.get("lastPrice", 0)) if ethbtc_spot else 0
    ethbtc_chg = float(ethbtc_spot.get("price24hPcnt", 0)) * 100 if ethbtc_spot else 0

    # Syklus-score
    cycle_score = 0
    cycle_signals = []

    # Fear = kjøps-mulighet (kontrarianer)
    if fg_val <= 15:
        cycle_score -= 3
        cycle_signals.append(f"EXTREME FEAR ({fg_val}) – historisk bunnfisking-sone")
    elif fg_val <= 25:
        cycle_score -= 2
        cycle_signals.append(f"Fear ({fg_val}) – kontrarianer-signal")
    elif fg_val >= 80:
        cycle_score += 3
        cycle_signals.append(f"EXTREME GREED ({fg_val}) – topp-fare, selg")
    elif fg_val >= 65:
        cycle_score += 1
        cycle_signals.append(f"Greed ({fg_val}) – forsiktighet")

    # Alt season
    if altseason >= 75:
        cycle_score += 2
        cycle_signals.append(f"ALT SEASON ({altseason}) – alts outperformer")
    elif altseason <= 25:
        cycle_score -= 2
        cycle_signals.append(f"BTC SEASON ({altseason}) – kun BTC")
    elif altseason <= 40:
        cycle_score -= 1
        cycle_signals.append(f"BTC-dominert ({altseason})")

    # BTC Dominans
    if btc_dom >= 60:
        cycle_score -= 1
        cycle_signals.append(f"BTC Dom {btc_dom:.1f}% – alts uinteressante")
    elif btc_dom <= 40:
        cycle_score += 2
        cycle_signals.append(f"BTC Dom {btc_dom:.1f}% – alt-rotasjon")

    # ETH/BTC
    if ethbtc >= 0.05:
        cycle_score += 1
        cycle_signals.append(f"ETH/BTC {ethbtc:.4f} – ETH sterk")
    elif ethbtc <= 0.025:
        cycle_score -= 2
        cycle_signals.append(f"ETH/BTC {ethbtc:.4f} – ETH kollapser")
    elif ethbtc <= 0.035:
        cycle_score -= 1
        cycle_signals.append(f"ETH/BTC {ethbtc:.4f} – ETH svak")

    # Bestem regime
    if cycle_score <= -4:
        regime = "KAPITULASJON"
        strategy = "Akkumuler BTC/ETH spot i trancher. Ikke bruk leverage. Historisk bunnområde."
    elif cycle_score <= -2:
        regime = "FEAR / BTC FOKUS"
        strategy = "Hold cash/BTC. Unngå alts. Vent på F&G under 15 for aggressivt kjøp."
    elif cycle_score <= 1:
        regime = "NØYTRAL / AVVENTENDE"
        strategy = "Små posisjoner OK. Tight stops. Ingen leverage over 2x."
    elif cycle_score <= 3:
        regime = "TIDLIG BULL"
        strategy = "Øk eksponering mot BTC og large-cap alts. ETH hvis ETH/BTC snur."
    else:
        regime = "EUFORI / DISTRIBUSJON"
        strategy = "SELG i styrke. Ta profit. Reduser leverage. Ikke FOMO."

    return {
        "fg_val": fg_val,
        "fg_label": fg_label,
        "fg_trend": fg_trend,
        "fg_7d": fg_7d,
        "altseason": altseason,
        "btc_dom": btc_dom,
        "eth_dom": eth_dom,
        "total_mcap": total_mcap,
        "mcap_chg": mcap_chg,
        "ethbtc": ethbtc,
        "ethbtc_chg": ethbtc_chg,
        "cycle_score": cycle_score,
        "cycle_signals": cycle_signals,
        "regime": regime,
        "strategy": strategy,
    }


# ─── AGENT-ANALYSE ───────────────────────────────────────────────────────────

def run_agent_analysis(cycle, spot, perp):
    """Kjør Bull/Bear agenter med reelle data."""
    btc = spot.get("BTCUSDT", {})
    eth = spot.get("ETHUSDT", {})
    sol = spot.get("SOLUSDT", {})
    btc_perp = perp.get("BTCUSDT", {})

    # Bestem trend fra daglige klines
    btc_chg = float(btc.get("price24hPcnt", 0)) * 100
    trend = "BULL" if btc_chg > 1 else "BEAR" if btc_chg < -1 else "NEUTRAL"
    supertrend = "UP" if btc_chg > 0.5 else "DOWN" if btc_chg < -0.5 else "NEUTRAL"

    m = MarketSignal(
        trend=trend,
        supertrend=supertrend,
        btc_trend=trend,
        btc_price=float(btc.get("lastPrice", 0)),
        eth_price=float(eth.get("lastPrice", 0)),
        sol_price=float(sol.get("lastPrice", 0)),
        altseason_index=cycle["altseason"],
        fear_greed=cycle["fg_val"],
        fear_greed_label=cycle["fg_label"],
        btc_dominance=cycle["btc_dom"],
        eth_btc=cycle["ethbtc"],
        eth_btc_change24=cycle["ethbtc_chg"] / 100,
        total_market_cap=cycle["total_mcap"],
        adx=25.0,
        bb_squeeze=False,
        atr=float(btc.get("lastPrice", 75000)) * 0.025,
    )

    funding_z = float(btc_perp.get("fundingRate", 0)) * 10000 if btc_perp else 0
    i = IndicatorSignal(rsi=35.0, signal="NEUTRAL")
    o = OnchainSignal(funding_zscore=funding_z, signal="NEUTRAL")
    n = NewsSignal(sentiment="NEUTRAL", breaking=False, headline="")

    bull = BullAnalyst()
    bear = BearAdvocate()

    results = {}
    for profile in ["auto", "aggressive", "defensive"]:
        bs, ba = bull.analyze(m, i, o, n, profile)
        ss, sa = bear.analyze(m, i, o, n, profile)
        total = bs + ss
        conf = int(abs(bs - ss) / total * 100) if total > 0 else 0
        results[profile] = {
            "bull_score": bs, "bull_args": ba,
            "bear_score": ss, "bear_args": sa,
            "confidence": conf,
        }

    return results


# ─── BOT-STATE SJEKK ─────────────────────────────────────────────────────────

def read_bot_state():
    """Les nåværende bot_state.json for aktiv posisjon og P&L."""
    state_file = Path(__file__).parent / "bot_state.json"
    if not state_file.exists():
        return None
    try:
        raw = state_file.read_text(encoding="utf-8")
        # Fiks potensielle JSON-feil med regex
        raw = re.sub(r'[\x00-\x1f]', ' ', raw)
        return json.loads(raw)
    except Exception:
        return None


# ─── RAPPORT GENERATOR ───────────────────────────────────────────────────────

def generate_report():
    now = datetime.now()
    print(f"[{now.strftime('%H:%M:%S')}] Genererer daglig alpha-rapport...")

    # 1. Hent all data
    print("  → Spot-priser...")
    spot = fetch_spot_tickers()

    print("  → Perpetual data...")
    perp = fetch_perp_data([s for s in WATCHLIST if s in spot or True])

    print("  → Fear & Greed...")
    fg = fetch_fear_greed(14)

    print("  → Global markedsdata...")
    glob = fetch_global()

    print("  → Altcoin Season...")
    alt = fetch_altseason()

    print("  → ETH/BTC...")
    ethbtc = spot.get("ETHBTC", {})

    print("  → Long/Short ratio...")
    ls_data = fetch_long_short(["BTCUSDT", "ETHUSDT", "SOLUSDT"])

    print("  → Daglige klines...")
    klines_cache = {}
    for sym in WATCHLIST[:10]:  # Top 10 for hastighet
        klines_cache[sym] = fetch_klines(sym, "D", 14)
        time.sleep(0.1)

    print("  → Bot-state...")
    bot_state = read_bot_state()

    # 2. Analyser
    print("  → Syklus-analyse...")
    cycle = analyze_cycle(fg, alt, glob, ethbtc)

    print("  → Agent-analyse...")
    agents = run_agent_analysis(cycle, spot, perp)

    print("  → Alpha-scanner...")
    alpha = scan_alpha(spot, perp, klines_cache)

    # 3. Bygg rapport
    lines = []
    L = lines.append

    L("=" * 70)
    L(f"  DAGLIG ALPHA-RAPPORT — {now.strftime('%A %d. %B %Y kl %H:%M')}")
    L("=" * 70)

    # ── SYKLUS-OVERSIKT ──
    L("")
    L("─── SYKLUS-BAROMETER ──────────────────────────────────────────────")
    L(f"  Regime:         {cycle['regime']}")
    L(f"  Fear & Greed:   {cycle['fg_val']} ({cycle['fg_label']})  Trend: {cycle['fg_trend']}")
    L(f"  F&G siste 7d:   {' → '.join(str(x) for x in cycle['fg_7d'])}")
    L(f"  Alt Season:     {cycle['altseason']}")
    L(f"  BTC Dominans:   {cycle['btc_dom']:.1f}%")
    L(f"  ETH Dominans:   {cycle['eth_dom']:.1f}%")
    L(f"  ETH/BTC:        {cycle['ethbtc']:.6f}  ({cycle['ethbtc_chg']:+.2f}% 24h)")
    L(f"  Total MCap:     ${cycle['total_mcap']/1e12:.2f}T  ({cycle['mcap_chg']:+.2f}% 24h)")
    L(f"  Syklus-score:   {cycle['cycle_score']}")
    for s in cycle["cycle_signals"]:
        L(f"    • {s}")
    L(f"")
    L(f"  ★ STRATEGI: {cycle['strategy']}")

    # ── SPOT PRISER ──
    L("")
    L("─── TOPP COINS ────────────────────────────────────────────────────")
    L(f"  {'Coin':<10} {'Pris':>12}  {'24h':>7}  {'Funding':>8}  {'Volum':>10}")
    L(f"  {'─'*10} {'─'*12}  {'─'*7}  {'─'*8}  {'─'*10}")
    for sym in WATCHLIST:
        s = spot.get(sym, {})
        p = perp.get(sym, {})
        if not s:
            continue
        price = float(s.get("lastPrice", 0))
        chg = float(s.get("price24hPcnt", 0)) * 100
        fund = float(p.get("fundingRate", 0)) * 100 if p else 0
        vol = float(s.get("turnover24h", 0))
        coin = sym.replace("USDT", "")

        # Flagg røde tall
        flag = " ⚠" if chg <= -5 else " 🔥" if chg >= 5 else ""
        L(f"  {coin:<10} ${price:>11,.4f}  {chg:>+6.2f}%  {fund:>+7.4f}%  ${vol/1e6:>8.1f}M{flag}")

    # ── LONG/SHORT RATIO ──
    L("")
    L("─── LONG/SHORT RATIO (RETAIL POSISJONERING) ────────────────────")
    for sym, entries in ls_data.items():
        if entries:
            r = entries[0]
            buy = float(r["buyRatio"]) * 100
            sell = float(r["sellRatio"]) * 100
            crowd = "CROWD LONG" if buy > 60 else "CROWD SHORT" if sell > 60 else "balansert"
            flag = " ← KONTRARIANER-SHORT" if buy > 65 else " ← KONTRARIANER-LONG" if sell > 65 else ""
            L(f"  {sym:<12}  Long: {buy:.1f}%  Short: {sell:.1f}%  [{crowd}]{flag}")

    # ── AGENT SCORING ──
    L("")
    L("─── AGENT-ANALYSE (BULL vs BEAR) ──────────────────────────────")
    for profile in ["auto", "aggressive", "defensive"]:
        a = agents[profile]
        winner = "BULL" if a["bull_score"] > a["bear_score"] else "BEAR" if a["bear_score"] > a["bull_score"] else "TIE"
        L(f"  [{profile.upper()}]  Bull: {a['bull_score']}  Bear: {a['bear_score']}  → {winner}  Conf: {a['confidence']}%")

    a = agents["auto"]
    L(f"")
    L(f"  Bull-argumenter:")
    for arg in a["bull_args"]:
        L(f"    + {arg}")
    L(f"  Bear-argumenter:")
    for arg in a["bear_args"]:
        L(f"    + {arg}")

    # ── ALPHA MULIGHETER ──
    L("")
    L("─── ALPHA-MULIGHETER (sortert etter score) ────────────────────")
    if not alpha:
        L("  Ingen sterke signaler funnet.")
    for opp in alpha[:10]:
        L(f"")
        L(f"  [{opp['score']}p] {opp['coin']}  ${opp['price']:,.4f}  24h:{opp['chg24']:+.2f}%  Vol:${opp['vol_m']:.0f}M  Fund:{opp['funding']:+.4f}%")
        for sig in opp["signals"]:
            L(f"       → {sig}")

    # ── RØDE FLAGG / PRIORITERINGER ──
    L("")
    L("─── ⚠️  RØDE FLAGG & PRIORITERINGER ────────────────────────────")
    red_flags = []

    # Sjekk extreme fear
    if cycle["fg_val"] <= 20:
        red_flags.append(f"EXTREME FEAR ({cycle['fg_val']}) – Markedet er i panikk. Historisk kjøpssone men KAN falle mer.")

    # Sjekk BTC dominans trend
    if cycle["btc_dom"] >= 58:
        red_flags.append(f"BTC Dominans {cycle['btc_dom']:.1f}% – Alts er irrelevante. KUN BTC-fokus.")

    # Sjekk ETH/BTC kollaps
    if cycle["ethbtc"] <= 0.032:
        red_flags.append(f"ETH/BTC {cycle['ethbtc']:.4f} – ETH underpresterer kraftig. Unngå ETH-tunge posisjoner.")

    # Sjekk coins med store fall
    for sym in WATCHLIST:
        s = spot.get(sym, {})
        chg = float(s.get("price24hPcnt", 0)) * 100
        if chg <= -10:
            red_flags.append(f"{sym.replace('USDT', '')} krasjet {chg:.1f}% – Undersøk årsak før kjøp!")

    # Sjekk retail crowd
    for sym, entries in ls_data.items():
        if entries:
            buy = float(entries[0]["buyRatio"]) * 100
            if buy > 70:
                red_flags.append(f"{sym} retail er {buy:.0f}% long – Likvidasjonsfare!")

    # Sjekk total markedsfall
    if cycle["mcap_chg"] < -5:
        red_flags.append(f"Total MCap falt {cycle['mcap_chg']:.1f}% – Bred markedskorreksjon.")

    if not red_flags:
        L("  Ingen kritiske flagg.")
    for i, flag in enumerate(red_flags, 1):
        L(f"  {i}. {flag}")

    # ── HANDLINGSPLAN ──
    L("")
    L("─── 📋 HANDLINGSPLAN NESTE 24 TIMER ──────────────────────────")

    if cycle["cycle_score"] <= -3:
        L("  MODUS: KAPITULASJONS-AKKUMULERING")
        L("  1. Sett kjøpsordre BTC spot: 3 trancher (-2%, -5%, -8% fra nå)")
        L("  2. INGEN leverage. INGEN alts.")
        L("  3. Vent på F&G < 10 for aggressivt kjøp")
        L("  4. Hold 80% cash")
    elif cycle["cycle_score"] <= -1:
        L("  MODUS: FORSIKTIG / BTC-FOKUS")
        L("  1. Hold cash/BTC. Maks 20% eksponert.")
        L("  2. Overvåk F&G-trend – stigende = tidlig reversal")
        L("  3. Unngå alts med BTC dom > 55%")
        btc_price = float(spot.get("BTCUSDT", {}).get("lastPrice", 0))
        if btc_price > 0:
            L(f"  4. BTC-kjøpssone: ${btc_price*0.95:,.0f} – ${btc_price*0.97:,.0f}")
            L(f"  5. BTC target: ${btc_price*1.08:,.0f} – ${btc_price*1.12:,.0f}")
    elif cycle["cycle_score"] <= 2:
        L("  MODUS: NØYTRAL – SMÅ POSISJONER")
        L("  1. Maks 2x leverage, tight stops")
        L("  2. Fokus på range-trading / scalps")
        L("  3. Vær klar for breakout begge veier")
    else:
        L("  MODUS: BULL – EKSPONER")
        L("  1. Øk allokering til 60-80%")
        L("  2. Roter til alts hvis Alt Season > 50")
        L("  3. Ta profit i trancher")

    # ── BOT STATUS ──
    if bot_state:
        perf = bot_state.get("performance", {})
        L("")
        L("─── BOT STATUS ────────────────────────────────────────────────")
        L(f"  Equity: ${perf.get('equity', 0):.2f}")
        L(f"  Posisjon: {perf.get('active_position_side', 'NONE')}")
        L(f"  Total PnL: ${perf.get('total_pnl', 0):.4f}")
        L(f"  Trades: {perf.get('total_trades', 0)} (W:{perf.get('win_trades', 0)} L:{perf.get('loss_trades', 0)})")
        L(f"  Win Rate: {perf.get('win_rate', 0):.1f}%")

    L("")
    L("=" * 70)
    L(f"  Generert: {now.strftime('%Y-%m-%d %H:%M:%S')} av Alpha-Rapport v1.0")
    L("=" * 70)

    report = "\n".join(lines)

    # Lagre
    filename = f"alpha_rapport_{now.strftime('%Y-%m-%d')}.txt"
    filepath = REPORT_DIR / filename
    filepath.write_text(report, encoding="utf-8")

    # Også lagre som "latest"
    latest = REPORT_DIR / "alpha_rapport_latest.txt"
    latest.write_text(report, encoding="utf-8")

    print(f"\n✅ Rapport lagret: {filepath}")
    print(f"✅ Kopi: {latest}")
    print(f"\n{'='*70}")
    print(report)

    return report


if __name__ == "__main__":
    generate_report()
