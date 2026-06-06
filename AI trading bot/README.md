# AI trading bot

GridGrim er en fleragent crypto-bot med live dashboard. Supervisoren starter agentene, skriver `bot_state.json` hvert 2. sekund og dashboardet leser denne filen i sanntid.

## Hovedfiler

- `supervisor.py` starter agentene og styrer posisjonslogikken.
- `dashboard_server.py` serverer `dashboard.html` og `bot_state.json` lokalt pÃ¥ port `8080`.
- `regime_detection.py` bygger HMM-basert markedsregime (SPY, BTC-USD, GLD) med confidence-score og 3-dagers stabilitetsfilter.
- Dashboardet viser ogsÃ¥ live status for API/state og lagringsstatus for tactics-gardinen, slik at heng eller stale data blir synlig med en gang.
- `dashboard.html` viser kapital, beslutning, indikatorer, trades, markedsvendinger og taktikk-gardin i sanntid.
- `dashboard.html` viser nå også en egen `ZEC / HYPER Trade-kalkulator` med live trade-nærhet, Lux-retning og 4h cross-status for rask vurdering i volatilitetsflyt.
- Kalkulatoren viser i tillegg estimert `ETA lyn` til trigger og `ZEC/HYPE`-forhold (relativ styrke) for timing mellom ZEC og HYPE.
- `archive/` samler eldre backup-/parked-filer (f.eks. `dashboard.html.bak`, `parked_bot_state*.json`, eldre zip-artefakter) for å holde prosjektroten ren.
- Avansert chart viser nÃ¥ `BOT SETUP NÃ…` (aktiv coin, regime, taktikk, profil, allokering) og `AI SIGNALER (ALLE)` for BTC/ETH/SOL/DOGE/ZEC/HYPE med siste signal og historikktelling.
- AI-markÃ¸rer i chartet beregnes nÃ¥ pÃ¥ utvidet historikk (`limit=1000`) slik at tidligere signaler fra oppstartsvinduet blir med.
- `bybit_client.py` hÃ¥ndterer Bybit v5 API mot testnet eller live.
- `runtime_config.py` lagrer aktiv taktikkprofil og sideways-modus som kan endres direkte fra dashboardet.
- `runtime_config.py` stotter na også `symbol_profiles` i `dashboard_config.json`, slik at enkelte coins kan kjore egen profil (f.eks. `HYPEUSDT: alpha`, `ZECUSDT: alpha`) uten å endre global profil.

## Oppsett

1. Kopier `.env.example` til `.env`.
2. Fyll inn Bybit-nÃ¸kler.
3. KjÃ¸r helst fÃ¸rst i DRY-RUN.

## KjÃ¸ring

### HMM regime detection (steg 1)

Kjor frittstaende regime-modell med Yahoo-data:

```powershell
python regime_detection.py --start 2018-01-01 --retrain
```

- Skriver labels til `logs/regime_labels.csv`.
- Lagrer modell til `models/regime_hmm.pkl` for persistent state mellom runs.
- Viser siste regime + confidence i terminalen.
- Hvis `hmmlearn` ikke kan installeres (f.eks. Python 3.14 uten C++ build tools), brukes automatisk en GaussianMixture+Markov fallback for fortsatt nattkjoring.

### Backtesting layer (steg 2)

Kjor walk-forward + Monte Carlo + sensitivitetsanalyse + stresstest:

```powershell
python backtesting_layer.py --start 2018-01-01 --symbol BTC-USD
```

- Walk-forward bruker 3 maneder in-sample og 1 maned out-of-sample.
- Monte Carlo kjorer shuffled return order for drawdown-robusthet.
- Sensitivitet kjorer parameter-sveip med +/-20% pa allokeringer.
- Stress tester inkluderer 2020-crash og 2022 bear market.
- Rapporter skrives til `logs/backtests/backtesting_report.json` og `logs/backtests/walk_forward_folds.csv`.

Kjor i tillegg 30-dagers multi-signal backtracking for alle coins i tracket universe:

```powershell
python backtrack_multisignal_30d.py
```

- Skriver rapport til `logs/backtests/multisignal_backtrack_30d.json`.
- Bruker tekniske signaler + 4h cross + pris/volum-impuls som nyhetsproxy for sammenlignbar score per symbol.

