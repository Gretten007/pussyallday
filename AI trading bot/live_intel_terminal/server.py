from __future__ import annotations

import html
import http.server
import json
import os
import re
import socketserver
import threading
import time
import webbrowser
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlparse

import requests

PORT = 8091
REFRESH_SECONDS = 90
REQUEST_TIMEOUT = 12

SOURCES = [
    {"id": "yahoo", "name": "Yahoo Finance", "url": "https://news.yahoo.com/rss/business", "cats": ["marked", "økonomi"], "group": "markets"},
    {"id": "wsj", "name": "WSJ Markets", "url": "https://feeds.a.dj.com/rss/RSSMarketsMain.xml", "cats": ["marked", "økonomi"], "group": "markets"},
    {"id": "bbc", "name": "BBC Business", "url": "https://feeds.bbci.co.uk/news/business/rss.xml", "cats": ["økonomi", "marked"], "group": "markets"},
    {"id": "nrk", "name": "NRK Nyheter", "url": "https://www.nrk.no/nyheter/siste.rss", "cats": ["norge", "geopolitikk"], "group": "nordic"},
    {"id": "e24", "name": "E24", "url": "https://e24.no/rss/alle", "cats": ["norge", "marked"], "group": "nordic"},
    {"id": "aljazeera", "name": "Al Jazeera", "url": "https://www.aljazeera.com/xml/rss/all.xml", "cats": ["geopolitikk"], "group": "geopolitics"},
    {"id": "oilprice", "name": "OilPrice", "url": "https://oilprice.com/rss/main", "cats": ["energi"], "group": "geopolitics"},
    {"id": "coindesk", "name": "CoinDesk", "url": "https://www.coindesk.com/arc/outboundfeeds/rss/", "cats": ["krypto"], "group": "crypto"},
]

CATEGORY_KEYWORDS = {
    "breaking": ["breaking", "urgent", "alert", "flash", "crash", "attack", "explosion"],
    "geopolitikk": ["war", "sanction", "nato", "china", "taiwan", "iran", "israel", "ukraine", "missile", "tariff", "trade war"],
    "økonomi": ["inflation", "gdp", "recession", "fed", "ecb", "central bank", "employment", "debt", "budget", "growth"],
    "energi": ["oil", "gas", "lng", "opec", "brent", "pipeline", "energy", "power", "electricity"],
    "marked": ["market", "stock", "shares", "nasdaq", "s&p", "dow", "earnings", "ipo", "bond", "yield"],
    "norge": ["norway", "norsk", "oslo", "norges bank", "equinor", "nordic", "scandinavia"],
    "krypto": ["bitcoin", "ethereum", "crypto", "token", "blockchain", "stablecoin", "btc", "eth"],
    "sentralbank": ["fed", "ecb", "norges bank", "rate hike", "rate cut", "interest rate", "powell", "lagarde"],
}


@dataclass
class SourceStatus:
    id: str
    name: str
    group: str
    ok: bool = False
    last_ok: float | None = None
    last_attempt: float | None = None
    article_count: int = 0
    error: str | None = None


class FeedStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.articles: list[dict[str, Any]] = []
        self.source_statuses = {
            src["id"]: SourceStatus(id=src["id"], name=src["name"], group=src["group"])
            for src in SOURCES
        }
        self.updated_at: float | None = None

    def update_source(self, source_id: str, ok: bool, articles: list[dict[str, Any]], error: str | None) -> None:
        with self._lock:
            status = self.source_statuses[source_id]
            status.last_attempt = time.time()
            status.ok = ok
            status.error = error
            status.article_count = len(articles)
            if ok:
                status.last_ok = time.time()

            remaining = [item for item in self.articles if item.get("sourceId") != source_id]
            remaining.extend(articles)
            remaining.sort(key=lambda item: item.get("timestamp", 0), reverse=True)

            seen: set[str] = set()
            deduped: list[dict[str, Any]] = []
            for item in remaining:
                key = re.sub(r"\s+", "", (item.get("title") or "").lower())[:90]
                if not key or key in seen:
                    continue
                seen.add(key)
                deduped.append(item)
            self.articles = deduped[:160]
            self.updated_at = time.time()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "updatedAt": self.updated_at,
                "articles": list(self.articles),
                "sources": [status.__dict__.copy() for status in self.source_statuses.values()],
            }


STORE = FeedStore()


def _local_name(tag: str) -> str:
    return tag.split("}", 1)[-1].lower()


def _child_text(node: ET.Element, *names: str) -> str:
    wanted = {name.lower() for name in names}
    for child in list(node):
        if _local_name(child.tag) in wanted:
            return "".join(child.itertext()).strip()
    return ""


