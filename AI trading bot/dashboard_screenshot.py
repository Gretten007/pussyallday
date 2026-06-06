"""
dashboard_screenshot.py — Automatisk screenshot av GridGrim-dashboardet.

Bruk:
  python dashboard_screenshot.py              → tar ett screenshot nå
  python dashboard_screenshot.py --watch      → tar screenshot hvert 5. minutt (og lagrer alltid siste)
  python dashboard_screenshot.py --compare    → sammenligner siste to screenshots, rapporterer diff
  python dashboard_screenshot.py --on-change  → tar screenshot automatisk når bot_state.json endres

Screenshots lagres i: ./screenshots/
  - dashboard_YYYY-MM-DD_HH-MM-SS.png  (hvert kall)
  - dashboard_latest.png               (alltid overskrevet — bruk denne til å se "nå")
  - dashboard_baseline.png             (manuelt satt som referanse: --set-baseline)
"""

import argparse
import hashlib
import os
import sys
import time
from datetime import datetime
from pathlib import Path

SCREENSHOT_DIR = Path(__file__).parent / "screenshots"
DASHBOARD_URL = "http://localhost:8080"
STATE_FILE = Path(__file__).parent / "bot_state_BTCUSDT.json"


def _ensure_dir():
    SCREENSHOT_DIR.mkdir(exist_ok=True)


def _timestamp_name() -> str:
    return "dashboard_" + datetime.now().strftime("%Y-%m-%d_%H-%M-%S") + ".png"


def _take_screenshot(save_as: str | None = None) -> Path:
    """
    Tar screenshot via playwright (headless Chromium) eller pyautogui som fallback.
    Returnerer stien til det lagrede bildet.
    """
    _ensure_dir()
    ts_path = SCREENSHOT_DIR / (save_as or _timestamp_name())
    latest_path = SCREENSHOT_DIR / "dashboard_latest.png"

    # --- Forsøk 1: Playwright (best, tar bare nettleseren) ---
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1600, "height": 900})
            page.goto(DASHBOARD_URL, wait_until="networkidle", timeout=8000)
            page.wait_for_timeout(1500)  # La JS populere dashboard
            page.screenshot(path=str(ts_path), full_page=False)
            browser.close()
        print(f"✅ Screenshot (playwright): {ts_path.name}")
    except ImportError:
        # --- Forsøk 2: pyautogui (tar hele skjermen) ---
        try:
            import pyautogui
            img = pyautogui.screenshot()
            img.save(str(ts_path))
            print(f"✅ Screenshot (pyautogui/fullskjerm): {ts_path.name}")
        except ImportError:
            print("❌ Ingen screenshot-backend funnet.")
            print("   Installer en av: pip install playwright  ELLER  pip install pyautogui pillow")
            print("   For playwright: playwright install chromium")
            sys.exit(1)

    # Kopier til dashboard_latest.png (alltid oppdatert)
    import shutil
    shutil.copy2(ts_path, latest_path)
    return ts_path


def _file_hash(path: Path) -> str:
    return hashlib.md5(path.read_bytes()).hexdigest()


def _pixel_diff_pct(img_a: Path, img_b: Path) -> float:
    """Returnerer prosentandel piksel-diff mellom to PNG-er (0.0 = identiske)."""
    try:
        from PIL import Image, ImageChops
        import math
        a = Image.open(img_a).convert("RGB")
        b = Image.open(img_b).convert("RGB")
        if a.size != b.size:
            b = b.resize(a.size, Image.LANCZOS)
        diff = ImageChops.difference(a, b)
        total = a.size[0] * a.size[1] * 3  # R,G,B per piksel
        changed = sum(sum(row) for row in diff.getdata())
        return changed / total / 255.0 * 100.0
    except ImportError:
        print("  (pip install pillow for pixel-diff)")
        return -1.0


def cmd_once():
    path = _take_screenshot()
    print(f"   Lagret: {path}")
    print(f"   Latest: {SCREENSHOT_DIR / 'dashboard_latest.png'}")


def cmd_watch(interval: int = 300):
    print(f"👁️  Watch-modus: screenshot hvert {interval}s. Ctrl+C for å stoppe.")
    while True:
        _take_screenshot()
        time.sleep(interval)


def cmd_on_change():
    """Overvåk bot_state.json og ta screenshot når filen endres."""
    print(f"👁️  On-change-modus: overvåker {STATE_FILE.name}")
    last_hash = ""
    while True:
        try:
            if STATE_FILE.exists():
                h = _file_hash(STATE_FILE)
                if h != last_hash:
                    last_hash = h
                    _take_screenshot()
        except Exception as e:
            print(f"  Feil: {e}")
        time.sleep(10)


def cmd_compare():
    screenshots = sorted(SCREENSHOT_DIR.glob("dashboard_2*.png"))
    if len(screenshots) < 2:
        print("Trenger minst 2 screenshots for sammenligning.")
        return
    a, b = screenshots[-2], screenshots[-1]
    pct = _pixel_diff_pct(a, b)
    if pct < 0:
        print(f"Sammenligner {a.name} ↔ {b.name}: (pillow ikke installert)")
    elif pct < 0.5:
        print(f"✅ {a.name} ↔ {b.name}: {pct:.2f}% diff — INGEN VESENTLIG ENDRING")
    elif pct < 5.0:
        print(f"⚠️  {a.name} ↔ {b.name}: {pct:.2f}% diff — LITEN ENDRING")
    else:
        print(f"🚨 {a.name} ↔ {b.name}: {pct:.2f}% diff — STOR ENDRING (mulig regresjon!)")


def cmd_set_baseline():
    latest = SCREENSHOT_DIR / "dashboard_latest.png"
    baseline = SCREENSHOT_DIR / "dashboard_baseline.png"
    if not latest.exists():
        print("Kjør uten argumenter først for å ta et screenshot.")
        return
    import shutil
    shutil.copy2(latest, baseline)
    print(f"✅ Baseline satt: {baseline}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="GridGrim dashboard screenshot-verktøy")
    parser.add_argument("--watch", action="store_true", help="Screenshot hvert 5. minutt")
    parser.add_argument("--interval", type=int, default=300, help="Intervall i sekunder (med --watch)")
    parser.add_argument("--on-change", action="store_true", help="Screenshot når bot_state endres")
    parser.add_argument("--compare", action="store_true", help="Sammenlign siste to screenshots")
    parser.add_argument("--set-baseline", action="store_true", help="Sett siste screenshot som baseline")
    args = parser.parse_args()

    if args.watch:
        cmd_watch(args.interval)
    elif args.on_change:
        cmd_on_change()
    elif args.compare:
        cmd_compare()
    elif args.set_baseline:
        cmd_set_baseline()
    else:
        cmd_once()
