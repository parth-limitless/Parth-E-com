"""
Spice Nest Hub - Automated Daily 8:00 AM Browser Console Runner
===============================================================
Automatically opens Flipkart, Meesho, and Amazon Storefront in real Chrome,
injects the verified console JS scrapers (auto-syncing JSON to localhost:5000),
and triggers the 23-ASIN Amazon Watchlist live price check.

Usage:
  python daily_console_runner.py                 # Run all 4 platforms
  python daily_console_runner.py --platform flipkart
  python daily_console_runner.py --platform meesho
  python daily_console_runner.py --platform amazon
  python daily_console_runner.py --platform watchlist
"""
import argparse
import datetime as dt
import json
import logging
import os
import sqlite3
import sys
import urllib.request
from pathlib import Path

if sys.stdout.encoding != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

INNER_DIR = Path(__file__).resolve().parent
REPO_ROOT = INNER_DIR.parent
DB_PATH = INNER_DIR / "spicenest.db"
LOG_DIR = INNER_DIR / "logs"
LOG_DIR.mkdir(exist_ok=True)
HUB_BASE = os.environ.get("SPICENEST_HUB_URL", "http://127.0.0.1:5000").rstrip("/")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_DIR / "daily_runner.log", encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("daily_runner")

JOBS = {
    "flipkart": {
        "url": "https://www.flipkart.com/food-products/spice-nest~brand/pr?sid=eat&page=1",
        "scripts": [REPO_ROOT / "flipkart_2pages_crawler.js"],
        "timeout_ms": 180_000,
    },
    "meesho": {
        "url": "https://www.meesho.com/SpiceNestImpexPrivateLimited?ms=2",
        "scripts": [Path(r"d:\e com - sep\Meesho\111.txt"), REPO_ROOT / "meesho_console_all_pages.js"],
        "timeout_ms": 240_000,
    },
    "amazon": {
        "url": "https://www.amazon.in/stores/page/54C3EB80-81B4-4B00-A314-8F6B1E20955A",
        "scripts": [REPO_ROOT / "amazon_console_all_products.js"],
        "timeout_ms": 240_000,
    },
}


def log_run_to_db(platform: str, status: str, detail: str):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS automation_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_at TEXT,
                platform TEXT,
                status TEXT,
                detail TEXT
            )
        """)
        conn.execute(
            "INSERT INTO automation_runs (run_at, platform, status, detail) VALUES (?, ?, ?, ?)",
            (dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), platform, status, detail[:500]),
        )
        conn.commit()


def run_browser_job(name: str, dry_run: bool = False) -> bool:
    from playwright.sync_api import sync_playwright

    cfg = JOBS[name]
    script_path = next((p for p in cfg["scripts"] if p.exists()), None)
    if not script_path:
        msg = f"Script not found for {name}"
        log.error(msg)
        log_run_to_db(name, "ERROR", msg)
        return False

    js_code = script_path.read_text(encoding="utf-8")
    # Replace localhost:5000 with HUB_BASE if custom
    if HUB_BASE != "http://localhost:5000":
        js_code = js_code.replace("http://localhost:5000", HUB_BASE)

    log.info("▶ Starting %s browser job using %s", name.upper(), script_path.name)
    try:
        with sync_playwright() as p:
            # Prefer real installed Google Chrome (avoids headless-shell spawn issues & reduces bot blocks)
            try:
                browser = p.chromium.launch(channel="chrome", headless=False)
            except Exception:
                browser = p.chromium.launch(headless=True)

            ctx = browser.new_context(
                viewport={"width": 1366, "height": 820},
                locale="en-IN",
                accept_downloads=True,
            )
            page = ctx.new_page()
            # Auto-accept alert()/confirm() so console scripts never stall waiting for user click
            alerts = []
            page.on("dialog", lambda d: (alerts.append(d.message), d.accept()))

            page.goto(cfg["url"], wait_until="domcontentloaded", timeout=60_000)
            page.wait_for_timeout(4000)

            if dry_run:
                title = page.title()
                log.info("🧪 DRY-RUN %s: page loaded OK | title=%s", name.upper(), title[:80])
                browser.close()
                return True

            # Strip leading comment lines so Playwright properly awaits the IIFE Promise
            clean_js = "\n".join(
                ln for ln in js_code.splitlines() if not ln.lstrip().startswith("//")
            ).strip().rstrip(";")
            page.evaluate(f"async () => {{ return await ({clean_js}); }}")
            page.wait_for_timeout(2000)

            summary = alerts[-1] if alerts else "Completed without alert"
            log.info("✅ %s finished: %s", name.upper(), summary.replace("\n", " | "))
            log_run_to_db(name, "OK", summary)
            browser.close()
            return True
    except Exception as exc:
        log.error("❌ %s failed: %s", name.upper(), exc)
        log_run_to_db(name, "ERROR", str(exc))
        return False


def run_amazon_watchlist() -> bool:
    log.info("▶ Starting Amazon 23-ASIN Watchlist check via %s", HUB_BASE)
    try:
        req = urllib.request.Request(
            f"{HUB_BASE}/api/amazon/watchlist/check",
            data=json.dumps({"only_missing": False}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=180) as r:
            res = json.loads(r.read().decode("utf-8"))
        # 1 automatic retry pass for any temporarily rate-limited ASINs
        if res.get("updated", 0) < res.get("checked", 0):
            req2 = urllib.request.Request(
                f"{HUB_BASE}/api/amazon/watchlist/check",
                data=json.dumps({"only_missing": True}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req2, timeout=120) as r2:
                res2 = json.loads(r2.read().decode("utf-8"))
            res["retry_updated"] = res2.get("updated", 0)
        detail = json.dumps(res)
        log.info("✅ Amazon Watchlist finished: %s", detail)
        log_run_to_db("amazon_watchlist", "OK", detail)
        return True
    except Exception as exc:
        log.error("❌ Amazon Watchlist failed: %s", exc)
        log_run_to_db("amazon_watchlist", "ERROR", str(exc))
        return False


def main():
    parser = argparse.ArgumentParser(description="Spice Nest Hub Daily Console Automation Runner")
    parser.add_argument(
        "--platform",
        choices=["all", "flipkart", "meesho", "amazon", "watchlist"],
        default="all",
        help="Which platform job to run (default: all)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Test browser page loads only without scraping/updating prices or DB",
    )
    args = parser.parse_args()

    log.info("=" * 60)
    log.info("🌶️ SPICE NEST DAILY 8AM AUTOMATION RUNNER (platform=%s, dry_run=%s)", args.platform, args.dry_run)
    log.info("=" * 60)

    if args.platform == "all":
        for name in ("flipkart", "meesho", "amazon"):
            run_browser_job(name, dry_run=args.dry_run)
        if not args.dry_run:
            run_amazon_watchlist()
    elif args.platform == "watchlist":
        if not args.dry_run:
            run_amazon_watchlist()
    else:
        run_browser_job(args.platform, dry_run=args.dry_run)

    log.info("🏁 Daily automation cycle finished.")


if __name__ == "__main__":
    main()
