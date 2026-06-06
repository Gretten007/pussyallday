"""
alpha_scout_agent.py – Daglig speider for alpha-kilder.

Kjører periodisk (standard hver 24h) og samler:
1) Høy-kvalitets GitHub-repoer for trading/infra.
2) Offentlige copy-trading-profiler (der API er tilgjengelig).
3) Altcoin-momentum med høy likviditet fra Bybit.

Resultat skrives til state.alpha_scout og heartbeat.
"""
from __future__ import annotations

import math
import os
import time
from datetime import datetime, timezone

import requests

from state import SharedState

SCOUT_INTERVAL_SECONDS = int(os.getenv("ALPHA_SCOUT_INTERVAL_SECONDS", str(60 * 60)))
REQUEST_TIMEOUT_SECONDS = 12
MAX_REPO_CANDIDATES = 12
MAX_TRADER_CANDIDATES = 10
MAX_MARKET_CANDIDATES = 20
TOP50_ONLY_DEFAULT = os.getenv("ALPHA_SCOUT_TOP50_ONLY", "1").strip().lower() in {"1", "true", "yes", "on"}
ALT_PRIORITY_SYMBOLS = {"ZECUSDT", "HYPEUSDT"}
SAFE_ALPHA_MAX_ABS_MOVE_PCT = float(os.getenv("SAFE_ALPHA_MAX_ABS_MOVE_PCT", "55"))
SAFE_ALPHA_HARD_EXCLUDE_ABS_MOVE_PCT = float(os.getenv("SAFE_ALPHA_HARD_EXCLUDE_ABS_MOVE_PCT", "80"))
CORE_WAKE_SYMBOLS = {
    "SOLUSDT", "DOGEUSDT", "ZECUSDT", "HYPEUSDT", "QNTUSDT", "SUIUSDT", "AVAXUSDT", "ONDOUSDT",
}
TOP50_PRIORITY_SYMBOLS = {
    "BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT", "ADAUSDT", "TRXUSDT", "TONUSDT",
    "AVAXUSDT", "SUIUSDT", "LINKUSDT", "DOTUSDT", "LTCUSDT", "BCHUSDT", "XLMUSDT", "HBARUSDT", "SHIBUSDT",
    "UNIUSDT", "ATOMUSDT", "ETCUSDT", "APTUSDT", "NEARUSDT", "FILUSDT", "OPUSDT", "ARBUSDT", "INJUSDT",
    "AAVEUSDT", "MKRUSDT", "QNTUSDT", "ALGOUSDT", "VETUSDT", "SEIUSDT", "TIAUSDT", "GRTUSDT", "SANDUSDT",
    "MANAUSDT", "THETAUSDT", "EGLDUSDT", "FLOWUSDT", "AXSUSDT", "RUNEUSDT", "PEPEUSDT", "ICPUSDT", "FETUSDT",
    "RENDERUSDT", "WLDUSDT", "JUPUSDT", "TAOUSDT", "ONDOUSDT", "ZECUSDT", "HYPEUSDT",
}

GITHUB_SEARCH_QUERIES = [
    "crypto trading bot language:python",
    "quant trading crypto language:python",
    "market making crypto bot language:python",
    "orderflow crypto trading language:python",
]
REPO_KEYWORDS = [
    "crypto", "trading", "trade", "bot", "quant", "orderbook", "market-maker",
    "marketmaking", "arbitrage", "defi", "exchange", "bybit", "binance", "signal",
]

BYBIT_TICKERS_URL = "https://api.bybit.com/v5/market/tickers"
GITHUB_SEARCH_URL = "https://api.github.com/search/repositories"
GITHUB_TRENDING_URL = "https://github.com/trending"
# Uoffisiell/offentlig endpoint kan endre seg; agenten degraderer grasiøst ved feil.
BINANCE_COPY_URL = "https://www.binance.com/bapi/futures/v1/friendly/future/copy-trade/home-page/query-list"


def _safe_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except Exception:
        return default


