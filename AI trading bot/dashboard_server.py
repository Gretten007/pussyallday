"""
dashboard_server.py - Kjører en lokal HTTP-server som serverer dashboardet,
bot_state.json og et lite API for taktikkprofiler.
"""
import http.server
import html
import json
import os
import threading
import time
import webbrowser
from urllib.parse import urlparse

import socketserver
from csv import DictReader

from runtime_config import load_config, save_config

PORT = 8080
STATE_FILE = "bot_state.json"
BOOTSTRAP_MARKER = "window.__GRIDGRIM_INITIAL_STATE__ = null;"
SCRIPT_MARKER = "<script>\nconst TABS = ['dashboard', 'ledger', 'chart', 'analysis', 'strateg', 'indicators', 'settings'];"
STATE_FRESHNESS_SECONDS = 15 * 60
TRADE_LOG_CSV = os.path.join("logs", "trade_log.csv")
TRADE_JOURNAL_JSONL = os.path.join("logs", "trade_journal.jsonl")
TRADE_HISTORY_LIMIT = 5000


def _load_json_tolerant(path: str) -> dict:
    """Les JSON robust: tillat trailing data ved race/partial write."""
    raw = open(path, "r", encoding="utf-8").read()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        decoder = json.JSONDecoder()
        obj, _ = decoder.raw_decode(raw.lstrip())
        if isinstance(obj, dict):
            return obj
        raise


def _best_state_file() -> str:
    """Velg fersk state-fil: aktiv posisjon prioriteres kun hvis state er nylig oppdatert."""
    import glob
    candidates = glob.glob("bot_state_*.json")
    if not candidates:
        return STATE_FILE
    best_active = None
    best_updated = None
    now_ts = time.time()
    for f in candidates:
        try:
            data = _load_json_tolerant(f)
            perf = data.get("performance", {})
            side = perf.get("active_position_side", "NONE") or "NONE"
            qty = float(perf.get("active_position_qty", 0) or 0)
            # Bruk intern updated-timestamp (ikke fil-mtime) for å unngå at
            # PatternAgent-skanning av andre symboler forstyrrer valget
            ts = float(data.get("updated") or data.get("last_updated")
                       or (data.get("decision") or {}).get("updated") or 0)
            if ts <= 0:
                ts = os.path.getmtime(f)
            age_s = max(0.0, now_ts - ts)
            is_fresh = age_s <= STATE_FRESHNESS_SECONDS

            if side not in ("NONE", "") and qty > 0 and is_fresh:
                if best_active is None or ts > best_active[1]:
                    best_active = (f, ts)
            if is_fresh and (best_updated is None or ts > best_updated[1]):
                best_updated = (f, ts)
        except Exception:
            continue
    if best_active:
        return best_active[0]
    if best_updated:
        return best_updated[0]
    # Fallback: returner nyeste fil på mtime hvis alle kandidater er stale
    try:
        return max(candidates, key=os.path.getmtime)
    except Exception:
        pass
    return STATE_FILE


def _parse_iso_ts(value: str) -> float:
    try:
        from datetime import datetime, timezone
        text = str(value or "").strip()
        if not text:
            return 0.0
        if text.endswith("Z"):
            text = text.replace("Z", "+00:00")
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


