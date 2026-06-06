# Live Intel Terminal

Dette er en helt separat live nyhetsterminal for økonomi, energi, geopolitikk og marked.

## Hvorfor denne finnes

- Den bruker **ingen mock-data**.
- Den henter RSS **server-side** i stedet for via `rss2json` i nettleseren.
- Den ligger i egen mappe og berorer ikke `dashboard_server.py`, `supervisor.py` eller botten.

## Hvordan den holder seg oppdatert

- Egne bakgrunns-workers henter kilder per gruppe: `markets`, `nordic`, `geopolitics`, `crypto`.
- Backend bygger et ferskt snapshot hvert `90s`.
- Frontend henter nytt snapshot hvert `15s` og viser bare ekte artikler fra backend.

## Kjoring

```powershell
python server.py
```

Deretter:

```text
http://localhost:8091
```