def _fetch_github_candidates() -> tuple[list[dict], list[str]]:
    notes: list[str] = []
    token = os.getenv("GITHUB_TOKEN", "").strip()
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "GridGrim-AlphaScout/1.0",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    candidates: dict[str, dict] = {}
    now = datetime.now(timezone.utc)

    for query in GITHUB_SEARCH_QUERIES:
        try:
            resp = requests.get(
                GITHUB_SEARCH_URL,
                params={"q": query, "sort": "stars", "order": "desc", "per_page": 20},
                headers=headers,
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            if resp.status_code == 403:
                notes.append("GitHub rate-limit truffet (bruk GITHUB_TOKEN for høyere grense).")
                continue
            resp.raise_for_status()
            data = resp.json()
            items = data.get("items", [])
        except Exception as exc:
            notes.append(f"GitHub-søk feilet for '{query}': {exc}")
            continue

        for item in items:
            full_name = str(item.get("full_name") or "").strip()
            if not full_name:
                continue

            stars = int(item.get("stargazers_count") or 0)
            forks = int(item.get("forks_count") or 0)
            pushed_at_raw = str(item.get("pushed_at") or "")
            pushed_age_days = 9999.0
            if pushed_at_raw:
                try:
                    pushed_dt = datetime.fromisoformat(pushed_at_raw.replace("Z", "+00:00"))
                    pushed_age_days = max(0.0, (now - pushed_dt).total_seconds() / 86400.0)
                except Exception:
                    pushed_age_days = 9999.0

            freshness = max(0.0, 30.0 - min(30.0, pushed_age_days))
            quality_score = (
                min(45.0, stars / 250.0)
                + min(20.0, forks / 80.0)
                + freshness
            )

            description = str(item.get("description") or "").strip()
            lang = str(item.get("language") or "").strip() or "Unknown"
            repo = {
                "name": full_name,
                "url": item.get("html_url") or "",
                "stars": stars,
                "forks": forks,
                "language": lang,
                "updated": pushed_at_raw,
                "score": round(quality_score, 2),
                "note": (description[:180] + "...") if len(description) > 180 else description,
            }

            prev = candidates.get(full_name)
            if prev is None or repo["score"] > prev["score"]:
                candidates[full_name] = repo

    ranked = sorted(candidates.values(), key=lambda x: x["score"], reverse=True)
    if ranked:
        return ranked[:MAX_REPO_CANDIDATES], notes

    # Fallback når GitHub API er rate-limited uten token.
    fallback, fb_notes = _fetch_github_html_search_fallback()
    notes.extend(fb_notes)
    if fallback:
        return fallback[:MAX_REPO_CANDIDATES], notes

    fallback2, fb_notes2 = _fetch_github_trending_fallback()
    notes.extend(fb_notes2)
    return fallback2[:MAX_REPO_CANDIDATES], notes


def _repo_relevant(name: str) -> bool:
    lowered = name.lower()
    return any(k in lowered for k in REPO_KEYWORDS)


def _fetch_github_html_search_fallback() -> tuple[list[dict], list[str]]:
    notes: list[str] = []
    import re

    out: dict[str, dict] = {}
    for query in GITHUB_SEARCH_QUERIES:
        try:
            resp = requests.get(
                "https://github.com/search",
                params={"q": query, "type": "repositories", "s": "stars", "o": "desc"},
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            resp.raise_for_status()
            html = resp.text
        except Exception as exc:
            notes.append(f"GitHub HTML-søk feilet for '{query}': {exc}")
            continue

        names = re.findall(r'href="/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)"', html)
        rank = 0
        for name in names:
            if not _repo_relevant(name):
                continue
            if name in out:
                continue
            rank += 1
            if rank > 20:
                break
            out[name] = {
                "name": name,
                "url": f"https://github.com/{name}",
                "stars": 0,
                "forks": 0,
                "language": "Unknown",
                "updated": "",
                "score": round(max(1.0, 35.0 - rank), 2),
                "note": "GitHub HTML search fallback",
            }

    ranked = sorted(out.values(), key=lambda x: x["score"], reverse=True)
    if ranked:
        notes.append("GitHub API rate-limit: brukte HTML-search fallback for repo-kandidater.")
    return ranked, notes


def _fetch_github_trending_fallback() -> tuple[list[dict], list[str]]:
    notes: list[str] = []
    try:
        resp = requests.get(
            GITHUB_TRENDING_URL,
            params={"since": "daily"},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        resp.raise_for_status()
        html = resp.text
    except Exception as exc:
        return [], [f"GitHub trending fallback feilet: {exc}"]

    import re

    # Match typiske trending-lenker: /owner/repo
    raw = re.findall(r'href="/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)"', html)
    seen: set[str] = set()
    out: list[dict] = []
    for idx, name in enumerate(raw):
        if name in seen:
            continue
        seen.add(name)
        # Kun første 25 unike for å unngå støy.
        if len(out) >= 25:
            break
        if not _repo_relevant(name):
            continue

        out.append(
            {
                "name": name,
                "url": f"https://github.com/{name}",
                "stars": 0,
                "forks": 0,
                "language": "Unknown",
                "updated": "",
                "score": round(max(1.0, 30.0 - idx), 2),
                "note": "GitHub trending fallback (API rate-limit)",
            }
        )

    if out:
        notes.append("GitHub API rate-limit: brukte trending-fallback for repo-kandidater.")
    else:
        notes.append("GitHub trending fallback ga ingen kandidater.")
    return out, notes


def _fetch_binance_copy_candidates() -> tuple[list[dict], list[str]]:
    notes: list[str] = []
    payload = {
        "pageNumber": 1,
        "pageSize": 20,
        "timeRange": "7D",
        "dataType": "ROI",
    }
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Content-Type": "application/json",
    }

    try:
        resp = requests.post(
            BINANCE_COPY_URL,
            json=payload,
            headers=headers,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        notes.append(f"Binance copy-trading API utilgjengelig: {exc}")
        return [], notes

    rows = data.get("data", {}).get("list") or data.get("data") or data.get("list") or []
    if not isinstance(rows, list):
        notes.append("Binance copy-trading ga uventet svarformat.")
        return [], notes

    out: list[dict] = []
    for row in rows:
        roi = _safe_float(row.get("roi") or row.get("roi7d") or row.get("weeklyRoi"), 0.0)
        pnl = _safe_float(row.get("pnl") or row.get("profit") or row.get("pnlAmount") or row.get("aum"), 0.0)
        followers = int(_safe_float(row.get("followerCount") or row.get("copierCount") or row.get("currentCopyCount") or 0, 0))
        if followers < 50:
            continue
        score = max(0.0, roi) * 0.65 + min(40.0, followers / 40.0) + min(20.0, pnl / 100.0)
        out.append(
            {
                "name": str(row.get("nickName") or row.get("nickname") or row.get("traderName") or "unknown"),
                "platform": "Binance",
                "roi_7d_pct": round(roi, 2),
                "pnl": round(pnl, 2),
                "followers": followers,
                "score": round(score, 2),
            }
        )

    out.sort(key=lambda x: x["score"], reverse=True)
    if not out:
        notes.append("Ingen Binance-kandidater passerte minstekrav (followers/ROI).")
    return out[:MAX_TRADER_CANDIDATES], notes


def _fetch_liquid_alt_momentum() -> tuple[list[dict], list[str]]:
    notes: list[str] = []
    try:
        resp = requests.get(
            BYBIT_TICKERS_URL,
            params={"category": "linear"},
            timeout=REQUEST_TIMEOUT_SECONDS,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        resp.raise_for_status()
        rows = resp.json().get("result", {}).get("list", [])
    except Exception as exc:
        return [], [f"Bybit ticker-søk feilet: {exc}"]

    # Kontekst: sjekk om BTC er under press. Da leter vi ekstra etter alt-rotasjon.
    btc_row = next((r for r in rows if str(r.get("symbol") or "") == "BTCUSDT"), None)
    btc_chg_pct = _safe_float((btc_row or {}).get("price24hPcnt"), 0.0) * 100.0

    candidates: list[dict] = []
    for row in rows:
        symbol = str(row.get("symbol") or "")
        if not symbol.endswith("USDT"):
            continue
        if symbol in {"BTCUSDT", "ETHUSDT"}:
            continue

        if TOP50_ONLY_DEFAULT and symbol not in TOP50_PRIORITY_SYMBOLS:
            continue

        chg_pct = _safe_float(row.get("price24hPcnt"), 0.0) * 100.0
        turnover = _safe_float(row.get("turnover24h"), 0.0)
        last_price = _safe_float(row.get("lastPrice"), 0.0)

        # Core-universet skal ikke sovne helt i roligere marked.
        min_turnover = 2_000_000 if symbol in CORE_WAKE_SYMBOLS else 8_000_000
        min_abs_move = 0.6 if symbol in CORE_WAKE_SYMBOLS else 4.0
        if turnover < min_turnover:
            continue
        abs_move_pct = abs(chg_pct)
        if abs_move_pct < min_abs_move:
            continue

        # Risikovern: ignorer ekstreme 24h-moves utenfor core/top50 (typisk pump/dump-støy).
        if (
            abs_move_pct >= SAFE_ALPHA_HARD_EXCLUDE_ABS_MOVE_PCT
            and symbol not in CORE_WAKE_SYMBOLS
            and symbol not in TOP50_PRIORITY_SYMBOLS
        ):
            continue

        score = abs(chg_pct) * 1.7 + min(40.0, math.log10(max(turnover, 1.0)) * 6.0)

        # Overheat-penalty: demper kandidater som allerede har flyttet veldig mye.
        overheat_penalty = 0.0
        if (
            abs_move_pct > SAFE_ALPHA_MAX_ABS_MOVE_PCT
            and symbol not in CORE_WAKE_SYMBOLS
        ):
            overheat_penalty = min(35.0, (abs_move_pct - SAFE_ALPHA_MAX_ABS_MOVE_PCT) * 1.2)
            score -= overheat_penalty

        # Rotasjonsbonus: når BTC faller og alt går opp, prioriteres disse kandidatene.
        rotation_bonus = 0.0
        if btc_chg_pct <= -0.8 and chg_pct > 0:
            rotation_bonus = min(18.0, abs(btc_chg_pct) * 5.0 + min(8.0, chg_pct * 0.5))
            score += rotation_bonus

        # ZEC/HYPE holdes ekstra synlig når de viser styrke.
        priority_bonus = 0.0
        if symbol in ALT_PRIORITY_SYMBOLS and chg_pct > 0:
            priority_bonus = 6.0 if symbol == "ZECUSDT" else 4.0
            score += priority_bonus
        elif symbol in CORE_WAKE_SYMBOLS:
            priority_bonus = 2.0
            score += priority_bonus

        top50_bonus = 0.0
        if symbol in TOP50_PRIORITY_SYMBOLS:
            # Store/likvide coins skal få en liten edge når score ellers er jevn.
            top50_bonus = 2.5 if turnover >= 10_000_000 else 1.0
            score += top50_bonus

        quality_bonus = 0.0
        if symbol in TOP50_PRIORITY_SYMBOLS and turnover >= 20_000_000 and 2.0 <= abs_move_pct <= 18.0:
            # Favoriser mer modne momentum-setups framfor sent jag i ekstreme spikes.
            quality_bonus = 3.0
            score += quality_bonus

        regime_note = ""
        if rotation_bonus > 0:
            regime_note = f"BTC↓ {btc_chg_pct:.2f}% mens alt↑"
        if priority_bonus > 0:
            regime_note = (regime_note + " | " if regime_note else "") + f"Priority {symbol.replace('USDT','')}"
        if top50_bonus > 0:
            regime_note = (regime_note + " | " if regime_note else "") + "Top50"
        if quality_bonus > 0:
            regime_note = (regime_note + " | " if regime_note else "") + "Quality"
        if overheat_penalty > 0:
            regime_note = (regime_note + " | " if regime_note else "") + "OverheatPenalty"

        candidates.append(
            {
                "symbol": symbol,
                "price": round(last_price, 6),
                "change24_pct": round(chg_pct, 2),
                "turnover24h": round(turnover, 2),
                "bias": "LONG" if chg_pct > 0 else "SHORT",
                "btc_change24_pct": round(btc_chg_pct, 2),
                "rotation_bonus": round(rotation_bonus, 2),
                "priority_bonus": round(priority_bonus, 2),
                "top50_bonus": round(top50_bonus, 2),
                "quality_bonus": round(quality_bonus, 2),
                "overheat_penalty": round(overheat_penalty, 2),
                "regime_note": regime_note,
                "score": round(score, 2),
            }
        )

    candidates.sort(key=lambda x: x["score"], reverse=True)
    if not candidates:
        notes.append("Ingen likvide alt-momentum kandidater fant i dette vinduet.")
    else:
        if btc_chg_pct <= -0.8:
            notes.append(
                f"Rotasjonsmodus aktiv: BTC {btc_chg_pct:.2f}% 24h, alt-runnere prioritert."
            )
        zec = next((c for c in candidates if c.get("symbol") == "ZECUSDT"), None)
        if zec is not None:
            notes.append(
                f"ZEC overvåkes: {zec.get('change24_pct', 0):.2f}% 24h, score {zec.get('score', 0):.1f}."
            )
    return candidates[:MAX_MARKET_CANDIDATES], notes


def _build_summary(repos: list[dict], traders: list[dict], markets: list[dict]) -> str:
    top_repo = repos[0]["name"] if repos else "ingen"
    top_trader = traders[0]["name"] if traders else "ingen"
    top_market = markets[0]["symbol"] if markets else "ingen"
    return (
        f"Alpha scout oppdatert: repo={top_repo}, trader={top_trader}, marked={top_market}"
    )


def run(state: SharedState) -> None:
    print(f"[AlphaScout] Starter alpha-speider (repo/copy-trading/momentum) hver {SCOUT_INTERVAL_SECONDS//60} min...")
    from agent_health import heartbeat

    while state.is_running:
        start_ts = time.time()
        status = "OK"
        source_notes: list[str] = []

        try:
            repos, repo_notes = _fetch_github_candidates()
            traders, trader_notes = _fetch_binance_copy_candidates()
            markets, market_notes = _fetch_liquid_alt_momentum()
            source_notes.extend(repo_notes)
            source_notes.extend(trader_notes)
            source_notes.extend(market_notes)

            if not repos and not traders and not markets:
                status = "DEGRADED"
                summary = "Alpha scout fant ingen kandidater i denne runden"
            else:
                summary = _build_summary(repos, traders, markets)

            next_run = start_ts + SCOUT_INTERVAL_SECONDS
            state.set_alpha_scout(
                status=status,
                summary=summary,
                repo_candidates=repos,
                trader_candidates=traders,
                market_candidates=markets,
                source_notes=source_notes[:20],
                last_run=start_ts,
                next_run=next_run,
                updated=time.time(),
            )

            heartbeat(
                "alpha_scout",
                status,
                {
                    "repos": len(repos),
                    "traders": len(traders),
                    "markets": len(markets),
                },
            )
            print(
                f"[AlphaScout] {status} | repo={len(repos)} trader={len(traders)} marked={len(markets)}"
            )

        except Exception as exc:
            status = "ERROR"
            msg = str(exc)
            state.set_alpha_scout(
                status=status,
                summary=f"Alpha scout-feil: {msg[:120]}",
                source_notes=[msg[:200]],
                last_run=start_ts,
                next_run=start_ts + SCOUT_INTERVAL_SECONDS,
                updated=time.time(),
            )
            heartbeat("alpha_scout", "ERROR", {"error": msg[:120]})
            print(f"[AlphaScout] ERROR: {msg}")

        # Sov i korte blokker for rask stopp ved shutdown.
        # Send heartbeat i venteperioden slik watchdog ikke markerer agenten som "stille".
        slept = 0
        while state.is_running and slept < SCOUT_INTERVAL_SECONDS:
            chunk = min(30, SCOUT_INTERVAL_SECONDS - slept)
            time.sleep(chunk)
            slept += chunk
            heartbeat(
                "alpha_scout",
                status,
                {
                    "sleep_s": int(max(0, SCOUT_INTERVAL_SECONDS - slept)),
                    "next_run": int(start_ts + SCOUT_INTERVAL_SECONDS),
                },
            )