### Strategier per regime (steg 3)

Generer regime-spesifikke signaler:

```powershell
python regime_strategies.py --start 2020-01-01 --symbol BTC-USD
```

- Bull Run: momentum + trend-following (`RSI > 50` og `pris > SMA50`), exit ved `RSI < 40` eller `pris < SMA20`.
- Neutral: mean reversion med Bollinger Bands (`2 std`), exit ved midtlinje.
- Bear Market / High Vol Crash: defensiv short-term mode med lav allokering og tight stop-loss.
- Output lagres til `logs/regime_strategy_signals.csv`.

Start dashboard-server:

```powershell
python dashboard_server.py
```

Start bot i DRY-RUN:

```powershell
python supervisor.py --symbol BTCUSDT --qty 0.001
```

Anbefalt fra na: start alltid via single-runtime skript (stopper gamle instanser og starter nøyaktig en supervisor):

```powershell
.\start_runtime_single.ps1 -Symbol HYPEUSDT -RiskPct 0.06 -EnsureDashboard
```

Ett-klikk variant:

```bat
start_runtime_single.bat
```

Hvis PowerShell blir rÃ¸d pga tegnsett/emoji-feil eller prosess-rot, bruk vaskedame-launcher:

```powershell
.\start_runtime_housekeeper.ps1 -Symbol HYPEUSDT -RiskPct 0.06 -EnsureDashboard
```

Eller ett-klikk:

```bat
start_runtime_housekeeper.bat
```

Direkte manuell oppstart med robust UTF-8 (anbefalt ved terminal-problemer):

```powershell
python -X utf8 -u .\supervisor.py --symbol HYPEUSDT --risk-pct 0.06
```

Ved oppstart skriver launcher alltid runtime-logger hit for rask feilsoking ved tidlig exit:

```text
logs/runtime/supervisor_<SYMBOL>_<TIMESTAMP>.out.log
logs/runtime/supervisor_<SYMBOL>_<TIMESTAMP>.err.log
```

Handelslogg i dashboard hentes na alltid fra permanente filer (`logs/trade_log.csv` + `logs/trade_journal.jsonl`) og merges med state-historikk. Dette gjør at historikken ikke forsvinner ved restart/state-reset.

- Exit-guard er na adaptiv for sma kontoer: `MIN_PROFIT_EXIT_USD` skaleres med kontostorrelse (full terskel fra ca. 500 USDT+) for tidligere gevinstsikring og mindre risiko for at tidlig MFE gis tilbake.

## Auto-Improver Guardian (nar du ikke er hjemme)

For kontinuerlig driftshjelp og lett auto-forbedring finnes en egen vaktmester:

- `auto_improver_guardian.py` kjorer i intervall og gjor folgende automatisk:
	- sjekker at runtime lever (og auto-restarter hvis den er nede)
	- kjorer `live_readiness_gate.py` og `trade_learning_report.py`
	- justerer `profile` i `dashboard_config.json` forsiktig (defensive/aggressive/alpha) basert pa data
	- skriver status til `logs/auto_improver_status.json` og logg til `logs/auto_improver.log`
	- sender Telegram-varsel ved tiltak (hvis token/chat-id er satt)

Kjor en enkelt runde:

```powershell
python auto_improver_guardian.py --once
```

Kjor kontinuerlig (hver 5. min):

```powershell
python auto_improver_guardian.py --interval 300
```

## Portfolio Autoscale (2 -> 3 posisjoner)

For oppsett med 2 samtidige posisjoner na (100 USD per DRY-instans), og automatisk oppskalering til 3 nar kapitalen er hoy nok:

```powershell
python portfolio_autoscale_guardian.py --once --symbols HYPEUSDT,ETHUSDT,DOGEUSDT --base-instances 2 --scale-instances 3 --scale-threshold 300 --risk-pct 0.12 --paper-start 100
```

Kjor kontinuerlig vakt (hver 3. min):

```powershell
python portfolio_autoscale_guardian.py --interval 180 --symbols HYPEUSDT,ETHUSDT,DOGEUSDT --base-instances 2 --scale-instances 3 --scale-threshold 300 --risk-pct 0.12 --paper-start 100
```