def _strip_html(raw: str) -> str:
    text = re.sub(r"<[^>]+>", " ", raw or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _parse_date(value: str) -> tuple[float, str]:
    if not value:
        now = time.time()
        return now, datetime.fromtimestamp(now, UTC).isoformat()
    try:
        dt = parsedate_to_datetime(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        dt = dt.astimezone(UTC)
        return dt.timestamp(), dt.isoformat()
    except Exception:
        now = time.time()
        return now, datetime.fromtimestamp(now, UTC).isoformat()


def _detect_categories(title: str, summary: str, default_cats: list[str]) -> list[str]:
    text = f"{title} {summary}".lower()
    cats = set(default_cats)
    for cat, keywords in CATEGORY_KEYWORDS.items():
        if any(keyword in text for keyword in keywords):
            cats.add(cat)
    return list(cats)


def _impact(title: str, summary: str, cats: list[str]) -> str:
    text = f"{title} {summary}".lower()
    critical = ["war", "attack", "crash", "collapse", "missile", "default", "explosion"]
    high = ["tariff", "rate", "inflation", "sanction", "opec", "yield", "layoffs"]
    medium = ["earnings", "forecast", "outlook", "deal", "merger", "guidance"]
    if "breaking" in cats or any(word in text for word in critical):
        return "critical"
    if any(word in text for word in high):
        return "high"
    if any(word in text for word in medium):
        return "medium"
    return "low"


def parse_feed(xml_text: str, source: dict[str, Any]) -> list[dict[str, Any]]:
    root = ET.fromstring(xml_text)
    articles: list[dict[str, Any]] = []
    for node in root.iter():
        name = _local_name(node.tag)
        if name not in {"item", "entry"}:
            continue
        title = _child_text(node, "title") or "Uten tittel"
        link = _child_text(node, "link")
        if not link:
            for child in list(node):
                if _local_name(child.tag) == "link":
                    link = child.attrib.get("href", "") or (child.text or "")
                    if link:
                        break
        summary = _strip_html(_child_text(node, "description", "summary", "content", "encoded"))[:280]
        timestamp, iso_date = _parse_date(_child_text(node, "pubdate", "published", "updated"))
        cats = _detect_categories(title, summary, source["cats"])
        articles.append(
            {
                "id": link or f"{source['id']}::{title[:40]}",
                "sourceId": source["id"],
                "sourceName": source["name"],
                "title": title,
                "summary": summary,
                "link": link,
                "timestamp": timestamp,
                "publishedAt": iso_date,
                "categories": cats,
                "impact": _impact(title, summary, cats),
            }
        )
    return articles


def fetch_source(source: dict[str, Any], session: requests.Session) -> tuple[bool, list[dict[str, Any]], str | None]:
    try:
        response = session.get(source["url"], timeout=REQUEST_TIMEOUT, headers={"User-Agent": "Mozilla/5.0 LiveIntelTerminal/1.0"})
        response.raise_for_status()
        encoding = response.encoding or response.apparent_encoding or "utf-8"
        xml_text = response.content.decode(encoding, errors="replace")
        return True, parse_feed(xml_text, source), None
    except Exception as exc:
        return False, [], str(exc)


def worker(group_name: str, sources: list[dict[str, Any]]) -> None:
    session = requests.Session()
    while True:
        for source in sources:
            ok, articles, error = fetch_source(source, session)
            STORE.update_source(source["id"], ok, articles, error)
        time.sleep(REFRESH_SECONDS)


class ReusableTCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True


class Handler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, payload: dict[str, Any], status: int = 200) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def end_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        super().end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/api/snapshot":
            snapshot = STORE.snapshot()
            snapshot["serverTime"] = time.time()
            snapshot["refreshSeconds"] = REFRESH_SECONDS
            return self._send_json(snapshot)
        if parsed.path == "/":
            self.path = "/index.html"
        else:
            self.path = parsed.path
        return http.server.SimpleHTTPRequestHandler.do_GET(self)


def start_workers() -> None:
    groups: dict[str, list[dict[str, Any]]] = {}
    for source in SOURCES:
        groups.setdefault(source["group"], []).append(source)
    for group_name, group_sources in groups.items():
        thread = threading.Thread(target=worker, args=(group_name, group_sources), daemon=True, name=f"rss-{group_name}")
        thread.start()


def main() -> None:
    directory = os.path.dirname(os.path.abspath(__file__))
    os.chdir(directory)
    start_workers()
    with ReusableTCPServer(("", PORT), Handler) as httpd:
        print("Live Intel Terminal kjører separat på:")
        print(f"  http://localhost:{PORT}")
        print("Denne appen bruker egne fetch-workers og berorer ikke bot-serveren eller supervisoren.")
        threading.Timer(1.0, lambda: webbrowser.open(f"http://localhost:{PORT}")).start()
        httpd.serve_forever()


if __name__ == "__main__":
    main()