"""
Polymarket kalibrering for crypto-markeder.

Bygger coin-spesifikke vekter fra resolved-markeder (siste N dager):
- hit rate (favoritt riktig)
- brier score (lavere er bedre)
- spread (std av p_yes, proxy for markedsuenighet/volatilitet)

Modulen brukes av news_agent for a vekte Polymarket-signaler per coin.
Kjor manuelt:
    python polymarket_calib.py
"""
from __future__ import annotations

import datetime as dt
import json
import math
import re
import time
from collections import defaultdict
from pathlib import Path

import requests

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
PAGE = 500
DEFAULT_DAYS_BACK = 60
DEFAULT_MIN_N = 5
DEFAULT_REFRESH_SECONDS = 6 * 3600

CACHE_PATH = Path(__file__).with_name("data") / "polymarket_calibration.json"

COINS = {
    "bitcoin": "BTC", "btc": "BTC",
    "ethereum": "ETH", "eth": "ETH",
    "solana": "SOL", "sol": "SOL",
    "ripple": "XRP", "xrp": "XRP",
    "dogecoin": "DOGE", "doge": "DOGE",
    "cardano": "ADA", "ada": "ADA",
    "bnb": "BNB",
    "zcash": "ZEC", "zec": "ZEC",
    "hyperliquid": "HYPE", "hype": "HYPE",
    "avalanche": "AVAX", "avax": "AVAX",
    "chainlink": "LINK", "link": "LINK",
    "sui": "SUI",
    "aptos": "APT", "apt": "APT",
    "near": "NEAR",
    "injective": "INJ", "inj": "INJ",
    "sei": "SEI",
    "litecoin": "LTC", "ltc": "LTC",
    "polkadot": "DOT", "dot": "DOT",
    "shiba": "SHIB", "shib": "SHIB",
    "pepe": "PEPE",
    "bonk": "BONK",
    "wif": "WIF", "dogwifhat": "WIF",
    "render": "RNDR", "rndr": "RNDR",
    "arbitrum": "ARB", "arb": "ARB",
    "optimism": "OP", "op": "OP",
    "ondo": "ONDO",
    "ena": "ENA", "ethena": "ENA",
    "tia": "TIA", "celestia": "TIA",
    "fartcoin": "FART", "fart": "FART",
}

AMBIGUOUS = {"HYPE", "OP", "DOT", "SEI", "LINK", "INJ", "ARB", "APT", "FART", "ENA", "NEAR"}
_CTX = re.compile(r"(\$|\babove\b|\bbelow\b|\bup or down\b|\bclose\b|\bhit\b|\breach\b|\bprice\b|\d)", re.I)


def coin_of_text(text: str) -> str | None:
    low = (text or "").lower()
    for key, ticker in COINS.items():
        if not re.search(rf"\b{re.escape(key)}\b", low):
            continue
        if ticker in AMBIGUOUS:
            upper_hit = re.search(rf"\b{re.escape(ticker)}\b", text or "")
            if not (upper_hit or _CTX.search(text or "")):
                continue
        return ticker
    return None


def _safe_json_loads(value: str | None, default):
    if not value:
        return default
    try:
        return json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return default


def _stdev(xs: list[float]) -> float:
    if len(xs) < 2:
        return 0.0
    mu = sum(xs) / len(xs)
    return math.sqrt(sum((x - mu) ** 2 for x in xs) / (len(xs) - 1))


def _fetch_resolved_crypto(days_back: int) -> list[dict]:
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days_back)
    out: list[dict] = []
    offset = 0

    while True:
        params = {
            "closed": "true",
            "tag_slug": "crypto",
            "limit": PAGE,
            "offset": offset,
            "order": "closedTime",
            "ascending": "false",
        }
        response = requests.get(f"{GAMMA}/markets", params=params, timeout=30)
        response.raise_for_status()
        batch = response.json()
        if not batch:
            break

        stop = False
        for market in batch:
            closed_ts = market.get("closedTime") or market.get("endDate")
            if not closed_ts:
                continue
            try:
                cdt = dt.datetime.fromisoformat(str(closed_ts).replace("Z", "+00:00"))
            except ValueError:
                continue
            if cdt < cutoff:
                stop = True
                break
            out.append(market)

        if stop or len(batch) < PAGE:
            break
        offset += PAGE
        time.sleep(0.3)

    return out


def _parse_yes_outcome(market: dict) -> tuple[int, bool] | None:
    prices = _safe_json_loads(market.get("outcomePrices"), [])
    outcomes = _safe_json_loads(market.get("outcomes"), [])
    if len(prices) != 2 or len(outcomes) != 2:
        return None

    try:
        parsed_prices = [float(x) for x in prices]
    except (TypeError, ValueError):
        return None

    if max(parsed_prices) < 0.98:
        return None

    won_idx = 0 if parsed_prices[0] > parsed_prices[1] else 1
    yes_idx = 0
    for i, out_name in enumerate(outcomes):
        if str(out_name).lower() == "yes":
            yes_idx = i
            break

    return yes_idx, (won_idx == yes_idx)


def _fetch_yes_probability_before_resolution(market: dict, yes_idx: int) -> float | None:
    token_ids = _safe_json_loads(market.get("clobTokenIds"), [])
    if len(token_ids) != 2:
        return None

    yes_token = token_ids[yes_idx]
    try:
        history = requests.get(
            f"{CLOB}/prices-history",
            params={"market": yes_token, "interval": "max", "fidelity": 720},
            timeout=30,
        ).json().get("history", [])
    except requests.RequestException:
        return None

    time.sleep(0.2)
    if len(history) < 2:
        return None

    try:
        p_yes = float(history[-2]["p"])
    except (TypeError, ValueError, KeyError):
        return None

    p_yes = min(max(p_yes, 1e-4), 1.0 - 1e-4)
    return p_yes


