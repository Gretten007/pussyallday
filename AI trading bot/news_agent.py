"""
news_agent.py – Aggregerer nyheter fra flere RSS-kilder i parallell.
Oppdaterer hvert 90. sekund og markerer breaking news med bullish/bearish bias.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse
import json
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
import os

import requests
import polymarket_calib

sys.path.insert(0, str(Path(__file__).parent.parent))
from state import SharedState

# RSS-feeds (krever ingen API-nøkkel)
DEFAULT_FEED_SOURCES = [
    # ── Kjernemedier ──────────────────────────────────────────────────────────
    {"name": "CoinTelegraph",    "url": "https://cointelegraph.com/rss"},
    {"name": "Bitcoin.com",      "url": "https://news.bitcoin.com/feed/"},
    {"name": "CoinDesk",         "url": "https://www.coindesk.com/arc/outboundfeeds/rss/"},
    {"name": "Decrypt",          "url": "https://decrypt.co/feed"},
    {"name": "BeInCrypto",       "url": "https://beincrypto.com/feed/"},
    {"name": "CryptoNews",       "url": "https://cryptonews.com/news/feed/"},
    {"name": "Bitcoin Magazine", "url": "https://bitcoinmagazine.com/.rss/full/"},
    {"name": "Investing.com",    "url": "https://www.investing.com/rss/news_301.rss"},
    # ── Google News – tematiske søk (fanget opp før mediene publiserer) ──────
    {"name": "GNews-Breaking",   "url": "https://news.google.com/rss/search?q=bitcoin+OR+crypto+breaking&hl=en-US&gl=US&ceid=US:en"},
    {"name": "GNews-ETF",        "url": "https://news.google.com/rss/search?q=bitcoin+ETF+approval+OR+SEC+crypto&hl=en-US&gl=US&ceid=US:en"},
    {"name": "GNews-Hack",       "url": "https://news.google.com/rss/search?q=crypto+hack+OR+exploit+OR+stolen&hl=en-US&gl=US&ceid=US:en"},
    {"name": "GNews-Regulation", "url": "https://news.google.com/rss/search?q=crypto+regulation+OR+ban+OR+legislation&hl=en-US&gl=US&ceid=US:en"},
    {"name": "GNews-Macro",      "url": "https://news.google.com/rss/search?q=fed+interest+rate+OR+inflation+OR+tariff+crypto&hl=en-US&gl=US&ceid=US:en"},
    {"name": "CoinGape",         "url": "https://news.google.com/rss/search?q=site:coingape.com+crypto&hl=en-US&gl=US&ceid=US:en"},
    {"name": "The Block",        "url": "https://news.google.com/rss/search?q=site:theblock.co+crypto&hl=en-US&gl=US&ceid=US:en"},
    {"name": "DL News",          "url": "https://news.google.com/rss/search?q=site:dlnews.com+crypto&hl=en-US&gl=US&ceid=US:en"},
    {"name": "CNBC Crypto",      "url": "https://news.google.com/rss/search?q=site:cnbc.com+crypto&hl=en-US&gl=US&ceid=US:en"},
    {"name": "Reuters Crypto",   "url": "https://news.google.com/rss/search?q=site:reuters.com+bitcoin+OR+cryptocurrency&hl=en-US&gl=US&ceid=US:en"},
    {"name": "Yahoo Finance",    "url": "https://finance.yahoo.com/news/rssindex"},
    {"name": "MarketWatch",      "url": "http://feeds.marketwatch.com/marketwatch/topstories/"},
    {"name": "GNews-Trump",      "url": "https://news.google.com/rss/search?q=Trump+crypto+OR+Trump+tariff+OR+Trump+bitcoin&hl=en-US&gl=US&ceid=US:en"},
    {"name": "GNews-TruthSocial", "url": "https://news.google.com/rss/search?q=Truth+Social+Trump+crypto+OR+Truth+Social+tariff&hl=en-US&gl=US&ceid=US:en"},
    {"name": "GNews-BanterBubbles", "url": "https://news.google.com/rss/search?q=site:banterbubbles.com+crypto&hl=en-US&gl=US&ceid=US:en"},
    # ── Whale-nyheter via Google News (erstatter whale-alert.io og rsshub) ───
    {"name": "GNews-Whales",     "url": "https://news.google.com/rss/search?q=whale+bitcoin+crypto+exchange+inflow+OR+outflow&hl=en-US&gl=US&ceid=US:en"},
    # ── X / Twitter via Nitter RSS: sett X_RSS_FEEDS i .env ─────────────────
    # Eksempel: X_RSS_FEEDS=WuBlockchain|https://nitter.poast.org/WuBlockchain/rss,CryptoQuant|https://nitter.poast.org/cryptoquant_com/rss
    # ── Telegram via egen RSSHub-instans: sett TELEGRAM_RSS_FEEDS i .env ─────
    # Eksempel: TELEGRAM_RSS_FEEDS=CT|http://din-rsshub/telegram/channel/cointelegraph
]

SCAN_INTERVAL_SECONDS = 60        # Raskere polling for breaking-varsling
BREAKING_COOLDOWN_SECONDS = 600
REQUEST_TIMEOUT_SECONDS = 8
MAX_ITEMS_PER_FEED = 10           # Hent flere per feed
MAX_RENDER_ITEMS = 40             # Vis flere i live-feeden
TRANSIENT_FEED_COOLDOWN_SECONDS = 900
CLIENT_FEED_COOLDOWN_SECONDS = 21600
POLYMARKET_API_URL = "https://gamma-api.polymarket.com/markets"
POLYMARKET_LIMIT = 500
POLYMARKET_TOP_MARKETS = 6
POLYMARKET_MAX_HOURS = 365 * 24
POLYMARKET_CALIB_DAYS_BACK = 60
POLYMARKET_CALIB_REFRESH_SECONDS = 6 * 3600
SOCIAL_WINDOW_SECONDS = 20 * 60
SOCIAL_ALERT_COOLDOWN_SECONDS = 5 * 60

# Stikkord for rask AI-parsing
BEAR_WORDS = [
    "hack", "hacked", "stolen", "exploit", "sec", "lawsuit", "ban", "banned",
    "crash", "scam", "fraud", "investigation", "delist", "sues", "collapse",
    "fbi", "doj", "arrest", "cuts", "layoffs", "layoff", "slump", "plunges",
    "falls", "drops", "decline", "concerns", "fears", "warning", "losses",
    "insolvent", "shutdown", "delisted", "blocked"
]

BULL_WORDS = [
    "etf", "approve", "approved", "adopt", "partnership", "launch",
    "breakout", "listing", "listed", "buyback", "surge", "legalized",
    "integration", "mainnet", "investment", "treasury", "acquires", "rally",
    "raises", "raised", "record", "institutional", "backed", "inflow",
    "growth", "climbs", "soars", "hits", "crosses", "tops", "high",
    "bullish", "fund", "capital", "secures", "expands", "milestone",
    "adoption", "gains", "rebounds", "recovery", "positive"
]

STRONG_BULL_WORDS = [
    "approved", "approval", "etf", "acquires", "investment",
    "treasury", "raises", "record", "institutional", "all-time", "ath",
    "milestone", "billion", "partnership", "crosses", "breaks", "tops"
]

STRONG_BEAR_WORDS = [
    "hack", "fraud", "lawsuit", "ban", "arrest", "exploit", "collapse",
    "war", "attack", "missile", "sanctions", "tariff", "bankruptcy", "outage",
    "layoffs", "insolvent", "shutdown"
]

BEAR_WORDS.extend(["war", "conflict", "attack", "missile", "sanctions", "tariff", "riot", "bankruptcy", "outage", "liquidation"])
BULL_WORDS.extend(["deal", "merger", "inflows", "approval", "greenlight", "alliance"])

POLY_RELEVANT_KEYWORDS = [
    "bitcoin", "btc", "crypto", "ethereum", "eth", "solana", "sol", "fed",
    "rate", "tariff", "iran", "war", "attack", "trump", "truth social",
    "truthsocial", "etf", "treasury", "sanction", "ceasefire", "recession",
    "ukraine", "russia", "impeach", "resign",
]
# Geopolitiske-bare nøkkelord — krever minst ett crypto/makro-ord for å telle
_POLY_GEO_ONLY_KEYWORDS: frozenset[str] = frozenset({
    "ceasefire", "ukraine", "russia", "iran", "war", "missile", "attack",
    "resign", "impeach",
})
_POLY_CRYPTO_MACRO_REQUIRED: frozenset[str] = frozenset({
    "bitcoin", "btc", "crypto", "ethereum", "eth", "sol", "solana",
    "fed", "fomc", "rate", "tariff", "etf", "treasury", "sanction",
    "recession", "trump", "truth social", "truthsocial",
})
POLY_BULLISH_KEYWORDS = [
    "bitcoin hit", "bitcoin above", "btc above", "etf approval", "rate cut",
    "fed cut", "ceasefire", "deal", "reserve", "treasury", "adoption", "approval",
]
POLY_BEARISH_KEYWORDS = [
    "tariff", "attack", "war", "missile", "ban", "recession", "hack", "default",
    "shutdown", "sanction", "conflict", "outage", "crash",
]
POLY_EXCLUDE_KEYWORDS = [
    "gta vi", "jesus christ", "rihanna", "playboi carti", "fifa world cup",
    "donald trump jr", "ivanka trump", "eric trump", "album", "celebrity",
    "2028 republican presidential nomination", "2028 republican nomination",
    "2028 us presidential election", "2028 presidential election",
    "ghislaine maxwell",
]
POLY_HIGH_PRIORITY_KEYWORDS = [
    "bitcoin above", "btc above", "bitcoin below", "btc below", "bitcoin hit",
    "btc hit", "spot bitcoin etf", "bitcoin etf", "fed", "rate cut", "rate hike",
    "tariff", "truth social", "truthsocial", "trump", "ceasefire", "iran",
    "treasury", "reserve", "recession", "sanction",
]
CRYPTO_RELEVANT_TERMS = [
    "bitcoin", "btc", "ethereum", "eth", "solana", "sol", "xrp", "doge",
    "dogecoin", "avax", "avalanche", "link", "chainlink", "ada", "cardano",
    "crypto", "cryptocurrency", "blockchain", "token", "defi", "stablecoin",
    "exchange", "binance", "coinbase", "bybit", "kraken", "etf", "mining",
]
MACRO_CRYPTO_TERMS = [
    "fed", "fomc", "powell", "inflation", "cpi", "tariff", "sanction", "war",
    "missile", "attack", "rates", "rate cut", "rate hike", "sec", "treasury",
]

SOCIAL_TRIGGER_TERMS = [
    "trump", "truth social", "truthsocial", "@realdonaldtrump", "x.com", "twitter",
    "postet", "tweet", "tweets", "tweeted", "white house",
]
SOCIAL_BULL_TERMS = [
    "bitcoin", "btc", "crypto", "bull", "rally", "approval", "etf", "deal",
    "cut", "easing", "ceasefire", "growth", "stimulus",
]
SOCIAL_BEAR_TERMS = [
    "tariff", "ban", "sanction", "attack", "war", "hawkish", "hike", "lawsuit",
    "selloff", "risk-off", "recession", "crackdown",
]


def _polymarket_coin_weights() -> dict[str, float]:
    try:
        return polymarket_calib.get_coin_reliability_weights(
            max_age_seconds=POLYMARKET_CALIB_REFRESH_SECONDS,
            days_back=POLYMARKET_CALIB_DAYS_BACK,
        )
    except Exception:
        return {}


def _label_from_url(url: str) -> str:
    host = urlparse(url).netloc.lower().replace("www.", "")
    return host.split(":")[0] or "RSS"


def _parse_feed_env(var_name: str) -> list[dict[str, str]]:
    raw = os.getenv(var_name, "")
    results: list[dict[str, str]] = []
    for item in raw.replace(";", ",").split(","):
        spec = item.strip()
        if not spec:
            continue
        if "|" in spec:
            name, url = spec.split("|", 1)
            results.append({"name": name.strip() or _label_from_url(url.strip()), "url": url.strip()})
        else:
            results.append({"name": _label_from_url(spec), "url": spec})
    return results


def _load_feed_sources() -> list[dict[str, str]]:
    dynamic = []
    for env_name in ["EXTRA_NEWS_FEEDS", "X_RSS_FEEDS", "TELEGRAM_RSS_FEEDS", "REDDIT_RSS_FEEDS", "GOOGLE_NEWS_FEEDS"]:
        dynamic.extend(_parse_feed_env(env_name))

    unique: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    for source in DEFAULT_FEED_SOURCES + dynamic:
        url = source["url"].strip()
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        unique.append({"name": source["name"].strip(), "url": url})
    return unique


def _parse_pubdate(published: str) -> float:
    """Gjør RFC-2822 eller ISO 8601 pubDate om til Unix-timestamp for sortering."""
    if not published:
        return 0.0
    try:
        return parsedate_to_datetime(published).timestamp()
    except Exception:
        pass
    try:
        import datetime
        return datetime.datetime.fromisoformat(published.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _parse_feed_items(xml_bytes: bytes, source_name: str) -> list[dict]:
    root = ET.fromstring(xml_bytes)
    items: list[dict] = []

    rss_items = root.findall(".//item")
    if rss_items:
        for item in rss_items[:MAX_ITEMS_PER_FEED]:
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            published = (item.findtext("pubDate") or "").strip()
            if title:
                items.append({
                    "title": title, "url": link, "source": source_name,
                    "published": published, "published_ts": _parse_pubdate(published),
                    "importance": "normal",
                })
        return items

    for entry in root.findall(".//{*}entry")[:MAX_ITEMS_PER_FEED]:
        title = (entry.findtext("{*}title") or "").strip()
        link = ""
        link_elem = entry.find("{*}link")
        if link_elem is not None:
            link = (link_elem.attrib.get("href") or link_elem.text or "").strip()
        published = (entry.findtext("{*}published") or entry.findtext("{*}updated") or "").strip()
        if title:
            items.append({
                "title": title, "url": link, "source": source_name,
                "published": published, "published_ts": _parse_pubdate(published),
                "importance": "normal",
            })
    return items


def _fetch_feed(source: dict[str, str]) -> list[dict]:
    response = requests.get(
        source["url"],
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return _parse_feed_items(response.content, source["name"])


def _feed_cooldown_seconds(exc: Exception) -> int:
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        if exc.response.status_code in {401, 403, 404, 410}:
            return CLIENT_FEED_COOLDOWN_SECONDS
    return TRANSIENT_FEED_COOLDOWN_SECONDS


def _identify_target_symbol(title: str) -> str:
    # Hvis en altcoin er nevnt sterkt, returner symbolet. Default = BTCUSDT.
    tokens = [w.strip(".,!?:;'\"()[]{}") for w in title.upper().split()]

    symbol_aliases = {
        "ETHUSDT": {"ETH", "ETHEREUM"},
        "SOLUSDT": {"SOL", "SOLANA"},
        "HYPEUSDT": {"HYPE", "HYPER"},
        "ZECUSDT": {"ZEC", "ZCASH"},
        "XRPUSDT": {"XRP", "RIPPLE"},
        "ADAUSDT": {"ADA", "CARDANO"},
        "DOGEUSDT": {"DOGE", "DOGECOIN"},
        "AVAXUSDT": {"AVAX", "AVALANCHE"},
        "DOTUSDT": {"DOT", "POLKADOT"},
        "LINKUSDT": {"LINK", "CHAINLINK"},
        "BTCUSDT": {"BTC", "BITCOIN"},
    }
    for symbol, aliases in symbol_aliases.items():
        if any(alias in tokens or f"{alias}USDT" in tokens for alias in aliases):
            return symbol
    return "BTCUSDT"


def _safe_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _polymarket_yes_price(market: dict) -> float:
    if market.get("lastTradePrice") is not None:
        price = _safe_float(market.get("lastTradePrice"), -1.0)
        if 0.0 <= price <= 1.0:
            return price

    raw_prices = market.get("outcomePrices")
    if isinstance(raw_prices, str) and raw_prices:
        try:
            parsed = json.loads(raw_prices)
            if isinstance(parsed, list) and parsed:
                price = _safe_float(parsed[0], -1.0)
                if 0.0 <= price <= 1.0:
                    return price
        except json.JSONDecodeError:
            pass

    best_bid = _safe_float(market.get("bestBid"), -1.0)
    best_ask = _safe_float(market.get("bestAsk"), -1.0)
    if 0.0 <= best_bid <= 1.0 and 0.0 <= best_ask <= 1.0:
        return (best_bid + best_ask) / 2
    return -1.0


def _polymarket_market_signal(question: str) -> tuple[str, int]:
    q = question.lower()
    bull_weight = sum(1 for keyword in POLY_BULLISH_KEYWORDS if keyword in q)
    bear_weight = sum(1 for keyword in POLY_BEARISH_KEYWORDS if keyword in q)

    if "bitcoin hit" in q or "bitcoin above" in q or "btc above" in q:
        bull_weight += 2
    if "trump" in q and ("tariff" in q or "attack" in q or "war" in q):
        bear_weight += 2
    if "ceasefire" in q:
        bull_weight += 1

    if bull_weight > bear_weight:
        return "BULLISH", bull_weight
    if bear_weight > bull_weight:
        return "BEARISH", bear_weight
    return "NEUTRAL", 0


def _parse_iso_timestamp(value: str | None) -> float:
    if not value:
        return 0.0
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _article_relevance(title: str, source: str = "") -> tuple[bool, str, str]:
    text = f"{source} {title}".lower()
    target_symbol = _identify_target_symbol(title)

    crypto_hits = sum(1 for term in CRYPTO_RELEVANT_TERMS if term in text)
    macro_hits = sum(1 for term in MACRO_CRYPTO_TERMS if term in text)
    target_hits = 0
    symbol_terms = {
        "BTCUSDT": ["bitcoin", "btc", "crypto", "cryptocurrency", "etf"],
        "ETHUSDT": ["ethereum", "eth"],
        "SOLUSDT": ["solana", "sol"],
        "HYPEUSDT": ["hype", "hyperliquid", "hyper"],
        "ZECUSDT": ["zec", "zcash"],
        "XRPUSDT": ["xrp", "ripple"],
        "DOGEUSDT": ["doge", "dogecoin"],
        "AVAXUSDT": ["avax", "avalanche"],
        "LINKUSDT": ["link", "chainlink"],
        "ADAUSDT": ["ada", "cardano"],
    }
    for term in symbol_terms.get(target_symbol, []):
        if term in text:
            target_hits += 1

    is_relevant = crypto_hits > 0 or (macro_hits > 0 and ("crypto" in text or "bitcoin" in text or "btc" in text))
    if not is_relevant:
        return False, target_symbol, "ingen crypto-relevans"
    if target_symbol != "BTCUSDT" and target_hits == 0:
        return False, target_symbol, "svak symbolrelevans"
    return True, target_symbol, "ok"


def _score_article(title: str, source: str = "") -> tuple[str, int, int, int, bool, str, str]:
    title_lower = title.lower()
    relevant, target_symbol, relevance_reason = _article_relevance(title, source)
    if not relevant:
        return "NEUTRAL", 0, 0, 0, False, target_symbol, relevance_reason

    bear_count = sum(1 for w in BEAR_WORDS if f" {w} " in f" {title_lower} " or f" {w}s " in f" {title_lower} ")
    bull_count = sum(1 for w in BULL_WORDS if f" {w} " in f" {title_lower} " or f" {w}s " in f" {title_lower} ")
    # Bruk også ordgrenser for strong-ordene for å unngå substring-treff (f.eks. "war" i "forward")
    strong_bear = sum(1 for w in STRONG_BEAR_WORDS if f" {w} " in f" {title_lower} " or f" {w}s " in f" {title_lower} " or title_lower.endswith(f" {w}"))
    strong_bull = sum(1 for w in STRONG_BULL_WORDS if f" {w} " in f" {title_lower} " or f" {w}s " in f" {title_lower} " or title_lower.endswith(f" {w}"))

    if bear_count >= 2 or strong_bear >= 1:
        return "BEARISH", (bear_count * 2) + (strong_bear * 4), bear_count, bull_count, True, target_symbol, "ok"
    # Balanser terskelen: BULLISH krever sterkt signal ELLER to vanlige bull-ord (= lik logikk som BEARISH)
    if strong_bull >= 1 or bull_count >= 2:
        return "BULLISH", (bull_count * 2) + (strong_bull * 4), bear_count, bull_count, True, target_symbol, "ok"
    return "NEUTRAL", 0, bear_count, bull_count, True, target_symbol, "ingen sterk bias"


def _score_social_impulse(
    title: str,
    source: str,
    item_sentiment: str,
    item_score: int,
    age_seconds: float,
) -> tuple[bool, str, int, str, int]:
    text = f"{source} {title}".lower()
    if not any(term in text for term in SOCIAL_TRIGGER_TERMS):
        return False, "NEUTRAL", 0, "PAUSE", 2
    if age_seconds > SOCIAL_WINDOW_SECONDS:
        return False, "NEUTRAL", 0, "PAUSE", 2

    bull_hits = sum(1 for term in SOCIAL_BULL_TERMS if term in text)
    bear_hits = sum(1 for term in SOCIAL_BEAR_TERMS if term in text)

    if item_sentiment == "BULLISH":
        bull_hits += 2
    elif item_sentiment == "BEARISH":
        bear_hits += 2

    if item_score >= 4:
        if item_sentiment == "BULLISH":
            bull_hits += 1
        elif item_sentiment == "BEARISH":
            bear_hits += 1

    if bull_hits == bear_hits:
        return False, "NEUTRAL", 0, "PAUSE", 2

    sentiment = "BULLISH" if bull_hits > bear_hits else "BEARISH"
    strength = abs(bull_hits - bear_hits) + min(3, max(0, item_score // 2))
    confidence = min(95, 48 + strength * 9)
    suggested_action = "LONG" if sentiment == "BULLISH" else "SHORT"
    leverage_cap = 3 if confidence >= 72 else 2
    return True, sentiment, confidence, suggested_action, leverage_cap


def _polymarket_market_quality(market: dict, question: str) -> tuple[bool, int, str]:
    q = question.lower()
    if any(keyword in q for keyword in POLY_EXCLUDE_KEYWORDS):
        return False, 0, "utelukket tema"

    end_ts = _parse_iso_timestamp(market.get("endDateIso") or market.get("endDate"))
    priority_hits = sum(1 for keyword in POLY_HIGH_PRIORITY_KEYWORDS if keyword in q)
    relevant_hits = sum(1 for keyword in POLY_RELEVANT_KEYWORDS if keyword in q)

    if end_ts:
        hours_left = (end_ts - time.time()) / 3600
        if hours_left <= 0:
            return False, 0, "utløpt"
        max_hours = POLYMARKET_MAX_HOURS if priority_hits > 0 else 120 * 24
        if hours_left > max_hours:
            return False, 0, "for lang horisont"
    else:
        hours_left = POLYMARKET_MAX_HOURS + 1

    volume_24h = _safe_float(market.get("volume24hr") or market.get("volume24hrClob") or market.get("volume24hrAmm") or 0.0)
    total_volume = _safe_float(market.get("volumeNum") or market.get("volume") or 0.0)
    liquidity = _safe_float(market.get("liquidityNum") or market.get("liquidity") or 0.0)
    category = str(market.get("category") or "").lower()

    if volume_24h < 1500 and total_volume < 25000:
        return False, 0, "for lav aktivitet"
    if liquidity < 500:
        return False, 0, "for lav likviditet"

    if priority_hits == 0 and relevant_hits < 2:
        return False, 0, "for svak relevans"

    quality = 0
    if category in {"crypto", "politics", "business", "economics", "world"}:
        quality += 2
    if priority_hits:
        quality += priority_hits * 2
    quality += min(3, relevant_hits)
    if end_ts:
        if hours_left <= 72:
            quality += 4
        elif hours_left <= 7 * 24:
            quality += 3
        elif hours_left <= 21 * 24:
            quality += 2
        else:
            quality += 1
    if volume_24h >= 50000:
        quality += 3
    elif volume_24h >= 10000:
        quality += 2
    elif volume_24h >= 3000:
        quality += 1
    if total_volume >= 250000:
        quality += 2
    elif total_volume >= 75000:
        quality += 1
    if liquidity >= 25000:
        quality += 2
    elif liquidity >= 5000:
        quality += 1

    return quality >= 5, quality, "ok"


def _fetch_polymarket_snapshot() -> tuple[str, int, str, list[dict], list[dict]]:
    coin_weights = _polymarket_coin_weights()
    response = requests.get(
        POLYMARKET_API_URL,
        params={"limit": POLYMARKET_LIMIT, "closed": "false"},
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    markets = response.json()

    relevant: list[dict] = []
    bull_score = 0.0
    bear_score = 0.0

    for market in markets:
        question = str(market.get("question") or "").strip()
        if not question:
            continue
        question_lower = question.lower()
        if not any(keyword in question_lower for keyword in POLY_RELEVANT_KEYWORDS):
            continue

        # Filtrer ut rent geopolitiske markeder uten crypto/makro-kobling
        _matched_poly = {kw for kw in POLY_RELEVANT_KEYWORDS if kw in question_lower}
        if _matched_poly and _matched_poly.issubset(_POLY_GEO_ONLY_KEYWORDS):
            if not any(kw in question_lower for kw in _POLY_CRYPTO_MACRO_REQUIRED):
                continue  # f.eks. Russia/Ukraine ceasefire uten BTC-relevans

        keep_market, quality_score, _ = _polymarket_market_quality(market, question)
        if not keep_market:
            continue

        yes_price = _polymarket_yes_price(market)
        if not 0.0 <= yes_price <= 1.0:
            continue

        signal, weight = _polymarket_market_signal(question)
        coin = polymarket_calib.coin_of_text(question) or "BTC"
        coin_weight = float(coin_weights.get(coin, 1.0) or 1.0)
        coin_weight = max(0.70, min(1.35, coin_weight))
        volume = _safe_float(market.get("volumeNum") or market.get("volume") or 0.0)
        volume_24h = _safe_float(market.get("volume24hr") or market.get("volume24hrClob") or market.get("volume24hrAmm") or 0.0)
        liquidity = _safe_float(market.get("liquidityNum") or market.get("liquidity") or 0.0)
        raw_impact = weight + quality_score + (2 if volume_24h >= 50000 else 1 if volume_24h >= 10000 else 0)
        impact = max(1, int(round(raw_impact * coin_weight)))
        market_entry = {
            "question": question,
            "coin": coin,
            "probability_yes": round(yes_price * 100, 1),
            "signal": signal,
            "impact": impact,
            "quality": quality_score,
            "coin_weight": round(coin_weight, 3),
            "volume": round(volume, 2),
            "volume24h": round(volume_24h, 2),
            "liquidity": round(liquidity, 2),
            "slug": market.get("slug") or "",
        }
        relevant.append(market_entry)

        score_weight = (max(1, weight + quality_score // 2) + (1 if volume >= 100000 else 0)) * coin_weight
        # Stretch price-target spørsmål (f.eks. "Will Bitcoin hit $150k?") med lav ja-sjanse
        # betyr ikke at BTC er bearish – bare at målet er urealistisk. Slike markeder skal
        # kun telle positivt (bullish) hvis ja-sjansen faktisk er høy.
        _is_stretch_target = any(kw in question_lower for kw in (
            "bitcoin hit", "btc hit", "bitcoin above", "btc above",
            "bitcoin reach", "btc reach", "bitcoin exceed", "btc exceed",
        ))
        if signal == "BULLISH":
            if yes_price >= 0.62:
                bull_score += yes_price * score_weight
            elif yes_price <= 0.38 and not _is_stretch_target:
                bear_score += (1.0 - yes_price) * score_weight * 0.8
        elif signal == "BEARISH":
            if yes_price >= 0.62:
                bear_score += yes_price * score_weight
            elif yes_price <= 0.38:
                bull_score += (1.0 - yes_price) * score_weight * 0.8

    relevant.sort(key=lambda item: (item["impact"], item["quality"], item["volume24h"], item["volume"], item["probability_yes"]), reverse=True)
    top_markets = relevant[:POLYMARKET_TOP_MARKETS]

    feed_items = []
    now_ts = time.time()
    for item in top_markets[:4]:
        slug = item.get("slug") or ""
        market_url = f"https://polymarket.com/event/{slug}" if slug else POLYMARKET_API_URL
        feed_items.append({
            "title": f"{item['probability_yes']:.1f}% YES: {item['question']}",
            "url": market_url,
            "source": "Polymarket",
            "published": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now_ts)),
            "published_ts": now_ts,
            "importance": "high" if item["impact"] >= 4 else "normal",
        })

    total_score = bull_score + bear_score
    if total_score < 1.5 or not top_markets:
        return "NEUTRAL", 0, "Polymarket er nøytral akkurat nå", top_markets, feed_items

    bias = "BULLISH" if bull_score > bear_score else "BEARISH"
    lead = max(bull_score, bear_score)
    confidence = min(95, int((lead / max(total_score, 0.01)) * 100))
    lead_market = top_markets[0]
    lead_coin_weight = float(lead_market.get("coin_weight", 1.0) or 1.0)
    confidence = min(95, max(0, int(round(confidence * lead_coin_weight))))
    display_side = "YES"
    display_probability = lead_market["probability_yes"]
    if bias == "BEARISH" and lead_market["signal"] == "BULLISH" and lead_market["probability_yes"] < 50:
        display_side = "NO"
        display_probability = round(100.0 - lead_market["probability_yes"], 1)
    elif bias == "BULLISH" and lead_market["signal"] == "BEARISH" and lead_market["probability_yes"] < 50:
        display_side = "NO"
        display_probability = round(100.0 - lead_market["probability_yes"], 1)
    summary = (
        f"{bias} {confidence}% – {display_probability:.1f}% {display_side} på "
        f"'{lead_market['question']}' (Q={lead_market['quality']}, coin={lead_market.get('coin','BTC')}, "
        f"w={lead_coin_weight:.2f}, 24h vol={lead_market['volume24h']:.0f})"
    )
    return bias, confidence, summary, top_markets, feed_items

def run(state: SharedState) -> None:
    print(f"[NewsAgent] Starter (Aggregerer RSS-kilder i parallell hvert {SCAN_INTERVAL_SECONDS}. sekund)...")
    seen_breaking_titles: dict[str, float] = {}
    seen_social_titles: dict[str, float] = {}
    first_seen_titles: dict[str, float] = {}  # Ny: for å unngå at en nyhet ligger som "breaking" i 24 timer
    feed_backoff_until: dict[str, float] = {}

    while state.is_running:
        sentiment = "NEUTRAL"
        headline = ""
        source = "Aggregert"
        breaking_found = False
        breaking_score = 0
        suggested_symbol = "BTCUSDT"
        suggested_leverage = 3
        feed_items: list[dict] = []
        polymarket_bias = "NEUTRAL"
        polymarket_confidence = 0
        polymarket_summary = "Ingen Polymarket-signal"
        polymarket_markets: list[dict] = []
        social_sentiment = "NEUTRAL"
        social_confidence = 0
        social_source = "none"
        social_headline = ""
        social_age_seconds = 0
        social_impulse_active = False
        social_suggested_action = "PAUSE"
        social_leverage_cap = 2
        social_strength = -1
        all_feed_sources = _load_feed_sources()
        now_s = time.time()
        feed_sources = [
            feed for feed in all_feed_sources
            if feed_backoff_until.get(feed["url"], 0) <= now_s
        ]

        try:
            fetched_articles: list[dict] = []
            with ThreadPoolExecutor(max_workers=min(8, max(1, len(feed_sources)))) as executor:
                future_map = {executor.submit(_fetch_feed, feed): feed for feed in feed_sources}
                for future in as_completed(future_map):
                    feed = future_map[future]
                    try:
                        fetched_articles.extend(future.result())
                    except Exception as exc:
                        cooldown = _feed_cooldown_seconds(exc)
                        retry_at = time.time() + cooldown
                        feed_backoff_until[feed["url"]] = retry_at
                        print(
                            f"[NewsAgent] Feed-karantene {feed['name']} i {cooldown}s: {exc}"
                        )

            # Sorter alle artikler nyest først (bruk published_ts)
            fetched_articles.sort(key=lambda a: a.get("published_ts", 0), reverse=True)

            try:
                polymarket_bias, polymarket_confidence, polymarket_summary, polymarket_markets, polymarket_feed_items = _fetch_polymarket_snapshot()
                feed_items.extend(polymarket_feed_items)
            except Exception as exc:
                print(f"[NewsAgent] Polymarket utilgjengelig: {exc}")

            # Kilder som aldri produserer crypto-relevante nyheter — filtrer dem fra display
            _OFFOPIC_SOURCES = frozenset({
                "MarketWatch", "Yahoo Finance",
            })

            now_s = time.time()
            seen_titles: set[str] = set()
            for article in fetched_articles:
                title = article.get("title", "").strip()
                if not title or title in seen_titles:
                    continue
                seen_titles.add(title)

                # Husk når vi første gang så denne overskriften
                if title not in first_seen_titles:
                    first_seen_titles[title] = now_s

                item_sentiment, item_score, _, _, relevant, target_symbol, _ = _score_article(
                    title,
                    article.get("source", "Aggregert"),
                )

                # Off-topic kilder: vis kun hvis artikkelen faktisk scorer (breaking/high)
                art_source = article.get("source", "")
                if art_source in _OFFOPIC_SOURCES and item_score < 2:
                    continue  # Slipp ikke gjennom livsstils-/personfinans-artikler

                # Merk artikkelen med importance basert på publiseringstidspunkt + score (for display)
                published_ts = float(article.get("published_ts", 0) or 0)
                display_anchor = published_ts if published_ts > 0 else first_seen_titles[title]
                display_age = max(0.0, now_s - display_anchor)
                if item_score >= 6 and display_age < 3600:
                    article["importance"] = "breaking"
                elif item_score >= 2 and display_age < 7200:
                    article["importance"] = "high"
                else:
                    article["importance"] = "normal"

                social_ok, s_sentiment, s_conf, s_action, s_lev_cap = _score_social_impulse(
                    title,
                    article.get("source", "Aggregert"),
                    item_sentiment,
                    item_score,
                    display_age,
                )
                if social_ok:
                    candidate_strength = s_conf + item_score
                    if candidate_strength > social_strength:
                        social_strength = candidate_strength
                        social_sentiment = s_sentiment
                        social_confidence = int(s_conf)
                        social_source = article.get("source", "Aggregert")
                        social_headline = title
                        social_age_seconds = int(display_age)
                        social_impulse_active = True
                        social_suggested_action = s_action
                        social_leverage_cap = int(s_lev_cap)

                feed_items.append(article)

                # Breaking-gate: bruk tidspunkt da DENNE bot-instansen første gang så artikkelen,
                # ikke published_ts — slik at artikler sett ved oppstart ikke er "for gamle" urettferdig.
                bot_seen_age = max(0.0, now_s - first_seen_titles[title])
                if not relevant or item_sentiment == "NEUTRAL" or bot_seen_age > 1800:
                    continue

                if item_score > breaking_score and item_score >= 4:
                    breaking_found = True
                    breaking_score = item_score
                    sentiment = item_sentiment
                    headline = title
                    source = article.get("source", "Aggregert")
                    suggested_symbol = target_symbol
                    # Dynamisk giring basert på score (sterkere signal → høyere giring, men alltid mellom 2–8)
                    suggested_leverage = min(8, max(2, item_score // 2))

            if breaking_found:
                now = time.time()
                should_alert = now - seen_breaking_titles.get(headline, 0) >= BREAKING_COOLDOWN_SECONDS
                seen_breaking_titles[headline] = now
                state.set_news(
                    sentiment=sentiment,
                    breaking=True,
                    headline=f"[{source}] {headline}",
                    source=source,
                    source_count=len(all_feed_sources),
                    suggested_symbol=suggested_symbol,
                    suggested_leverage=suggested_leverage,
                    polymarket_bias=polymarket_bias,
                    polymarket_confidence=polymarket_confidence,
                    polymarket_summary=polymarket_summary,
                    polymarket_markets=polymarket_markets,
                    social_sentiment=social_sentiment,
                    social_confidence=social_confidence,
                    social_source=social_source,
                    social_headline=social_headline,
                    social_age_seconds=social_age_seconds,
                    social_impulse_active=social_impulse_active,
                    social_suggested_action=social_suggested_action,
                    social_leverage_cap=social_leverage_cap,
                    refresh_seconds=SCAN_INTERVAL_SECONDS,
                    feed_items=feed_items[:MAX_RENDER_ITEMS],
                    updated=now,
                )
                if should_alert:
                    print(f"\n[NewsAgent] 🚨 BREAKING {sentiment}: [{source}] {headline} -> Kaller {suggested_symbol} med {suggested_leverage}x giring\n")
                if social_impulse_active:
                    social_key = f"{social_source}|{social_headline}"
                    should_social_alert = now - seen_social_titles.get(social_key, 0) >= SOCIAL_ALERT_COOLDOWN_SECONDS
                    seen_social_titles[social_key] = now
                    if should_social_alert:
                        print(
                            f"[NewsAgent] SoMe-impuls {social_sentiment} {social_confidence}% "
                            f"({social_source}) -> {social_suggested_action}, cap {social_leverage_cap}x"
                        )
            else:
                neutral_headline = "Ingen breaking news"
                neutral_source = "Aggregert"
                neutral_sentiment = "NEUTRAL"
                if polymarket_confidence >= 60 and polymarket_bias != "NEUTRAL":
                    neutral_headline = polymarket_summary
                    neutral_source = "Polymarket"
                    neutral_sentiment = polymarket_bias
                state.set_news(
                    sentiment=neutral_sentiment,
                    breaking=False,
                    headline=neutral_headline,
                    source=neutral_source,
                    source_count=len(all_feed_sources),
                    suggested_symbol="BTCUSDT",
                    suggested_leverage=0,
                    polymarket_bias=polymarket_bias,
                    polymarket_confidence=polymarket_confidence,
                    polymarket_summary=polymarket_summary,
                    polymarket_markets=polymarket_markets,
                    social_sentiment=social_sentiment,
                    social_confidence=social_confidence,
                    social_source=social_source,
                    social_headline=social_headline,
                    social_age_seconds=social_age_seconds,
                    social_impulse_active=social_impulse_active,
                    social_suggested_action=social_suggested_action,
                    social_leverage_cap=social_leverage_cap,
                    refresh_seconds=SCAN_INTERVAL_SECONDS,
                    feed_items=feed_items[:MAX_RENDER_ITEMS],
                    updated=time.time(),
                )
                if social_impulse_active:
                    social_key = f"{social_source}|{social_headline}"
                    now = time.time()
                    should_social_alert = now - seen_social_titles.get(social_key, 0) >= SOCIAL_ALERT_COOLDOWN_SECONDS
                    seen_social_titles[social_key] = now
                    if should_social_alert:
                        print(
                            f"[NewsAgent] SoMe-impuls {social_sentiment} {social_confidence}% "
                            f"({social_source}) -> {social_suggested_action}, cap {social_leverage_cap}x"
                        )

        except Exception as e:
            print(f"[NewsAgent] Feil under nyhetshenting: {e}")
            from agent_health import heartbeat
            heartbeat("news", "ERROR", {"error": str(e)})

        else:
            from agent_health import heartbeat
            heartbeat("news", "OK")

        time.sleep(SCAN_INTERVAL_SECONDS)