- `start_runtime_single.ps1` stotter na `-PaperStart` for DRY-kjoring per instans.
- Guardian holder prioritet i oppgitt symbol-liste og stopper ekstra managed symboler over target-count.
- I live-modus filtrerer guardian na bort gamle DRY-run symboler og holder seg til stottet `TIER1`-univers fra `policy_v3.py`.
- Symbolrekkefolgen kan na re-prioriteres av fersk `alpha_scout.market_candidates`, slik at dagens sterkeste stottede coins brukes for autoscale.
- Aktiv state (`bot_state_<SYMBOL>.json`) inneholder na `watchlist.top_candidates` med topp 5 stottede kandidater for dashboard/API.
- Kritisk kontrollagent ("DevilsAdvocate") kan styres via `dashboard_config.json`:
	- `devils_advocate_enabled`: true/false
	- `devils_advocate_strictness`: 1..3 (1-2 = soft riskodemping, 3 = kan hardblokkere kun ved ekstreme svakheter)

I VS Code Tasks kan du bruke:

- `Auto Improver Guardian (Once)`
- `Auto Improver Guardian (Run)`

Start bot i live-modus:

```powershell
python supervisor.py --symbol BTCUSDT --qty 0.001 --live
```

For rask oppstart av dashboard + dry-run bot i morgen:

```powershell
.\kjor_i_morgen_dryrun.bat
```

- Skriptet starter `dashboard_server.py`, starter `supervisor.py --symbol BTCUSDT --qty 0.001` i eget vindu og apner `http://localhost:8080` automatisk.
- Skriptet stopper gamle `supervisor.py`-prosesser og rydder stale `supervisor.lock` for ren enkelt-instans oppstart.
- Supervisoren bruker i tillegg intern parent/duplikat-dedupe ved oppstart som ekstra sikkerhet.
- Dette er satt opp for dry-run som standard.

Ã…pne deretter:

```text
http://localhost:8080
```

## Separate live-terminaler

Disse er laget som egne, ikke-inngripende dashboarder og bruker ikke `dashboard_server.py` eller `supervisor.py`.

Start separat server:

```powershell
python standalone_terminals_server.py
```

Ã…pne deretter:

```text
http://localhost:8090/crypto_terminal_live.html
http://localhost:8090/economy_terminal_live.html
```

- `crypto_terminal_live.html` er en egen live crypto-terminal med TradingView-widgets, CoinGecko-markedsdata og crypto-nyhetsfeed.
- `economy_terminal_live.html` er en egen live Ã¸konomi-/makroterminal med TradingView-widgets, FX-data og Ã¸konominyheter.
- Disse filene er bevisst holdt separate for Ã¥ unngÃ¥ konflikt med eksisterende bot-dashboard eller annet agentarbeid.

## Isolert live intel-terminal

Denne ligger i egen mappe og er laget spesifikt for live nyheter innen Ã¸konomi, energi, geopolitikk og marked, uten mock-data.

Start den slik:

```powershell
cd live_intel_terminal
python server.py
```

Ã…pne deretter:

```text
http://localhost:8091
```

- Backend henter RSS server-side med egne bakgrunns-workers.
- Frontend leser bare snapshots fra `/api/snapshot` og viser ikke statiske eksempelartikler.
- Denne delen er isolert fra bot-dashboard, supervisor og andre pÃ¥gÃ¥ende endringer.

## Sanntidsflyt

