import json, re

with open("bot_state.json", "r") as f:
    raw = f.read()

# Fix broken JSON: news titles with unescaped apostrophes spanning lines
raw = re.sub(r'(?<="title": ")[^"]*\n\s*(?="url")', lambda m: m.group(0).replace('\n', '').strip() + '",\n        ', raw)

d = json.loads(raw)
m = d.get("market", {})
print(f"BTC: {m.get('btc_price')}  24h: {m.get('btc_change24')}")
print(f"ETH: {m.get('eth_price')}  24h: {m.get('eth_change24')}")
print(f"SOL: {m.get('sol_price')}  24h: {m.get('sol_change24')}")
p = d.get("performance", {})
print(f"equity: {p.get('equity')}  pnl: {p.get('total_pnl')}  trades: {p.get('total_trades')}")
print(f"snapshots: {len(p.get('equity_snapshots', []))}")
print(f"mode: {d.get('mode')}  price: {d.get('price')}")
print(f"altseason: {m.get('altseason_index', 0)}")

# Check indicator/decision
i = d.get("indicator", {})
print(f"RSI: {i.get('rsi')}  MACD: {i.get('macd_hist')}  Signal: {i.get('signal')}")
dec = d.get("decision", {})
print(f"Action: {dec.get('action')}  Conf: {dec.get('confidence')}  Reason: {dec.get('reason')}")
