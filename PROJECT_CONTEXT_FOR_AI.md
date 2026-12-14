# 🌶️ Spice Nest Hub — Complete Project Context & Architecture Guide (For AI Assistants)

> **How to use this file with another AI (ChatGPT, Claude, Gemini, Cursor, etc.):**  
> Upload or paste this entire file at the start of a new chat and say:  
> *"Read this project blueprint carefully. This is my existing codebase (`Spice Nest Hub`). Help me build/fix [your task] while staying 100% consistent with this architecture, routes, and SQLite schema."*

---

## 1. Project Overview

**Spice Nest Hub** is an all-in-one **Multi-Platform E-Commerce Price Monitoring, Competitor Intelligence, Catalog Tracking, P&L Analytics, and AI Assistant** web platform built for the Indian food/spices brand **Spice Nest Impex Private Limited** (pickles, pastes, spices) selling across:

- **Flipkart**
- **Meesho**
- **Amazon**
- **Blinkit**
- **JioMart**
- **Shopsy**

**GitHub Repository:** `https://github.com/parth-limitless/Parth-E-com.git`  
**Runtime:** Python 3.11+ (Windows local venv at `spice-nest-hub/venv/`) + Flask Web Server (`http://localhost:5000`, bound to `0.0.0.0:5000`) + SQLite (`spicenest.db`) + Playwright/Crawlee + Google Gemini AI + Telegram Bot + Power BI Excel / GitHub Pages exports.

---

## 2. High-Level System Architecture

```mermaid
flowchart TB
    subgraph Client["Browser / User Interfaces"]
        DashHome["/ Home Price Hub (Inline PAGE template)"]
        DashMeesho["/meesho-catalog (meesho_dashboard.html)"]
        DashFK["/flipkart-seller (flipkart_dashboard.html)"]
        DashCLV["/clv (clv_dashboard.html)"]
        GeminiUI["Floating Gemini AI Chat Widget (_gemini_widget.html)"]
        ConsoleJS["Browser Console Scrapers (Flipkart / Meesho / Amazon / JioMart JS)"]
        Telegram["Telegram Bot (@Spicenestt_bot)"]
    end

    subgraph Backend["Flask Server (app.py -> spice-nest-hub/app.py :5000)"]
        Routes["60+ REST & HTML Routes"]
        GeminiAPI["/api/gemini/chat (Gemini Flash Lite / Flash Fallback)"]
        UploadAPI["/api/{platform}/upload-json"]
        MeeshoPkg["meesho_tracker/ + meesho_buyer_monitor/"]
        FKMod["flipkart_tracker.py"]
        CLVMod["clv_analytics.py"]
    end

    subgraph Storage["Data & Exports"]
        SQLite[("SQLite: spice-nest-hub/spicenest.db (24 tables)")]
        Excel["Power BI Excel: output/meesho_store_tracker.xlsx"]
        GHPages["Static Export: docs/index.html (GitHub Pages)"]
        JSONFiles["Catalog Snapshots: flipkart_catalog.json, meesho_catalog.csv"]
    end

    subgraph Automation["Daily Automation"]
        GHA["GitHub Actions (.github/workflows/daily_check.yml)"]
        LocalSync["daily_sync.py / daily_sync.bat"]
        N8N["n8n Workflow (n8n_spicenest_telegram_workflow.json)"]
    end

    Client --> Backend
    ConsoleJS -->|POST JSON + Download| UploadAPI
    GeminiUI -->|POST /api/gemini/chat| GeminiAPI
    Backend --> SQLite
    MeeshoPkg --> Excel
    Automation --> Backend
    Automation --> GHPages
    Telegram --> SQLite
```

---

## 3. Repository & Directory Structure