- `market_agent.py` oppdaterer trend, ATR, ADX, Supertrend og BTC-filter.
- `indicator_agent.py` oppdaterer RSI, Stoch, MACD, OBV og VWAP.
- `indicator_agent.py` beregner også EMA50/EMA200-konfluens for `4h`, `12h` og `1d` (`golden/death cross`) som brukes av `coordinator.py` for entry-timing.
- `dashboard.html` viser nå MTF cross-status i indikatorpanelet som `4h | 12h | 1d`, inkludert fargekodet samlet bias.
- `onchain_agent.py` oppdaterer funding rate og open interest.
- `news_agent.py` oppdaterer nyhetssentiment og breaking-flagg.
- `exit_scout_agent.py` vurderer aktiv posisjon for smart exit ved å kombinere trend, indikatorer og enkel backtrack av nylige resultater per symbol.
- `alpha_scout_agent.py` kjører nå hver time som standard og henter alpha-kandidater fra GitHub-repoer, offentlige copy-trading-kilder og likvide altcoin-momentum-markeder.
- `alpha_scout_agent.py` har nå en `core wake`-regel for dashboard-universet (`SOL/DOGE/ZEC/HYPE/QNT/SUI/AVAX/ONDO`): mildere min-terskler for turnover og 24h-move, samt liten prioriteringsbonus for å redusere "sovende" coins i rolige perioder.
- `alpha_scout_agent.py` har nå også en liten `Top50`-bonus for store/likvide coins, slik at shortlist blir mindre dominert av tilfeldige microcaps når markedet er ujevnt.
- `alpha_scout_agent.py` kjører nå som standard med `Top50-only` shortlist (`ALPHA_SCOUT_TOP50_ONLY=1`). Sett `ALPHA_SCOUT_TOP50_ONLY=0` hvis du vil åpne for bredere univers igjen.
- `rally_watch_agent.py` scanner nå et bredt univers (inntil 50 USDT-coins) hvert minutt med nøkterne terskler, og følger `ZECUSDT`/`HYPEUSDT` tettere med egen fokusliste.
- `coordinator.py` har nå egen `VolatilityWatch` for hele dashboard-universet (`BTC/ETH/SOL/DOGE/ZEC/HYPE/SUI/AVAX/QNT`), inkl. alias-normalisering (`HYPERUSDT -> HYPEUSDT`, `LIQ/LIQUID/QUANT -> QNTUSDT`).
- `coordinator.py` beregner nå også `VolatilityHOT`-nærhet per symbol (score + move + likviditet + konfluens), som gir ekstra confidence/leverage når setup er klart.
- `coordinator.py` har nå `LightningOverride` på alle dashboard-coins i `alpha/aggressive`: `PAUSE/GRID` kan overstyres til tidlig trade ved sterk align (trend/supertrend), minimum `3` confirmations og ekstra indikator-konfluens (MACD/OBV/VWAP/RSI), med tydelig tag i reason.
- `VolatilityWatch` bruker sniper-prioritet på `BTCUSDT`, `ZECUSDT` og `QNTUSDT` når momentum er tydelig.
- `coordinator.py` har nå også `ETHSniperShort`: ved sterk bearish konfluens på ETH i flat struktur nær motstand kan beslutningen løftes til `SHORT` med mål om `3x` (innenfor risikocaps).
- `supervisor.py` har nå også en liten `Lightning size floor` for ZEC/HYPE: når `LightningOverride` trigges settes minimum notional via `LIGHTNING_MIN_NOTIONAL_USD` (default `$3`, så langt margin-cap tillater).
- `supervisor.py` håndhever nå minimum gevinstmål før diskresjonær close: standard minst `$3` per trade, og minst `$5` når confidence er høy (>=90).
- `supervisor.py` begrenser nye entries til ca `10` per dag (kan styres via `MAX_TRADES_PER_DAY`) for å unngå overtrading med mikropnl.
- `coordinator.py` setter `LONG`, `SHORT`, `GRID`, `PAUSE` eller `STOP`.
- `coordinator.py` bruker nå et hardt 1h-regimefilter før entry: `ATR(1h) > ATR-MA50`, `|ΔBTC.D 24h| < 1.5pp`, og funding over `0.05%/8h` gir defensiv leverage-cap.
- `coordinator.py` bruker nå også MTF-profit-initiering: ved `12h/1d` headwind strammes TP/SL og aggressivitet reduseres (tidlig gevinstsikring), mens full `12h+1d` alignment lar vinnere løpe lenger.
- Bruk `kjor_i_morgen_dryrun_4t.bat` for en rask script-kopi som starter samme bot-oppsett i 4t-modus (setter `MARKET_INTERVAL_MIN=240`, `INDICATOR_INTERVAL_MIN=240`, `CROSS_INTERVAL_MIN=240`).
- `supervisor.py` håndhever core-universe i immutable guards: `BTCUSDT`, `ETHUSDT`, `SOLUSDT`, `ZECUSDT`, `HYPEUSDT`.
- `supervisor.py` kjører nå en egen `vekkerunde` hver time som sjekker heartbeat-status for alle agenter og logger `OK/DEGRADED/PAUSE` i hovedløkken.
- `supervisor.py` dumper tilstanden til `bot_state.json` hvert 2. sekund.
- `dashboard_server.py` eksponerer ogsÃ¥ `/api/config` for taktikkprofilene i dashboardet.
- `alpha_scout` ligger i state (`/api/state`) med `repo_candidates`, `trader_candidates`, `market_candidates`, `summary` og `source_notes`.
- Topbar viser nå `ALPHA <alder> · CORE <hits>/8` som rask health-sjekk for alpha-refresh + core-univers coverage.

