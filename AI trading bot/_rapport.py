import json, os, time, re, glob

print("=" * 55)
print("  SYSTEM-RAPPORT  " + time.strftime("%H:%M:%S %d.%m.%Y"))
print("=" * 55)

# ── Lock-filer (kjørende boter)
locks = glob.glob("supervisor_*.lock")
if locks:
    for lf in sorted(locks):
        pid = open(lf).read().strip()
        sym = lf.replace("supervisor_", "").replace(".lock", "")
        print(f"\n[BOT KJORER] {sym}  PID={pid}")
else:
    print("\n[ADVARSEL] Ingen boter ser ut til å kjøre (ingen lock-filer)")

# ── State-filer
print()
state_files = sorted(glob.glob("bot_state_*.json"))
if not state_files:
    state_files = ["bot_state.json"] if os.path.exists("bot_state.json") else []

for f in state_files + (["bot_state.json"] if "bot_state.json" not in state_files and os.path.exists("bot_state.json") else []):
    try:
        d = json.loads(open(f, encoding="utf-8").read())
        perf = d.get("performance", {})
        side = perf.get("active_position_side", "NONE")
        qty = perf.get("active_position_qty", 0)
        entry = perf.get("active_position_entry", 0)
        pnl_akt = perf.get("active_position_pnl", 0)
        total_pnl = perf.get("total_pnl", 0)
        wr = perf.get("win_rate", 0)
        trades = perf.get("total_trades", 0)
        equity = perf.get("equity") or perf.get("paper_equity") or 0
        sym = d.get("symbol", "?")
        mode = d.get("mode", "?")
        age_s = int(time.time() - os.path.getmtime(f))
        print(f"--- {f} ---")
        print(f"  Symbol={sym}  Mode={mode}  Oppdatert: {age_s}s siden")
        print(f"  Posisjon={side}  Qty={qty}  Entry={entry:.4f}  AktPnL={pnl_akt:+.2f}")
        print(f"  TotPnL={total_pnl:+.2f}  WR={wr:.1f}%  Trades={trades}  Equity={equity:.2f}")
        # Taktikk
        tactics = d.get("tactics", {})
        if tactics:
            print(f"  Profil={tactics.get('profile','?')}  Sideways={tactics.get('sideways_mode','?')}")
        print()
    except Exception as e:
        print(f"{f}: feil ({e})\n")

# ── Trade-historikk
try:
    best_f = state_files[0] if state_files else "bot_state.json"
    d = json.loads(open(best_f, encoding="utf-8").read())
    hist = d.get("performance", {}).get("trade_history", [])
    if hist:
        print(f"=== Siste {min(len(hist), 6)} trades ===")
        for t in hist[-6:]:
            pnl = float(t.get("pnl") or 0)
            icon = "WIN" if pnl > 0 else ("TAP" if pnl < 0 else "---")
            sym_t = t.get("symbol", "?")
            tp = t.get("type", "?")
            print(f"  {icon}  {sym_t}  {tp}  PnL={pnl:+.2f}")
        print()
except Exception as e:
    print(f"Trade-historikk feil: {e}\n")

# ── Kaptein-rapport (siste)
try:
    log = json.loads(open("logs/pattern_log.json", encoding="utf-8").read())
    last = log[-1]
    age = int(time.time() - last["ts"])
    print(f"=== Kaptein-rapport (syklus #{last['cycle']}, for {age//60}m {age%60}s siden) ===")
    print(f"ADX={last['adx']:.1f}  Trend={last['trend']}  RSI={last['rsi']:.0f}  BTC24h={last['btc_24h']:+.2f}%")
    print(f"PnL={last['pnl']:+.2f}  WR={last['wr']:.1f}%  Profil={last['profile']}  Tags={last['tags']}")
    print()
    for line in last["report"].split("\n")[:30]:
        clean = re.sub(r"<[^>]+>", "", line).strip()
        if clean:
            print(f"  {clean}")
except Exception as e:
    print(f"Kaptein-log feil: {e}")

print()
print("=" * 55)
