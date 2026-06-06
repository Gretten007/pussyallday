"""Live signal scanner – henter alle markedsdata for taktisk analyse."""
import requests, re, json

# === 1. Bybit Spot Priser ===
spot = requests.get('https://api.bybit.com/v5/market/tickers', params={'category':'spot'}, timeout=10).json()
tickers = {t['symbol']: t for t in spot['result']['list']}

print('=== SPOT PRISER ===')
for sym in ['BTCUSDT','ETHUSDT','SOLUSDT','XRPUSDT','DOGEUSDT','AVAXUSDT','LINKUSDT','SUIUSDT','PEPEUSDT','AAVEUSDT']:
    t = tickers.get(sym, {})
    if t:
        p = float(t.get('lastPrice', 0))
        chg = float(t.get('price24hPcnt', 0)) * 100
        hi = float(t.get('highPrice24h', 0))
        lo = float(t.get('lowPrice24h', 0))
        vol = float(t.get('turnover24h', 0))
        print(f'  {sym:12s}  ${p:>12,.4f}  24h:{chg:+6.2f}%  H:{hi:>12,.4f} L:{lo:>12,.4f}  Vol:${vol/1e6:,.0f}M')

ethbtc = tickers.get('ETHBTC', {})
print(f'\n  ETH/BTC: {float(ethbtc.get("lastPrice",0)):.6f}  24h: {float(ethbtc.get("price24hPcnt",0))*100:+.2f}%')

# === 2. Fear & Greed ===
fg = requests.get('https://api.alternative.me/fng/?limit=7', timeout=10).json()
print('\n=== FEAR & GREED (7 dager) ===')
for d in fg['data']:
    print(f'  {d["value"]:>3s} - {d["value_classification"]}')

# === 3. CoinGecko Global ===
cg = requests.get('https://api.coingecko.com/api/v3/global', timeout=10).json()['data']
print('\n=== GLOBAL MARKEDSDATA ===')
print(f'  BTC Dominans: {cg["market_cap_percentage"]["btc"]:.1f}%')
print(f'  ETH Dominans: {cg["market_cap_percentage"]["eth"]:.1f}%')
print(f'  Total MCap: ${cg["total_market_cap"]["usd"]/1e12:.2f}T')
print(f'  24h Volum: ${cg["total_volume"]["usd"]/1e9:.1f}B')
print(f'  MCap endring 24h: {cg.get("market_cap_change_percentage_24h_usd", 0):.2f}%')

# === 4. Altcoin Season ===
try:
    html = requests.get('https://www.blockchaincenter.net/altcoin-season-index/', timeout=15, headers={'User-Agent':'Mozilla/5.0'}).text
    m = re.search(r'Altcoin\s+Season\s*\((?:<!--\s*-->)?(\d+)(?:<!--\s*-->)?\)', html)
    alt_idx = int(m.group(1)) if m else 0
    label = 'ALT SEASON' if alt_idx >= 75 else 'BITCOIN SEASON' if alt_idx <= 25 else 'Nøytral'
    print(f'\n=== ALTCOIN SEASON INDEX ===')
    print(f'  Index: {alt_idx} → {label}')
except Exception as e:
    alt_idx = 0
    print(f'\nAlt Season: feil - {e}')

# === 5. Perpetual Funding + Open Interest ===
print('\n=== FUNDING & OPEN INTEREST (Perpetual) ===')
for sym in ['BTCUSDT','ETHUSDT','SOLUSDT','XRPUSDT','DOGEUSDT']:
    fr = requests.get('https://api.bybit.com/v5/market/tickers', params={'category':'linear','symbol':sym}, timeout=10).json()
    t = fr['result']['list'][0]
    rate = float(t.get('fundingRate', '0'))
    oi = float(t.get('openInterest', '0'))
    chg = float(t.get('price24hPcnt', '0')) * 100
    print(f'  {sym:12s}  Funding:{rate*100:+.4f}%  OI:{oi:>12,.0f}  24h:{chg:+.2f}%')

# === 6. BTC 4H Klines ===
print('\n=== BTC 4H KLINE (siste 10) ===')
kl = requests.get('https://api.bybit.com/v5/market/kline', params={'category':'linear','symbol':'BTCUSDT','interval':'240','limit':'10'}, timeout=10).json()
candles = kl['result']['list']
for k in candles:
    ts, o, h, l, c, vol, turnover = k
    body = float(c) - float(o)
    print(f'  O={float(o):>9,.0f} H={float(h):>9,.0f} L={float(l):>9,.0f} C={float(c):>9,.0f}  {"▲" if body>0 else "▼"}{abs(body):>6,.0f}  Vol:{float(vol):>8,.0f}')

# === 7. ETH 4H Klines ===
print('\n=== ETH 4H KLINE (siste 5) ===')
kl2 = requests.get('https://api.bybit.com/v5/market/kline', params={'category':'linear','symbol':'ETHUSDT','interval':'240','limit':'5'}, timeout=10).json()
for k in kl2['result']['list']:
    ts, o, h, l, c, vol, turnover = k
    body = float(c) - float(o)
    print(f'  O={float(o):>8,.2f} H={float(h):>8,.2f} L={float(l):>8,.2f} C={float(c):>8,.2f}  {"▲" if body>0 else "▼"}{abs(body):>6,.2f}')

# === 8. Long/Short Ratio ===
print('\n=== LONG/SHORT RATIO ===')
for sym in ['BTCUSDT','ETHUSDT','SOLUSDT']:
    ls = requests.get('https://api.bybit.com/v5/market/account-ratio', params={'category':'linear','symbol':sym,'period':'1d','limit':'3'}, timeout=10).json()
    if ls['result']['list']:
        for r in ls['result']['list']:
            print(f'  {sym:12s}  Buy:{float(r["buyRatio"])*100:.1f}%  Sell:{float(r["sellRatio"])*100:.1f}%')

# === 9. BTC Daily for weekly trend ===
print('\n=== BTC DAGLIG KLINE (siste 7 dager) ===')
kld = requests.get('https://api.bybit.com/v5/market/kline', params={'category':'linear','symbol':'BTCUSDT','interval':'D','limit':'7'}, timeout=10).json()
for k in kld['result']['list']:
    ts, o, h, l, c, vol, turnover = k
    body = float(c) - float(o)
    rng = float(h) - float(l)
    print(f'  O={float(o):>9,.0f} C={float(c):>9,.0f}  {"▲" if body>0 else "▼"}{abs(body):>6,.0f}  Range:{rng:>6,.0f}  Vol:{float(vol):>10,.0f}')

print('\n=== FERDIG ===')