## Taktikkprofiler

- `Auto` er standard og lar boten bruke balansen i dagens regelsett.
- `Defensive` krever sterkere signaler og er mer forsiktig i usikre markeder.
- `Aggressive` senker terskler og lar boten folge trend mer aktivt.
- I `Aggressive` er entry-terskler ytterligere lettet: lavere confidence/margin-krav, raskere squeeze-override og mindre streng strategist-demper for at BTC-handler skal kunne utloses tidligere i tydelige trendoppsett.
- `Sideways taktikk` kan settes til `Auto`, `Grid`, `Pause` eller `Trend follow` direkte fra tactics-gardinen i dashboardet.
- `pattern_agent.py` fungerer na som en coach som overvaker regime, trade-kvalitet og nylig ytelse, og kan auto-oppdatere `dashboard_config.json` (`profile` + `sideways_mode`) med innebygd cooldown for a unnga hyppig flapping.
- I sideveis-marked bruker `coordinator.py` nÃ¥ ogsÃ¥ en liten mean-reversion-logikk med lav gearing for Ã¥ utnytte oversolgte/overkjopte ytterpunkter i lav ADX, i stedet for Ã¥ falle direkte tilbake til bare `GRID` eller `PAUSE`.
- `supervisor.py` holder nÃ¥ ogsÃ¥ range-posisjoner lenger i lave ADX-/squeeze-regimer og lukker/reverserer ikke automatisk ved fÃ¸rste `PAUSE`, `GRID` eller svake motsignal, sÃ¥ lenge range-strukturen fortsatt ser intakt ut.
- `supervisor.py` har nå en kontrollert `early-entry` for aller første trade i ny runtime: ved høy confidence kan første entry gå uten ekstra bekreftelsesrunde/konfidensgulv. Styres med `SUPERVISOR_EARLY_ENTRY_ENABLE` (default `1`) og `SUPERVISOR_EARLY_ENTRY_MIN_CONF` (default `72`).
- `supervisor.py` bruker `VolatilityHOT`-tag fra coordinator til en moderat ekstra størrelse/giring på dashboard-coins når beslutningen allerede er directional med høy confidence.
- `supervisor.py` har nå `TopSellWatch` for LONG-posisjoner: ved tydelig pullback fra lokal topp + svake bearish varsler ("små piler"-mønster via indikatorer) lukkes posisjonen for gevinstsikring nær topp.
- `TopSellWatch` og `exit_scout_agent.py` er nå også skjerpet for `LightningOverride`-trades: eget gevinstgulv (default `$9`) og raskere gevinstsikring når "små piler" / topp-fade begynner å dukke opp.
- `exit_scout_agent.py` speiler nå også chartets `⚡▼`-idé i backend via en `LuxSell`-proxy: RSI-rejection fra overkjøpt, MACD histogram kryss ned, prisfade under referanse og flow-svekkelse kan trigge tidligere gevinstsikring.
- Retningshandler er normalt capped til `4x`, men `BTCUSDT` kan bruke opptil `10x` i sjeldne high-conviction `LONG`-setups med sterk trend, volum, MTF-align, positivt momentum og uten aktiv bearish breaking-news-blokkering.
- I `alpha`-profil skalerer `supervisor.py` nÃ¥ opp minimum margin-andel for smÃ¥ kontoer (`equity <= 25`) basert pÃ¥ confidence, slik at kapital faktisk blir satt i arbeid i stedet for Ã¥ ligge passivt.
- Eksponeringscap i sizing tolkes nÃ¥ som `notional/equity` (effektiv gearing) og justeres adaptivt i `alpha` etter kontostÃ¸rrelse, i stedet for Ã¥ bli overstram av dobbel leverage-multiplikasjon.
- Standard-risiko for `alpha` er nÃ¥ hÃ¸yere (`--risk-pct 0.06`, `--max-risk-pct 0.65`), og smÃ¥ kontoer kan i sterk confidence fÃ¥ en egen turbo-gulvlogikk for stÃ¸rre posisjonseffekt per trade.
- `coordinator.py` tillater nÃ¥ hÃ¸yere leverage pÃ¥ altcoins i `alpha` ved tydelig bull-setup, slik at DOGE ikke lÃ¥ses unÃ¸dig til lav gearing nÃ¥r markedet faktisk er med.
- `coordinator.py` har nÃ¥ en adaptiv degen-motor som leser `brain.json` per setup (`regime|edge|retning`): kroniske tapere blokkeres automatisk, mot-trend `SHORT` i sterk bull stoppes uten solid historikk, og dokumenterte vinnere fÃ¥r confidence/leverage-boost.
- Adaptiv degen er videre skjerpet for nattkjoring: tidlig hard-blokk ved tydelig negativ setup-PnL, innebygd loss-streak-throttle (2 tap pa rad demper risiko, 3 tap pa rad gir midlertidig pause) og confidence-cap pa news-drevne LONG-signaler uten full intern teknisk bekreftelse.
- Adaptiv degen har nå også tidlig `THROTTLE`: når setup har svak edge tidlig (lav WR + negativ PnL) dempes confidence og leverage før full blokkering.
- `alpha_scout_agent.py` har nå `safe alpha`-vern: ekstreme 24h-moves utenfor core/top50 filtreres bort, overopphetede movers får score-penalty, og mer modne top50-momentum-setups får liten kvalitetsbonus.
- Alpha er na justert mot mer convex payoff: lavere brems i alpha ved tapstreak, hoyere TP-multiplikator i sterke setups, lengre holdetid og trailing som i mindre grad tar tidlig break-even i momentumfaser.
- Mikro-PnL-stoy filtreres na bort: trades med absolutt netto-PnL under $1 ignoreres i brain-laering og loss-streak-vurdering, slik at boten ikke overtilpasser pa irrelevante cent-bevegelser.
- I tillegg er diskresjonare exits (reversal/time-cap/DRY TP) hardblokkert for positiv PnL under $1; boten holder da posisjonen videre til enten storre gevinst eller annen risikostyrt exit.

