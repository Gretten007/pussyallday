# Opus 2. runde - presis review

Bruk denne reviewen som kontekst, men IKKE anta at alt er riktig. Vi har allerede evaluert første runde.

Mål:
1. Behold beastmode-tactic der data er fersk og edge er dokumentert.
2. Prioriter kun defensive tillegg med hoy overlevelsesverdi.
3. Ingen bred de-tuning av aggressiv logikk uten sterk evidens.

## Ground truth fra vår kodebase (allerede håndtert)
- Live restart reconcile av åpen posisjon fra børs er implementert.
- DD-referanser persisteres over restart.
- Readiness gate er strammet (50 trades + R-multiple).
- Risk/leverage caps er allerede hard-clampet i runtime.

## Vår policy for forslag
Kategoriser hvert forslag slik:
- ACCEPT: tydelig bug/risk med lav endringskost
- HOLD: mulig riktig, men krever mer data/backtest
- REJECT: strider mot eksisterende hard guards eller svekker beastmode unodig

For hvert forslag du gir:
- Evidens i kode
- Forventet effekt
- Risiko for alpha-demping
- Minimal patch (hvis ACCEPT)

## Leveranseformat
- Topp 5 ACCEPT (hoyest ROI)
- Topp 5 HOLD/REJECT med kort begrunnelse
- Mini valideringsplan (maks 8 punkter)

## Viktig
- Ikke foreslå endringer som deaktiverer aggressive setup globalt.
- Ikke introduser store arkitekturendringer.
- Hold deg til små, verifiserbare patcher.