def _parse_trade_ts(item: dict) -> float:
    ts = _parse_iso_ts(item.get("exit_time") or item.get("time") or "")
    if ts > 0:
        return ts
    try:
        from datetime import datetime, timezone
        txt = str(item.get("time") or "").strip()
        if txt:
            return datetime.strptime(txt, "%Y-%m-%d, %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    except Exception:
        pass
    return 0.0


def _trade_history_key(item: dict) -> tuple[str, str, str, str, str, str, str]:
    return (
        str(item.get("symbol") or ""),
        str(item.get("type") or ""),
        str(item.get("time") or item.get("exit_time") or ""),
        str(item.get("qty") or ""),
        str(item.get("pnl") or ""),
        str(item.get("price") or ""),
        str(item.get("exit_price") or ""),
    )


def _merge_trade_history(primary: list[dict], fallback: list[dict], limit: int = TRADE_HISTORY_LIMIT) -> list[dict]:
    merged: list[dict] = []
    seen: set[tuple[str, str, str, str, str, str, str]] = set()
    for item in list(primary or []) + list(fallback or []):
        if not isinstance(item, dict):
            continue
        key = _trade_history_key(item)
        if key in seen:
            continue
        seen.add(key)
        merged.append(item)
    merged.sort(key=_parse_trade_ts, reverse=True)
    return merged[:limit]


def _load_trade_history_fallback(limit: int = TRADE_HISTORY_LIMIT) -> list[dict]:
    history: list[dict] = []

    if os.path.exists(TRADE_LOG_CSV):
        try:
            with open(TRADE_LOG_CSV, "r", encoding="utf-8-sig", newline="") as handle:
                rows = list(DictReader(handle))
            for row in rows:
                timestamp = str(row.get("timestamp", "") or "")
                side = str(row.get("side", "") or "").upper()
                symbol = str(row.get("symbol", "") or "")
                pnl = row.get("pnl", None)
                pnl_val = None
                try:
                    pnl_val = float(pnl) if pnl not in (None, "") else None
                except Exception:
                    pnl_val = None

                entry_price = row.get("entry_price", None)
                exit_price = row.get("exit_price", None)
                qty = row.get("qty", None)

                history.append(
                    {
                        "time": timestamp,
                        "exit_time": timestamp,
                        "symbol": symbol,
                        "type": f"Close {side}" if side else "Close",
                        "price": float(entry_price) if entry_price not in (None, "") else None,
                        "exit_price": float(exit_price) if exit_price not in (None, "") else None,
                        "qty": float(qty) if qty not in (None, "") else None,
                        "pnl": pnl_val,
                        "exit_reason": row.get("exit_reason", ""),
                        "duration_sec": float(row.get("duration_sec", 0) or 0),
                        "source": "trade_log.csv",
                    }
                )
        except Exception:
            history = []

    if os.path.exists(TRADE_JOURNAL_JSONL):
        try:
            with open(TRADE_JOURNAL_JSONL, "r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    item = json.loads(line)
                    history.append(item)
        except Exception:
            pass

    history.sort(key=_parse_trade_ts, reverse=True)
    return history[:limit]


def _ensure_trade_history(payload: dict) -> dict:
    perf = dict(payload.get("performance") or {})
    current_history = perf.get("trade_history") or []
    fallback = _load_trade_history_fallback()
    merged = _merge_trade_history(current_history, fallback)
    if merged:
        perf["trade_history"] = merged
        perf["total_trades"] = sum(1 for trade in merged if trade.get("pnl") is not None)
        closed = [trade for trade in merged if trade.get("pnl") is not None]
        if closed:
            pnl_total = sum(float(trade.get("pnl", 0) or 0) for trade in closed)
            wins = sum(1 for trade in closed if float(trade.get("pnl", 0) or 0) > 0)
            perf["total_pnl"] = pnl_total
            perf["win_trades"] = wins
            perf["loss_trades"] = len(closed) - wins
            perf["win_rate"] = (wins / len(closed)) * 100 if closed else 0.0
        payload["performance"] = perf
    return payload


class ReusableTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True

class DashboardHandler(http.server.SimpleHTTPRequestHandler):
    def _build_preload_script(self, state_payload: dict | None) -> str:
        payload_json = json.dumps(state_payload or {})
        return f"""<script>\n(function() {{\n  const state = {payload_json};\n  const perf = state.performance || {{}};\n  const market = state.market || {{}};\n  const indicator = state.indicator || {{}};\n  const news = state.news || {{}};\n  const decision = state.decision || {{}};\n\n  const setText = (id, value) => {{\n    const element = document.getElementById(id);\n    if (element) element.textContent = value;\n  }};\n\n  const setHtml = (id, value) => {{\n    const element = document.getElementById(id);\n    if (element) element.innerHTML = value;\n  }};\n\n  const money = (value) => '$' + Number(value || 0).toLocaleString('en-US', {{ minimumFractionDigits: 2, maximumFractionDigits: 2 }});\n  const pct = (value) => Number(value || 0).toFixed(1) + '%';\n  const trend = (value) => value || '-';\n\n  setText('metric-equity', money(perf.available_balance ?? perf.equity ?? 0));\n  setText('metric-pnl', money(perf.total_pnl ?? 0));\n  setText('metric-winrate', Number(perf.total_trades || 0) > 0 ? pct(perf.win_rate || 0) : '—');\n  setText('metric-trades', String(perf.total_trades || 0));\n  setText('metric-exposure', money((perf.active_position_qty || 0) > 0 ? (perf.active_position_qty || 0) * (state.price || 0) : (perf.available_balance ?? perf.equity ?? 0)));\n  setText('metric-position-state', (perf.active_position_side && perf.active_position_side !== 'NONE') ? perf.active_position_side + ' / ' + Number(perf.active_position_qty || 0).toFixed(4) + ' kontrakter' : 'Ingen åpen posisjon');\n  setText('metric-bias', trend(market.trend));\n  setText('metric-bias-detail', decision.reason || 'Live-state lastet fra server.');\n  setText('metric-action', decision.action || 'WAIT');\n  setText('metric-reason', decision.reason || '-');\n  setText('metric-confidence', String(decision.confidence || 0) + '%');\n  setText('metric-leverage', String(decision.leverage || 1) + 'x');\n  setText('metric-stoploss', String(decision.stop_loss_pct ?? 5) + '%');\n  setText('metric-takeprofit', String(decision.take_profit_pct ?? 10) + '%');\n  setText('metric-rsi', indicator.rsi !== undefined ? Number(indicator.rsi).toFixed(1) : '-');\n  setText('metric-funding-z', market.funding_zscore !== undefined ? Number(market.funding_zscore).toFixed(2) + ' Z' : (state.onchain && state.onchain.funding_zscore !== undefined ? Number(state.onchain.funding_zscore).toFixed(2) + ' Z' : '-'));\n  setText('metric-vwap', indicator.vwap !== undefined ? money(indicator.vwap) : '-');\n  setText('metric-adx', market.adx !== undefined ? Number(market.adx).toFixed(1) : '-');\n  setHtml('metric-trend', trend(market.trend));\n  setHtml('metric-supertrend', trend(market.supertrend));\n  setHtml('metric-btc-trend', trend(market.btc_trend));\n  setHtml('metric-news', (news.sentiment || 'NEUTRAL') + (news.breaking ? ' / BREAKING' : ''));\n  setText('top-equity', money(perf.available_balance ?? perf.equity ?? 0));\n  setText('top-symbol', state.symbol || 'BTCUSDT');\n  setText('top-price', money(state.price || 0));\n  setText('status-txt', state.mode ? 'LIVE / O.K.' : 'Offline');\n\n  const sessionStatus = document.getElementById('metric-session-status');\n  if (sessionStatus) {{\n    const hasOpenPosition = (perf.active_position_side || 'NONE') !== 'NONE' && Number(perf.active_position_qty || 0) > 0;\n    sessionStatus.textContent = hasOpenPosition ? 'LIVE TRADE AKTIV' : ((perf.total_trades || 0) > 0 ? 'LIVE HAR HANDLET' : 'LIVE KLAR - INGEN HANDLER ENNÅ');\n  }}\n\n  const ticker = document.getElementById('news-ticker-container');\n  if (ticker) {{\n    const esc = (s) => String(s || '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');\n    if (news.breaking && news.headline) {{\n      ticker.classList.add('breaking');\n      ticker.innerHTML = '<span style="color:#ff3355;font-weight:700;">\\ud83d\\udd34 BREAKING: ' + esc(news.headline) + '</span>';\n    }} else if (Array.isArray(news.feed_items) && news.feed_items.length) {{\n      ticker.classList.remove('breaking');\n      ticker.innerHTML = news.feed_items.slice(0, 8).map(item => {{\n        const imp = item.importance || 'normal';\n        const t = esc(item.title || '');\n        if (imp === 'breaking') return '<span style="color:#ff3355;font-weight:700;">\\ud83d\\udd34 ' + t + '</span>';\n        if (imp === 'high') return '<span style="color:#ffd600;">' + t + '</span>';\n        return t;\n      }}).filter(Boolean).join('<span style="color:#4a5568;">   &middot;   </span>');\n    }}\n  }}\n\n  const feed = document.getElementById('news-feed-list');\n  if (feed && Array.isArray(news.feed_items) && news.feed_items.length) {{\n    const items = [];\n    if (news.breaking && news.headline) {{\n      items.push('<div class="news-item breaking"><div class="news-src">BOT</div><div><div class="news-breaking-badge">BREAKING NEWS</div><div class="news-title">' + {json.dumps(html.escape(''))} + news.headline.replace(/[&<>\"']/g, (m) => ({{'&':'&amp;','<':'&lt;','>':'&gt;','\\"':'&quot;',"'":'&#39;'}}[m])) + '</div><div class="news-meta">' + (news.sentiment || 'NEUTRAL') + '</div></div></div>');\n    }}\n    news.feed_items.slice(0, 12).forEach((item) => {{\n      const title = String(item.title || 'Ingen tittel').replace(/[&<>\"']/g, (m) => ({{'&':'&amp;','<':'&lt;','>':'&gt;','\\"':'&quot;',"'":'&#39;'}}[m]));\n      const source = String(item.source || 'RSS').replace(/[&<>\"']/g, (m) => ({{'&':'&amp;','<':'&lt;','>':'&gt;','\\"':'&quot;',"'":'&#39;'}}[m]));\n      items.push('<div class="news-item"><div class="news-src">' + source.slice(0,3).toUpperCase() + '</div><div><div class="news-title">' + title + '</div><div class="news-meta">' + source + '</div></div></div>');\n    }});\n    feed.innerHTML = items.join('');\n  }}\n}})();\n</script>\n"""

    def _read_state_payload(self) -> dict:
        last_error = None
        state_file = _best_state_file()
        for _ in range(3):
            try:
                return _ensure_trade_history(_load_json_tolerant(state_file))
            except FileNotFoundError:
                return {"error": "state file not found"}
            except json.JSONDecodeError as error:
                last_error = error
                time.sleep(0.05)

        raise last_error or ValueError("Kunne ikke lese state")

    def _send_html(self, html: str, status: int = 200) -> None:
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _render_dashboard_html(self) -> str:
        with open("dashboard.html", "r", encoding="utf-8") as handle:
            html = handle.read()

        try:
            state_payload = self._read_state_payload()
        except Exception:
            state_payload = None

        bootstrap = "window.__GRIDGRIM_INITIAL_STATE__ = " + json.dumps(state_payload) + ";"
        html = html.replace(BOOTSTRAP_MARKER, bootstrap, 1)
        preload = self._build_preload_script(state_payload)
        return html.replace(SCRIPT_MARKER, preload + SCRIPT_MARKER, 1)

    def _send_json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        self.wfile.write(body)

    def end_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)

        if parsed.path == "/api/config":
            return self._send_json(load_config())

        if parsed.path == "/api/alpha-mode":
            cfg = load_config()
            return self._send_json(
                {
                    "alpha_plus": bool(cfg.get("alpha_plus", True)),
                    "kill_switch": bool(cfg.get("kill_switch", False)),
                    "updated": float(cfg.get("updated") or 0.0),
                }
            )

        if parsed.path == "/api/state":
            try:
                payload = self._read_state_payload()
                cfg = load_config()
                tactics = dict(payload.get("tactics") or {})
                tactics["profile"] = str(cfg.get("profile", tactics.get("profile", "auto")))
                tactics["sideways_mode"] = str(cfg.get("sideways_mode", tactics.get("sideways_mode", "auto")))
                tactics["alpha_plus"] = bool(cfg.get("alpha_plus", tactics.get("alpha_plus", True)))
                tactics["kill_switch"] = bool(cfg.get("kill_switch", tactics.get("kill_switch", False)))
                tactics["updated"] = float(cfg.get("updated") or payload.get("updated") or time.time())
                payload["tactics"] = tactics
                return self._send_json(payload)
            except Exception as error:
                return self._send_json({"error": str(error)}, status=500)

        if parsed.path == "/api/rapport":
            try:
                from datetime import datetime, timezone
                state = self._read_state_payload()
                perf = state.get("performance", {})
                now = datetime.now(timezone.utc)
                session_start = perf.get("session_start_time", 0) or 0
                session_start_pnl = float(perf.get("session_start_pnl", 0) or 0)
                total_pnl = float(perf.get("total_pnl", 0) or 0)
                session_pnl = total_pnl - session_start_pnl

                # 24t PnL fra trade_history
                cutoff_24h = now.timestamp() - 86400
                trades_24h = [
                    t for t in perf.get("trade_history", [])
                    if t.get("exit_time") and
                    datetime.fromisoformat(t["exit_time"].replace("Z", "+00:00")).timestamp() >= cutoff_24h
                    and t.get("pnl") is not None
                ]
                pnl_24h = sum(float(t.get("pnl", 0) or 0) for t in trades_24h)
                wins_24h = sum(1 for t in trades_24h if float(t.get("pnl", 0) or 0) > 0)

                session_start_str = datetime.fromtimestamp(session_start, tz=timezone.utc).strftime("%d.%m.%Y %H:%M UTC") if session_start else "Ukjent"
                rapport = {
                    "tidspunkt": now.strftime("%d.%m.%Y %H:%M UTC"),
                    "symbol": state.get("symbol", "—"),
                    "modus": state.get("mode", "—"),
                    "profil": state.get("tactics", {}).get("profile", "—"),
                    "sesjon_startet": session_start_str,
                    "sesjon_pnl": round(session_pnl, 4),
                    "siste_24h_pnl": round(pnl_24h, 4),
                    "siste_24h_trades": len(trades_24h),
                    "siste_24h_wins": wins_24h,
                    "total_pnl": round(total_pnl, 4),
                    "total_trades": perf.get("total_trades", 0),
                    "win_rate": round(float(perf.get("win_rate", 0) or 0), 1),
                    "paper_equity": round(float(perf.get("paper_equity", 100) or 100), 2),
                    "konto_total": round(float(perf.get("account_equity", 0) or 0), 2),
                    "tilgjengelig": round(float(perf.get("available_balance", 0) or 0), 2),
                    "apen_posisjon": perf.get("active_position_side", "NONE"),
                    "apen_pnl": round(float(perf.get("active_position_pnl", 0) or 0), 4),
                    "rsi": state.get("indicator", {}).get("rsi") or state.get("market", {}).get("rsi"),
                    "trend": state.get("market", {}).get("trend", "—"),
                    "beslutning": state.get("decision", {}).get("action", "WAIT"),
                    "konfidens": state.get("decision", {}).get("confidence", 0),
                }
                return self._send_json(rapport)
            except Exception as error:
                return self._send_json({"error": str(error)}, status=500)

        # Hvis brukeren går til roten, server dashboard.html
        if parsed.path == '/':
            return self._send_html(self._render_dashboard_html())
        if parsed.path == '/dashboard.html':
            return self._send_html(self._render_dashboard_html())
        else:
            self.path = parsed.path
        
        return http.server.SimpleHTTPRequestHandler.do_GET(self)

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path not in {"/api/config", "/api/alpha-mode"}:
            return self._send_json({"error": "unknown endpoint"}, status=404)

        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length else b"{}"
            payload = json.loads(raw.decode("utf-8") or "{}")
            if parsed.path == "/api/alpha-mode":
                current = load_config()
                merged = dict(current)
                if "alpha_plus" in payload:
                    merged["alpha_plus"] = bool(payload.get("alpha_plus"))
                if "kill_switch" in payload:
                    merged["kill_switch"] = bool(payload.get("kill_switch"))
                saved = save_config(merged)
                return self._send_json(
                    {
                        "alpha_plus": bool(saved.get("alpha_plus", True)),
                        "kill_switch": bool(saved.get("kill_switch", False)),
                        "updated": float(saved.get("updated") or 0.0),
                    }
                )
            return self._send_json(save_config(payload))
        except json.JSONDecodeError:
            return self._send_json({"error": "invalid json"}, status=400)

def run_server():
    # Sørg for at vi serverer fra samme mappe som dashboardet ligger i
    directory = os.path.dirname(os.path.abspath(__file__))
    os.chdir(directory)
    
    # Skru av de gigantiske apache-loggmeldingene i terminalen
    class QuietHandler(DashboardHandler):
        def log_message(self, format, *args):
            pass 

    with ReusableTCPServer(("", PORT), QuietHandler) as httpd:
        print(f"🚀 GridGrim Live Dashboard lansert p\u00e5:")
        print(f"   http://localhost:{PORT}")
        print(f"   (Trykk Ctrl+C for \u00e5 avslutte)\n")
        httpd.serve_forever()

if __name__ == '__main__':
    # Åpne nettleseren automatisk når serveren starter
    threading.Timer(1.0, lambda: webbrowser.open(f"http://localhost:{PORT}")).start()
    run_server()