## Breaking news

- `Breaking bearish` setter boten i `PAUSE` hvis signalene er uklare, men kan gi `SHORT` ved sterk bekreftelse.
- `Breaking bearish` hardblokkerer ikke lenger automatisk pga. perifere kryptonyheter; hard blokk brukes primart ved BTC-/makro-/systemiske hendelser, ellers far signalet konkurrere mot trend, squeeze-override og Ã¸vrige markedssignaler.
- `Breaking bullish` er ikke nok alene. Boten krever flere bekreftelser fra trend, supertrend, BTC-filter, momentum, RSI og onchain fÃ¸r den blir offensiv.
- Dashboardet markerer breaking news tydelig i rodt og viser om bullish nyhet faktisk er bekreftet i modellen.
- `news_agent.py` bruker nÃ¥ ogsÃ¥ `Polymarket` som egen signalgiver og fletter sannsynlighetsmarkedene sammen med RSS, breaking news, Trump-relaterte nyheter og Truth Social-relaterte omtaler.
- `news_agent.py` følger også `banterbubbles.com` indirekte via `GNews-BanterBubbles` (Google News site-feed) for bubble-drevet nyhetskontekst.
- `news_agent.py` beregner i tillegg et eget `SoMe Impuls`-signal fra Trump/X/Truth Social-relaterte overskrifter i et kort tidsvindu (20 min), med forslag til retning (`LONG`/`SHORT`) og innebygd leverage-cap (`2x-3x`) som brukes av `coordinator.py`.
- Polymarket kan gi et ikke-breaking `BULLISH` eller `BEARISH` bias som veier inn hos veilederen, men det overstyrer ikke alene Ã¸vrige markedsfilter.
- Polymarket-filteret er strammet inn slik at langtids- og meme-markeder som `before GTA VI` og 2028-spekuasjon filtreres bort, mens BTC-, makro-, tariff- og geopolitikkmarkeder med faktisk volum prioriteres.