> **Important Architectural Note:** The repository has a **root wrapper directory** (`d:\code\spice-nest-hub\`) and an **inner application package** (`d:\code\spice-nest-hub\spice-nest-hub\`).  
> - Root `app.py` (642 B) adds `spice-nest-hub/` to `sys.path`, calls `os.chdir("spice-nest-hub")`, and imports `app, init` from `spice-nest-hub/app.py`.
> - Root `run.bat` delegates to `spice-nest-hub/run.bat`, which activates `spice-nest-hub/venv` and runs `python app.py` directly inside `spice-nest-hub/`.
> - **Primary active source of truth** for the web app and database is inside **`spice-nest-hub/`** (`spice-nest-hub/app.py` and `spice-nest-hub/spicenest.db`).

```text
d:\code\spice-nest-hub\
├── app.py                              # Cloud/root entry point -> imports spice-nest-hub/app.py
├── run.bat                             # Calls spice-nest-hub/run.bat
├── daily_sync.py / daily_sync.bat      # 24h local headless scan + GitHub Pages export + git push
├── export_price_hub.py                 # Generates static docs/index.html from spicenest.db
├── push_to_github.bat                  # Manual Git push helper
├── telegram_bot.py / start_bot.bat     # Telegram bot (@Spicenestt_bot) querying spicenest.db
├── n8n_spicenest_telegram_workflow.json / start_n8n.bat  # n8n automation workflow
├── render.yaml / Procfile              # Cloud deployment configs (Render / Gunicorn)
├── requirements.txt                    # Python dependencies
├── .github/workflows/daily_check.yml   # GitHub Actions 24h stealth cron job (~9:53 AM IST)
├── docs/index.html                     # Static GitHub Pages Price Hub snapshot
├── output/meesho_store_tracker.xlsx    # Multi-sheet Power BI Excel workbook
│
├── Browser Console Scrapers (Root):
│   ├── flipkart_2pages_crawler.js      # Latest 2-page (Page 1+2, ~50 items) Flipkart scraper + Hub sync
│   ├── flipkart_all_variants_deep_scraper.js  # Flipkart PDP variant clicker (200g/500g/1kg) + listing scraper
│   ├── flipkart_console_all_products.js       # Multi-page Flipkart store crawler with floating HUD
│   ├── flipkart_all_products_visual_scraper*.js # Earlier visual outline scraper iterations
│   ├── meesho_console_all_pages.js     # Full Meesho storefront crawler (86+ items, auto-pagination + Hub sync)
│   ├── meesho_all_pages_deep_scraper.js       # Visual red/green deep scraper for full Meesho titles
│   ├── meesho_page1_deep_scraper.js    # Page-1 deep Meesho scraper
│   ├── amazon_console_all_products.js  # Amazon catalog console scraper
│   └── jiomart_console_all_products.js # JioMart catalog console scraper
│
└── spice-nest-hub/                     # CORE APPLICATION PACKAGE
    ├── app.py                          # Main Flask app (~5,100 lines, 60+ routes, inline Home HTML)
    ├── spicenest.db                    # Primary SQLite DB (24 tables, ~1.6 MB)
    ├── check_runner.py                 # Headless price & competitor check runner
    ├── flipkart_tracker.py             # Flipkart catalog snapshot, diff engine, P&L & order sync
    ├── clv_analytics.py                # Customer Lifetime Value (BG/NBD + Gamma-Gamma via lifetimes)
    ├── meesho_catalog_sync.py          # Meesho public catalog sync (ScrapingBee + sitemap + JSON-LD)
    ├── meesho_watchdog.py              # 24h Meesho storefront watchdog & SKU discovery
    ├── meesho_analytics_engine.py      # Meesho pricing/rating/stock analytics engine
    ├── save_meesho_session.py          # Interactive login session saver (storage/meesho_session.json)
    ├── save_shopsy_session.py          # Interactive Shopsy session saver
    ├── setup_windows_service.ps1       # Windows scheduled task / background service installer
    │
    ├── templates/
    │   ├── _gemini_widget.html         # Reusable floating Gemini AI Assistant chat modal (included on all pages)
    │   ├── meesho_dashboard.html       # /meesho-catalog dashboard (catalog, price history chart, buyer monitor)
    │   ├── flipkart_dashboard.html     # /flipkart-seller dashboard (catalog JSON upload, changes, SKU P&L)
    │   └── clv_dashboard.html          # /clv dashboard (CLV predictions & month x platform matrix)
    │
    ├── meesho_tracker/                 # Production Meesho Store Tracker package (Crawlee + Pydantic v2)
    │   ├── runner.py, crawler.py, enricher.py, parsers.py, diff.py
    │   ├── storage.py, excel_writer.py, alerts.py, block_detector.py, guards.py
    │   ├── cli.py, scheduler.py, config.py, config.yaml, selectors.yaml, models.py
    │   └── playwright_engine/          # Resilient Playwright wrapper (locators, pacing, session, challenge, idempotency)
    │
    ├── meesho_buyer_monitor/           # 24h Buyer-side price & delivery PIN monitor
    │   ├── collector.py, searcher.py, db.py, scheduler.py, exporter.py
    │
    └── tests/                          # Pytest test suite
        ├── test_buyer_monitor.py
        ├── test_meesho_analytics_engine.py
        ├── test_meesho_tracker.py
        └── test_playwright_automation.py
```

---

## 4. Tech Stack & Dependencies

- **Backend:** Flask (`>=3.1.0`), `flask-cors`, `gunicorn`
- **Database:** SQLite3 (`spice-nest-hub/spicenest.db`)
- **Scraping & Browser Automation:** `playwright==1.64.1`, `crawlee==1.11.0`, `beautifulsoup4`, `selectolax`, `lxml`, `httpx`, `requests`
- **Data, Analytics & Excel:** `pandas`, `lifetimes` (CLV modeling), `openpyxl` (Power BI Excel workbooks), `pydantic` v2
- **Scheduling & Concurrency:** `apscheduler`, `filelock`, Python `threading`
- **Frontend:** Jinja2 templates, Bootstrap 5 (on sub-dashboards), Chart.js v4.4.1, vanilla JS, dark theme (`#0a0f1d` / `#0f172a` / `#10b981`)
- **AI Integration:** Google Gemini REST API (`generativelanguage.googleapis.com/v1beta/models/{model}:generateContent`) via Python `urllib.request` (no extra SDK dependency required)

---

## 5. Core Features Built

### A. Home Price Hub & Competitor Spy Engine (`/`)
- Tracks core Spice Nest SKUs across all 6 platforms (`Flipkart`, `Amazon`, `Meesho`, `Blinkit`, `JioMart`, `Shopsy`).
- Normalizes pricing to **Price per 100g** for fair pack-size comparisons.
- Flags **>20% cross-platform price mismatches**, price hikes/drops, and **Out of Stock / Deactivated** listings.
- **Competitor Live Spy:** Paste any competitor product URL to extract price, weight, rating, reviews, estimated monthly orders, and generate strategic action cards.
- **Interactive Price History Chart** (Chart.js) backed by `prices` history.
- **1-Click GitHub Sync** (`/api/sync_to_github`) and CSV import/export.

### B. Flipkart Catalog Tracker & Seller P&L Dashboard (`/flipkart-seller`)
- Displays live Flipkart catalog (`flipkart_catalog`, 78 rows), historical snapshots (`flipkart_snapshots`, 607 rows), and detected price/stock/delisting changes (`flipkart_changes`, 179 rows).
- **1-Click Browser Console JSON Upload:** Accepts JSON directly from browser console scrapers (`POST /api/flipkart/upload-json`) or manual file upload, automatically calculating price hikes, price drops, out-of-stock, delisted, and new listings.
- **Seller Orders & SKU Profitability P&L:** Tracks `flipkart_orders` (50 rows) and `sku_costs` (6 rows) for gross sales, COGS, marketplace fees, shipping penalties, and net P&L.
- Browser console scrapers support multi-page crawling (Page 1 + Page 2) and PDP variant extraction (`200g`, `500g`, `1kg`) with green visual card highlights.

### C. Meesho Store Tracker, Catalog Sync & Buyer Monitor (`/meesho-catalog`)
- Tracks all **88+ Spice Nest Meesho products** (`meesho_catalog`, `meesho_public_catalog`, `meesho_snapshots` with 874 rows, `meesho_changes` with 125 rows).
- **3 Data Ingestion Modes:**
  1. Browser Console Crawler (`meesho_console_all_pages.js` / `meesho_all_pages_deep_scraper.js`) → auto-downloads JSON & POSTs to `/api/meesho/upload-json`.
  2. Production Crawlee + Playwright Tracker (`meesho_tracker/`) with Akamai block circuit breaker (24h→48h→72h cooldown), 24-hour guard, single-instance `filelock`, and Pydantic v2 validation.
  3. ScrapingBee + Sitemap Synchronizer (`meesho_catalog_sync.py`).
- **Interactive Meesho Price History Chart** (`/api/meesho/price-history`).
- **Power BI Multi-Sheet Excel Export** (`/download/meesho-tracker-excel` → `Dashboard`, `Latest`, `History`, `Changes`, `Run_Log`, `Rejected`).
- **24h Buyer Monitor (`meesho_buyer_monitor/`):** Tracks final payable price, delivery charges by PIN code, and offers.

### D. Customer Lifetime Value & Multi-Platform Analytics (`/clv`)
- Uses `clv_analytics.py` (`lifetimes` library) for customer RFM segmentation, 30-day revenue forecasting, and Month × Platform order/revenue matrix.

### E. Integrated Gemini AI Business Assistant (All Pages)
- Floating **`✨ Gemini AI Assistant`** button in the bottom-right corner via reusable partial `spice-nest-hub/templates/_gemini_widget.html` (included on `/`, `/meesho-catalog`, `/flipkart-seller`, and `/clv`).
- Features:
  - Interactive dark-themed chat modal with Enter-to-send, Esc-to-close, multi-turn conversation history (last 6 turns), and 1-click business quick-prompt chips (*Pricing Strategy, Flipkart Title, Boost Orders, Social Caption*).
  - Backend route `POST /api/gemini/chat` injects live SKU + latest price context from `spicenest.db`.
  - Model fallback chain for speed & reliability:
    `gemini-flash-lite-latest` → `gemini-3.5-flash-lite` → `gemini-3.1-flash-lite` → `gemini-3.5-flash` → `gemini-3.8-flash`
  - Safely extracts non-thought text parts from `candidates[0].content.parts`.

### F. Telegram Bot & n8n Integration
- `telegram_bot.py` (`@Spicenestt_bot`) connects to `spicenest.db` to answer product/price search queries on Telegram.
- `n8n_spicenest_telegram_workflow.json` provides a ready-made n8n automation workflow.

---

## 6. Complete Flask API & Route Map (`spice-nest-hub/app.py`)

### Web Pages (HTML)
| Method | Route | Handler | Description |
|---|---|---|---|
| GET | `/` | `home()` | Main Multi-Platform Price Hub & Competitor Spy (inline `PAGE`) |
| GET | `/meesho-catalog`, `/meesho-store-tracker` | `meesho_catalog_dashboard()` | Meesho Catalog, Price History Chart & Buyer Monitor |
| GET | `/flipkart-seller` | `flipkart_seller_dashboard()` | Flipkart Catalog, Daily Snapshots, Changes & SKU P&L |
| GET | `/clv` | `clv_dashboard()` | CLV Analytics & Month × Platform Matrix |

### Gemini AI Chat API
| Method | Route | Handler | Description |
|---|---|---|---|
| POST, OPTIONS | `/api/gemini/chat` | `api_gemini_chat()` | Chat with Gemini AI using live DB catalog context (`{prompt, history}`) |

### SKU, Competitor & Core Price Hub APIs
- `POST /sku/save`, `POST /sku/check/<int:sid>`, `POST /sku/delete/<int:sid>`
- `POST /check` (Manual full scan), `GET /api/history`, `POST /import`, `GET /export.csv`
- `POST /api/competitor/spy`, `POST /api/competitor/save`, `POST /competitor/delete/<int:cid>`, `POST /competitor/refresh/<int:cid>`
- `GET /api/preview_url`, `POST /api/sync_to_github`

### Catalog Upload & Clear APIs (Used by Browser Console Scrapers)
- `POST, OPTIONS /api/flipkart/upload-json` & `/api/flipkart/clear-catalog`
- `POST, OPTIONS /api/meesho/upload-json` & `/api/meesho/clear-catalog`
- `POST, OPTIONS /api/amazon/upload-json` & `/api/amazon/clear-catalog`
- `POST, OPTIONS /api/jiomart/upload-json` & `/api/jiomart/clear-catalog`

### Flipkart, Meesho Tracker & Export APIs
- `POST /api/flipkart/sync`, `GET /api/flipkart/data`, `GET /flipkart/export`, `GET /download/flipkart-catalog-json`
- `GET /api/meesho/catalog`, `POST /api/meesho/scan`, `POST /api/meesho/sync`, `GET /api/meesho/data`, `POST /api/meesho/save-key`
- `GET /api/meesho/price-history`, `GET /api/meesho/product-timeline/<product_id>`, `GET/POST /api/meesho/verify-all-prices`, `GET /api/meesho/alerts`, `GET /meesho/export`
- `POST /api/meesho-tracker/run-live`, `POST /api/meesho-tracker/run-full`, `GET /api/meesho-tracker/health`
- `GET /download/meesho-tracker-excel`, `GET /download/meesho-catalog-json`

### Meesho 24h Buyer Monitor APIs
- `POST /api/buyer-monitor/search-candidates`, `POST /api/buyer-monitor/confirm-product`
- `GET /api/buyer-monitor/products`, `POST /api/buyer-monitor/product/<int:pid>/toggle`, `check-now`, `delete`
- `GET /api/buyer-monitor/product/<int:pid>/history`, `export-history-csv`
- `GET /api/buyer-monitor/scheduler-status`, `POST /api/buyer-monitor/run-cycle`, `GET /api/buyer-monitor/export-csv`

### CLV APIs
- `POST /api/clv/seed`, `GET /api/clv/data`, `GET /api/clv/monthly-platform`, `GET /clv/export`

---

## 7. SQLite Database Schema (`spice-nest-hub/spicenest.db`)

| Table | Current Rows | Key Columns |
|---|---:|---|
| `sku` | 8 | `id, name, grams` |
| `links` | 42 | `sku_id, platform, url` |
| `prices` | 447 | `id, ts, sku_id, platform, price, live, note` |
| `competitors` | 0 | `id, sku_id, name, brand, platform, url, price, grams, rating, reviews, est_orders, live, note, ts` |
| `flipkart_catalog` | 78 | `product_id, name, price, mrp, rating, review_count, in_stock, image_url, product_url, last_seen` |
| `flipkart_snapshots` | 607 | `id, snapshot_id, snapshot_date, product_id, name, price, mrp, rating, review_count, in_stock, product_url, image_url` |
| `flipkart_changes` | 179 | `id, snapshot_id, detected_at, product_id, name, change_type, old_value, new_value, diff_amount, pct_change, product_url, image_url` |
| `flipkart_orders` | 50 | `order_item_id, order_id, order_date, fsn, sku, title, quantity, selling_price, total_revenue, item_unit_cost, total_cogs, marketplace_fee, shipping_penalty, net_pnl, pnl_status, shipment_status, return_type, tracking_id, dispatch_date, delivery_date, last_synced_at` |
| `sku_costs` | 6 | `sku, product_title, unit_cost, packaging_cost` |
| `meesho_catalog` | 88 | `product_id, title, price, product_url, image_url, status, first_seen, last_seen, deactivated_at` |
| `meesho_public_catalog` | 88 | `product_id, name, price, mrp, supplier_name, rating, review_count, in_stock, image_url, product_url, data_source, updated_at, prev_price` |
| `meesho_snapshots` | 874 | `id, product_id, name, url, price, mrp, discount_pct, rating, review_count, image_url, in_stock, sku, supplier, category_path, description, is_ad_product, mall_verified, run_id, run_type, scraped_at` |
| `meesho_changes` | 125 | `id, run_id, product_id, name, change_type, old_value, new_value, pct_change, detected_at` |
| `meesho_run_logs` | 19 | `run_id, mode, status, started_at, finished_at, duration_sec, products_found, products_valid, products_rejected, cooldown_until, notes` |
| `meesho_tracker_state` | 1 | `id, last_success_time, last_run_time, last_live_time, cooldown_until, consecutive_blocks, force_used_at` |
| `meesho_monitored_products` | 0 | `id, name, seller_name, variant, pack_qty, product_code, target_price, delivery_pin, confirmed_*, current_*, match_status, is_active, ...` |
| `meesho_price_observations` | 0 | `id, monitored_product_id, run_id, check_type, check_timestamp, displayed_selling_price, mrp, discount_pct, offer_price, delivery_charge, final_payable_amount, availability, ...` |
| `meesho_scheduler_state` | 1 | `id, scheduler_name, is_running, last_run_start, last_run_finish, next_scheduled_run, lock_token, ...` |
| `meesho_rejected` | 0 | `id, run_id, raw_data, reason, rejected_at` |
| `amazon_catalog` | 1 | `product_id, name, price, mrp, rating, review_count, in_stock, image_url, product_url, last_seen` |
| `jiomart_catalog` | 1 | `product_id, name, price, mrp, rating, review_count, in_stock, image_url, product_url, last_seen` |
| `transactions` | 0 | `order_id, customer_id, customer_name, order_date, order_value, platform, product_name` |
| `system_settings` | 1 | `key, value, updated_at` |

---

## 8. Environment Variables & Secrets (Do NOT Commit!)

All secrets are ignored via `.gitignore` (`.env`, `*.env`, `*telegram_config.json`, `*meesho_session.json`).

**`.env` & `spice-nest-hub/.env`:**
```ini
SCRAPINGBEE_API_KEY=<YOUR_SCRAPINGBEE_API_KEY>
GEMINI_API_KEY=<YOUR_GEMINI_API_KEY>
```

**`telegram_config.json` & `spice-nest-hub/telegram_config.json`:**
```json
{
  "bot_token": "<YOUR_TELEGRAM_BOT_TOKEN>",
  "bot_username": "Spicenestt_bot",
  "bot_name": "Spicenest",
  "gemini_api_key": "<YOUR_GEMINI_API_KEY>"
}
```

---

## 9. How to Run Locally & Test

### Start Web Dashboard
```powershell
# Option 1 (recommended): From repo root
cd d:\code\spice-nest-hub
.\spice-nest-hub\venv\Scripts\python.exe app.py

# Option 2: Double-click run.bat
```
- Local URL: `http://localhost:5000`
- Office/LAN URL: `http://<PC_LAN_IP>:5000`

### Start Telegram Bot
```powershell
.\start_bot.bat
```

### Run Daily Automated Sync + GitHub Pages Export
```powershell
.\daily_sync.bat
```

### Run Test Suite
```powershell
cd d:\code\spice-nest-hub\spice-nest-hub
.\venv\Scripts\python.exe -m pytest tests/ -v
```

---

## 10. Known Technical Quirks & Recommended Future Improvements (For Next AI)

1. **Nested Repo Structure:** Many scripts exist in both root (`d:\code\spice-nest-hub\`) and `spice-nest-hub\`. Always verify which file is executed by `app.py` / `run.bat` / `.github/workflows/daily_check.yml` before editing (primary web server code is `spice-nest-hub/app.py`).
2. **Missing `flask-cors` in `requirements.txt`:** `flask-cors` is installed in the local `venv` and imported in `spice-nest-hub/app.py` (wrapped in `try/except`), so add `flask-cors` to `requirements.txt` and `spice-nest-hub/requirements.txt` before deploying to Render/cloud.
3. **`/clv` Empty-Data Guard:** When `transactions` table has 0 rows, `clv_dashboard.html` line 401 (`analysis.pred_30d_revenue`) can raise a Jinja `Undefined.__format__` error unless seeded via `POST /api/clv/seed` or guarded with `| default(0)`.
4. **Public Deployment Security:** Currently there is no authentication middleware on `http://localhost:5000`. Before exposing the Flask dashboard publicly (e.g., on Render or a public tunnel), add simple session/Basic Auth so external users cannot consume `GEMINI_API_KEY` or trigger `/api/*/clear-catalog`.
5. **Render Deployment Target:** `render.yaml` currently starts `python telegram_bot.py`. To host the web dashboard 24×7 on Render, add a second web service running `gunicorn app:app` with `GEMINI_API_KEY` set in Render Environment Variables (not hardcoded in `render.yaml`).
