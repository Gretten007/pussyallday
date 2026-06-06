"""Taktisk agentanalyse med live data – 19. april 2026."""
from state import MarketSignal, IndicatorSignal, OnchainSignal, NewsSignal
from coordinator import BullAnalyst, BearAdvocate

# === NØYAKTIGE LIVE DATA 19. april 2026 ===
m = MarketSignal(
    trend='BEAR',
    supertrend='DOWN',
    btc_trend='BEAR',
    btc_price=75594.0,
    eth_price=2341.0,
    sol_price=85.55,
    altseason_index=39,
    fear_greed=27,
    fear_greed_label='Fear',
    btc_dominance=57.5,
    eth_btc=0.030971,
    eth_btc_change24=-0.0105,
    total_market_cap=2.63e12,
    adx=28.0,
    bb_squeeze=False,
    atr=1800.0,  # ca 2.4% av pris
)

i = IndicatorSignal(
    rsi=35.3,
    signal='LONG',
    stoch_k=22.0,
    stoch_d=25.0,
    macd_hist=-0.017,
)

o = OnchainSignal(
    funding_zscore=-0.1,
    signal='NEUTRAL',
    open_interest=51305.0,
)

n = NewsSignal(
    sentiment='NEUTRAL',
    breaking=False,
    headline='',
)

bull = BullAnalyst()
bear = BearAdvocate()

for profile in ['auto', 'aggressive', 'defensive']:
    bs, ba = bull.analyze(m, i, o, n, profile)
    ss, sa = bear.analyze(m, i, o, n, profile)

    total = bs + ss
    conf = int(abs(bs - ss) / total * 100) if total > 0 else 0

    # Replicate coordinator logic
    atr = m.atr or m.btc_price * 0.03
    sl_pct = round(1.5 * atr / m.btc_price * 100, 1)
    tp_pct = round(3.0 * atr / m.btc_price * 100, 1)

    if total == 0 or conf < 34:
        action = "PAUSE"
        lev = 1
    elif bs > ss:
        if "Macrowind: BTC Bear" in sa and profile != "aggressive":
            action = "PAUSE"
            lev = 1
        elif bs >= 4:
            action = "LONG"
            lev = 3 if conf >= 60 else 2
            if profile == "defensive": lev = 1
            if profile == "aggressive": lev += 1
        else:
            action = "PAUSE"
            lev = 1
    elif ss > bs:
        if "Macrowind: BTC Bull" in ba and profile != "aggressive":
            action = "PAUSE"
            lev = 1
        elif ss >= 4:
            action = "SHORT"
            lev = 2 if conf >= 60 else 1
            if profile == "aggressive": lev += 1
        else:
            action = "PAUSE"
            lev = 1
    else:
        action = "PAUSE"
        lev = 1

    lev = min(lev, 4)

    print('=' * 60)
    print(f'PROFIL: {profile.upper()}')
    print(f'BULL SCORE: {bs}')
    for a in ba:
        print(f'  + {a}')
    print(f'BEAR SCORE: {ss}')
    for a in sa:
        print(f'  + {a}')
    print(f'Confidence: {conf}%')
    print(f'BESLUTNING: {action}  Leverage: {lev}x')
    print(f'SL: {sl_pct}%  TP: {tp_pct}%')
    print()

