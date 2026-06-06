# BACKLOG – Trading Bot

Observasjoner som IKKE er implementert og krever separat steg med shadow testing.

---

## Steg 1 – Brain v2: WR-grener logikkfeil (coordinator.py ~linje 96)

**Observasjon:**
Nåværende kode har `wr <= 35` som dead code fordi `wr <= 40` treffer først:
```python
if wr <= 40:
    return 0.65, [f"Brain:WR={wr:.0f}%↓"]
if wr <= 35:          # aldri nådd – dead code
    return 0.75, [f"Brain:WR={wr:.0f}%↓"]
```

**Foreslått fix:**
Flytt den strengere blokkeringen opp og gi riktig semantikk:
```python
if wr <= 35:
    return 0.65, [f"Brain:WR={wr:.0f}%↓"]
if wr <= 40:
    return 0.75, [f"Brain:WR={wr:.0f}%↓"]
```

**Krav før implementering:**
- Schema-migrasjon av `trade_history` (ny `brain_mult`-kolonne)
- Shadow mode: kjør ny logikk parallelt mot siste 76 historiske trades
- Dokumenter hvilke beslutninger som endrer seg

---

## Steg 2 – Adaptiv profil-terskler i hovedløkken (coordinator.py ~linje 796)

**Observasjon:**
Profil-terskler (`min_directional_conf`, `adx_ranging_threshold`, `min_net_margin`, `bull_wait_rsi`, `bear_wait_rsi`) er hardkodet til defensive-verdier i hovedløkken, men `_decision_thresholds(profile)` finnes allerede og returnerer profil-spesifikke verdier.

Nåværende hardkodede verdier (defensive default):
- `adx_ranging_threshold = 20.0`
- `min_directional_conf = 70`
- `min_net_margin = 4`
- `bull_wait_rsi = 45.0`
- `bear_wait_rsi = 55.0`

Aggressive-profil-verdier fra `_decision_thresholds`:
- `adx_ranging_threshold = 17`
- `min_directional_conf = 60`
- `min_net_margin = 2`
- `bull_wait_rsi = 52`
- `bear_wait_rsi = 46`

**Krav før implementering:**
- Verifiser hvilke av siste 20 dry run-trades som ville fått annen beslutning med aggressive-profil-verdier
- Kjør sanity-test mot historiske trades per profil
- Diskuter med bruker om adaptive terskler er ønsket atferd

---

## Steg 3 – Gebyr-floor i _open_position (supervisor.py)

Status 2026-05-27: IMPLEMENTERT i `_open_position` med guard `tp_pct < 0.25` som hopper over ordre.
Dette reduserer risiko for micro-trades der forventet TP blir spist av fees.

**Observasjon:**
Ingen minimum TP-guard. Hvis ATR < 0.3% av pris vil TP bli under ~$0.23 for 0.001 BTC,
og fees (Bybit taker 0.055% × 2 = 0.11%) spiser >17% av gevinsten.

**Foreslått fix:**
Legg inn en sjekk i `_open_position` — hopp over ordre hvis `tp_pct < 0.25` (fee-floor):
```python
if tp_pct < 0.25:
    print(f"  Hopper over ordre: TP {tp_pct:.2f}% er under fee-floor 0.25%")
    return
```

**Krav:** Verifiser at dette ikke trigger feil på normale ATR-nivåer.
Nåværende ATR er ~1.0%, så dette er ikke et akutt problem.

## Steg 4 – Adaptive cooldown

Ikke spesifisert ennå. Legges til etter Steg 1-3 er verifisert.

---

## Steg 5 – Hylere: la vinnere løpe (supervisor.py)

Status 2026-05-27: IMPLEMENTERT i `_manage_trailing_stop` + tidsstopp-vindu.

Hva som ble gjort:
- Alpha trailing gjort mindre aggressiv tidlig i traden (`req_be/req_half/req_full` hevet).
- Chandelier-avstand i alpha økt fra `1.5 ATR` til `2.0 ATR` for mer pust i sterke trender.
- Profit-lock lagt til i R-enheter (gulv ved ~`0.6R`, `1.2R`, `2.0R` ved høyere `profit_r`).
- Tidsstopp i alpha utvidet (`4h -> 5h`, sterk trend `6h -> 8h`).

Forventet effekt:
- Færre tidlige uttak av trendvinnere.
- Bedre payoff-convexity uten å fjerne hard stop-loss.

Krav etter implementering:
- Følg minst ett helt lukket trade-vindu i LIVE og bekreft nettoeffekt på realisert PnL per trade.