## Ekstra kilder

- `news_agent.py` aggregerer 16 standardkilder i parallell og oppdaterer hver `90s`.
- Standardlisten er: `CoinTelegraph`, `Bitcoin.com`, `CoinDesk`, `Decrypt`, `BeInCrypto`, `CryptoNews`, `CoinGape`, `The Block`, `DL News`, `Bitcoin Magazine`, `CNBC Crypto`, `Yahoo Finance`, `MarketWatch`, `Reuters Business`, `Trading Economics`, `Investing.com`.
- Du kan legge til egne mirrors eller aggregatorer via `EXTRA_NEWS_FEEDS`.
- For X-kontoer eller Telegram-kanaler bruker du RSS/Atom-mirrors via `X_RSS_FEEDS` og `TELEGRAM_RSS_FEEDS`.
- Reddit- eller Google News-feeds kan kobles inn via `REDDIT_RSS_FEEDS` og `GOOGLE_NEWS_FEEDS`.
- Breaking bearish kan gi `SHORT` hvis nyheten er bekreftet av flere markedssignaler. Hvis ikke gar boten til `PAUSE`.

## Viktig

- Dashboardet viser ikke noe nyttig fÃ¸r `supervisor.py` kjÃ¸rer.
- FÃ¸rste komplette datasett kan bruke rundt 60-75 sekunder fordi agentene mÃ¥ hente inn fÃ¸rste runde med marked- og indikatorverdier.
- Test alltid i DRY-RUN eller testnet fÃ¸r live-kjÃ¸ring.

## SystemPrompt v3 (single source of truth)

- Aktiv policy ligger i `SYSTEMPROMPT_v3.md` og kodekonstanter i `policy_v3.py`.
- Immutable risk er satt for kontrollert trykk: `base_risk_pct=0.12` og `risk_pct_max=0.18`.
- `regime_agent.py` kjÃ¸rer hvert 15. minutt og skriver regimeskift til `regime_switches.jsonl`.
- `regime_agent.py` klassifiserer nÃ¥ med deterministisk walk-forward: hver bar evalueres via fresh replay av historikk, slik at hysteresis bygges fra historiske data alene og ikke fra skjÃ¸r intern minnetilstand.
- `runtime_config.py` har RiskGuard-veto pÃ¥ self-tuning mot immutable-seksjonen (5A) og logger avslag til `audit.log`.
- Top-kandidat-rotasjon styres av `top_candidate_rotation` i `dashboard_config.json` (default `true`).
- `start_runtime_single.ps1` er strammet inn med PID-basert stabilitetsvindu; den feiler eksplisitt hvis supervisor ikke overlever oppstart, og viser nÃ¸yaktig runtime-loggsti.
- FÃ¸r live: kjÃ¸r `python backtest_regime.py --years 2` og verifiser edge + regime-skift per symbol.

## Funding Fade backtest

- `backtest.py` kjÃ¸rer en lokal funding-fade backtest mot offentlig Bybit-historikk.
- Scriptet skriver alltid artefakter til `logs/`, ogsÃ¥ nÃ¥r resultatet er `0` trades.
- Ved `0` trades fÃ¥r du fortsatt tom trade-CSV, egen diagnose-CSV, vanlig HTML-rapport og `diagnostic_*.html` med funding-profiler, threshold-tabell og foreslÃ¥tt `--funding`-verdi.
- StandardkjÃ¸ring bruker nÃ¥ symbolspesifikk `funding-map` for `BTCUSDT`, `ETHUSDT` og `SOLUSDT`, med global `--funding` som fallback for andre symboler.
- Du kan overstyre dette med `--funding-map BTCUSDT:0.0084,ETHUSDT:0.0100,SOLUSDT:0.0163` eller bruke kun global fallback via `--funding`.
- Diagnostikken logger nÃ¥ ogsÃ¥ hvilke signalregler som oftest stopper kandidater etter funding-filteret, bÃ¥de i terminalen og i diagnosefilene.