def build_calibration(days_back: int = DEFAULT_DAYS_BACK, min_n: int = DEFAULT_MIN_N) -> dict:
    markets = _fetch_resolved_crypto(days_back=days_back)

    per_coin = defaultdict(lambda: {"n": 0, "hit": 0, "brier": 0.0, "probs": []})
    brier_sum = 0.0
    brier_n = 0
    skipped = 0

    for market in markets:
        outcome = _parse_yes_outcome(market)
        if outcome is None:
            skipped += 1
            continue
        yes_idx, won_yes = outcome

        p_yes = _fetch_yes_probability_before_resolution(market, yes_idx)
        if p_yes is None:
            skipped += 1
            continue

        question = str(market.get("question") or "")
        slug = str(market.get("slug") or "")
        coin = coin_of_text(f"{question} {slug}") or "BTC"

        y = 1.0 if won_yes else 0.0
        brier = (p_yes - y) ** 2
        brier_sum += brier
        brier_n += 1

        fav_yes = p_yes >= 0.5
        correct = fav_yes == won_yes

        row = per_coin[coin]
        row["n"] += 1
        row["hit"] += 1 if correct else 0
        row["brier"] += brier
        row["probs"].append(p_yes)

    global_brier = brier_sum / brier_n if brier_n > 0 else 0.25

    weights: dict[str, dict] = {}
    for coin, row in per_coin.items():
        n = int(row["n"])
        if n <= 0:
            continue
        hit_rate = float(row["hit"]) / float(n)
        coin_brier = float(row["brier"]) / float(n)
        spread = _stdev(list(row["probs"]))

        if n < min_n:
            reliability = 1.0
        else:
            # Treff + kalibrering relativt global baseline.
            hit_component = (hit_rate - 0.5) * 1.6
            brier_component = (max(0.0, global_brier - coin_brier) / max(global_brier, 1e-6)) * 0.8
            spread_component = min(0.20, spread * 0.6)
            reliability = 1.0 + hit_component + brier_component + spread_component
            reliability = max(0.70, min(1.35, reliability))

        weights[coin] = {
            "n": n,
            "hit_rate": round(hit_rate, 4),
            "brier": round(coin_brier, 5),
            "spread": round(spread, 5),
            "reliability": round(float(reliability), 4),
        }

    payload = {
        "generated_ts": time.time(),
        "generated_iso": dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        "days_back": int(days_back),
        "min_n": int(min_n),
        "global_brier": round(float(global_brier), 5),
        "samples": int(brier_n),
        "skipped": int(skipped),
        "weights": weights,
    }

    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    CACHE_PATH.write_text(json.dumps(payload, indent=2, ensure_ascii=True), encoding="utf-8")
    return payload


def load_calibration(max_age_seconds: int = DEFAULT_REFRESH_SECONDS, days_back: int = DEFAULT_DAYS_BACK) -> dict:
    if CACHE_PATH.exists():
        try:
            payload = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
            ts = float(payload.get("generated_ts") or 0.0)
            if (time.time() - ts) <= max_age_seconds:
                return payload
        except (json.JSONDecodeError, OSError, ValueError, TypeError):
            pass

    try:
        return build_calibration(days_back=days_back)
    except Exception:
        if CACHE_PATH.exists():
            try:
                return json.loads(CACHE_PATH.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                pass
        return {
            "generated_ts": 0.0,
            "generated_iso": "",
            "days_back": int(days_back),
            "min_n": int(DEFAULT_MIN_N),
            "global_brier": 0.25,
            "samples": 0,
            "skipped": 0,
            "weights": {},
        }


def get_coin_reliability_weights(max_age_seconds: int = DEFAULT_REFRESH_SECONDS, days_back: int = DEFAULT_DAYS_BACK) -> dict[str, float]:
    payload = load_calibration(max_age_seconds=max_age_seconds, days_back=days_back)
    out: dict[str, float] = {}
    for coin, row in (payload.get("weights") or {}).items():
        try:
            out[str(coin).upper()] = float(row.get("reliability") or 1.0)
        except (TypeError, ValueError):
            out[str(coin).upper()] = 1.0
    return out


def _print_report(payload: dict) -> None:
    print(f"Calib generated: {payload.get('generated_iso')} | samples={payload.get('samples')} | global_brier={payload.get('global_brier')}")
    print("coin   N   hit%   brier   spread  weight")
    rows = []
    for coin, row in (payload.get("weights") or {}).items():
        rows.append(
            (
                coin,
                int(row.get("n") or 0),
                float(row.get("hit_rate") or 0.0),
                float(row.get("brier") or 0.0),
                float(row.get("spread") or 0.0),
                float(row.get("reliability") or 1.0),
            )
        )
    rows.sort(key=lambda r: (-r[5], -r[1], r[3]))
    for coin, n, hit, brier, spread, weight in rows[:20]:
        print(f"{coin:>5} {n:>4} {hit*100:>6.1f}% {brier:>7.3f} {spread:>7.3f} {weight:>7.3f}")


if __name__ == "__main__":
    result = build_calibration(days_back=DEFAULT_DAYS_BACK)
    _print_report(result)
