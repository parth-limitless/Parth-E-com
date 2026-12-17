"""Spice Nest Hub - Multi-Platform Price Monitor & Competitor Spy Engine
Run run.bat, then open http://localhost:5000
"""
import csv, io, json, os, random, re, sqlite3, sys, threading, time
import datetime as dt
import urllib.request
import urllib.parse
from flask import Flask, Response, jsonify, redirect, render_template_string, render_template, request, session, url_for

from hub_config import DB_PATH as DB
from inventory import prepare_inventory, record_prices
import secrets
PLATFORMS = ["Flipkart", "Amazon", "Meesho", "Blinkit", "JioMart", "Shopsy"]
MISMATCH_PCT = 20

# Anti-Bot Genuine User-Agents Pool
UA_POOL = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:125.0) Gecko/20100101 Firefox/125.0"
]

NOT_LIVE = [
    "currently unavailable", "out of stock", "sold out",
    "item is out of stock", "temporarily unavailable", "page not found"
]

app = Flask(__name__)
state = {
    "running": False,
    "last": "-",
    "next": "Scheduling...",
    "msg": "Randomized 24h Scheduler Active 🛡️"
}


def get_ua():
    return random.choice(UA_POOL)


def db():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    return c


def now():
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def num(x):
    m = re.search(r"[\d.]+", str(x or ""))
    try:
        return float(m.group()) if m else 0.0
    except ValueError:
        return 0.0


def detect_platform(url):
    u = (url or "").lower()
    if "shopsy" in u:
        return "Shopsy"
    if "flipkart" in u:
        return "Flipkart"
    if "amazon" in u:
        return "Amazon"
    if "meesho" in u:
        return "Meesho"
    if "blinkit" in u:
        return "Blinkit"
    if "jiomart" in u:
        return "JioMart"
    return "Unknown"


def init():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS sku(id INTEGER PRIMARY KEY, name TEXT, grams REAL);
        CREATE TABLE IF NOT EXISTS links(sku_id INT, platform TEXT, url TEXT, PRIMARY KEY(sku_id, platform));
        CREATE TABLE IF NOT EXISTS prices(id INTEGER PRIMARY KEY, ts TEXT, sku_id INT,
            platform TEXT, price REAL, live INT, note TEXT);
        CREATE TABLE IF NOT EXISTS competitors (
            id INTEGER PRIMARY KEY,
            sku_id INT,
            name TEXT,
            brand TEXT,
            platform TEXT,
            url TEXT,
            price REAL,
            grams REAL,
            rating REAL,
            reviews INT,
            est_orders TEXT,
            live INT,
            note TEXT,
            ts TEXT
        );
        """)
        try:
            import clv_analytics
            clv_analytics.init_clv_db(c)
        except Exception as e:
            print(f"[CLV Init Warning]: {e}")

        try:
            import meesho_buyer_monitor
            meesho_buyer_monitor.init_buyer_monitor_db(DB)
            if os.getenv("SPICE_NEST_DISABLE_SCHEDULER") != "1":
                meesho_buyer_monitor.start_background_scheduler(DB)
        except Exception as e:
            print(f"[Buyer Monitor Init Warning]: {e}")


# ---------- Extraction Helpers ----------
def jsonld_extract(html):
    for m in re.finditer(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', html, re.S):
        try:
            data = json.loads(m.group(1))
        except Exception:
            continue
        stack = [data] if not isinstance(data, list) else list(data)
        while stack:
            d = stack.pop()
            if isinstance(d, list):
                stack.extend(d)
            elif isinstance(d, dict):
                o = d.get("offers")
                if o or d.get("@type") in ["Product", "IndividualProduct"]:
                    offers = o if isinstance(o, list) else [o] if o else []
                    price = None
                    avail = ""
                    for off in offers:
                        if isinstance(off, dict):
                            p = off.get("price") or off.get("lowPrice")
                            if p:
                                try:
                                    price = float(str(p).replace(",", ""))
                                except ValueError:
                                    pass
                            avail = str(off.get("availability") or "").lower()
                    
                    agg = d.get("aggregateRating") or {}
                    rating = agg.get("ratingValue") if isinstance(agg, dict) else None
                    reviews = (agg.get("ratingCount") or agg.get("reviewCount")) if isinstance(agg, dict) else None
                    
                    brand = d.get("brand")
                    brand_name = brand.get("name") if isinstance(brand, dict) else str(brand) if brand else ""

                    return {
                        "price": price,
                        "name": d.get("name"),
                        "brand": brand_name,
                        "instock": "instock" in avail if avail else None,
                        "rating": float(rating) if rating else None,
                        "reviews": int(str(reviews).replace(",", "")) if reviews else None
                    }
                stack.extend(v for v in d.values() if isinstance(v, (dict, list)))
    return None


def text_price(text, min_price=50.0):
    """Robust price extraction ignoring discounts, coupons, cashbacks, and percentage savings."""
    if not text:
        return None
    
    t_clean = text.strip()
    # If the snippet is short and purely discount, coupon, cashback, or MRP, reject it
    if len(t_clean) < 50:
        t_low = t_clean.lower()
        if any(w in t_low for w in ["save", "cashback", "coupon", "discount", "off", "upto", "up to", "%", "m.r.p", "mrp"]):
            if not any(k in t_low for k in ["price:", "deal price:"]):
                return None

    # Find price candidates with surrounding context
    pattern = re.compile(
        r'(?:(?P<prefix>\w+)\s+)?(?:₹|Rs\.?)\s*(?P<amount>[\d,]+(?:\.\d+)?)(?:\s*(?P<suffix>off|cashback|discount|coupon|%))?',
        re.I
    )
    
    for match in pattern.finditer(text):
        prefix = (match.group('prefix') or '').lower()
        suffix = (match.group('suffix') or '').lower()
        
        # Skip if prefix is discount or MRP related
        if prefix in ['save', 'discount', 'cashback', 'coupon', 'upto', 'mrp', 'off']:
            continue
        # Skip if suffix is discount related
        if suffix in ['off', 'cashback', 'discount', 'coupon', '%']:
            continue
            
        amt_str = match.group('amount').replace(',', '')
        try:
            val = float(amt_str)
            if val >= min_price:  # Enforce authentic product price threshold (no discounts/cashbacks)
                return val
        except ValueError:
            continue
            
    return None


def extract_grams(text, html=None):
    """Robust weight / quantity extraction (grams, gm, gms, kg, ml, ltr, l).
    Supports titles, Flipkart swatches, Selected Quantity pills, and specification tables.
    """
    def parse_unit(val_str, unit_str):
        try:
            val = float(val_str)
            u = unit_str.strip().lower()
            if u in ["kg", "ltr", "l", "litre", "liter"]:
                val *= 1000
            return val
        except (ValueError, TypeError):
            return 0.0

    # 1. Check title/text first
    if text:
        m = re.search(r'(\d+(?:\.\d+)?)\s*(kg|ltr|litre|liter|ml|gms|gm|grams|g|l)\b', text, re.I)
        if m:
            return parse_unit(m.group(1), m.group(2))

    # 2. Check HTML if available
    if html:
        # Pattern A: Explicit Flipkart / E-com "Selected Quantity: 120 g"
        m_sel = re.search(r'Selected\s*Quantity\s*:\s*(\d+(?:\.\d+)?)\s*(kg|ltr|litre|liter|ml|gms|gm|grams|g|l)\b', html, re.I)
        if m_sel:
            return parse_unit(m_sel.group(1), m_sel.group(2))

        # Pattern B: Swatch JSON / Attribute, e.g. "text":"120 g" or ATLAS_SWATCH_QUANTITY_ATTRIBUTE
        m_swatch = re.search(r'["\'](?:text|value|title|displayValue|selected)["\']\s*:\s*["\'](\d+(?:\.\d+)?)\s*(kg|ltr|litre|liter|ml|gms|gm|grams|g|l)["\']', html, re.I)
        if m_swatch:
            return parse_unit(m_swatch.group(1), m_swatch.group(2))

        # Pattern C: Net Quantity / Weight in specifications or attributes table
        m_net = re.search(r'(?:Net\s*(?:Quantity|Weight)|Item\s*Weight|Size\s*Name|Package\s*Quantity)\b[^<>{}\n]{0,80}?(\d+(?:\.\d+)?)\s*(kg|ltr|litre|liter|ml|gms|gm|grams|g|l)\b', html, re.I)
        if m_net:
            return parse_unit(m_net.group(1), m_net.group(2))

        # Pattern D: Quoted string with weight e.g. "120 g" or '120g'
        m_quote = re.search(r'["\'](\d+(?:\.\d+)?)\s*(kg|ltr|litre|liter|ml|gms|gm|grams|g|l)["\']', html, re.I)
        if m_quote:
            return parse_unit(m_quote.group(1), m_quote.group(2))

        # Pattern E: Clean text search (strip script/style so CSS classes like .v1zwn2g don't match)
        clean = re.sub(r'<(script|style)[^>]*>.*?</\1>', '', html, flags=re.S | re.I)
        m_clean = re.search(r'\b(\d+(?:\.\d+)?)\s*(kg|ltr|litre|liter|ml|gms|gm|grams|g|l)\b', clean, re.I)
        if m_clean:
            return parse_unit(m_clean.group(1), m_clean.group(2))

    return 0.0



def resolve_meesho_product(url):
    """
    Smart Meesho product resolver:
    Extracts product ID, clean title, grams from slug, and queries local catalog DB.
    Works for long slug URLs, mobile share URLs, and URLs with tracking parameters (?ms=2&source=...).
    """
    m_id = re.search(r'/p/([a-zA-Z0-9_-]+)', url)
    pid = m_id.group(1) if m_id else None

    grams = None
    m_g = re.search(r'(\d+(?:\.\d+)?)\s*(kg|gm|grams?|g|ml|ltr|l)\b', url, re.I)
    if m_g:
        v = float(m_g.group(1))
        unit = m_g.group(2).lower()
        if unit in ['kg', 'l', 'ltr']:
            v *= 1000
        grams = v

    m_slug = re.search(r'meesho\.com/([^/]+)/p/', url)
    clean_name = None
    if m_slug:
        slug = m_slug.group(1)
        words = [w.capitalize() for w in slug.split('-') if w]
        clean_name = ' '.join(words[:6])
        if grams and str(int(grams)) not in clean_name:
            clean_name += f' - {int(grams)}g'

    price, live, note = None, -1, "No verified data available"
    if pid:
        from meesho_catalog_sync import install_meesho_views
        with db() as c:
            install_meesho_views(c)
            if c.execute("PRAGMA table_info(meesho_public_catalog)").fetchone():
                row = c.execute(
                    "SELECT * FROM verified_meesho_public_catalog WHERE product_id=?", (pid,)
                ).fetchone()
                if row:
                    price = row["price"]
                    clean_name = clean_name or row["name"]
                    if row["in_stock"] is not None:
                        live = int(bool(row["in_stock"]))
                        note = "In Stock" if live else "Out of stock"
                elif c.execute("SELECT 1 FROM meesho_public_catalog WHERE product_id=?", (pid,)).fetchone():
                    return price, live, note, clean_name, grams
            if price is None and c.execute("PRAGMA table_info(meesho_catalog)").fetchone():
                row = c.execute("SELECT * FROM meesho_catalog WHERE product_id=?", (pid,)).fetchone()
                if row:
                    price = row["price"]
                    clean_name = clean_name or row["title"]
                    if row["status"] == "DEACTIVATED":
                        live, note = 0, "Deactivated"

    return price, live, note, clean_name, grams


def resolve_shopsy_product(url):
    """
    Smart Shopsy product resolver:
    Extracts product title, price, and stock status directly from Shopsy Next.js __NEXT_DATA__ SSR state or HTML regex.
    Fast, reliable, genuine Indian IP without heavy browser overhead.
    """
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": get_ua(),
                "Accept-Language": "en-IN,en;q=0.9",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            }
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            html = resp.read().decode("utf-8", errors="ignore")

        name = None
        price = None
        live = 1
        note = "In Stock"

        # 1. Parse __NEXT_DATA__
        m = re.search(r'<script id="__NEXT_DATA__" type="application/json">([^<]+)</script>', html)
        if m:
            try:
                data = json.loads(m.group(1))
                page_data = data.get("props", {}).get("pageProps", {}).get("initialState", {}).get("pageData", {}).get("RESPONSE", {}).get("pageData", {})
                page_context = page_data.get("pageContext", {})
                seo_data = page_data.get("seoData", {})
                
                # Title
                name = page_context.get("titles", {}).get("title") or page_context.get("seo", {}).get("title")
                if not name and seo_data.get("schema") and len(seo_data["schema"]) > 0:
                    name = seo_data["schema"][0].get("name")
                
                # Price
                pricing = page_context.get("pricing", {})
                if pricing.get("finalPrice") and isinstance(pricing["finalPrice"], dict):
                    price = float(pricing["finalPrice"].get("value") or 0)
                if not price and seo_data.get("schema") and len(seo_data["schema"]) > 0:
                    offers = seo_data["schema"][0].get("offers", {})
                    if offers.get("price"):
                        price = float(offers.get("price"))
                if not price and pricing.get("prices"):
                    for p in pricing["prices"]:
                        if p.get("value"):
                            price = float(p["value"])
                            break

                # Availability
                if seo_data.get("schema") and len(seo_data["schema"]) > 0:
                    avail = str(seo_data["schema"][0].get("offers", {}).get("availability", ""))
                    if "OutOfStock" in avail:
                        live = 0
                        note = "Out of stock"
            except Exception:
                pass

        # 2. Fallbacks if __NEXT_DATA__ missed
        if price is None:
            # Check JSON-LD
            jld = jsonld_extract(html)
            if jld and jld.get("price") and float(jld["price"]) >= 50.0:
                price = float(jld["price"])

            if price is None:
                # Shopsy React Native Web price tag style or class
                m_p = re.search(r'style="[^"]*font-size:\s*18px[^"]*">₹\s*([\d,]+)', html)
                if not m_p:
                    m_p = re.search(r'class="[^"]*(?:Nx9bqj|_30jeq3|css-146c3p1)[^"]*">₹\s*([\d,]+)', html)
                if not m_p:
                    m_p = re.search(r'₹\s*([\d,]+)', html)
                if m_p:
                    val = float(m_p.group(1).replace(",", ""))
                    if val >= 50.0:
                        price = val

        if not name:
            m_title = re.search(r'<title>([^<]+)</title>', html)
            if m_title:
                name = m_title.group(1).split("Price in India")[0].strip()

        # 3. Stock fallback
        low = html.lower()
        if any(k in low for k in ["out of stock", "currently unavailable", "sold out", "item is out of stock"]):
            if not ("add to cart" in low or "buy now" in low):
                live = 0
                note = "Out of stock"

        grams = extract_grams(name, html)
        return price, live, note, name, grams
    except Exception as e:
        print("Error resolving Shopsy URL:", e)
    return None


def resolve_jiomart_product(url):
    """
    Extracts accurate JioMart product name and pack grams from window.APP_DATA SSR state.
    """
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": get_ua(),
                "Accept-Language": "en-IN,en;q=0.9",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            }
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            html = resp.read().decode("utf-8", errors="ignore")

        name = None
        idx = html.find('window.APP_DATA = ')
        if idx != -1:
            script_end = html.find('</script>', idx)
            script_content = html[idx + len('window.APP_DATA = '):script_end].strip()
            if script_content.endswith(';'):
                script_content = script_content[:-1].strip()
            fixed_json = re.sub(r':\s*undefined\b', ': null', script_content)
            data = json.loads(fixed_json)
            prod = data.get("reduxData", {}).get("catalog", {}).get("product_details", {})
            name = prod.get("name")

        if not name:
            m_title = re.search(r'<title[^>]*>(.*?)</title>', html, re.I | re.S)
            if m_title and m_title.group(1).strip() and "Access Denied" not in m_title.group(1):
                name = m_title.group(1).strip().split("Online at Best Prices")[0].strip()

        grams = extract_grams(name, html) if name else 0.0
        return None, 1, "In Stock", name, grams
    except Exception:
        pass
    return None


def fast_http_scrape(platform, url):
    """Fast extraction using lightweight HTTP request without launching heavy browser."""
    if platform == "Meesho":
        return resolve_meesho_product(url)
    if platform == "Shopsy":
        return resolve_shopsy_product(url)
    if platform == "JioMart":
        return resolve_jiomart_product(url)

    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": get_ua(),
                "Accept-Language": "en-IN,en;q=0.9",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            }
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            html = resp.read().decode("utf-8", errors="ignore")

        low = html.lower()
        if "enter the characters you see below" in low or "robot check" in low or "please complete the security check" in low:
            return None

        # Strip script and style tags so hidden JavaScript analytics don't cause false positives
        clean_html = re.sub(r'<(script|style)[^>]*>.*?</\1>', '', html, flags=re.S | re.I)
        clean_text = clean_html.lower()

        jld = jsonld_extract(html)
        gone = False
        if jld and jld.get("instock") is not None:
            gone = not jld.get("instock")
        else:
            gone = any(k in clean_text for k in [
                "out of stock", "sold out", "currently unavailable",
                "item is out of stock", "temporarily unavailable"
            ])

        # If visible 'Add to cart' exists and not explicitly out of stock, it's Live
        if ("add to cart" in clean_text or "buy now" in clean_text) and not ("out of stock" in clean_text):
            gone = False

        price = None
        name = None
        if jld:
            price = jld.get("price")
            name = jld.get("name")

        if price is None and platform == "Flipkart":
            m = re.search(r'class="[^"]*(?:Nx9bqj|_30jeq3)[^"]*">₹?([\d,]+)', html)
            if m:
                price = float(m.group(1).replace(",", ""))

        if price is not None:
            live = 0 if gone else 1
            note = "Out of stock" if gone else "In Stock"
            grams = extract_grams(name, html)
            return price, live, note, name, grams
    except Exception:
        pass
    return None


def create_stealth_context(browser, platform=None):
    context_kwargs = {
        "viewport": {"width": 1366, "height": 768},
        "locale": "en-IN",
        "timezone_id": "Asia/Kolkata",
        "user_agent": get_ua(),
        "extra_http_headers": {
            "Accept-Language": "en-IN,en;q=0.9",
            "sec-ch-ua": '"Chromium";v="124", "Google Chrome";v="124"',
            "sec-ch-ua-platform": '"Windows"'
        }
    }
    base_dir = os.path.dirname(os.path.abspath(__file__))
    session_files = []
    if platform == "Shopsy":
        session_files = ["storage/shopsy_session.json", "storage/flipkart_session.json"]
    elif platform == "Meesho":
        session_files = ["storage/meesho_session.json"]
    else:
        session_files = ["storage/shopsy_session.json", "storage/meesho_session.json"]

    for sf in session_files:
        full_p = os.path.join(base_dir, sf)
        if os.path.exists(full_p):
            try:
                context_kwargs["storage_state"] = full_p
                break
            except Exception:
                pass

    return browser.new_context(**context_kwargs)


def read_page(page, platform, url):
    """Robust playwright extraction with dynamic selector waiting & multi-selector fallbacks."""
    resp = page.goto(url, wait_until="domcontentloaded", timeout=45000)
    
    # Wait for price elements to render dynamically
    if platform == "Amazon":
        try:
            page.wait_for_selector(".a-price, #corePriceDisplay_desktopFeature_div, .a-price-whole", timeout=8000)
        except Exception:
            pass
    elif platform == "Flipkart":
        try:
            page.wait_for_selector("div.Nx9bqj, div._30jeq3, div.hl05eU", timeout=8000)
        except Exception:
            pass
    elif platform == "Shopsy":
        try:
            page.wait_for_selector("div[class*='css-146c3p1'], div[dir='auto']", timeout=8000)
        except Exception:
            pass
    elif platform == "JioMart":
        try:
            page.wait_for_selector("span.PriceContainer__currentPrice, [class*='currentPrice']", timeout=8000)
        except Exception:
            pass

    page.wait_for_timeout(random.randint(1500, 2500))
    if resp and resp.status >= 400:
        if platform == "Meesho":
            p_price, p_live, p_note, p_name, p_grams = resolve_meesho_product(url)
            if p_price is not None:
                return p_price, p_live, p_note
        elif platform == "Shopsy":
            s_res = resolve_shopsy_product(url)
            if s_res and s_res[0] is not None:
                return s_res[0], s_res[1], s_res[2]
        return None, 0, f"HTTP {resp.status}"

    html = page.content()
    text = page.inner_text("body").lower()
    if "enter the characters you see below" in text or "robot check" in text:
        return None, -1, "blocked/captcha"

    jld = jsonld_extract(html)
    gone = False
    if jld and jld.get("instock") is not None:
        gone = not jld.get("instock")
    else:
        gone = any(k in text for k in [
            "out of stock", "sold out", "currently unavailable",
            "item is out of stock", "temporarily unavailable"
        ])

    if ("add to cart" in text or "buy now" in text) and not ("out of stock" in text):
        gone = False
    price, note = None, ""

    if platform == "Amazon":
        # 1. Primary: Official Amazon final price container (extract whole price directly)
        amazon_primary = [
            "#corePriceDisplay_desktopFeature_div span.priceToPay",
            "#corePrice_desktop span.priceToPay",
            "#apex_desktop span.priceToPay",
            "span.priceToPay",
            ".apexPriceToPay",
            "#priceblock_ourprice",
            "#priceblock_dealprice"
        ]
        for sel in amazon_primary:
            el = page.query_selector(sel)
            if el:
                whole = el.query_selector(".a-price-whole")
                if whole:
                    val = num(whole.inner_text().strip())
                    if val and val >= 50.0:
                        price = val
                        break
                p = text_price(el.inner_text())
                if p and p >= 50.0:
                    price = p
                    break

        # 2. Secondary: .a-price-whole in core price sections
        if price is None:
            for sel in [
                "#corePriceDisplay_desktopFeature_div .a-price-whole",
                "#corePrice_desktop .a-price-whole",
                "#apex_desktop .a-price-whole",
                "span.a-price:not(.a-text-price) span.a-offscreen"
            ]:
                el = page.query_selector(sel)
                if el:
                    val = num(el.inner_text().strip()) or text_price(el.text_content())
                    if val and val >= 50.0:
                        price = val
                        break

    elif platform == "Flipkart":
        fk_selectors = [
            "div.Nx9bqj",
            "div._30jeq3",
            "div.hl05eU div._30jeq3",
            "div._16FRp0"
        ]
        for sel in fk_selectors:
            el = page.query_selector(sel)
            if el:
                p = text_price(el.text_content())
                if p and p >= 50.0:
                    price = p
                    break

    elif platform == "Shopsy":
        # 1. Try Next.js __NEXT_DATA__
        try:
            next_data_raw = page.evaluate("() => document.getElementById('__NEXT_DATA__')?.textContent")
            if next_data_raw:
                nd = json.loads(next_data_raw)
                pricing = nd.get("props", {}).get("pageProps", {}).get("initialState", {}).get("pageData", {}).get("RESPONSE", {}).get("pageData", {}).get("pageContext", {}).get("pricing", {})
                if pricing.get("finalPrice") and isinstance(pricing["finalPrice"], dict):
                    price = float(pricing["finalPrice"].get("value") or 0)
                elif pricing.get("minPrice") and isinstance(pricing["minPrice"], dict):
                    price = float(pricing["minPrice"].get("value") or 0)
                elif pricing.get("prices"):
                    for p_item in pricing["prices"]:
                        if p_item.get("priceType") in ("SPECIAL_PRICE", "FSP") and p_item.get("value"):
                            price = float(p_item["value"])
                            break
        except Exception:
            pass

        # 2. Try JSON-LD schema fallback
        if not price and jld and jld.get("price") and float(jld["price"]) >= 50.0:
            price = float(jld["price"])

        # 3. Try Shopsy React Native Web DOM elements
        if not price:
            for sel in [
                "div[class*='css-146c3p1']:has-text('₹')",
                "div[dir='auto']:has-text('₹')",
                "div:has-text('₹')"
            ]:
                elements = page.query_selector_all(sel)
                for el in elements:
                    txt = el.inner_text().strip()
                    m_p = re.search(r'₹\s*([\d,]+(?:\.\d+)?)', txt)
                    if m_p:
                        val = float(m_p.group(1).replace(",", ""))
                        if val >= 50.0:
                            price = val
                            break
                if price:
                    break

    elif platform == "JioMart":
        jm_selectors = [
            "span.PriceContainer__currentPrice",
            "[class*='PriceContainer__currentPrice']",
            ".PriceContainer__priceWrapperSec span",
            "[class*='currentPrice']",
            "[class*='priceContainer'] span"
        ]
        for sel in jm_selectors:
            el = page.query_selector(sel)
            if el:
                p = text_price(el.text_content())
                if p and p >= 50.0:
                    price = p
                    note = "In Stock"
                    break

    if price is None:
        jld = jsonld_extract(html)
        if jld:
            j_price = jld.get("price")
            if j_price and float(j_price) >= 50.0:
                price = float(j_price)
            if jld.get("instock") is False:
                gone = True

    if price is None:
        price = text_price(text)
        note = "approx" if price else ""

    if price is None:
        # Retry once after short delay
        page.wait_for_timeout(2000)
        text = page.inner_text("body")
        price = text_price(text)


    if price is None:
        return None, (0 if gone else -1), "price nahi mila"

    return price, (0 if gone else 1), ("Out of stock" if gone else note)


# ---------- Competitor Deep Scrape & Advice Engine ----------
def scrape_competitor(url):
    """Extract competitor product title, brand, price, grams, rating, reviews, stock & estimated orders."""
    pf = detect_platform(url)
    data = {
        "platform": pf,
        "url": url,
        "name": "",
        "brand": "",
        "price": None,
        "grams": 0.0,
        "p100": None,
        "rating": None,
        "reviews": None,
        "stock": "In Stock",
        "live": 1,
        "est_orders": "N/A"
    }

    if pf == "Meesho":
        p_price, p_live, p_note, p_name, p_grams = resolve_meesho_product(url)
        data["name"] = p_name or "Meesho Product"
        data["brand"] = "Spice Nest" if "spice" in url.lower() else "Meesho Brand"
        data["price"] = p_price
        data["grams"] = p_grams
        data["stock"] = p_note
        data["live"] = p_live
        if data["price"] and data["grams"] and data["grams"] > 0:
            data["p100"] = round((data["price"] / data["grams"]) * 100, 1)
        return data

    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": get_ua(),
                "Accept-Language": "en-IN,en;q=0.9",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            }
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            html = resp.read().decode("utf-8", errors="ignore")
    except Exception:
        html = ""

    # Parse JSON-LD
    jld = jsonld_extract(html) if html else None
    low = html.lower() if html else ""

    if jld:
        data["name"] = jld.get("name") or ""
        data["brand"] = jld.get("brand") or ""
        data["price"] = jld.get("price")
        data["rating"] = jld.get("rating")
        data["reviews"] = jld.get("reviews")
    # Stock check on clean visible text
    clean_html = re.sub(r'<(script|style)[^>]*>.*?</\1>', '', html, flags=re.S | re.I) if html else ""
    clean_text = clean_html.lower()

    if jld and jld.get("instock") is not None:
        if not jld.get("instock"):
            data["stock"] = "Out of Stock"
            data["live"] = 0
    elif any(k in clean_text for k in NOT_LIVE):
        data["stock"] = "Out of Stock"
        data["live"] = 0
    else:
        m_stock = re.search(r'only\s+(\d+)\s+left\s+in\s+stock', clean_text)
        if m_stock:
            data["stock"] = f"Only {m_stock.group(1)} left in stock!"

    if ("add to cart" in clean_text or "buy now" in clean_text) and not ("out of stock" in clean_text):
        data["stock"] = "In Stock"
        data["live"] = 1

    # Amazon Social proof ("500+ bought in past month")
    m_bought = re.search(r'([\d,kK\+]+)\s+bought\s+in\s+past\s+month', html or "", re.I)
    if m_bought:
        data["est_orders"] = f"{m_bought.group(1)} bought in past month"
    elif data["reviews"] and data["reviews"] > 0:
        # Review Velocity estimation (average 2-3% leave reviews)
        rev = data["reviews"]
        if rev > 1000:
            data["est_orders"] = f"~1,500 - 3,000+ orders/mo ({rev} total ratings)"
        elif rev > 300:
            data["est_orders"] = f"~500 - 900 orders/mo ({rev} ratings)"
        elif rev > 50:
            data["est_orders"] = f"~150 - 300 orders/mo ({rev} ratings)"
        else:
            data["est_orders"] = f"~30 - 80 orders/mo ({rev} ratings)"

    # Fallback price regex for Flipkart / Amazon
    if data["price"] is None and html:
        if pf == "Flipkart":
            m = re.search(r'class="[^"]*(?:Nx9bqj|_30jeq3)[^"]*">₹?([\d,]+)', html)
            if m:
                data["price"] = float(m.group(1).replace(",", ""))
        elif pf == "Amazon":
            m = re.search(r'class="a-price-whole">([\d,]+)', html)
            if m:
                data["price"] = float(m.group(1).replace(",", ""))

    # Fallback to Playwright if price still None
    if data["price"] is None:
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as p:
                b = p.chromium.launch(headless=True)
                page = b.new_context(locale="en-IN", user_agent=get_ua()).new_page()
                price, live, note = read_page(page, pf, url)
                if price:
                    data["price"] = price
                    data["live"] = live
                    if live == 0:
                        data["stock"] = "Out of Stock"
                if not data["name"]:
                    data["name"] = page.title()[:120]
                b.close()
        except Exception:
            pass

    # Clean name & extract grams
    if data["name"]:
        data["grams"] = extract_grams(data["name"], html)
    if not data["name"]:
        data["name"] = f"{pf} Competitor Listing"

    # Guard against invalid discount / cashback extraction
    if data["price"] is not None and data["price"] < 50.0:
        data["price"] = None

    if data["price"] and data["grams"]:
        data["p100"] = round((data["price"] / data["grams"]) * 100, 1)

    return data


def generate_action_advice(my_sku, comp):
    """Generate 4 Actionable Strategies based on competitor comparison."""
    advice = []
    my_price = my_sku.get("price") or 0.0
    my_grams = my_sku.get("grams") or 0.0
    comp_price = comp.get("price") or 0.0
    comp_grams = comp.get("grams") or 0.0

    my_p100 = round((my_price / my_grams) * 100, 1) if my_price and my_grams else None
    comp_p100 = comp.get("p100") or (round((comp_price / comp_grams) * 100, 1) if comp_price and comp_grams else None)

    # 1. 🎯 Pricing & Coupon Strategy
    if my_p100 and comp_p100:
        gap_pct = round(((my_p100 - comp_p100) / comp_p100) * 100, 1)
        if gap_pct > 8:
            advice.append({
                "type": "pricing",
                "badge": "⚠️ Rate Gap Alert",
                "color": "#f59e0b",
                "title": f"Aapka rate competitor se {gap_pct}% mehanga hai (₹{my_p100} vs ₹{comp_p100} / 100g)",
                "action": "Price seedha girane ke bajay listing par ₹15 ya ₹20 ka Instant Coupon lagayein. Isse CTR aur conversion badhega bina base rate giraye."
            })
        elif gap_pct < -8:
            advice.append({
                "type": "pricing",
                "badge": "🔥 Pricing Advantage",
                "color": "#10b981",
                "title": f"Aapka rate competitor se {abs(gap_pct)}% sasta hai! (₹{my_p100} vs ₹{comp_p100} / 100g)",
                "action": "Rate mat girao! Apni secondary image aur title me 'Best Value Pack / Pocket Friendly' highlight karein taaki budget buyers turant convert hon."
            })
        else:
            advice.append({
                "type": "pricing",
                "badge": "✅ Competitive Price",
                "color": "#3b82f6",
                "title": f"Dono ka per-100g rate lagbhag barabar hai (₹{my_p100} vs ₹{comp_p100})",
                "action": "Price war me mat pado. Sara dhyan product images, Korean recipe use-case videos aur taste authenticity dikhane par lagao."
            })
    else:
        advice.append({
            "type": "pricing",
            "badge": "💰 Price Check",
            "color": "#3b82f6",
            "title": f"Competitor Price: ₹{comp_price or 'N/A'}",
            "action": "Competitor ke discounts aur bank offers ko track karte rahein."
        })

    # 2. 🚨 Stock Window Alert (Golden Opportunity)
    stock_str = str(comp.get("stock") or "").lower()
    if "out of stock" in stock_str or comp.get("live") == 0:
        advice.append({
            "type": "stock",
            "badge": "🚨 GOLDEN OPPORTUNITY",
            "color": "#ef4444",
            "title": f"Competitor ({comp.get('brand') or 'Listing'}) OUT OF STOCK ho chuka hai!",
            "action": "Apne Flipkart / Amazon PPC ads ka budget agle 48 ghante ke liye 25% badha dijiye! Unke search keywords par aapka Spice Nest top par dikhega aur unke saare repeat buyers aapke paas aayenge."
        })
    elif "only" in stock_str and "left" in stock_str:
        advice.append({
            "type": "stock",
            "badge": "⚡ Low Inventory Detected",
            "color": "#f59e0b",
            "title": f"Competitor ki inventory khatam hone wali hai ({comp.get('stock')})",
            "action": "Apna stock FBA / Flipkart Fulfillment me ready rakhein. Jaise hi inka stock zero hoga, BuyBox aur search rank aapko milegi."
        })
    else:
        advice.append({
            "type": "stock",
            "badge": "📦 Stock Live",
            "color": "#10b981",
            "title": "Competitor ke paas healthy inventory live hai",
            "action": "Continuous daily check active rakhein taaki stock drop hote hi alert mil sake."
        })

    # 3. ⭐ Review & Social Proof Strategy
    rev_count = comp.get("reviews") or 0
    rating_val = comp.get("rating") or 0.0
    if rev_count >= 100:
        advice.append({
            "type": "review",
            "badge": "⭐ Social Proof Defense",
            "color": "#8b5cf6",
            "title": f"Competitor ke paas {rev_count}+ reviews ({rating_val}★) ka trust advantage hai",
            "action": "Competitor ke 1-star / 2-star complaints (jaise 'leaking bottle' ya 'too sweet') ke against apne bullet points me likhein: '100% Leak-Proof Seal & Balanced Authentic Flavor'. Saath hi product box me review insert card bhejna shuru karein."
        })
    else:
        advice.append({
            "type": "review",
            "badge": "⭐ Low Review Defense",
            "color": "#8b5cf6",
            "title": f"Competitor ke paas sirf {rev_count} ratings hain ({rating_val or 'New'}★)",
            "action": "Competitor abhi naya ya slow hai! Agar aap 20-30 positive customer ratings jaldi le aate hain, toh search rank me ise asaani se beat kar denge."
        })

    # 4. 📦 Pack Size & Combo Idea
    if comp_grams and my_grams:
        diff_g = abs(comp_grams - my_grams)
        if diff_g >= 25:
            advice.append({
                "type": "packaging",
                "badge": "📦 Pack Size Tactic",
                "color": "#ec4899",
                "title": f"Competitor {int(comp_grams)}g bech raha hai jabki aapka pack {int(my_grams)}g hai",
                "action": f"Agar customer bada size pasand kar raha hai, toh Spice Nest ka 'Pack of 2' (2x{int(my_grams)}g) combo offer nikal kar Average Order Value (AOV) badhayein."
            })
        else:
            advice.append({
                "type": "packaging",
                "badge": "📦 Packaging Match",
                "color": "#ec4899",
                "title": f"Dono ka pack size lagbhag same hai ({int(my_grams)}g vs {int(comp_grams)}g)",
                "action": "Cross-sell bundle banayein (jaise Gochujang Paste + Chilli Flakes / Schezwan Sauce) taaki buyer ek ke sath doosra product bhi add kare."
            })
    else:
        advice.append({
            "type": "packaging",
            "badge": "📦 Combo Idea",
            "color": "#ec4899",
            "title": "Family / Bulk Combo Opportunity",
            "action": "1+1 free ya combo trial pack launch karke customer acquisition cost (CAC) kam karein."
        })

    return advice


# ---------- Check Execution & Randomized Scheduler ----------
def check_sku_links(sku_id):
    """Check links for a single SKU with anti-bot randomized jitter."""
    with db() as c:
        rows = c.execute("SELECT sku_id, platform, url FROM links WHERE sku_id=? AND url<>''", (sku_id,)).fetchall()
    if not rows:
        return 0

    browser = None
    page = None
    count = 0
    try:
        for r in rows:
            fast_res = fast_http_scrape(r["platform"], r["url"])
            if fast_res and fast_res[0] is not None:
                price, live, note = fast_res[0], fast_res[1], fast_res[2]
            else:
                if browser is None:
                    from playwright.sync_api import sync_playwright
                    p_ctx = sync_playwright().start()
                    browser = p_ctx.chromium.launch(headless=True)
                    page = create_stealth_context(browser).new_page()
                try:
                    price, live, note = read_page(page, r["platform"], r["url"])
                except Exception as e:
                    price, live, note = None, -1, str(e)[:80]
                # Anti-bot delay
                time.sleep(random.uniform(3.5, 7.5))

            with db() as c:
                if fast_res and len(fast_res) > 4 and fast_res[4] and fast_res[4] > 0:
                    c.execute("UPDATE sku SET grams=? WHERE id=? AND (grams IS NULL OR grams<=0)", (fast_res[4], r["sku_id"]))

                if price is not None:
                    c.execute(
                        "INSERT INTO prices(ts,sku_id,platform,price,live,note) VALUES(?,?,?,?,?,?)",
                        (now(), r["sku_id"], r["platform"], price, live, note)
                    )
                else:
                    # Retain last known good price so transient errors don't corrupt the dashboard
                    prev = c.execute(
                        "SELECT price, note FROM prices WHERE sku_id=? AND platform=? AND price IS NOT NULL ORDER BY id DESC LIMIT 1",
                        (r["sku_id"], r["platform"])
                    ).fetchone()
                    if prev:
                        c.execute(
                            "INSERT INTO prices(ts,sku_id,platform,price,live,note) VALUES(?,?,?,?,?,?)",
                            (now(), r["sku_id"], r["platform"], prev["price"], 1, prev["note"] or "Last verified")
                        )
                    else:
                        c.execute(
                            "INSERT INTO prices(ts,sku_id,platform,price,live,note) VALUES(?,?,?,?,?,?)",
                            (now(), r["sku_id"], r["platform"], price, live, note)
                        )
            count += 1
    finally:
        if browser:
            browser.close()
    return count


def check_all_headless():
    """Runs a full scan of all SKUs and tracked competitors with anti-bot jitter."""
    if state["running"]:
        return
    state.update(running=True, msg="Checking all SKUs & Competitors (Anti-bot delays active 🛡️)...")
    try:
        # Check SKUs
        with db() as c:
            sku_links = c.execute("SELECT sku_id, platform, url FROM links WHERE url<>''").fetchall()
            comps = c.execute("SELECT * FROM competitors").fetchall()

        browser = None
        page = None

        for r in sku_links:
            fast_res = fast_http_scrape(r["platform"], r["url"])
            if fast_res and fast_res[0] is not None:
                price, live, note = fast_res[0], fast_res[1], fast_res[2]
            else:
                if browser is None:
                    from playwright.sync_api import sync_playwright
                    p_ctx = sync_playwright().start()
                    browser = p_ctx.chromium.launch(headless=True)
                    page = create_stealth_context(browser).new_page()
                try:
                    price, live, note = read_page(page, r["platform"], r["url"])
                except Exception as e:
                    price, live, note = None, -1, str(e)[:80]
            
            with db() as c:
                if fast_res and len(fast_res) > 4 and fast_res[4] and fast_res[4] > 0:
                    c.execute("UPDATE sku SET grams=? WHERE id=? AND (grams IS NULL OR grams<=0)", (fast_res[4], r["sku_id"]))

                if price is not None:
                    c.execute("INSERT INTO prices(ts,sku_id,platform,price,live,note) VALUES(?,?,?,?,?,?)",
                              (now(), r["sku_id"], r["platform"], price, live, note))
                else:
                    prev = c.execute(
                        "SELECT price, note FROM prices WHERE sku_id=? AND platform=? AND price IS NOT NULL ORDER BY id DESC LIMIT 1",
                        (r["sku_id"], r["platform"])
                    ).fetchone()
                    if prev:
                        c.execute("INSERT INTO prices(ts,sku_id,platform,price,live,note) VALUES(?,?,?,?,?,?)",
                                  (now(), r["sku_id"], r["platform"], prev["price"], 1, prev["note"] or "Last verified"))
                    else:
                        c.execute("INSERT INTO prices(ts,sku_id,platform,price,live,note) VALUES(?,?,?,?,?,?)",
                                  (now(), r["sku_id"], r["platform"], price, live, note))
            # Human jitter delay
            time.sleep(random.uniform(3.5, 7.5))

        # Check Tracked Competitors
        for comp in comps:
            try:
                c_data = scrape_competitor(comp["url"])
                with db() as c:
                    c.execute("""
                        UPDATE competitors SET price=?, grams=?, rating=?, reviews=?,
                        est_orders=?, live=?, note=?, ts=? WHERE id=?
                    """, (
                        c_data.get("price"), c_data.get("grams"), c_data.get("rating"),
                        c_data.get("reviews"), c_data.get("est_orders"), c_data.get("live"),
                        c_data.get("stock"), now(), comp["id"]
                    ))
            except Exception:
                pass
            time.sleep(random.uniform(3.5, 7.5))

        if browser:
            browser.close()
        state["msg"] = f"Check complete ({len(sku_links)} SKU links + {len(comps)} Competitors checked)."
    except Exception as e:
        state["msg"] = f"Error: {e}"
    finally:
        state.update(running=False, last=now())


def randomized_24h_loop():
    """Anti-Bot Scheduler: Runs once every 24 hours at a random time window to prevent pattern detection."""
    while True:
        # Random sleep between 21 to 27 hours (averages 24 hours, randomized daily)
        delay_seconds = random.randint(21 * 3600, 27 * 3600)
        next_dt = dt.datetime.now() + dt.timedelta(seconds=delay_seconds)
        state["next"] = next_dt.strftime("%d %b, %I:%M %p (Randomized)")
        
        time.sleep(delay_seconds)
        check_all_headless()


# ---------- Flask Routes ----------
@app.route("/price-hub")
def home():
    with db() as c:
        skus = [dict(r) for r in c.execute("SELECT * FROM sku ORDER BY name")]
        for s in skus:
            s["links"] = {
                r["platform"]: r["url"]
                for r in c.execute("SELECT platform,url FROM links WHERE sku_id=?", (s["id"],))
            }
            s["latest"] = {}
            for pf in PLATFORMS:
                rows = c.execute(
                    "SELECT * FROM prices WHERE sku_id=? AND platform=? AND price IS NOT NULL ORDER BY id DESC LIMIT 2",
                    (s["id"], pf)
                ).fetchall()
                if rows:
                    r = rows[0]
                    d = dict(r)
                    d["p100"] = round(r["price"] / s["grams"] * 100, 1) if r["price"] and s["grams"] else None
                    d["cmp"] = d["p100"] or r["price"]
                    if len(rows) > 1:
                        prev_p = rows[1]["price"]
                        curr_p = r["price"]
                        if prev_p and curr_p and round(curr_p, 2) != round(prev_p, 2):
                            diff = round(curr_p - prev_p, 2)
                            pct = round(abs(diff) / prev_p * 100, 1)
                            d["price_change"] = {
                                "type": "hike" if diff > 0 else "drop",
                                "diff": abs(diff),
                                "pct": pct,
                                "old": prev_p,
                                "new": curr_p
                            }
                    s["latest"][pf] = d
                else:
                    r = c.execute(
                        "SELECT * FROM prices WHERE sku_id=? AND platform=? ORDER BY id DESC LIMIT 1",
                        (s["id"], pf)
                    ).fetchone()
                    if r:
                        d = dict(r)
                        d["p100"] = round(r["price"] / s["grams"] * 100, 1) if r["price"] and s["grams"] else None
                        d["cmp"] = d["p100"] or r["price"]
                        s["latest"][pf] = d
            vals = [v["cmp"] for v in s["latest"].values() if v.get("cmp") and v.get("live") == 1]
            s["mismatch"] = len(vals) > 1 and max(vals) > min(vals) * (1 + MISMATCH_PCT / 100)

        # Get saved competitors
        competitors = [dict(r) for r in c.execute("""
            SELECT c.*, s.name as sku_name, s.grams as sku_grams
            FROM competitors c
            LEFT JOIN sku s ON c.sku_id = s.id
            ORDER BY c.id DESC
        """)]

        # Collect Deactivated / Missing listings
        deactivated_listings = []
        # 1. From active SKUs where portal is not live
        for s in skus:
            for pf in PLATFORMS:
                v = s["latest"].get(pf)
                link = s["links"].get(pf)
                if link and v:
                    if v.get("live") == 0:
                        deactivated_listings.append({
                            "name": s["name"],
                            "grams": s["grams"],
                            "platform": pf,
                            "price": v.get("price"),
                            "status": "OUT_OF_STOCK",
                            "badge_color": "#f59e0b",
                            "reason": v.get("note") or "Out of Stock / Unavailable",
                            "last_seen": v.get("ts"),
                            "url": link
                        })
                    elif v.get("live") == -1:
                        deactivated_listings.append({
                            "name": s["name"],
                            "grams": s["grams"],
                            "platform": pf,
                            "price": v.get("price"),
                            "status": "DEACTIVATED",
                            "badge_color": "#ef4444",
                            "reason": v.get("note") or "Listing Removed / Error",
                            "last_seen": v.get("ts"),
                            "url": link
                        })

        # 2. From meesho_catalog where status == 'DEACTIVATED'
        try:
            m_rows = c.execute("SELECT * FROM meesho_catalog WHERE status = 'DEACTIVATED' ORDER BY deactivated_at DESC").fetchall()
            for mr in m_rows:
                deactivated_listings.append({
                    "name": mr["title"],
                    "grams": None,
                    "platform": "Meesho",
                    "price": mr["price"],
                    "status": "STORE_DEACTIVATED",
                    "badge_color": "#ec4899",
                    "reason": "🔴 Deactivated from Meesho Storefront",
                    "last_seen": mr["deactivated_at"] or mr["last_seen"],
                    "url": mr["product_url"]
                })
        except Exception:
            pass

        # 3. Pre-load daily price history dictionary for all SKUs
        history_map = {}
        for s in skus:
            h_rows = c.execute(
                "SELECT strftime('%Y-%m-%d', ts) d, platform, AVG(price) p FROM prices "
                "WHERE sku_id=? AND price IS NOT NULL GROUP BY d, platform ORDER BY d",
                (s["id"],)
            ).fetchall()
            history_map[s["id"]] = [dict(hr) for hr in h_rows]

    return render_template_string(
        PAGE, skus=skus, platforms=PLATFORMS, competitors=competitors,
        state=state, pct=MISMATCH_PCT,
        deactivated_listings=deactivated_listings, history_map=history_map
    )


@app.post("/api/competitor/spy")
def api_competitor_spy():
    """Live Spy on competitor link & generate action advice against selected SKU."""
    data = request.get_json(force=True, silent=True) or request.form
    url = (data.get("url") or "").strip()
    sku_id = data.get("sku_id")

    if not url:
        return jsonify({"error": "Competitor link is required"}), 400

    comp = scrape_competitor(url)

    my_sku = {}
    if sku_id:
        with db() as c:
            row = c.execute("SELECT * FROM sku WHERE id=?", (sku_id,)).fetchone()
            if row:
                my_sku = dict(row)
                # fetch latest price
                pr = c.execute("SELECT price, platform FROM prices WHERE sku_id=? AND price IS NOT NULL ORDER BY id DESC LIMIT 1", (sku_id,)).fetchone()
                if pr:
                    my_sku["price"] = pr["price"]
                    my_sku["platform"] = pr["platform"]

    advice = generate_action_advice(my_sku, comp)

    return jsonify({
        "competitor": comp,
        "my_sku": my_sku,
        "advice": advice
    })


@app.post("/api/competitor/save")
def api_competitor_save():
    """Save an analyzed competitor to the permanent watchlist."""
    data = request.get_json(force=True, silent=True) or request.form
    url = (data.get("url") or "").strip()
    sku_id = data.get("sku_id") or None
    name = data.get("name") or "Competitor Product"
    brand = data.get("brand") or ""
    platform = data.get("platform") or detect_platform(url)
    price = num(data.get("price"))
    grams = num(data.get("grams"))
    rating = num(data.get("rating"))
    reviews = int(num(data.get("reviews")))
    est_orders = data.get("est_orders") or "N/A"
    stock = data.get("stock") or "In Stock"
    live = 0 if "out" in stock.lower() else 1

    with db() as c:
        c.execute("""
            INSERT INTO competitors (sku_id, name, brand, platform, url, price, grams, rating, reviews, est_orders, live, note, ts)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (sku_id, name, brand, platform, url, price, grams, rating, reviews, est_orders, live, stock, now()))

    return jsonify({"success": True, "msg": "Competitor added to Watchlist!"})


@app.post("/competitor/delete/<int:cid>")
def delete_competitor(cid):
    with db() as c:
        c.execute("DELETE FROM competitors WHERE id=?", (cid,))
    return redirect("/price-hub")


@app.post("/competitor/refresh/<int:cid>")
def refresh_competitor(cid):
    with db() as c:
        row = c.execute("SELECT * FROM competitors WHERE id=?", (cid,)).fetchone()
    if row:
        c_data = scrape_competitor(row["url"])
        with db() as c:
            c.execute("""
                UPDATE competitors SET price=?, grams=?, rating=?, reviews=?,
                est_orders=?, live=?, note=?, ts=? WHERE id=?
            """, (
                c_data.get("price"), c_data.get("grams"), c_data.get("rating"),
                c_data.get("reviews"), c_data.get("est_orders"), c_data.get("live"),
                c_data.get("stock"), now(), cid
            ))
    return redirect("/price-hub")


@app.get("/api/preview_url")
def preview_url():
    url = request.args.get("url", "").strip()
    if not url:
        return jsonify({"error": "No url provided"}), 400
    pf = detect_platform(url)
    res = fast_http_scrape(pf, url)
    if res and (res[0] is not None or res[3] or (len(res) > 4 and res[4] and res[4] > 0)):
        price, live, note, name, grams = res
        return jsonify({
            "platform": pf,
            "name": name,
            "grams": grams,
            "price": price,
            "live": live,
            "note": note
        })
    # Fallback lightweight HTTP extraction for name & grams
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": get_ua(),
                "Accept-Language": "en-IN,en;q=0.9",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            }
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            html = resp.read().decode("utf-8", errors="ignore")
            jld = jsonld_extract(html)
            name = jld.get("name") if jld else None
            if not name:
                m_title = re.search(r'<title[^>]*>(.*?)</title>', html, re.I)
                if m_title:
                    name = m_title.group(1).split('|')[0].split('-')[0].strip()
            grams = extract_grams(name, html)
            price = jld.get("price") if jld else None
            return jsonify({
                "platform": pf,
                "name": name,
                "grams": grams,
                "price": price,
                "live": 1,
                "note": ""
            })
    except Exception:
        pass
    return jsonify({"platform": pf, "name": None, "grams": 0, "price": None})


def trigger_github_sync_background():
    """Runs in a background thread to export docs/index.html and push to GitHub Pages."""
    def _task():
        time.sleep(3)
        try:
            repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            if repo_root not in sys.path:
                sys.path.insert(0, repo_root)
            import export_price_hub
            export_price_hub.export_price_hub_dashboard()
            export_price_hub.publish_snapshot()
            print("[AutoSync] Successfully synced changes to GitHub Pages!")
        except Exception as e:
            print("[AutoSync] Error during GitHub sync:", str(e))
    threading.Thread(target=_task, daemon=True).start()


@app.post("/api/sync_to_github")
def api_sync_to_github():
    trigger_github_sync_background()
    return redirect("/price-hub?msg=synced")


@app.post("/sku/save")
def save():
    f = request.form
    raw_name = f.get("name", "").strip()
    raw_grams = num(f.get("grams"))
    sid = f.get("id")

    links = {p: f.get(p, "").strip() for p in PLATFORMS}

    # If raw_name is a URL, detect platform and link
    if raw_name.startswith("http://") or raw_name.startswith("https://"):
        pf = detect_platform(raw_name)
        if pf:
            links[pf] = raw_name
            res = fast_http_scrape(pf, raw_name)
            if res and res[3]:
                raw_name = res[3]
                if (not raw_grams or raw_grams <= 0) and res[4]:
                    raw_grams = res[4]
            else:
                raw_name = f"{pf} Product"

    # Auto-extract grams from links if user left grams empty or 0
    if not raw_grams or raw_grams <= 0:
        for pf, u in links.items():
            if u and (u.startswith("http://") or u.startswith("https://")):
                try:
                    res = fast_http_scrape(pf, u)
                    if res and len(res) > 4 and res[4] and res[4] > 0:
                        raw_grams = res[4]
                        if not raw_name or raw_name == f"{pf} Product":
                            raw_name = res[3]
                        break
                    # Direct HTML fallback to extract grams
                    req = urllib.request.Request(
                        u,
                        headers={"User-Agent": get_ua(), "Accept-Language": "en-IN,en;q=0.9"}
                    )
                    with urllib.request.urlopen(req, timeout=8) as resp:
                        html = resp.read().decode("utf-8", errors="ignore")
                        g = extract_grams(raw_name, html)
                        if g > 0:
                            raw_grams = g
                            break
                except Exception:
                    continue

    with db() as c:
        if sid:
            c.execute("UPDATE sku SET name=?, grams=? WHERE id=?", (raw_name, raw_grams, sid))
        else:
            sid = c.execute("INSERT INTO sku(name,grams) VALUES(?,?)", (raw_name, raw_grams)).lastrowid

        for pf in PLATFORMS:
            c.execute("INSERT OR REPLACE INTO links VALUES(?,?,?)", (sid, pf, links.get(pf, "")))

    threading.Thread(target=check_sku_links, args=(sid,), daemon=True).start()
    trigger_github_sync_background()
    time.sleep(0.3)
    return redirect("/price-hub")


@app.post("/sku/check/<int:sid>")
def check_single(sid):
    threading.Thread(target=check_sku_links, args=(sid,), daemon=True).start()
    trigger_github_sync_background()
    time.sleep(0.5)
    return redirect("/price-hub")


@app.post("/sku/delete/<int:sid>")
def delete(sid):
    with db() as c:
        for t, k in (("sku", "id"), ("links", "sku_id"), ("prices", "sku_id")):
            c.execute(f"DELETE FROM {t} WHERE {k}=?", (sid,))
    trigger_github_sync_background()
    return redirect("/price-hub")


@app.post("/import")
def imp():
    f = request.files.get("file")
    if f:
        text = f.read().decode("utf-8-sig")
        with db() as c:
            for row in csv.DictReader(io.StringIO(text)):
                name = (row.get("sku") or "").strip()
                if not name:
                    continue
                g = num(row.get("grams"))
                r = c.execute("SELECT id FROM sku WHERE name=?", (name,)).fetchone()
                if r:
                    sid = r["id"]
                    c.execute("UPDATE sku SET grams=? WHERE id=?", (g, sid))
                else:
                    sid = c.execute("INSERT INTO sku(name,grams) VALUES(?,?)", (name, g)).lastrowid
                for pf in PLATFORMS:
                    c.execute("INSERT OR REPLACE INTO links VALUES(?,?,?)", (sid, pf, (row.get(pf) or "").strip()))
    return redirect("/price-hub")


@app.get("/export.csv")
def export():
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["sku", "grams"] + PLATFORMS)
    with db() as c:
        for s in c.execute("SELECT * FROM sku ORDER BY name").fetchall():
            L = {
                r["platform"]: r["url"]
                for r in c.execute("SELECT platform,url FROM links WHERE sku_id=?", (s["id"],))
            }
            w.writerow([s["name"], s["grams"]] + [L.get(p, "") for p in PLATFORMS])
    return Response(
        "\ufeff" + out.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=sku_links.csv"}
    )


@app.post("/check")
def check():
    threading.Thread(target=check_all_headless, daemon=True).start()
    time.sleep(0.5)
    return redirect("/price-hub")


@app.get("/api/history")
def history():
    fmt = "%Y-%m" if request.args.get("g") == "month" else "%Y-%m-%d"
    with db() as c:
        rows = c.execute(
            f"SELECT strftime('{fmt}', ts) d, platform, AVG(price) p FROM prices "
            "WHERE sku_id=? AND price IS NOT NULL GROUP BY d, platform ORDER BY d",
            (request.args.get("sku"),)
        ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.get("/api/meesho/catalog")
def api_meesho_catalog():
    with db() as c:
        c.execute("""
            CREATE TABLE IF NOT EXISTS meesho_catalog (
                product_id TEXT PRIMARY KEY,
                title TEXT,
                price REAL,
                product_url TEXT,
                image_url TEXT,
                status TEXT,
                first_seen TEXT,
                last_seen TEXT,
                deactivated_at TEXT
            )
        """)
        rows = [dict(r) for r in c.execute("SELECT * FROM meesho_catalog ORDER BY status ASC, last_seen DESC").fetchall()]
        active_cnt = sum(1 for r in rows if r["status"] == "ACTIVE")
        deact_cnt = sum(1 for r in rows if r["status"] == "DEACTIVATED")
    return jsonify({
        "total": len(rows),
        "active": active_cnt,
        "deactivated": deact_cnt,
        "products": rows
    })


@app.post("/api/meesho/scan")
def api_meesho_scan():
    import meesho_watchdog
    threading.Thread(target=meesho_watchdog.run_watchdog_cycle, daemon=True).start()
    return jsonify({"success": True, "msg": "Meesho Watchdog scan started in background!"})


# ---------- Customer Lifetime Value (CLV) & Segmentation Routes ----------
@app.route("/clv")
def clv_dashboard():
    """Customer Lifetime Value (CLV) & RFM Segmentation Dashboard."""
    import clv_analytics
    analysis = clv_analytics.analyze_customer_clv(DB)
    return render_template("clv_dashboard.html", analysis=analysis)


@app.get("/api/clv/data")
def api_clv_data():
    """JSON API returning full CLV model calculations and customer segments."""
    import clv_analytics
    analysis = clv_analytics.analyze_customer_clv(DB)
    return jsonify(analysis)


@app.get("/api/clv/monthly-platform")
def api_clv_monthly_platform():
    """JSON API returning month-wise total orders and revenue breakdown per platform."""
    import clv_analytics
    data = clv_analytics.get_month_wise_platform_analytics(DB)
    return jsonify(data)


@app.get("/clv/export")
def clv_export():
    """Export customer RFM, P(Alive), and 12-Month CLV predictions as CSV."""
    import clv_analytics
    analysis = clv_analytics.analyze_customer_clv(DB)
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow([
        "Customer ID", "Customer Name", "Segment", "Total Orders",
        "Recency (Days)", "Total Spend (Rs)", "Average Basket (Rs)",
        "P(Alive) %", "Predicted 30D Orders", "Predicted 12M CLV (Rs)",
        "Preferred Channel", "Recommended Strategy"
    ])
    for c in analysis.get("customers", []):
        w.writerow([
            c["customer_id"], c["customer_name"], c["segment"], c["total_orders"],
            c["recency_days"], c["total_spend"], c["avg_order_value"],
            c["p_alive_pct"], c["pred_purchases_30d"], c["predicted_clv_12m"],
            c["primary_platform"], c["segment_action"]
        ])
    return Response(
        out.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=spicenest_clv_segmentation_{dt.datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"}
    )


# ---------- Flipkart Marketplace Seller Intelligence & P&L Routes ----------
def _latest_upload(conn, platform):
    if not _is_admin():
        return None
    try:
        row = conn.execute(f"SELECT * FROM {platform}_upload_logs ORDER BY id DESC LIMIT 1").fetchone()
    except sqlite3.OperationalError:
        return None
    if not row:
        return None
    log = dict(row)
    for key in ("added_skus", "missing_skus"):
        log[key] = json.loads(log.get(key + "_json") or "[]")
    return log


from decimal import Decimal


@app.template_filter("inr")
def format_inr(value):
    if value is None:
        return "—"
    number = Decimal(str(value))
    if not number.is_finite():
        return "—"
    amount = format(number, ",f")
    if "." in amount:
        amount = amount.rstrip("0").rstrip(".")
    return "₹" + amount


@app.route("/flipkart-seller")
def flipkart_seller_dashboard():
    """Flipkart Seller Intelligence, P&L & Returns Tracking Dashboard."""
    import flipkart_tracker
    data = flipkart_tracker.get_flipkart_dashboard_analytics(DB)
    with sqlite3.connect(DB) as conn:
        conn.row_factory = sqlite3.Row
        try:
            catalog_rows = [dict(r) for r in conn.execute("SELECT * FROM flipkart_catalog ORDER BY last_seen DESC").fetchall()]
        except sqlite3.OperationalError:
            catalog_rows = []
        delta_analytics = flipkart_tracker.get_flipkart_delta_analytics(conn)
    data["catalog_items"] = catalog_rows
    data["changes_items"] = delta_analytics.get("changes_items", [])
    data["delta_summary"] = delta_analytics.get("summary", {})
    try:
        import sku_cleaner
        with sqlite3.connect(DB) as conn:
            conn.row_factory = sqlite3.Row
            sku_cleaner.ensure_sku_map_table(conn)
            seller_listings = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT l.*, m.clean_sku, m.status AS sku_status, m.reason AS sku_reason
                    FROM flipkart_seller_listings l
                    LEFT JOIN sku_map m
                      ON m.raw_sku = l.seller_sku_id AND m.product_name = l.product_title
                    WHERE l.is_current=1
                    ORDER BY l.updated_at DESC, l.product_title ASC
                    """
                ).fetchall()
            ]
            for listing in seller_listings:
                price, final = listing["selling_price"], listing["new_final_price"]
                listing.update(discounted=False, discount=None, discount_pct=None)
                if price is not None and final is not None and price > final >= 0:
                    discount = Decimal(str(price)) - Decimal(str(final))
                    listing.update(discounted=True, discount=discount,
                                   discount_pct=discount * 100 / Decimal(str(price)))
            needs_review_items = [
                s
                for s in seller_listings
                if not s.get("clean_sku")
                or s.get("sku_status") == "NEEDS_REVIEW"
                or str(s.get("clean_sku") or "").startswith("UNKNOWN:")
            ]
            latest_upload_log = _latest_upload(conn, "flipkart")
    except sqlite3.OperationalError:
        seller_listings = []
        needs_review_items = []
        latest_upload_log = None
    return render_template(
        "flipkart_dashboard.html",
        data=data,
        seller_listings=seller_listings,
        needs_review_items=needs_review_items,
        latest_upload_log=latest_upload_log,
    )


@app.post("/api/flipkart/upload-seller-xls")
def api_flipkart_upload_seller_xls():
    f = request.files.get("file")
    if not f:
        return jsonify({"status": "ERROR", "message": "No Excel file uploaded"}), 400
    import pandas as pd
    import datetime as _dt

    try:
        df = pd.read_excel(f, sheet_name=0)
    except (ValueError, OSError) as exc:
        return jsonify(status="ERROR", message=f"Invalid seller spreadsheet: {exc}"), 400
    required = ["Product Title", "Seller SKU Id", "Listing Status", "MRP", "Your Selling Price", "Bank Settlement"]
    missing = [c for c in required if c not in df.columns]
    if missing:
        return jsonify({"status": "ERROR", "message": f"Missing columns: {', '.join(missing)}"}), 400

    def _num(val):
        try:
            s = str(val).replace(",", "").replace("₹", "").strip()
            return float(s) if s and s.lower() != "nan" else None
        except Exception:
            return None

    now_ts = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    saved = 0
    uploaded_pairs = []
    with sqlite3.connect(DB) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS flipkart_seller_listings (
                seller_sku_id TEXT PRIMARY KEY,
                is_current INTEGER NOT NULL DEFAULT 1,
                listing_id TEXT, new_final_price REAL, new_settlement REAL,
                product_title TEXT,
                listing_status TEXT,
                mrp REAL,
                selling_price REAL,
                bank_settlement REAL,
                prev_selling_price REAL,
                prev_bank_settlement REAL,
                updated_at TEXT
            )
            """
        )
        conn.execute("BEGIN IMMEDIATE")
        prev_skus = {
            r[0]
            for r in conn.execute("SELECT seller_sku_id FROM flipkart_seller_listings WHERE is_current=1").fetchall()
            if r[0]
        }
        uploaded_skus = set()
        conn.execute("UPDATE flipkart_seller_listings SET is_current=0 WHERE is_current=1")
        for _, row in df.iterrows():
            sku = str(row.get("Seller SKU Id") or "").strip()
            listing_id = str(
                row.get("Listing ID")
                or row.get("Listing Id")
                or row.get("Flipkart Serial Number")
                or row.get("FSN")
                or ""
            ).strip()
            if listing_id.lower() == "nan":
                listing_id = ""
            title = "" if pd.isna(row.get("Product Title")) else str(row["Product Title"]).strip()
            status = "" if pd.isna(row.get("Listing Status")) else str(row["Listing Status"]).strip().upper()
            mrp = _num(row.get("MRP"))
            sp = _num(row.get("Your Selling Price"))
            bs = _num(row.get("Bank Settlement"))
            # Skip Flipkart's description/header row
            if not sku or sku.lower() == "nan" or (mrp is None and sp is None and bs is None):
                continue
            prev = conn.execute(
                "SELECT selling_price, bank_settlement FROM flipkart_seller_listings WHERE seller_sku_id=?",
                (sku,),
            ).fetchone()
            prev_sp = prev[0] if prev else sp
            prev_bs = prev[1] if prev else bs
            conn.execute(
                """
                INSERT INTO flipkart_seller_listings
                (seller_sku_id, listing_id, product_title, listing_status, mrp, selling_price, bank_settlement, prev_selling_price, prev_bank_settlement, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(seller_sku_id) DO UPDATE SET
                    is_current=1,
                    listing_id=CASE WHEN excluded.listing_id != '' THEN excluded.listing_id ELSE flipkart_seller_listings.listing_id END,
                    product_title=excluded.product_title,
                    listing_status=excluded.listing_status,
                    mrp=excluded.mrp,
                    prev_selling_price=flipkart_seller_listings.selling_price,
                    prev_bank_settlement=flipkart_seller_listings.bank_settlement,
                    selling_price=excluded.selling_price,
                    bank_settlement=excluded.bank_settlement,
                    updated_at=excluded.updated_at
                """,
                (sku, listing_id, title, status, mrp, sp, bs, prev_sp, prev_bs, now_ts),
            )
            uploaded_pairs.append((sku, title))
            uploaded_skus.add(sku)
            saved += 1
        if not uploaded_skus:
            conn.rollback()
            return jsonify(status="ERROR", message="No valid inventory rows"), 400
        record_prices(conn, "flipkart", now_ts[:10], conn.execute(
            "SELECT seller_sku_id, selling_price FROM flipkart_seller_listings WHERE is_current=1"
        ))
        import json as _json
        import sku_cleaner
        sku_summary = sku_cleaner.process_listings_skus(conn, uploaded_pairs, commit=False)
        added_skus = sorted(uploaded_skus - prev_skus)
        missing_skus = sorted(prev_skus - uploaded_skus)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS flipkart_upload_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                upload_date TEXT,
                total_rows INTEGER,
                added_count INTEGER,
                missing_count INTEGER,
                added_skus_json TEXT,
                missing_skus_json TEXT,
                created_at TEXT
            )
            """
        )
        conn.execute(
            """
            INSERT INTO flipkart_upload_logs
            (upload_date, total_rows, added_count, missing_count, added_skus_json, missing_skus_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                now_ts[:10],
                saved,
                len(added_skus),
                len(missing_skus),
                _json.dumps(added_skus),
                _json.dumps(missing_skus),
                now_ts,
            ),
        )
        conn.commit()
        sku_summary["added_count"] = len(added_skus)
        sku_summary["missing_count"] = len(missing_skus)
    return jsonify({"status": "SUCCESS", "saved": saved, "updated_at": now_ts, "sku_summary": sku_summary})


@app.post("/api/flipkart/upload-promo-xls")
def api_flipkart_upload_promo_xls():
    f = request.files.get("file")
    if not f:
        return jsonify({"status": "ERROR", "message": "No Excel file uploaded"}), 400
    import pandas as pd
    try:
        df = pd.read_excel(f, sheet_name=0)
        if "Listing ID" not in df.columns:
            f.seek(0)
            df = pd.read_excel(f, sheet_name=0, header=1)
    except (ValueError, OSError) as exc:
        return jsonify(status="ERROR", message=f"Invalid promotion spreadsheet: {exc}"), 400
    required = ["Listing ID", "New Final Price", "New Settlement"]
    missing = [c for c in required if c not in df.columns]
    if missing:
        return jsonify({"status": "ERROR", "message": f"Missing columns: {', '.join(missing)}"}), 400

    def _num(val):
        try:
            s = str(val).replace(",", "").replace("₹", "").strip()
            return float(s) if s and s.lower() != "nan" else None
        except Exception:
            return None

    matched = 0
    total = 0
    with sqlite3.connect(DB) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='flipkart_seller_listings'").fetchone():
            return jsonify(status="ERROR", message="Upload seller listings first"), 400
        for _, row in df.iterrows():
            lid = "" if pd.isna(row.get("Listing ID")) else str(row["Listing ID"]).strip()
            sku_id = "" if pd.isna(row.get("SKU ID")) else str(row["SKU ID"]).strip()
            if not (lid or sku_id):
                continue
            nfp = _num(row.get("New Final Price"))
            ns = _num(row.get("New Settlement"))
            total += 1
            cur = conn.execute(
                """
                UPDATE flipkart_seller_listings
                SET new_final_price = ?, new_settlement = ?,
                    listing_id = COALESCE(NULLIF(?, ''), listing_id)
                WHERE is_current=1 AND seller_sku_id = COALESCE(
                    (SELECT seller_sku_id FROM flipkart_seller_listings
                     WHERE is_current=1 AND listing_id=? AND ?!=''), NULLIF(?, ''))
                """,
                (nfp, ns, lid, lid, lid, sku_id),
            )
            if cur.rowcount > 0:
                matched += cur.rowcount
        conn.commit()
    return jsonify({"status": "SUCCESS", "matched": matched, "total": total})


@app.post("/api/flipkart/sku-map/resolve")
def api_flipkart_sku_map_resolve():
    payload = request.get_json(silent=True) or {}
    items = payload.get("items")
    if not isinstance(items, list):
        items = [payload]

    clean_items = []
    for it in items:
        raw_sku = str(it.get("raw_sku") or "").strip()
        product_name = str(it.get("product_name") or "").strip()
        clean_sku = str(it.get("clean_sku") or "").strip()
        if (raw_sku or product_name) and clean_sku:
            clean_items.append((raw_sku, product_name, clean_sku))

    if not clean_items:
        return jsonify({"status": "ERROR", "message": "raw_sku/product_name and clean_sku are required"}), 400

    import datetime as _dt
    import sku_cleaner
    now_ts = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with sqlite3.connect(DB) as conn:
        sku_cleaner.ensure_sku_map_table(conn)
        for raw_sku, product_name, clean_sku in clean_items:
            conn.execute(
                """
                INSERT INTO sku_map (raw_sku, product_name, clean_sku, status, reason, verified_by, updated_at)
                VALUES (?, ?, ?, 'MANUAL', '', 'manual', ?)
                ON CONFLICT(raw_sku, product_name) DO UPDATE SET
                    clean_sku=excluded.clean_sku,
                    status='MANUAL',
                    reason='',
                    verified_by='manual',
                    updated_at=excluded.updated_at
                """,
                (raw_sku, product_name, clean_sku, now_ts),
            )
        conn.commit()
    return jsonify({"status": "SUCCESS", "saved": len(clean_items), "clean_sku": clean_items[0][2]})


@app.get("/api/flipkart/sku-map/export")
def api_flipkart_sku_map_export():
    fmt = (request.args.get("format") or "csv").lower()
    import csv
    import io
    import sku_cleaner
    from flask import Response
    with sqlite3.connect(DB) as conn:
        conn.row_factory = sqlite3.Row
        sku_cleaner.ensure_sku_map_table(conn)
        rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT l.seller_sku_id, l.product_title, m.clean_sku, m.status AS sku_status,
                       l.listing_status, l.mrp, l.selling_price, l.bank_settlement, l.updated_at
                FROM flipkart_seller_listings l
                LEFT JOIN sku_map m
                  ON m.raw_sku = l.seller_sku_id AND m.product_name = l.product_title
                WHERE l.is_current=1
                ORDER BY l.product_title ASC
                """
            ).fetchall()
        ]
    if fmt == "json":
        return jsonify(rows)
    buf = io.StringIO()
    fieldnames = [
        "seller_sku_id", "product_title", "clean_sku", "sku_status",
        "listing_status", "mrp", "selling_price", "bank_settlement", "updated_at",
    ]
    writer = csv.DictWriter(buf, fieldnames=fieldnames)
    writer.writeheader()
    writer.writerows(rows)
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=flipkart_clean_skus.csv"},
    )


def _record_amazon_snapshot_and_diff(conn, rows, now_iso):
    """Record date-wise Amazon price snapshots and detect price hikes/drops."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS amazon_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            snapshot_date TEXT,
            product_id TEXT,
            name TEXT,
            price REAL,
            mrp REAL,
            in_stock INT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS amazon_changes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            detected_at TEXT,
            product_id TEXT,
            name TEXT,
            change_type TEXT,
            old_price REAL,
            new_price REAL,
            diff_amount REAL,
            pct_change REAL,
            product_url TEXT
        )
    """)
    snap_date = now_iso[:10]
    hikes = drops = 0
    for r in rows:
        pid = str(r.get("product_id") or r.get("asin") or "").strip()
        price = float(r.get("price") or 0)
        if not pid or price <= 0:
            continue
        prev = conn.execute(
            "SELECT price FROM amazon_snapshots WHERE product_id=? ORDER BY id DESC LIMIT 1",
            (pid,),
        ).fetchone()
        if prev and prev[0] and round(float(prev[0]), 2) != round(price, 2):
            old_p = float(prev[0])
            diff = round(price - old_p, 2)
            pct = round((abs(diff) / old_p) * 100, 1) if old_p else 0.0
            ctype = "PRICE_HIKE" if diff > 0 else "PRICE_DROP"
            if diff > 0:
                hikes += 1
            else:
                drops += 1
            conn.execute(
                """INSERT INTO amazon_changes
                   (detected_at, product_id, name, change_type, old_price, new_price, diff_amount, pct_change, product_url)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (now_iso, pid, r.get("name", pid), ctype, old_p, price, diff, pct, r.get("product_url") or f"https://www.amazon.in/dp/{pid}"),
            )
        conn.execute(
            "INSERT INTO amazon_snapshots (snapshot_date, product_id, name, price, mrp, in_stock) VALUES (?, ?, ?, ?, ?, ?)",
            (snap_date, pid, r.get("name", pid), price, float(r.get("mrp") or price), int(r.get("in_stock", 1))),
        )
    return {"price_hikes": hikes, "price_drops": drops}


@app.route("/amazon-seller")
@app.route("/amazon-catalog")
def amazon_seller_dashboard():
    """Amazon Storefront Catalog & Extra ASINs Watchlist Dashboard."""
    default_asins = [
        "B0HQJKXM2H", "B0HNKCJSCR", "B0HNK2J3PJ", "B0HNDBJ88Z", "B0HNDBBSQH",
        "B0HND4NJCR", "B0HNCHFKZH", "B0HMR7LFFZ", "B0HMHZY9JB", "B0HCZL7CW8",
        "B0HCZYNCN5", "B0HCZVKTXC", "B0HD12F1R8", "B0H3FH5F8Z", "B0H3FDS31B",
        "B0H1LPY1ZP", "B0H1LQDVH1", "B0H1LRLM6Z", "B0H1LSPC96", "B0GX6V82PR",
        "B0GS1F7QB7", "B0GQTPBK2C", "B0GPXWN84F"
    ]
    with sqlite3.connect(DB) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("""
            CREATE TABLE IF NOT EXISTS amazon_watchlist (
                asin TEXT PRIMARY KEY, name TEXT, price REAL, mrp REAL,
                rating REAL, in_stock INT, image_url TEXT, product_url TEXT, last_checked TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS amazon_changes (
                id INTEGER PRIMARY KEY AUTOINCREMENT, detected_at TEXT, product_id TEXT,
                name TEXT, change_type TEXT, old_price REAL, new_price REAL,
                diff_amount REAL, pct_change REAL, product_url TEXT
            )
        """)
        for a in default_asins:
            conn.execute(
                "INSERT OR IGNORE INTO amazon_watchlist (asin, name, product_url, in_stock) VALUES (?, ?, ?, 1)",
                (a, f"Amazon Product ({a})", f"https://www.amazon.in/dp/{a}")
            )
        conn.commit()
        try:
            items = [dict(r) for r in conn.execute("SELECT * FROM amazon_catalog ORDER BY last_seen DESC").fetchall()]
        except sqlite3.OperationalError:
            items = []
        watchlist = [dict(r) for r in conn.execute("SELECT * FROM amazon_watchlist ORDER BY last_checked DESC, asin ASC").fetchall()]
        changes = [dict(r) for r in conn.execute("SELECT * FROM amazon_changes ORDER BY id DESC LIMIT 50").fetchall()]
    combined = {x.get("product_id"): x for x in items}
    for w in watchlist:
        combined.setdefault(w.get("asin"), w)
    all_rows = list(combined.values())
    in_stock = sum(1 for x in all_rows if x.get("in_stock") != 0)
    prices = [float(x["price"]) for x in all_rows if x.get("price") is not None]
    summary = {
        "total": len(all_rows),
        "in_stock": in_stock,
        "out_of_stock": len(all_rows) - in_stock,
        "avg_price": (sum(prices) / len(prices)) if prices else 0.0,
    }
    try:
        import sku_cleaner
        with sqlite3.connect(DB) as sconn:
            sconn.row_factory = sqlite3.Row
            sku_cleaner.ensure_sku_map_table(sconn)
            seller_listings = [
                dict(r)
                for r in sconn.execute(
                    """
                    SELECT l.*, m.clean_sku, m.status AS sku_status, m.reason AS sku_reason
                    FROM amazon_seller_listings l
                    LEFT JOIN sku_map m
                      ON m.raw_sku = l.sku AND m.product_name = l.sku
                    WHERE l.is_current=1
                    ORDER BY l.updated_at DESC, l.sku ASC
                    """
                ).fetchall()
            ]
            needs_review_items = [
                s
                for s in seller_listings
                if not s.get("clean_sku")
                or s.get("sku_status") == "NEEDS_REVIEW"
                or str(s.get("clean_sku") or "").startswith("UNKNOWN:")
            ]
            latest_upload_log = _latest_upload(sconn, "amazon")
    except sqlite3.OperationalError:
        seller_listings = []
        needs_review_items = []
        latest_upload_log = None
    return render_template(
        "amazon_dashboard.html",
        items=items,
        summary=summary,
        watchlist=watchlist,
        changes=changes,
        seller_listings=seller_listings,
        needs_review_items=needs_review_items,
        latest_upload_log=latest_upload_log,
    )


@app.post("/api/amazon/upload-inventory-txt")
def api_amazon_upload_inventory_txt():
    f = request.files.get("file")
    if not f:
        return jsonify({"status": "ERROR", "message": "No Inventory Report file uploaded"}), 400
    import csv
    import datetime as _dt
    import io
    import json as _json
    import sku_cleaner

    raw_text = f.read().decode("utf-8-sig", errors="replace")
    first_line = raw_text.splitlines()[0] if raw_text.splitlines() else ""
    delim = "\t" if "\t" in first_line else ","
    reader = csv.DictReader(io.StringIO(raw_text), delimiter=delim)
    reader.fieldnames = [(h or "").strip() for h in (reader.fieldnames or [])]
    headers = set(reader.fieldnames)
    if "sku" not in headers or "asin" not in headers:
        return jsonify({"status": "ERROR", "message": "Missing required columns: sku, asin"}), 400

    def _num(val):
        try:
            s = str(val).replace(",", "").replace("₹", "").strip()
            return float(s) if s and s.lower() != "nan" else None
        except Exception:
            return None

    now_ts = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    saved = 0
    uploaded_pairs = []
    uploaded_skus = set()

    with sqlite3.connect(DB) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS amazon_seller_listings (
                sku TEXT PRIMARY KEY,
                is_current INTEGER NOT NULL DEFAULT 1,
                asin TEXT,
                price REAL,
                prev_price REAL,
                quantity INTEGER,
                business_price REAL,
                updated_at TEXT
            )
            """
        )
        conn.execute("BEGIN IMMEDIATE")
        prev_skus = {
            r[0]
            for r in conn.execute("SELECT sku FROM amazon_seller_listings WHERE is_current=1").fetchall()
            if r[0]
        }
        conn.execute("UPDATE amazon_seller_listings SET is_current=0 WHERE is_current=1")
        for row in reader:
            # Normalize non-breaking spaces in Amazon SKU strings
            sku = (row.get("sku") or "").replace("\xa0", " ").strip()
            asin = (row.get("asin") or "").strip()
            if not sku or not asin:
                conn.rollback()
                return jsonify(status="ERROR", message=f"Missing SKU or ASIN on row {reader.line_num}"), 400
            price = _num(row.get("price"))
            qty_f = _num(row.get("quantity"))
            qty = int(qty_f) if qty_f is not None else None
            bprice = _num(row.get("Business Price"))
            prev = conn.execute("SELECT price FROM amazon_seller_listings WHERE sku=?", (sku,)).fetchone()
            prev_price = prev[0] if prev else price
            conn.execute(
                """
                INSERT INTO amazon_seller_listings
                (sku, asin, price, prev_price, quantity, business_price, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sku) DO UPDATE SET
                    is_current=1,
                    asin=excluded.asin,
                    prev_price=amazon_seller_listings.price,
                    price=excluded.price,
                    quantity=excluded.quantity,
                    business_price=excluded.business_price,
                    updated_at=excluded.updated_at
                """,
                (sku, asin, price, prev_price, qty, bprice, now_ts),
            )
            uploaded_pairs.append((sku, sku))
            uploaded_skus.add(sku)
            saved += 1
        if not uploaded_skus:
            conn.rollback()
            return jsonify(status="ERROR", message="No valid inventory rows"), 400
        record_prices(conn, "amazon", now_ts[:10], conn.execute(
            "SELECT sku, price FROM amazon_seller_listings WHERE is_current=1"
        ))

        sku_summary = sku_cleaner.process_listings_skus(conn, uploaded_pairs, commit=False)
        added_skus = sorted(uploaded_skus - prev_skus)
        missing_skus = sorted(prev_skus - uploaded_skus)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS amazon_upload_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                upload_date TEXT,
                total_rows INTEGER,
                added_count INTEGER,
                missing_count INTEGER,
                added_skus_json TEXT,
                missing_skus_json TEXT,
                created_at TEXT
            )
            """
        )
        conn.execute(
            """
            INSERT INTO amazon_upload_logs
            (upload_date, total_rows, added_count, missing_count, added_skus_json, missing_skus_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                now_ts[:10],
                saved,
                len(added_skus),
                len(missing_skus),
                _json.dumps(added_skus),
                _json.dumps(missing_skus),
                now_ts,
            ),
        )
        conn.commit()
        sku_summary["added_count"] = len(added_skus)
        sku_summary["missing_count"] = len(missing_skus)
    return jsonify({"status": "SUCCESS", "saved": saved, "updated_at": now_ts, "sku_summary": sku_summary})


@app.get("/api/amazon/sku-map/export")
def api_amazon_sku_map_export():
    fmt = (request.args.get("format") or "csv").lower()
    import csv
    import io
    import sku_cleaner
    from flask import Response

    with sqlite3.connect(DB) as conn:
        conn.row_factory = sqlite3.Row
        sku_cleaner.ensure_sku_map_table(conn)
        try:
            rows = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT l.sku, l.asin, m.clean_sku, m.status AS sku_status,
                           l.price, l.business_price, l.quantity, l.updated_at
                    FROM amazon_seller_listings l
                    LEFT JOIN sku_map m ON m.raw_sku = l.sku AND m.product_name = l.sku
                    WHERE l.is_current=1
                    ORDER BY l.sku ASC
                    """
                ).fetchall()
            ]
        except sqlite3.OperationalError:
            rows = []
    if fmt == "json":
        return jsonify(rows)
    buf = io.StringIO()
    fieldnames = ["sku", "asin", "clean_sku", "sku_status", "price", "business_price", "quantity", "updated_at"]
    writer = csv.DictWriter(buf, fieldnames=fieldnames)
    writer.writeheader()
    writer.writerows(rows)
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=amazon_clean_skus.csv"},
    )


@app.get("/api/amazon/price-history")
def api_amazon_price_history():
    """Returns date-wise Amazon price history for Chart.js."""
    asin = (request.args.get("asin") or "ALL").strip()
    with sqlite3.connect(DB) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("""
            CREATE TABLE IF NOT EXISTS amazon_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT, snapshot_date TEXT,
                product_id TEXT, name TEXT, price REAL, mrp REAL, in_stock INT
            )
        """)
        cnt = conn.execute("SELECT COUNT(*) FROM amazon_snapshots").fetchone()[0]
        if cnt == 0:
            today = dt.datetime.now().strftime("%Y-%m-%d")
            cat_rows = [dict(r) for r in conn.execute("SELECT product_id, name, price, mrp, in_stock FROM amazon_catalog WHERE price IS NOT NULL").fetchall()]
            wl_rows = [dict(r) for r in conn.execute("SELECT asin as product_id, name, price, mrp, in_stock FROM amazon_watchlist WHERE price IS NOT NULL").fetchall()]
            _record_amazon_snapshot_and_diff(conn, cat_rows + wl_rows, today + " 00:00:00")
            conn.commit()
        if asin == "ALL":
            rows = conn.execute(
                "SELECT snapshot_date as dt, ROUND(AVG(price), 1) as price FROM amazon_snapshots WHERE price > 0 GROUP BY snapshot_date ORDER BY snapshot_date ASC"
            ).fetchall()
            title = "All Amazon Products (Avg Selling Price ₹)"
        else:
            rows = conn.execute(
                "SELECT snapshot_date as dt, ROUND(AVG(price), 1) as price, MAX(name) as name FROM amazon_snapshots WHERE product_id=? AND price > 0 GROUP BY snapshot_date ORDER BY snapshot_date ASC",
                (asin,),
            ).fetchall()
            title = f"{rows[-1]['name']} ({asin})" if rows else asin
    resp = jsonify({"asin": asin, "title": title, "timeline": [{"dt": r["dt"], "price": r["price"]} for r in rows]})
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp


@app.get("/api/flipkart/price-history")
def api_flipkart_price_history():
    """Returns date-wise Flipkart price history from flipkart_snapshots for Chart.js."""
    pid = (request.args.get("pid") or "ALL").strip()
    with sqlite3.connect(DB) as conn:
        conn.row_factory = sqlite3.Row
        if pid == "ALL":
            rows = conn.execute(
                "SELECT substr(snapshot_date, 1, 10) as dt, ROUND(AVG(price), 1) as price FROM flipkart_snapshots WHERE price > 0 GROUP BY dt ORDER BY dt ASC"
            ).fetchall()
            title = "All Flipkart Products (Avg Selling Price ₹)"
        else:
            rows = conn.execute(
                "SELECT substr(snapshot_date, 1, 10) as dt, ROUND(AVG(price), 1) as price, MAX(name) as name FROM flipkart_snapshots WHERE product_id=? AND price > 0 GROUP BY dt ORDER BY dt ASC",
                (pid,),
            ).fetchall()
            title = f"{rows[-1]['name']} ({pid})" if rows else pid
    resp = jsonify({"pid": pid, "title": title, "timeline": [{"dt": r["dt"], "price": r["price"]} for r in rows]})
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp


@app.post("/api/amazon/watchlist/add")
def api_amazon_watchlist_add():
    """Add one or more ASINs to amazon_watchlist without touching amazon_catalog."""
    data = request.get_json(force=True, silent=True) or {}
    raw = str(data.get("asins") or "")
    asins = list(dict.fromkeys(re.findall(r"\b[A-Z0-9]{10}\b", raw.upper())))
    if not asins:
        return jsonify({"status": "ERROR", "msg": "No valid 10-character ASINs found"}), 400
    with sqlite3.connect(DB) as conn:
        for a in asins:
            conn.execute(
                "INSERT OR IGNORE INTO amazon_watchlist (asin, name, product_url, in_stock) VALUES (?, ?, ?, 1)",
                (a, f"Amazon Product ({a})", f"https://www.amazon.in/dp/{a}")
            )
        conn.commit()
    return jsonify({"status": "OK", "added": len(asins)})


@app.post("/api/amazon/watchlist/check")
def api_amazon_watchlist_check():
    """Fetch live price/title/stock for watchlist ASINs from Amazon.in."""
    from bs4 import BeautifulSoup
    data = request.get_json(force=True, silent=True) or {}
    only_asin = (data.get("asin") or "").strip().upper()
    only_missing = bool(data.get("only_missing"))
    with sqlite3.connect(DB) as conn:
        conn.row_factory = sqlite3.Row
        if only_asin:
            rows = [dict(r) for r in conn.execute("SELECT asin FROM amazon_watchlist WHERE asin=?", (only_asin,)).fetchall()]
        elif only_missing:
            rows = [dict(r) for r in conn.execute("SELECT asin FROM amazon_watchlist WHERE price IS NULL OR name LIKE 'Amazon Product (%'").fetchall()]
        else:
            rows = [dict(r) for r in conn.execute("SELECT asin FROM amazon_watchlist").fetchall()]
        updated = 0
        for idx, r in enumerate(rows):
            asin = r["asin"]
            url = f"https://www.amazon.in/dp/{asin}?th=1&psc=1"
            for attempt in range(2):
                try:
                    req = urllib.request.Request(url, headers={
                        "User-Agent": get_ua(),
                        "Accept-Language": "en-IN,en;q=0.9",
                    })
                    with urllib.request.urlopen(req, timeout=12) as resp:
                        html = resp.read().decode("utf-8", errors="ignore")
                    soup = BeautifulSoup(html, "html.parser")
                    t_el = soup.select_one("#productTitle, h1#title span")
                    if not t_el:
                        if attempt == 0:
                            time.sleep(1.5)
                            continue
                        break
                    name = t_el.get_text(" ", strip=True)
                    p_el = soup.select_one("#corePriceDisplay_desktop_feature_div .a-price:not(.a-text-price) .a-offscreen, .apexPriceToPay .a-offscreen, .a-price:not(.a-text-price) .a-offscreen")
                    price = num(p_el.get_text()) if p_el else 0.0
                    m_el = soup.select_one("#corePriceDisplay_desktop_feature_div .a-text-price .a-offscreen, .basisPrice .a-text-price .a-offscreen")
                    mrp = num(m_el.get_text()) if m_el else price
                    if mrp < price:
                        mrp = price
                    img_el = soup.select_one("#landingImage, #imgBlkFront")
                    img_url = (img_el.get("data-old-hires") or img_el.get("src") or "") if img_el else ""
                    avail = (soup.select_one("#availability").get_text(" ", strip=True) if soup.select_one("#availability") else "").lower()
                    in_stock = 0 if any(k in avail for k in ("currently unavailable", "out of stock", "sold out")) else 1
                    conn.execute(
                        """UPDATE amazon_watchlist SET name=?, price=?, mrp=?, in_stock=?, image_url=?, product_url=?, last_checked=? WHERE asin=?""",
                        (name, price or None, mrp or None, in_stock, img_url, url, now(), asin)
                    )
                    if price > 0:
                        _record_amazon_snapshot_and_diff(conn, [{"product_id": asin, "name": name, "price": price, "mrp": mrp, "in_stock": in_stock, "product_url": url}], now())
                    updated += 1
                    break
                except Exception:
                    if attempt == 0:
                        time.sleep(1.2)
            if idx < len(rows) - 1:
                time.sleep(0.8)
        conn.commit()
    return jsonify({"status": "OK", "checked": len(rows), "updated": updated})


@app.post("/api/flipkart/sync")
def api_flipkart_sync():
    """Sync verified orders from the Flipkart Seller API."""
    import flipkart_tracker
    res = flipkart_tracker.sync_flipkart_orders(db_path=DB)
    if "application/json" in request.headers.get("Accept", "") and not request.form:
        return jsonify(res)
    return redirect("/flipkart-seller" if res["success"] else "/flipkart-seller?sync=unavailable")


@app.get("/api/flipkart/data")
def api_flipkart_data():
    """JSON API returning Flipkart Seller P&L analytics and order audit data."""
    import flipkart_tracker
    data = flipkart_tracker.get_flipkart_dashboard_analytics(DB)
    return jsonify(data)


@app.get("/flipkart/export")
def flipkart_export():
    """Export Flipkart orders P&L dataset as CSV for analysis or Power BI."""
    import flipkart_tracker
    data = flipkart_tracker.get_flipkart_dashboard_analytics(DB)
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow([
        "Order Item ID", "Order ID", "Order Date", "SKU", "Product Title",
        "Quantity", "Selling Price (Rs)", "Total Revenue (Rs)", "Unit Cost (Rs)",
        "Total COGS (Rs)", "Marketplace Fee (Rs)", "Return/Shipping Penalty (Rs)",
        "Net Profit Loss (Rs)", "P&L Status", "Shipment Status", "Return Category", "Last Synced At"
    ])
    for r in data.get("recent_orders", []):
        w.writerow([
            r["order_item_id"], r["order_id"], r["order_date"], r["sku"], r["title"],
            r["quantity"], r["selling_price"], r["total_revenue"], r["item_unit_cost"],
            r["total_cogs"], r["marketplace_fee"], r["shipping_penalty"],
            r["net_pnl"], r["pnl_status"], r["shipment_status"], r["return_type"], r["last_synced_at"]
        ])
    return Response(
        out.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=flipkart_pnl_orders_{dt.datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"}
    )


# ---------- System Settings Helpers ----------
def get_system_setting(key: str, default: str = "") -> str:
    try:
        with db() as c:
            c.execute("CREATE TABLE IF NOT EXISTS system_settings (key TEXT PRIMARY KEY, value TEXT, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
            row = c.execute("SELECT value FROM system_settings WHERE key = ?", (key,)).fetchone()
            if row and row["value"]:
                return str(row["value"]).strip()
    except Exception:
        pass
    return os.getenv(key, default)


def set_system_setting(key: str, value: str):
    with db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS system_settings (key TEXT PRIMARY KEY, value TEXT, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        c.execute("""
            INSERT INTO system_settings (key, value, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP
        """, (key, value.strip()))
        c.commit()
    os.environ[key] = value.strip()


# ---------- Meesho Public Catalog & Store Tracker Routes ----------
@app.route("/meesho-catalog")
@app.route("/meesho-store-tracker")
def meesho_catalog_dashboard():
    """Meesho Public Catalog & Production Store Tracker Intelligence Dashboard."""
    try:
        import meesho_catalog_sync
        api_key = get_system_setting("SCRAPINGBEE_API_KEY", "")
        data = meesho_catalog_sync.get_meesho_dashboard_analytics(DB)
        import meesho_analytics_engine
        alerts = meesho_analytics_engine.get_meesho_store_alerts(DB)
        intel = meesho_analytics_engine.enrich_catalog_with_intelligence(data.get("catalog", []), alerts=alerts)
        data["catalog"] = intel["products"]
        data["intelligence"] = intel["summary"]
        data["alerts"] = alerts

        # Attach Clean SKU from sku_map
        try:
            import sku_cleaner
            with sqlite3.connect(DB) as sconn:
                sconn.row_factory = sqlite3.Row
                sku_cleaner.ensure_sku_map_table(sconn)
                map_rows = sconn.execute("SELECT raw_sku, product_name, clean_sku, status, reason FROM sku_map").fetchall()
                sku_lookup = {(r["raw_sku"], r["product_name"]): dict(r) for r in map_rows}
        except Exception:
            sku_lookup = {}

        needs_review_items = []
        for p in data["catalog"]:
            m = sku_lookup.get((str(p.get("product_id") or "").strip(), str(p.get("name") or "").strip()))
            p["clean_sku"] = m["clean_sku"] if m else ""
            p["sku_status"] = m["status"] if m else ""
            p["sku_reason"] = m["reason"] if m else ""
            if not p["clean_sku"] or p["sku_status"] == "NEEDS_REVIEW" or str(p["clean_sku"]).startswith("UNKNOWN:"):
                needs_review_items.append(p)
        data["needs_review_items"] = needs_review_items
        masked_key = f"{api_key[:6]}...{api_key[-4:]}" if len(api_key) > 10 else ("Configured" if api_key else "")
    
        # Fetch Tracker Health & Diagnostics
        try:
            from meesho_tracker.runner import TrackerRunner
            runner = TrackerRunner()
            tracker_health = runner.get_health_status()
        except Exception as e:
            tracker_health = {"status": "UNKNOWN", "error": str(e)}

        # Fetch 24h Buyer Monitor State
        buyer_data = {}
        try:
            import meesho_buyer_monitor
            meesho_buyer_monitor.init_buyer_monitor_db(DB)
            buyer_prods = meesho_buyer_monitor.get_monitored_products(DB)
            buyer_sched = meesho_buyer_monitor.get_scheduler_status(DB)
            buyer_data = {
                "products": buyer_prods,
                "scheduler": buyer_sched,
                "summary": {
                    "total": len(buyer_prods),
                    "active": sum(1 for p in buyer_prods if p.get("is_active")),
                    "in_stock": sum(1 for p in buyer_prods if p.get("current_availability") == "IN_STOCK"),
                    "price_drops": sum(1 for p in buyer_prods if (p.get("price_change_rs") or 0) < 0),
                    "price_hikes": sum(1 for p in buyer_prods if (p.get("price_change_rs") or 0) > 0)
                }
            }
        except Exception as e:
            print(f"[Buyer Monitor Dashboard Error]: {e}")

        return render_template(
            "meesho_dashboard.html",
            data=data,
            has_api_key=bool(api_key),
            masked_key=masked_key,
            tracker=tracker_health,
            buyer_monitor=buyer_data
        )
    except Exception:
        import traceback
        return traceback.format_exc(), 500


@app.post("/api/meesho-tracker/run-live")
def api_meesho_tracker_run_live():
    """Trigger Live Lightweight Store Refresh (Store listing only, min 30 min cooldown)."""
    from meesho_tracker.runner import TrackerRunner
    try:
        runner = TrackerRunner()
        res = runner.run(mode="live", force=True)
    except Exception as e:
        res = {"status": "ERROR", "error": str(e)}

    if "application/json" in request.headers.get("Accept", "") and not request.form:
        return jsonify(res)
    return redirect("/meesho-catalog")


@app.post("/api/meesho-tracker/run-full")
def api_meesho_tracker_run_full():
    """Trigger Full Store Scan (Guarded by 24h rule)."""
    from meesho_tracker.runner import TrackerRunner
    force = request.form.get("force") == "1"
    try:
        runner = TrackerRunner()
        res = runner.run(mode="full", force=force)
    except Exception as e:
        res = {"status": "ERROR", "error": str(e)}

    if "application/json" in request.headers.get("Accept", "") and not request.form:
        return jsonify(res)
    return redirect("/meesho-catalog")


@app.route("/api/meesho/price-history")
def api_meesho_price_history():
    """Returns price trend timeline and change events for any Meesho product or all products."""
    pid = request.args.get("pid", "ALL")
    db_path = DB
    
    with sqlite3.connect(db_path) as conn:
        from meesho_catalog_sync import install_meesho_views
        install_meesho_views(conn)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        
        if pid == "ALL":
            rows = cur.execute("""
                SELECT SUBSTR(scraped_at, 1, 10) as dt, 
                       ROUND(AVG(price), 1) as avg_price,
                       COUNT(DISTINCT product_id) as count
                FROM verified_meesho_snapshots
                GROUP BY dt
                ORDER BY dt ASC
            """).fetchall()
            
            latest = cur.execute("SELECT SUBSTR(MAX(updated_at), 1, 10) as dt, COUNT(price) as count, ROUND(AVG(price), 1) as avg_price FROM verified_meesho_public_catalog").fetchone()
            timeline = [dict(r) for r in rows]
            if latest and latest["dt"]:
                if not any(t["dt"] == latest["dt"] for t in timeline):
                    timeline.append({"dt": latest["dt"], "avg_price": latest["avg_price"], "count": latest["count"]})
            
            changes = [dict(c) for c in cur.execute("""
                SELECT detected_at as ts, product_id, name, old_value as old_p, new_value as new_p, pct_change, change_type
                FROM meesho_changes
                WHERE change_type IN ('PRICE_CHANGE', 'PRICE_DROP', 'PRICE_HIKE')
                ORDER BY id DESC LIMIT 50
            """).fetchall()]
            
            resp = jsonify({
                "mode": "ALL",
                "timeline": timeline,
                "changes": changes,
                "title": "All Products Average Selling Price Trend"
            })
            resp.headers["Access-Control-Allow-Origin"] = "*"
            return resp
        else:
            curr = cur.execute("SELECT * FROM verified_meesho_public_catalog WHERE product_id = ?", (pid,)).fetchone()
            p_name = curr["name"] if curr else f"Product {pid}"
            current_p = curr["price"] if curr else None
            prev_p = curr["prev_price"] if curr else None
            
            snaps = cur.execute("""
                SELECT SUBSTR(scraped_at, 1, 10) as dt, price
                FROM verified_meesho_snapshots
                WHERE product_id = ?
                ORDER BY scraped_at ASC
            """, (pid,)).fetchall()
            
            changes = cur.execute("""
                SELECT detected_at as ts, old_value as old_p, new_value as new_p, pct_change, change_type
                FROM meesho_changes
                WHERE product_id = ? AND change_type IN ('PRICE_CHANGE', 'PRICE_DROP', 'PRICE_HIKE')
                ORDER BY id ASC
            """, (pid,)).fetchall()
            
            date_price_map = {}
            for s in snaps:
                date_price_map[s["dt"]] = float(s["price"])
            
            for c in changes:
                c_dt = c["ts"][:10]
                date_price_map[c_dt] = float(c["new_p"])
            
            if curr and curr["updated_at"]:
                u_dt = curr["updated_at"][:10]
                date_price_map[u_dt] = float(curr["price"])
            sorted_dates = sorted(date_price_map.keys())
            timeline = [{"dt": d, "price": date_price_map[d]} for d in sorted_dates]
            
            resp = jsonify({
                "mode": "SINGLE",
                "product_id": pid,
                "name": p_name,
                "current_price": current_p,
                "prev_price": prev_p,
                "timeline": timeline,
                "changes": [dict(c) for c in changes],
                "title": f"{p_name} ({pid})"
            })
            resp.headers["Access-Control-Allow-Origin"] = "*"
            return resp


@app.get("/download/meesho-tracker-excel")
def download_meesho_tracker_excel():
    """Downloads Power BI Ready Multi-Sheet Excel Workbook."""
    from flask import send_file
    from pathlib import Path
    excel_path = Path("output/meesho_store_tracker.xlsx")
    if not excel_path.exists():
        from meesho_tracker.runner import TrackerRunner
        runner = TrackerRunner()
        runner.run(mode="export-only")

    return send_file(
        excel_path.resolve(),
        as_attachment=True,
        download_name=f"meesho_store_tracker_{dt.datetime.now().strftime('%Y%m%d')}.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )


@app.get("/download/flipkart-catalog-json")
@app.get("/flipkart_catalog.json")
def download_flipkart_catalog_json():
    """Downloads the latest live Flipkart catalog JSON file."""
    from flask import send_file
    from pathlib import Path
    json_path = Path("flipkart_catalog.json")
    if not json_path.exists():
        json_path = Path("../flipkart_catalog.json")
    return send_file(
        json_path.resolve(),
        as_attachment=True,
        download_name="flipkart_catalog.json",
        mimetype="application/json"
    )


@app.get("/download/meesho-catalog-json")
@app.get("/meesho_catalog.json")
def download_meesho_catalog_json():
    """Downloads the latest Meesho catalog as JSON."""
    from flask import Response
    import json, sqlite3
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    rows = c.execute("SELECT * FROM meesho_catalog").fetchall()
    data = [dict(r) for r in rows]
    conn.close()
    return Response(
        json.dumps(data, indent=2, ensure_ascii=False),
        mimetype="application/json",
        headers={"Content-Disposition": "attachment; filename=meesho_catalog.json"}
    )


@app.get("/api/meesho-tracker/health")
def api_meesho_tracker_health():
    """Returns JSON diagnostics of the tracker state, cooldowns, and recent runs."""
    from meesho_tracker.runner import TrackerRunner
    try:
        runner = TrackerRunner()
        return jsonify(runner.get_health_status())
    except Exception as e:
        return jsonify({"status": "ERROR", "error": str(e)})


@app.post("/api/meesho/save-key")
def api_meesho_save_key():
    """Saves ScrapingBee API Key into database and triggers live sync."""
    key = request.form.get("api_key", "").strip()
    if key:
        set_system_setting("SCRAPINGBEE_API_KEY", key)
        import meesho_catalog_sync
        meesho_catalog_sync.run_pipeline(api_key=key, max_products=51, db_path=DB, use_mock=False)
    return redirect("/meesho-catalog")


@app.post("/api/meesho/sync")
def api_meesho_sync():
    """Trigger Meesho Catalog sync via ScrapingBee."""
    import meesho_catalog_sync
    api_key = get_system_setting("SCRAPINGBEE_API_KEY", "")
    res = meesho_catalog_sync.run_pipeline(
        api_key=api_key,
        max_products=51,
        db_path=DB,
    )
    if "application/json" in request.headers.get("Accept", "") and not request.form:
        return jsonify({"status": "success" if res else "unavailable", "count": len(res), "mode": "live" if res else "unavailable"})
    return redirect("/meesho-catalog")


@app.get("/api/meesho/data")
def api_meesho_data():
    """JSON API returning Meesho public catalog items & metrics."""
    import meesho_catalog_sync
    import meesho_analytics_engine
    data = meesho_catalog_sync.get_meesho_dashboard_analytics(DB)
    intel = meesho_analytics_engine.enrich_catalog_with_intelligence(data.get("catalog", []))
    data["catalog"] = intel["products"]
    data["intelligence"] = intel["summary"]
    return jsonify(data)


@app.get("/api/meesho/product-timeline/<product_id>")
def api_meesho_product_timeline(product_id):
    """Returns 30-day price, rating, SEO and competitor intelligence for a product."""
    import meesho_analytics_engine
    res = meesho_analytics_engine.get_product_timeline_history(product_id, DB)
    return jsonify(res)


@app.route("/api/meesho/verify-all-prices", methods=["POST"])
def api_meesho_verify_all_prices():
    """Verify & Audit Exact Live Prices for All 51 Meesho SKUs."""
    import meesho_analytics_engine
    res = meesho_analytics_engine.verify_and_sync_all_meesho_prices(DB)
    if "application/json" in request.headers.get("Accept", "") and not request.form:
        return jsonify(res)
    return redirect("/meesho-catalog")


@app.get("/api/meesho/alerts")
def api_meesho_alerts():
    """Returns real-time Price Drop, New SKU, Out-of-Stock and Unlisted alerts."""
    import meesho_analytics_engine
    res = meesho_analytics_engine.get_meesho_store_alerts(DB)
    return jsonify(res)


@app.get("/meesho/export")
def meesho_export():
    """Export Meesho catalog items as CSV."""
    import meesho_catalog_sync
    data = meesho_catalog_sync.get_meesho_dashboard_analytics(DB)
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow([
        "Product ID", "Product Name", "Selling Price (Rs)", "MRP (Rs)",
        "Supplier Name", "Rating", "Review Count", "In Stock", "Product URL", "Data Source", "Updated At"
    ])
    for p in data.get("catalog", []):
        w.writerow([
            p.get("product_id"), p.get("name"), p.get("price"), p.get("mrp"),
            p.get("supplier_name"), p.get("rating"), p.get("review_count"),
            "In Stock" if p.get("in_stock") else "Out of Stock",
            p.get("product_url"), p.get("data_source"), p.get("updated_at")
        ])
    return Response(
        out.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=meesho_catalog_{dt.datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"}
    )




def _parse_catalog_rows(rows, parse_item):
    """Reject incomplete imports before a catalog or its history is modified."""
    parsed = []
    for row in rows:
        product = parse_item(row)
        if not product or not (0 <= product["price"] < float("inf")):
            raise ValueError("Missing or invalid product price")
        for key, cast in (("rating", float), ("review_count", int)):
            if product.get(key) is not None:
                product[key] = cast(product[key])
        parsed.append(product)
    return parsed


@app.route("/api/meesho/upload-json", methods=["POST", "OPTIONS"])
def api_meesho_upload_json():
    """
    1-Click Meesho Daily Catalog & Exact Price Importer:
    Accepts downloaded JSON from browser console, extracts exact selling price,
    MRP, ratings, reviews, calculates price drops, and updates all 51 SKUs.
    """
    if request.method == "OPTIONS":
        resp = Response()
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Accept"
        return resp

    raw_data = None
    if "file" in request.files:
        f = request.files["file"]
        if f and f.filename:
            try:
                raw_data = json.loads(f.read().decode("utf-8-sig"))
            except Exception as e:
                resp = jsonify({"status": "ERROR", "error": f"Invalid JSON file: {e}"})
                resp.headers["Access-Control-Allow-Origin"] = "*"
                return resp, 400
    elif request.is_json:
        raw_data = request.get_json(silent=True)
    elif request.data:
        try:
            raw_data = json.loads(request.data.decode("utf-8"))
        except Exception:
            pass

    # Only an explicit, admin-confirmed full store snapshot may retire products.
    complete = _is_admin() and (
        request.form.get("complete_snapshot") == "true" or
        (isinstance(raw_data, dict) and raw_data.get("complete_snapshot") is True)
    )
    if isinstance(raw_data, dict):
        if "products" in raw_data and isinstance(raw_data["products"], list):
            raw_data = raw_data["products"]
        elif "catalog" in raw_data and isinstance(raw_data["catalog"], list):
            raw_data = raw_data["catalog"]
        elif "data" in raw_data and isinstance(raw_data["data"], list):
            raw_data = raw_data["data"]
        else:
            raw_data = [raw_data]

    if not raw_data or not isinstance(raw_data, list):
        resp = jsonify({"status": "ERROR", "error": "No valid products JSON array received"})
        resp.headers["Access-Control-Allow-Origin"] = "*"
        return resp, 400

    def parse_item(it):
        pid = it.get('id') or it.get('product_id')
        url = it.get('url') or it.get('product_url')
        img = it.get('img') or it.get('image_url') or ''
        txt = it.get('text', '')

        if 'price' in it and 'name' in it and not re.match(r'^\+\d+\s*more', str(it.get('name', '')), re.I):
            p_val = it.get('price')
            price_f = float(p_val)
            m_val = it.get('mrp')
            mrp_f = float(m_val) if m_val is not None else None
            return {
                'product_id': pid,
                'name': it['name'],
                'price': price_f,
                'mrp': mrp_f,
                'rating': it.get('rating'),
                'review_count': it.get('review_count'),
                'product_url': url,
                'image_url': img,
                'in_stock': bool(it.get('in_stock', True))
            }

        parts = [p.strip() for p in txt.split('|') if p.strip()]
        # Ignore badges like '+5 More', 'Free Delivery', 'Delivery ₹70', etc.
        clean_parts = [p for p in parts if not re.match(r'^\+\d+\s*more', p, re.I) and not re.match(r'^(free\s*delivery|delivery|special\s*price|best\s*seller|trending|deals?|₹|\d+\s*reviews?)', p, re.I)]
        name = clean_parts[0] if clean_parts else (it.get('name') or (parts[0] if parts else 'Spice Nest Product'))

        if re.match(r'^\+\d+\s*more', str(name), re.I) or len(str(name)) < 3:
            if url:
                slug_match = re.search(r'meesho\.com/(.*?)/p/', url)
                if slug_match:
                    name = ' '.join(w.capitalize() for w in slug_match.group(1).split('-'))

        # Extract selling price & MRP
        prices = [float(x.replace(',', '')) for x in re.findall(r'₹\s*([\d,]+(?:\.\d+)?)', txt)]
        if not prices:
            return None
        selling_price = prices[0]
        mrp = prices[1] if len(prices) > 1 else None
        rating = None
        review_count = None
        for p in parts:
            if re.match(r'^\d\.\d$', p):
                try: rating = float(p)
                except Exception: pass
            m_rev = re.search(r'([\d,]+)\s*(?:Reviews|Ratings)', p, re.IGNORECASE)
            if m_rev:
                try: review_count = int(m_rev.group(1).replace(',', ''))
                except Exception: pass

        return {
            'product_id': pid,
            'name': name,
            'price': selling_price,
            'mrp': mrp,
            'rating': rating,
            'review_count': review_count,
            'product_url': url,
            'image_url': img,
            'in_stock': True
        }

    if any(not isinstance(it, dict) or not str(it.get("id") or it.get("product_id") or "").strip()
           for it in raw_data):
        return jsonify(status="ERROR", message="Missing product ID"), 400
    try:
        parsed_items = _parse_catalog_rows(raw_data, parse_item)
    except (ValueError, TypeError, OverflowError):
        return jsonify(status="ERROR", message="Invalid catalog number"), 400
    for item in parsed_items:
        item["product_id"] = str(item["product_id"]).strip()
        item["name"] = item["name"].strip()
    if complete and len({p["product_id"] for p in parsed_items}) != len(parsed_items):
        return jsonify(status="ERROR", message="Duplicate IDs in complete snapshot"), 400
    if not parsed_items:
        resp = jsonify({"status": "ERROR", "error": "No valid products found in JSON"})
        resp.headers["Access-Control-Allow-Origin"] = "*"
        return resp, 400

    now_iso = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    run_id = f"import_{dt.datetime.now().strftime('%Y%m%d_%H%M%S')}"
    price_drops_count = 0
    price_hikes_count = 0
    new_skus_count = 0

    from meesho_tracker.storage import TrackerStorage
    TrackerStorage(DB)
    with sqlite3.connect(DB) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()

        cur.execute("BEGIN IMMEDIATE")
        linked = {}
        for row in cur.execute("SELECT sku_id, url FROM links WHERE platform='Meesho'"):
            match = re.search(r"/p/([^/?#]+)", row["url"] or "")
            if match:
                linked.setdefault(match.group(1), []).append(row["sku_id"])
        existing = {r["product_id"]: dict(r) for r in cur.execute("SELECT * FROM meesho_public_catalog").fetchall()}

        for p in parsed_items:
            pid = str(p['product_id'])
            p_old = existing.get(pid)
            new_price = float(p['price'])
            prev_price = None

            if p_old:
                old_price = float(p_old.get('price') or new_price)
                if new_price != old_price:
                    prev_price = old_price
                    diff = round(abs(new_price - old_price), 1)
                    pct = round((diff / old_price) * 100, 1)
                    if new_price < old_price:
                        price_drops_count += 1
                    else:
                        price_hikes_count += 1
                    cur.execute("""
                        INSERT INTO meesho_changes (run_id, product_id, name, change_type, old_value, new_value, pct_change, detected_at)
                        VALUES (?, ?, ?, 'PRICE_CHANGE', ?, ?, ?, ?)
                    """, (run_id, pid, p['name'], old_price, new_price, pct, now_iso))
                else:
                    prev_price = p_old.get('prev_price') or old_price
            else:
                new_skus_count += 1
                cur.execute("""
                    INSERT INTO meesho_changes (run_id, product_id, name, change_type, old_value, new_value, pct_change, detected_at)
                    VALUES (?, ?, ?, 'NEW_PRODUCT', '0', ?, 0, ?)
                """, (run_id, pid, p['name'], new_price, now_iso))

            clean_slug = re.sub(r'[^a-zA-Z0-9]+', '-', p['name']).strip('-').lower()
            p_url = p.get('product_url') or f"https://www.meesho.com/{clean_slug}/p/{pid}?ms=2&source=Meri+Shop"

            cur.execute("""
                INSERT INTO meesho_public_catalog 
                (product_id, name, price, mrp, supplier_name, rating, review_count, in_stock, image_url, product_url, data_source, updated_at, prev_price)
                VALUES (?, ?, ?, ?, 'Spice Nest Impex Private Limited', ?, ?, 1, ?, ?, 'console_sync', ?, ?)
                ON CONFLICT(product_id) DO UPDATE SET
                    name=excluded.name,
                    prev_price=COALESCE(?, meesho_public_catalog.prev_price),
                    price=excluded.price,
                    mrp=excluded.mrp,
                    rating=excluded.rating,
                    review_count=excluded.review_count,
                    in_stock=excluded.in_stock,
                    image_url=excluded.image_url,
                    product_url=excluded.product_url,
                    data_source=excluded.data_source,
                    updated_at=excluded.updated_at
            """, (pid, p['name'], new_price, p['mrp'], p['rating'], p['review_count'], p.get('image_url', ''), p_url, now_iso, prev_price, prev_price))

            # Also keep meesho_catalog synchronized
            cur.execute("""
                INSERT INTO meesho_catalog (product_id, title, price, product_url, image_url, status, first_seen, last_seen)
                VALUES (?, ?, ?, ?, ?, 'ACTIVE', ?, ?)
                ON CONFLICT(product_id) DO UPDATE SET
                    title=excluded.title,
                    price=excluded.price,
                    product_url=excluded.product_url,
                    image_url=excluded.image_url,
                    status='ACTIVE', deactivated_at=NULL,
                    last_seen=excluded.last_seen
            """, (pid, p['name'], new_price, p_url, p.get('image_url', ''), now_iso, now_iso))

            cur.executemany(
                "INSERT INTO prices (ts, sku_id, platform, price, live, note) VALUES (?, ?, 'Meesho', ?, 1, 'In Stock')",
                [(now_iso, sku_id, new_price) for sku_id in linked.get(pid, [])],
            )

        record_prices(conn, "meesho", now_iso[:10], ((p["product_id"], p["price"]) for p in parsed_items))
        uploaded_pids = [str(p["product_id"]).strip() for p in parsed_items]
        if complete and uploaded_pids:
            placeholders = ",".join("?" for _ in uploaded_pids)
            cur.execute(
                f"UPDATE meesho_public_catalog SET in_stock = 0 WHERE supplier_name LIKE '%Spice Nest%' AND product_id NOT IN ({placeholders})",
                uploaded_pids,
            )
            cur.execute(
                f"UPDATE meesho_catalog SET status = 'DEACTIVATED', deactivated_at = COALESCE(deactivated_at, ?) WHERE product_id NOT IN ({placeholders})",
                [now_iso] + uploaded_pids,
            )
        import sku_cleaner
        sku_cleaner.process_listings_skus(
            conn, [(p["product_id"], p["name"]) for p in parsed_items], commit=False
        )
        conn.commit()
        current_catalog = conn.execute(
            "SELECT * FROM meesho_public_catalog WHERE in_stock=1 AND supplier_name LIKE '%Spice Nest%'"
        ).fetchall()

    try:
        csv_path = os.path.join(os.path.dirname(DB), "meesho_catalog.csv")
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["product_id", "name", "price", "mrp", "supplier_name", "rating", "review_count", "in_stock", "image_url", "product_url", "data_source"])
            for p in map(dict, current_catalog):
                w.writerow([p["product_id"], p["name"], p["price"], p["mrp"], "Spice Nest Impex Private Limited", p["rating"], p["review_count"], True, p.get("image_url", ""), p.get("product_url", ""), "console_sync"])
    except Exception:
        pass

    if "application/json" in request.headers.get("Accept", "") or request.is_json:
        resp = jsonify({
            "status": "SUCCESS",
            "message": f"Successfully synced {len(parsed_items)} products with 100% exact prices!",
            "total_items": len(parsed_items),
            "price_drops": price_drops_count,
            "price_hikes": price_hikes_count,
            "new_skus": new_skus_count
        })
        resp.headers["Access-Control-Allow-Origin"] = "*"
        return resp
    return redirect("/meesho-catalog")


# ===========================================================================
# Flipkart 1-Click Catalog & Exact Selling Price Importer
# ===========================================================================
@app.route("/api/flipkart/upload-json", methods=["POST", "OPTIONS"])
def api_flipkart_upload_json():
    """
    1-Click Flipkart Daily Catalog & Exact Price Importer:
    Accepts downloaded JSON from browser console, extracts exact selling price,
    MRP, ratings, reviews, and updates all Flipkart SKUs in Price Hub.
    """
    if request.method == "OPTIONS":
        resp = Response()
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Accept"
        return resp

    raw_data = None
    if "file" in request.files:
        f = request.files["file"]
        if f and f.filename:
            try:
                raw_data = json.loads(f.read().decode("utf-8-sig"))
            except Exception as e:
                resp = jsonify({"status": "ERROR", "error": f"Invalid JSON file: {e}"})
                resp.headers["Access-Control-Allow-Origin"] = "*"
                return resp, 400
    elif request.is_json:
        raw_data = request.get_json(silent=True)
    elif request.data:
        try:
            raw_data = json.loads(request.data.decode("utf-8"))
        except Exception:
            pass

    if isinstance(raw_data, dict):
        if "products" in raw_data and isinstance(raw_data["products"], list):
            raw_data = raw_data["products"]
        elif "catalog" in raw_data and isinstance(raw_data["catalog"], list):
            raw_data = raw_data["catalog"]
        elif "data" in raw_data and isinstance(raw_data["data"], list):
            raw_data = raw_data["data"]
        else:
            raw_data = [raw_data]

    if not raw_data or not isinstance(raw_data, list):
        resp = jsonify({"status": "ERROR", "error": "No valid products JSON array received"})
        resp.headers["Access-Control-Allow-Origin"] = "*"
        return resp, 400

    def parse_item(it):
        pid = it.get('id') or it.get('product_id') or it.get('fsn') or ''
        url = it.get('url') or it.get('product_url') or ''
        img = it.get('img') or it.get('image_url') or ''
        txt = it.get('text', '')
        name = it.get('name') or it.get('title') or ''

        if 'price' in it and name:
            try:
                p_val = float(str(it['price']).replace('₹', '').replace(',', '').strip())
            except Exception:
                return None
            try:
                mrp_val = float(str(it.get('mrp')).replace('₹', '').replace(',', '').strip())
            except Exception:
                mrp_val = None
            return {
                'product_id': pid or re.sub(r'[^a-zA-Z0-9]+', '', name)[:16],
                'name': name,
                'price': p_val,
                'mrp': mrp_val,
                'rating': it.get('rating'),
                'review_count': it.get('review_count'),
                'product_url': url,
                'image_url': img,
                'in_stock': bool(it.get('in_stock', True))
            }

        parts = [p.strip() for p in txt.split('|') if p.strip()]
        if not name:
            name = parts[0] if parts else 'Spice Nest Flipkart Product'

        prices = [float(x.replace(',', '')) for x in re.findall(r'₹\s*([\d,]+(?:\.\d+)?)', txt)]
        if not prices:
            return None
        selling_price = prices[0]
        mrp = prices[1] if len(prices) > 1 else None
        rating = None
        review_count = None
        for p in parts:
            if re.match(r'^\d\.\d$', p):
                try: rating = float(p)
                except Exception: pass
            m_rev = re.search(r'([\d,]+)\s*(?:Reviews|Ratings)', p, re.IGNORECASE)
            if m_rev:
                try: review_count = int(m_rev.group(1).replace(',', ''))
                except Exception: pass

        if not pid and url:
            m_pid = re.search(r'pid=([a-zA-Z0-9_-]+)', url) or re.search(r'/p/([a-zA-Z0-9_-]+)', url)
            if m_pid:
                pid = m_pid.group(1)
        if not pid:
            pid = re.sub(r'[^a-zA-Z0-9]+', '', name)[:16]

        return {
            'product_id': pid,
            'name': name,
            'price': selling_price,
            'mrp': mrp,
            'rating': rating,
            'review_count': review_count,
            'product_url': url,
            'image_url': img,
            'in_stock': True
        }

    try:
        parsed_items = _parse_catalog_rows(raw_data, parse_item)
    except (ValueError, TypeError, OverflowError):
        return jsonify(status="ERROR", message="Invalid catalog number"), 400
    if not parsed_items:
        resp = jsonify({"status": "ERROR", "error": "No valid products found in JSON"})
        resp.headers["Access-Control-Allow-Origin"] = "*"
        return resp, 400

    now_iso = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    with sqlite3.connect(DB) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()

        cur.execute("""
            CREATE TABLE IF NOT EXISTS flipkart_catalog (
                product_id TEXT PRIMARY KEY,
                name TEXT,
                price REAL,
                mrp REAL,
                rating REAL,
                review_count INT,
                in_stock INT,
                image_url TEXT,
                product_url TEXT,
                last_seen TEXT
            )
        """)

        fk_links = cur.execute("""
            SELECT l.sku_id, l.url, s.name as sku_name, s.grams 
            FROM links l 
            JOIN sku s ON l.sku_id = s.id 
            WHERE l.platform = 'Flipkart'
        """).fetchall()

        matched_count = 0

        for p in parsed_items:
            pid = str(p['product_id'])
            new_price = float(p['price'])
            p_name = p['name']
            p_url = p.get('product_url', '')

            cur.execute("""
                INSERT INTO flipkart_catalog (product_id, name, price, mrp, rating, review_count, in_stock, image_url, product_url, last_seen)
                VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                ON CONFLICT(product_id) DO UPDATE SET
                    name=excluded.name,
                    price=excluded.price,
                    mrp=excluded.mrp,
                    rating=excluded.rating,
                    review_count=excluded.review_count,
                    in_stock=excluded.in_stock,
                    image_url=excluded.image_url,
                    product_url=excluded.product_url,
                    last_seen=excluded.last_seen
            """, (pid, p_name, new_price, p['mrp'], p['rating'], p['review_count'], p.get('image_url', ''), p_url, now_iso))

            matched_sku_ids = set()
            if pid:
                for fl in fk_links:
                    if fl["url"] and pid in fl["url"]:
                        matched_sku_ids.add(fl["sku_id"])
            if p_url:
                for fl in fk_links:
                    if fl["url"] and (fl["url"] in p_url or p_url in fl["url"]):
                        matched_sku_ids.add(fl["sku_id"])

            if not matched_sku_ids:
                p_lower = p_name.lower()
                for fl in fk_links:
                    s_lower = fl["sku_name"].lower()
                    if "gochujang" in p_lower and "gochujang" in s_lower:
                        matched_sku_ids.add(fl["sku_id"])
                    elif "2x" in p_lower and "2x" in s_lower:
                        matched_sku_ids.add(fl["sku_id"])
                    elif "red" in p_lower and "red" in s_lower and "chili" in p_lower:
                        matched_sku_ids.add(fl["sku_id"])
                    elif "green" in p_lower and "green" in s_lower and "chilli" in p_lower:
                        matched_sku_ids.add(fl["sku_id"])
                    elif "ginger" in p_lower and "ginger" in s_lower:
                        matched_sku_ids.add(fl["sku_id"])
                    elif "garlic" in p_lower and "ginger" not in p_lower and "garlic" in s_lower and "ginger" not in s_lower:
                        matched_sku_ids.add(fl["sku_id"])
                    elif "jam" in p_lower and "jam" in s_lower:
                        if ("1kg" in p_lower or "1 kg" in p_lower or "1000" in p_lower) and ("1 kg" in s_lower or "1000" in s_lower):
                            matched_sku_ids.add(fl["sku_id"])
                        elif ("370" in p_lower or "370g" in p_lower) and "370" in s_lower:
                            matched_sku_ids.add(fl["sku_id"])

            pass # Do not modify prices table on Main Price Hub

        # Record daily snapshot & perform delta audit (Price Hikes/Drops, Out of Stock, Delisted)
        import flipkart_tracker
        diff_res = flipkart_tracker.record_flipkart_snapshot_and_diff(conn, parsed_items, now_iso)

        conn.commit()


    try:
        csv_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "flipkart_catalog.csv")
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["product_id", "name", "price", "mrp", "rating", "review_count", "in_stock", "image_url", "product_url"])
            for p in parsed_items:
                w.writerow([p["product_id"], p["name"], p["price"], p["mrp"], p["rating"], p["review_count"], True, p.get("image_url", ""), p.get("product_url", "")])
    except Exception:
        pass

    resp = jsonify({
        "status": "SUCCESS",
        "message": f"Flipkart ke {len(parsed_items)} products ka daily snapshot save ho gaya aur delta analysis complete!",
        "total_items": len(parsed_items),
        "snapshot_id": diff_res.get("snapshot_id"),
        "price_hikes": diff_res.get("price_hikes", 0),
        "price_drops": diff_res.get("price_drops", 0),
        "out_of_stock": diff_res.get("out_of_stock", 0),
        "delisted": diff_res.get("delisted", 0),
        "new_listings": diff_res.get("new_listings", 0)
    })
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp

# ===========================================================================
# Amazon 1-Click Catalog & Exact Selling Price Importer
# ===========================================================================
@app.route("/api/amazon/upload-json", methods=["POST", "OPTIONS"])
def api_amazon_upload_json():
    """
    1-Click Amazon Daily Catalog & Exact Price Importer:
    Accepts downloaded JSON from browser console, extracts exact selling price,
    MRP, ratings, reviews, ASIN, and updates all Amazon SKUs in Price Hub.
    """
    if request.method == "OPTIONS":
        resp = Response()
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Accept"
        return resp

    raw_data = None
    if "file" in request.files:
        f = request.files["file"]
        if f and f.filename:
            try:
                raw_data = json.loads(f.read().decode("utf-8-sig"))
            except Exception as e:
                resp = jsonify({"status": "ERROR", "error": f"Invalid JSON file: {e}"})
                resp.headers["Access-Control-Allow-Origin"] = "*"
                return resp, 400
    elif request.is_json:
        raw_data = request.get_json(silent=True)
    elif request.data:
        try:
            raw_data = json.loads(request.data.decode("utf-8"))
        except Exception:
            pass

    if isinstance(raw_data, dict):
        if "products" in raw_data and isinstance(raw_data["products"], list):
            raw_data = raw_data["products"]
        elif "catalog" in raw_data and isinstance(raw_data["catalog"], list):
            raw_data = raw_data["catalog"]
        elif "data" in raw_data and isinstance(raw_data["data"], list):
            raw_data = raw_data["data"]
        else:
            raw_data = [raw_data]

    if not raw_data or not isinstance(raw_data, list):
        resp = jsonify({"status": "ERROR", "error": "No valid products JSON array received"})
        resp.headers["Access-Control-Allow-Origin"] = "*"
        return resp, 400

    def parse_amazon_item(it):
        asin = it.get('asin') or it.get('id') or it.get('product_id') or ''
        url = it.get('url') or it.get('product_url') or ''
        img = it.get('img') or it.get('image_url') or ''
        txt = it.get('text', '')
        name = it.get('name') or it.get('title') or ''

        if 'price' in it and name and it['price'] is not None:
            try:
                p_val = float(str(it['price']).replace('₹', '').replace(',', '').strip())
            except Exception:
                return None
            try:
                mrp_val = float(str(it.get('mrp')).replace('₹', '').replace(',', '').strip())
            except Exception:
                mrp_val = None
            return {
                'product_id': asin or re.sub(r'[^a-zA-Z0-9]+', '', name)[:16],
                'name': name,
                'price': p_val,
                'mrp': mrp_val,
                'rating': it.get('rating'),
                'review_count': it.get('review_count'),
                'product_url': url,
                'image_url': img,
                'in_stock': bool(it.get('in_stock', True))
            }

        parts = [p.strip() for p in txt.split('|') if p.strip()]
        if not name:
            name = parts[0] if parts else 'Spice Nest Amazon Product'

        prices = [float(x.replace(',', '')) for x in re.findall(r'₹\s*([\d,]+(?:\.\d+)?)', txt)]
        if not prices:
            return None
        selling_price = prices[0]
        mrp = prices[1] if len(prices) > 1 else None
        rating = None
        review_count = None
        for p in parts:
            if re.match(r'^\d\.\d$', p):
                try: rating = float(p)
                except Exception: pass
            m_rev = re.search(r'([\d,]+)\s*(?:Reviews|Ratings)', p, re.IGNORECASE)
            if m_rev:
                try: review_count = int(m_rev.group(1).replace(',', ''))
                except Exception: pass

        if not asin and url:
            m_asin = re.search(r'/dp/([a-zA-Z0-9]{10})', url) or re.search(r'/gp/product/([a-zA-Z0-9]{10})', url)
            if m_asin:
                asin = m_asin.group(1)
        if not asin:
            asin = re.sub(r'[^a-zA-Z0-9]+', '', name)[:16]

        return {
            'product_id': asin,
            'name': name,
            'price': selling_price,
            'mrp': mrp,
            'rating': rating,
            'review_count': review_count,
            'product_url': url,
            'image_url': img,
            'in_stock': True
        }

    try:
        parsed_items = _parse_catalog_rows(raw_data, parse_amazon_item)
    except (ValueError, TypeError, OverflowError):
        return jsonify(status="ERROR", message="Invalid catalog number"), 400
    if not parsed_items:
        resp = jsonify({"status": "ERROR", "error": "No valid products found in JSON"})
        resp.headers["Access-Control-Allow-Origin"] = "*"
        return resp, 400

    now_iso = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    with sqlite3.connect(DB) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()

        cur.execute("""
            CREATE TABLE IF NOT EXISTS amazon_catalog (
                product_id TEXT PRIMARY KEY,
                name TEXT,
                price REAL,
                mrp REAL,
                rating REAL,
                review_count INT,
                in_stock INT,
                image_url TEXT,
                product_url TEXT,
                last_seen TEXT
            )
        """)

        amz_links = cur.execute("""
            SELECT l.sku_id, l.url, s.name as sku_name, s.grams 
            FROM links l 
            JOIN sku s ON l.sku_id = s.id 
            WHERE l.platform = 'Amazon'
        """).fetchall()

        matched_count = 0

        for p in parsed_items:
            pid = str(p['product_id'])
            new_price = float(p['price'])
            p_name = p['name']
            p_url = p.get('product_url', '')

            cur.execute("""
                INSERT INTO amazon_catalog (product_id, name, price, mrp, rating, review_count, in_stock, image_url, product_url, last_seen)
                VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                ON CONFLICT(product_id) DO UPDATE SET
                    name=excluded.name,
                    price=excluded.price,
                    mrp=excluded.mrp,
                    rating=excluded.rating,
                    review_count=excluded.review_count,
                    in_stock=excluded.in_stock,
                    image_url=excluded.image_url,
                    product_url=excluded.product_url,
                    last_seen=excluded.last_seen
            """, (pid, p_name, new_price, p['mrp'], p['rating'], p['review_count'], p.get('image_url', ''), p_url, now_iso))

            matched_sku_ids = set()
            if pid:
                for al in amz_links:
                    if al["url"] and pid in al["url"]:
                        matched_sku_ids.add(al["sku_id"])
            if p_url:
                for al in amz_links:
                    if al["url"] and (al["url"] in p_url or p_url in al["url"]):
                        matched_sku_ids.add(al["sku_id"])

            if not matched_sku_ids:
                p_lower = p_name.lower()
                for al in amz_links:
                    s_lower = al["sku_name"].lower()
                    if "gochujang" in p_lower and "gochujang" in s_lower:
                        matched_sku_ids.add(al["sku_id"])
                    elif "2x" in p_lower and "2x" in s_lower:
                        matched_sku_ids.add(al["sku_id"])
                    elif "red" in p_lower and "red" in s_lower and ("chili" in p_lower or "chilli" in p_lower):
                        matched_sku_ids.add(al["sku_id"])
                    elif "green" in p_lower and "green" in s_lower and "chilli" in p_lower:
                        matched_sku_ids.add(al["sku_id"])
                    elif "ginger" in p_lower and "ginger" in s_lower:
                        matched_sku_ids.add(al["sku_id"])
                    elif "garlic" in p_lower and "ginger" not in p_lower and "garlic" in s_lower and "ginger" not in s_lower:
                        matched_sku_ids.add(al["sku_id"])
                    elif "jam" in p_lower and "jam" in s_lower:
                        if ("1kg" in p_lower or "1 kg" in p_lower or "1000" in p_lower) and ("1 kg" in s_lower or "1000" in s_lower):
                            matched_sku_ids.add(al["sku_id"])
                        elif ("370" in p_lower or "370g" in p_lower) and "370" in s_lower:
                            matched_sku_ids.add(al["sku_id"])

            pass # Do not modify prices table on Main Price Hub

        _record_amazon_snapshot_and_diff(conn, parsed_items, now_iso)
        conn.commit()


    try:
        csv_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "amazon_catalog.csv")
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["product_id", "name", "price", "mrp", "rating", "review_count", "in_stock", "image_url", "product_url"])
            for p in parsed_items:
                w.writerow([p["product_id"], p["name"], p["price"], p["mrp"], p["rating"], p["review_count"], True, p.get("image_url", ""), p.get("product_url", "")])
    except Exception:
        pass

    resp = jsonify({
        "status": "SUCCESS",
        "message": f"Successfully synced {len(parsed_items)} Amazon products ({matched_count} Price Hub SKUs updated)!",
        "total_items": len(parsed_items),
        "matched_skus": matched_count
    })
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp


# ===========================================================================
# JioMart 1-Click Catalog & Exact Selling Price Importer
# ===========================================================================
@app.route("/api/jiomart/upload-json", methods=["POST", "OPTIONS"])
def api_jiomart_upload_json():
    from jiomart_catalog import CatalogValidationError, init_catalog, parse_catalog, save_catalog

    if request.method == "OPTIONS":
        return Response(status=204)
    try:
        upload = request.files.get("file")
        data = json.load(upload) if upload is not None else json.loads(request.get_data())
        rows = parse_catalog(data)
    except CatalogValidationError as exc:
        return jsonify(status="ERROR", message=str(exc), issues=exc.issues), 400
    except (ValueError, UnicodeError, RecursionError) as exc:
        return jsonify(status="ERROR", message=str(exc)), 400

    if request.args.get("validate") == "1":
        return jsonify(status="SUCCESS", total_items=len(rows))

    with sqlite3.connect(DB) as conn:
        conn.execute("BEGIN IMMEDIATE")
        init_catalog(conn)
        summary = save_catalog(conn, rows)
    return jsonify(status="SUCCESS", total_items=len(rows),
                   matched_skus=len(rows) - summary["pending_mapping"], sku_summary=summary)


@app.get("/jiomart-catalog")
def jiomart_catalog_page():
    from jiomart_catalog import read_catalog

    with sqlite3.connect(DB) as conn:
        conn.row_factory = sqlite3.Row
        products = read_catalog(conn)
    return render_template("jiomart_dashboard.html", products=products)


@app.post("/api/jiomart/sku-map/resolve")
def resolve_jiomart_sku():
    from jiomart_catalog import init_catalog

    product_id = request.form.get("product_id", "").strip()
    clean_sku = request.form.get("clean_sku", "").strip()
    if not clean_sku or clean_sku.upper().startswith("UNKNOWN:") or len(clean_sku) > 300:
        return jsonify(status="ERROR", message="Enter a valid Clean SKU"), 400
    with sqlite3.connect(DB) as conn:
        conn.execute("BEGIN IMMEDIATE")
        init_catalog(conn)
        if not conn.execute("SELECT 1 FROM jiomart_catalog WHERE product_id=?", (product_id,)).fetchone():
            return jsonify(status="ERROR", message="Product not found"), 404
        conn.execute("""
            INSERT INTO jiomart_sku_map VALUES (?,?)
            ON CONFLICT(product_id) DO UPDATE SET clean_sku=excluded.clean_sku
        """, (product_id, clean_sku))
    return redirect(url_for("jiomart_catalog_page"), code=303)


# ===========================================================================
# Meesho Buyer-Side Monitor & 24h Scheduler Endpoints
# ===========================================================================


# ===========================================================================
# Catalog Reset / Clear Endpoints (Flipkart, Meesho, Amazon, JioMart)
# ===========================================================================
@app.route("/api/flipkart/clear-catalog", methods=["POST", "OPTIONS"])
def api_flipkart_clear_catalog():
    if request.method == "OPTIONS":
        resp = Response()
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        return resp
    with sqlite3.connect(DB) as conn:
        conn.execute("DELETE FROM flipkart_catalog")
        conn.execute("DELETE FROM flipkart_changes")
        conn.execute("DELETE FROM flipkart_snapshots")
        conn.commit()
    csv_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "flipkart_catalog.csv")
    if os.path.exists(csv_path):
        try: os.remove(csv_path)
        except Exception: pass
    resp = jsonify({"status": "SUCCESS", "message": "Flipkart catalog cleared successfully!"})
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp

@app.route("/api/meesho/clear-catalog", methods=["POST", "OPTIONS"])
def api_meesho_clear_catalog():
    if request.method == "OPTIONS":
        resp = Response()
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        return resp
    with sqlite3.connect(DB) as conn:
        conn.execute("DELETE FROM meesho_catalog")
        conn.commit()
    csv_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "meesho_catalog.csv")
    if os.path.exists(csv_path):
        try: os.remove(csv_path)
        except Exception: pass
    resp = jsonify({"status": "SUCCESS", "message": "Meesho catalog cleared successfully!"})
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp

@app.route("/api/amazon/clear-catalog", methods=["POST", "OPTIONS"])
def api_amazon_clear_catalog():
    if request.method == "OPTIONS":
        resp = Response()
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        return resp
    with sqlite3.connect(DB) as conn:
        conn.execute("DELETE FROM amazon_catalog")
        conn.commit()
    csv_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "amazon_catalog.csv")
    if os.path.exists(csv_path):
        try: os.remove(csv_path)
        except Exception: pass
    resp = jsonify({"status": "SUCCESS", "message": "Amazon catalog cleared successfully!"})
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp

@app.route("/api/jiomart/clear-catalog", methods=["POST", "OPTIONS"])
def api_jiomart_clear_catalog():
    if request.method == "OPTIONS":
        resp = Response()
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        return resp
    with sqlite3.connect(DB) as conn:
        from jiomart_catalog import init_catalog
        init_catalog(conn)
        conn.execute("DELETE FROM jiomart_catalog")
        conn.execute("DELETE FROM jiomart_price_history")
        conn.execute("DELETE FROM jiomart_sku_map")
        conn.commit()
    csv_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "jiomart_catalog.csv")
    if os.path.exists(csv_path):
        try: os.remove(csv_path)
        except Exception: pass
    resp = jsonify({"status": "SUCCESS", "message": "JioMart catalog cleared successfully!"})
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp

@app.post("/api/buyer-monitor/search-candidates")
def api_buyer_monitor_search_candidates():
    """Searches Meesho for candidate listings matching buyer criteria using Playwright."""
    import meesho_buyer_monitor
    payload = request.get_json(silent=True) or request.form.to_dict()
    name = payload.get("name", "").strip()
    if not name:
        return jsonify({"status": "FAILED", "message": "Product name is required"}), 400
    
    seller_name = payload.get("seller_name", "").strip() or None
    variant = payload.get("variant", "").strip() or None
    try:
        pack_qty = int(payload.get("pack_qty", 1))
    except (ValueError, TypeError):
        pack_qty = 1
    product_code = payload.get("product_code", "").strip() or None
    product_url = payload.get("product_url", "").strip() or None

    res = meesho_buyer_monitor.search_meesho_candidates(
        name=name,
        seller_name=seller_name,
        variant=variant,
        pack_qty=pack_qty,
        product_code=product_code,
        product_url=product_url,
        headless=True
    )
    return jsonify(res)


@app.post("/api/buyer-monitor/confirm-product")
def api_buyer_monitor_confirm_product():
    """Saves candidate confirmation once and triggers initial verified observation."""
    import meesho_buyer_monitor
    payload = request.get_json(silent=True) or request.form.to_dict()
    name = payload.get("name", "").strip()
    if not name:
        return jsonify({"status": "FAILED", "message": "Product name is required"}), 400

    seller_name = payload.get("seller_name", "").strip() or None
    variant = payload.get("variant", "").strip() or None
    try:
        pack_qty = int(payload.get("pack_qty", 1))
    except (ValueError, TypeError):
        pack_qty = 1
    product_code = payload.get("product_code", "").strip() or None
    try:
        target_price = float(payload.get("target_price")) if payload.get("target_price") else None
    except (ValueError, TypeError):
        target_price = None
    delivery_pin = payload.get("delivery_pin", "110001").strip() or "110001"

    confirmed_product_id = payload.get("confirmed_product_id", "").strip()
    confirmed_url = payload.get("confirmed_url", "").strip()
    confirmed_title = payload.get("confirmed_title", "").strip() or name
    confirmed_seller = payload.get("confirmed_seller", "").strip() or seller_name
    confirmed_variant = payload.get("confirmed_variant", "").strip() or variant
    confirmed_image_url = payload.get("confirmed_image_url", "").strip()

    pid = meesho_buyer_monitor.add_monitored_product(
        db_path=DB,
        name=name,
        seller_name=seller_name,
        variant=variant,
        pack_qty=pack_qty,
        product_code=product_code,
        target_price=target_price,
        delivery_pin=delivery_pin,
        direct_url=confirmed_url
    )

    if confirmed_url and confirmed_product_id:
        meesho_buyer_monitor.confirm_product_match(
            db_path=DB,
            product_id=pid,
            confirmed_product_id=confirmed_product_id,
            confirmed_url=confirmed_url,
            confirmed_title=confirmed_title,
            confirmed_seller=confirmed_seller,
            confirmed_variant=confirmed_variant,
            confirmed_image_url=confirmed_image_url
        )
        # Perform initial verified price collection
        try:
            meesho_buyer_monitor.trigger_manual_check(DB, pid)
        except Exception as check_ex:
            print(f"[Initial Check Note]: {check_ex}")

    return jsonify({
        "status": "SUCCESS",
        "product_id": pid,
        "message": "Product confirmed and 24-hour monitoring enabled."
    })


@app.get("/api/buyer-monitor/products")
def api_buyer_monitor_products():
    """Returns all monitored products with calculated price changes and target diffs."""
    import meesho_buyer_monitor
    prods = meesho_buyer_monitor.get_monitored_products(DB)
    return jsonify(prods)


@app.post("/api/buyer-monitor/product/<int:pid>/toggle")
def api_buyer_monitor_toggle_product(pid):
    """Enables or pauses monitoring for a product."""
    import meesho_buyer_monitor
    payload = request.get_json(silent=True) or request.form.to_dict()
    is_active = bool(int(payload.get("is_active", 1)))
    res = meesho_buyer_monitor.toggle_product_monitoring(DB, pid, is_active)
    return jsonify({"status": "SUCCESS" if res else "FAILED", "is_active": is_active})


@app.post("/api/buyer-monitor/product/<int:pid>/check-now")
def api_buyer_monitor_check_now(pid):
    """Triggers an on-demand manual check for a single product."""
    import meesho_buyer_monitor
    res = meesho_buyer_monitor.trigger_manual_check(DB, pid)
    return jsonify(res)


@app.get("/api/buyer-monitor/product/<int:pid>/history")
def api_buyer_monitor_product_history(pid):
    """Returns price observations history for a monitored product."""
    import meesho_buyer_monitor
    history = meesho_buyer_monitor.get_product_observations_history(DB, pid, limit=100)
    return jsonify({"status": "SUCCESS", "history": history, "count": len(history)})


@app.post("/api/buyer-monitor/product/<int:pid>/delete")
def api_buyer_monitor_delete_product(pid):
    """Deletes monitored product and its observations."""
    import meesho_buyer_monitor
    res = meesho_buyer_monitor.delete_monitored_product(DB, pid)
    return jsonify({"status": "SUCCESS" if res else "FAILED"})


@app.get("/api/buyer-monitor/scheduler-status")
def api_buyer_monitor_scheduler_status():
    """Returns persistent 24h scheduler state in Asia/Kolkata timezone."""
    import meesho_buyer_monitor
    status = meesho_buyer_monitor.get_scheduler_status(DB)
    return jsonify(status)


@app.post("/api/buyer-monitor/run-cycle")
def api_buyer_monitor_run_cycle():
    """Triggers a manual monitoring cycle across all active verified products."""
    import meesho_buyer_monitor
    res = meesho_buyer_monitor.run_monitoring_cycle(DB, check_type="manual")
    return jsonify(res)


@app.get("/api/buyer-monitor/export-csv")
def api_buyer_monitor_export_csv():
    """Downloads clean CSV export of all monitored products."""
    import meesho_buyer_monitor
    csv_data = meesho_buyer_monitor.export_buyer_monitor_csv(DB)
    now_ts = meesho_buyer_monitor.get_now_ist_str().replace(":", "-").replace(" ", "_")
    return Response(
        csv_data,
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=meesho_buyer_monitor_{now_ts}.csv"}
    )


@app.get("/api/buyer-monitor/product/<int:pid>/export-history-csv")
def api_buyer_monitor_export_history_csv(pid):
    """Downloads observation audit history CSV for a single product."""
    import meesho_buyer_monitor
    csv_data = meesho_buyer_monitor.export_observations_history_csv(DB, pid)
    now_ts = meesho_buyer_monitor.get_now_ist_str().replace(":", "-").replace(" ", "_")
    return Response(
        csv_data,
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=product_{pid}_history_{now_ts}.csv"}
    )


PAGE = """<!doctype html>
<html lang="hi">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Spice Nest Hub - Multi-Platform Price Monitor & Competitor Spy Engine</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&display=swap" rel="stylesheet">
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js"></script>
  <style>
    :root {
      --bg: #0a0f1d;
      --card-bg: #111827;
      --card-border: #1f2937;
      --card-hover: #1e293b;
      --border: #24324f;
      --text: #f9fafb;
      --text-muted: #9ca3af;
      --primary: #10b981;
      --primary-hover: #059669;
      --accent-blue: #3b82f6;
      --accent-purple: #8b5cf6;
      --accent-pink: #ec4899;
      --flipkart: #2874f0;
      --amazon: #ff9900;
      --danger: #ef4444;
      --danger-bg: #451215;
      --badge-live: #064e3b;
      --badge-live-txt: #34d399;
      --badge-off: #4c1d24;
      --badge-off-txt: #f87171;
    }

    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      font-family: 'Plus Jakarta Sans', system-ui, -apple-system, sans-serif;
      background-color: var(--bg);
      color: var(--text);
      line-height: 1.5;
      padding: 24px;
      max-width: 1400px;
      margin: 0 auto;
    }

    /* Header */
    header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 16px;
      padding-bottom: 20px;
      border-bottom: 1px solid var(--border);
      margin-bottom: 20px;
    }
    .brand {
      display: flex;
      align-items: center;
      gap: 14px;
    }
    .brand-icon {
      width: 46px;
      height: 46px;
      border-radius: 12px;
      background: linear-gradient(135deg, #10b981, #06b6d4);
      display: flex;
      align-items: center;
      justify-content: center;
      font-size: 24px;
      box-shadow: 0 4px 18px rgba(16, 185, 129, 0.4);
    }
    h1 {
      font-size: 24px;
      font-weight: 800;
      letter-spacing: -0.02em;
    }
    .subtitle {
      font-size: 13px;
      color: var(--text-muted);
    }

    /* Security Status Banner */
    .security-banner {
      background: linear-gradient(90deg, rgba(16, 185, 129, 0.12), rgba(59, 130, 246, 0.1));
      border: 1px solid rgba(16, 185, 129, 0.3);
      border-radius: 10px;
      padding: 12px 18px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 12px;
      margin-bottom: 24px;
      font-size: 13px;
    }
    .sec-badge {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      background: rgba(16, 185, 129, 0.2);
      color: #34d399;
      padding: 4px 10px;
      border-radius: 20px;
      font-weight: 600;
      font-size: 12px;
    }

    /* Cards */
    .card {
      background: var(--card-bg);
      border: 1px solid var(--card-border);
      border-radius: 14px;
      padding: 22px;
      margin-bottom: 24px;
      box-shadow: 0 4px 20px rgba(0,0,0,0.3);
    }
    .card-title {
      font-size: 17px;
      font-weight: 700;
      margin-bottom: 14px;
      display: flex;
      align-items: center;
      justify-content: space-between;
    }

    /* Buttons */
    button, .btn {
      font-family: inherit;
      font-size: 13px;
      font-weight: 600;
      padding: 9px 18px;
      border-radius: 8px;
      border: 1px solid transparent;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 6px;
      transition: all 0.2s ease;
      text-decoration: none;
      color: var(--text);
      background: #1f2937;
    }
    button:hover, .btn:hover { background: #374151; }
    button.primary, .btn.primary {
      background: var(--primary);
      color: #042f2e;
    }
    button.primary:hover, .btn.primary:hover {
      background: var(--primary-hover);
      box-shadow: 0 0 16px rgba(16, 185, 129, 0.4);
    }
    button.accent, .btn.accent {
      background: linear-gradient(135deg, #3b82f6, #8b5cf6);
      color: #fff;
    }
    button.accent:hover, .btn.accent:hover {
      box-shadow: 0 0 18px rgba(99, 102, 241, 0.45);
    }
    button.danger, .btn.danger {
      background: #2c1a1d;
      color: #f87171;
      border-color: #551d24;
    }
    button.danger:hover { background: var(--danger-bg); color: #ff9999; }
    button.sm, .btn.sm { padding: 5px 10px; font-size: 12px; border-radius: 6px; }

    /* Inputs */
    input, select {
      font-family: inherit;
      font-size: 13px;
      padding: 10px 14px;
      border: 1px solid var(--border);
      border-radius: 8px;
      background: #0b1324;
      color: var(--text);
      outline: none;
      transition: border-color 0.2s;
    }
    input:focus, select:focus {
      border-color: var(--primary);
      box-shadow: 0 0 0 2px rgba(16, 185, 129, 0.2);
    }

    /* Spy Scanner Grid */
    .spy-grid {
      display: grid;
      grid-template-columns: 2.5fr 1.5fr auto;
      gap: 12px;
      align-items: center;
      margin-bottom: 16px;
    }
    @media(max-width: 850px) {
      .spy-grid { grid-template-columns: 1fr; }
    }

    /* Battle Card (Competitor vs Spice Nest) */
    .battle-card {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 16px;
      background: #0c1222;
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 18px;
      margin: 18px 0;
    }
    @media(max-width: 768px) {
      .battle-card { grid-template-columns: 1fr; }
    }
    .battle-side {
      padding: 14px;
      border-radius: 10px;
      background: #111827;
      border: 1px solid #1f2937;
    }
    .side-title {
      font-size: 12px;
      text-transform: uppercase;
      letter-spacing: 0.05em;
      font-weight: 700;
      margin-bottom: 8px;
    }
    .side-comp { border-left: 4px solid #ef4444; }
    .side-mine { border-left: 4px solid #10b981; }

    /* Strategy Advice Cards */
    .advice-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(280px, 1fr));
      gap: 14px;
      margin: 18px 0;
    }
    .advice-card {
      background: #0f172a;
      border: 1px solid #1e293b;
      border-radius: 10px;
      padding: 16px;
      position: relative;
    }
    .advice-badge {
      display: inline-block;
      font-size: 11px;
      font-weight: 700;
      padding: 3px 8px;
      border-radius: 6px;
      margin-bottom: 8px;
    }
    .advice-title {
      font-size: 14px;
      font-weight: 600;
      margin-bottom: 6px;
      color: #f3f4f6;
    }
    .advice-action {
      font-size: 13px;
      color: #94a3b8;
      line-height: 1.45;
    }

    /* Search Bar & Tabs */
    .sku-search-bar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 14px;
      flex-wrap: wrap;
    }
    .search-input-wrap {
      position: relative;
      flex: 1;
      min-width: 260px;
      max-width: 480px;
    }
    .search-input-wrap input {
      width: 100%;
      box-sizing: border-box;
      padding: 9px 36px 9px 38px;
      background: #0b1324;
      border: 1px solid var(--border);
      border-radius: 8px;
      color: var(--text);
      font-size: 13px;
      font-weight: 500;
      outline: none;
      transition: all 0.2s ease;
    }
    .search-input-wrap input:focus {
      border-color: var(--accent-blue);
      box-shadow: 0 0 0 3px rgba(59, 130, 246, 0.2);
      background: #0d172e;
    }
    .search-input-wrap input::placeholder {
      color: #64748b;
    }
    .search-icon-inside {
      position: absolute;
      left: 12px;
      top: 50%;
      transform: translateY(-50%);
      font-size: 14px;
      color: var(--text-muted);
      pointer-events: none;
    }
    .search-clear-btn {
      display: none;
      position: absolute;
      right: 10px;
      top: 50%;
      transform: translateY(-50%);
      background: rgba(255, 255, 255, 0.08);
      border: none;
      color: var(--text-muted);
      cursor: pointer;
      font-size: 11px;
      width: 20px;
      height: 20px;
      border-radius: 50%;
      line-height: 20px;
      text-align: center;
      padding: 0;
    }
    .search-clear-btn:hover {
      background: rgba(255, 255, 255, 0.2);
      color: var(--text);
    }
    .search-stats-badge {
      font-size: 12px;
      color: var(--text-muted);
      font-weight: 600;
      background: #0b1324;
      padding: 6px 12px;
      border-radius: 6px;
      border: 1px solid var(--border);
      display: inline-flex;
      align-items: center;
      gap: 6px;
    }

    /* Tabs */
    .filter-bar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      flex-wrap: wrap;
      margin-bottom: 16px;
    }
    .tabs {
      display: flex;
      gap: 6px;
      background: #0b1324;
      padding: 4px;
      border-radius: 8px;
      border: 1px solid var(--border);
    }
    .tab-btn {
      background: transparent;
      border: none;
      padding: 6px 14px;
      border-radius: 6px;
      font-size: 12px;
      color: var(--text-muted);
    }
    .tab-btn:hover { color: var(--text); background: #19243d; }
    .tab-btn.active { background: var(--accent-blue); color: #fff; }

    /* Tables */
    .table-container {
      overflow-x: auto;
      border-radius: 10px;
      border: 1px solid var(--border);
    }
    table { width: 100%; border-collapse: collapse; font-size: 13px; }
    th {
      background: #0c1427;
      padding: 12px 14px;
      font-weight: 600;
      color: var(--text-muted);
      border-bottom: 1px solid var(--border);
      text-transform: uppercase;
      font-size: 11px;
      letter-spacing: 0.04em;
    }
    td {
      padding: 14px;
      border-bottom: 1px solid var(--border);
      vertical-align: top;
      background: var(--card-bg);
    }
    tr:hover td { background: var(--card-hover); }
    tr.mismatch td:first-child { border-left: 4px solid var(--danger); }

    .sku-title { font-weight: 600; color: #fff; font-size: 14px; margin-bottom: 3px; }
    .sku-grams {
      display: inline-block;
      padding: 2px 8px;
      border-radius: 4px;
      background: #1e293b;
      color: var(--text-muted);
      font-size: 11px;
      font-weight: 600;
    }
    .price-tag { font-size: 15px; font-weight: 700; color: #fff; }
    .unit-price { font-size: 11px; color: var(--text-muted); margin-top: 1px; }
    .badge {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      padding: 2px 7px;
      border-radius: 12px;
      font-size: 11px;
      font-weight: 600;
      margin-top: 4px;
    }
    .badge-live { background: var(--badge-live); color: var(--badge-live-txt); }
    .badge-off { background: var(--badge-off); color: var(--badge-off-txt); }
    .badge-none { color: var(--text-muted); font-style: italic; }
    .portal-link {
      color: #60a5fa;
      font-size: 11px;
      text-decoration: none;
      display: inline-flex;
      align-items: center;
      gap: 2px;
      margin-top: 4px;
    }
    .portal-link:hover { text-decoration: underline; }
    .mismatch-badge {
      display: inline-block;
      margin-top: 4px;
      padding: 2px 6px;
      border-radius: 4px;
      background: var(--danger-bg);
      color: var(--danger);
      font-size: 11px;
      font-weight: 600;
    }
    .row-actions { display: flex; gap: 6px; align-items: center; }

    /* Form styling */
    .form-grid {
      display: grid;
      grid-template-columns: 2fr 1fr;
      gap: 12px;
      margin-bottom: 12px;
    }
    .platform-links-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
      gap: 10px;
      margin-bottom: 16px;
    }
    .input-group { display: flex; flex-direction: column; gap: 4px; }
    .input-label {
      font-size: 12px;
      font-weight: 500;
      color: var(--text-muted);
      display: flex;
      align-items: center;
      gap: 6px;
    }
    .auto-hint {
      font-size: 12px;
      color: var(--primary);
      background: rgba(16, 185, 129, 0.1);
      padding: 6px 12px;
      border-radius: 6px;
      margin-bottom: 12px;
      display: none;
    }
    .tag-flipkart { color: #5aa1ff; }
    .tag-amazon { color: #fba42b; }
    .tag-meesho { color: #ff68b5; }
    .tag-blinkit { color: #fbd658; }
    .tag-jiomart { color: #32d0ff; }
    .tag-shopsy { color: #c084fc; }
  </style>
  <link rel="stylesheet" href="/static/css/spicenest-pro.css">
  <link rel="stylesheet" href="/static/css/hub-nav.css">
</head>
<body>
  {% include "_compare_nav.html" %}

  <!-- Header -->
  <header>
    <div class="brand">
      <div class="brand-icon">🌶️</div>
      <div>
        <h1>Spice Nest Hub</h1>
        <div class="subtitle">Multi-Platform Price Monitoring & Competitor Intelligence Engine</div>
      </div>
    </div>
    <div style="display:flex; gap:10px; align-items:center; flex-wrap:wrap;">
      <a href="/clv" class="btn accent" style="padding: 8px 16px; font-weight: 700; text-decoration: none;">
        📈 Customer CLV
      </a>
      <a href="/monitor" class="btn" style="background: #0ea5e9; color: #fff; padding: 8px 16px; font-weight: 700; text-decoration: none;">
        🩺 Bot Monitor
      </a>
      {% if is_admin %}
      <form method="post" action="/check" style="display:inline">
        <button class="primary" {% if state.running %}disabled{% endif %}>
          {% if state.running %}⏳ Running Scan...{% else %}🔄 Scan All Now (Manual){% endif %}
        </button>
      </form>
      <form method="post" action="/api/sync_to_github" style="display:inline">
        <button type="submit" class="btn" style="background: #0284c7; color: #fff; border: 1px solid #38bdf8; padding: 8px 16px; font-weight: 700; border-radius: 8px; cursor: pointer;" title="Push latest updates to GitHub Pages">
          🚀 Sync To GitHub
        </button>
      </form>
      {% endif %}
    </div>
  </header>

  {% if request.args.get('msg') == 'synced' %}
  <div style="background: rgba(16, 185, 129, 0.2); border: 1px solid #10b981; color: #6ee7b7; padding: 12px 18px; border-radius: 8px; margin-bottom: 20px; font-weight: 600;">
    ✅ GitHub Pages Sync shuru ho gaya hai! Background me export & push ho raha hai (30 seconds me live link update ho jayegi).
  </div>
  {% endif %}

  <!-- Anti-Bot Security & Random 24h Scheduler Banner -->
  <div class="security-banner">
    <div>
      <span class="sec-badge">🛡️ Stealth Anti-Bot Mode Active</span>
      <span style="margin-left: 10px; color: #e2e8f0;">
        <b>Last Run:</b> {{ state.last }} &nbsp;|&nbsp; 
        <b>Next Randomized Auto-Check:</b> {{ state.next }}
      </span>
      <div style="font-size: 12px; color: var(--text-muted); margin-top: 3px;">
        Automated checks run on a randomized 24-hour schedule with 3–8s human jitter delays to prevent portal rate-limiting.
      </div>
    </div>
    <div style="font-size: 12px; color: #94a3b8;">
      Price gap alert: <b>&gt; {{ pct }}%</b>
    </div>
  </div>

{% if is_admin %}
  <!-- SECTION: 🔍 Competitor Live Spy & Action Advice Card -->
  <div class="card" style="border: 1px solid rgba(139, 92, 246, 0.35); background: linear-gradient(180deg, #131b2e 0%, #111827 100%);">
    <div class="card-title">
      <span style="display:flex; align-items:center; gap:8px;">
        <span style="font-size: 20px;">🔍</span> Competitor Live Spy & Action Advice Engine
      </span>
      <span style="font-size: 12px; font-weight: normal; color: #c4b5fd;">
        Paste any Flipkart / Amazon / Meesho / Blinkit link to spy orders & get strategic advice
      </span>
    </div>

    <div class="spy-grid">
      <div class="input-group">
        <label class="input-label">Competitor Product Link</label>
        <input type="text" id="compUrl" placeholder="Paste any Flipkart, Amazon, or Meesho product URL...">
      </div>
      <div class="input-group">
        <label class="input-label">Compare With Your Spice Nest SKU</label>
        <select id="compTargetSku">
          {% for s in skus %}
          <option value="{{ s.id }}">{{ s.name }} ({{ '%g'|format(s.grams) }}g)</option>
          {% endfor %}
        </select>
      </div>
      <div style="margin-top: 20px;">
        <button class="accent" type="button" id="spyBtn" onclick="runCompetitorSpy()">
          🚀 Spy & Get Action Plan
        </button>
      </div>
    </div>

    <!-- Spinner / Loading state -->
    <div id="spyLoading" style="display:none; padding: 20px; text-align: center; color: #a78bfa;">
      ⏳ Analyzing Competitor link... Fetching live price, stock, ratings & estimated monthly orders...
    </div>

    <!-- Spy Results Box -->
    <div id="spyResultBox" style="display:none;">
      <div class="battle-card">
        <!-- Competitor Side -->
        <div class="battle-side side-comp">
          <div class="side-title" style="color: #f87171;">🎯 Competitor Listing</div>
          <h3 id="resCompName" style="font-size: 15px; margin-bottom: 6px; color:#fff;">-</h3>
          <div style="font-size: 12px; color: var(--text-muted); margin-bottom: 8px;">
            Brand: <b id="resCompBrand" style="color:#e2e8f0;">-</b> | Platform: <b id="resCompPlatform" style="color:#60a5fa;">-</b>
          </div>
          <div style="display:flex; gap: 14px; align-items:baseline; margin-bottom: 8px;">
            <div style="font-size: 20px; font-weight:800; color:#fff;" id="resCompPrice">₹0</div>
            <div style="font-size: 12px; color:#94a3b8;" id="resCompP100">₹0 / 100g</div>
            <div id="resCompStockBadge" class="badge badge-live">In Stock</div>
          </div>
          <div style="font-size: 12px; color: #e2e8f0; background: #1e293b; padding: 8px 12px; border-radius: 6px; margin-top: 8px;">
            ⭐ <b id="resCompRating">-</b> &nbsp;|&nbsp; 
            📊 <b>Est. Orders:</b> <span id="resCompOrders" style="color:#34d399; font-weight:700;">-</span>
          </div>
        </div>

        <!-- Spice Nest Side -->
        <div class="battle-side side-mine">
          <div class="side-title" style="color: #34d399;">🌶️ Your Spice Nest Product</div>
          <h3 id="resMyName" style="font-size: 15px; margin-bottom: 6px; color:#fff;">-</h3>
          <div style="font-size: 12px; color: var(--text-muted); margin-bottom: 8px;">
            Pack Weight: <b id="resMyGrams" style="color:#e2e8f0;">-</b>
          </div>
          <div style="display:flex; gap: 14px; align-items:baseline; margin-bottom: 8px;">
            <div style="font-size: 20px; font-weight:800; color:#10b981;" id="resMyPrice">₹0</div>
            <div style="font-size: 12px; color:#94a3b8;" id="resMyP100">₹0 / 100g</div>
            <div class="badge badge-live">Your Product</div>
          </div>
          <div style="font-size: 12px; color: #94a3b8; background: #1e293b; padding: 8px 12px; border-radius: 6px; margin-top: 8px;">
            Rate Gap Status: <b id="resGapStatus" style="color:#38bdf8;">-</b>
          </div>
        </div>
      </div>

      <!-- Actionable AI Recommendations -->
      <div style="margin-top: 14px;">
        <h4 style="font-size: 15px; font-weight:700; color:#c4b5fd; margin-bottom: 10px;">
          💡 Hamein Kya Action Lena Chahiye (Strategic Action Plan):
        </h4>
        <div class="advice-grid" id="adviceContainer"></div>
      </div>

      <div style="margin-top: 16px; display:flex; justify-content: flex-end; gap:10px;">
        <button class="primary" type="button" onclick="saveAnalyzedCompetitor()">
          💾 Save This Competitor to Watchlist
        </button>
      </div>
    </div>
  </div>

{% endif %}
  <!-- SECTION: 📋 Competitor Watchlist Table -->
  {% if competitors %}
  <div class="card">
    <div class="card-title">
      <span>📋 Tracked Competitors Watchlist ({{ competitors|length }})</span>
      <span style="font-size: 12px; font-weight: normal; color: var(--text-muted);">
        These competitors are tracked automatically in every 24h scan
      </span>
    </div>
    <div class="table-container">
      <table>
        <thead>
          <tr>
            <th>Competitor Product</th>
            <th>Brand & Portal</th>
            <th>Price & Rate/100g</th>
            <th>Rating & Est. Orders</th>
            <th>Stock Status</th>
            <th>Compared SKU</th>
            {% if is_admin %}
            <th style="text-align: right;">Actions</th>
            {% endif %}
          </tr>
        </thead>
        <tbody>
          {% for c in competitors %}
          <tr>
            <td>
              <div class="sku-title">{{ c.name }}</div>
              <a href="{{ c.url }}" target="_blank" class="portal-link">Open Listing ↗</a>
            </td>
            <td>
              <b>{{ c.brand or 'Unknown' }}</b>
              <br><span style="font-size:12px; color:var(--text-muted);">{{ c.platform }}</span>
            </td>
            <td>
              <div class="price-tag">₹{{ '%g'|format(c.price) if c.price else 'N/A' }}</div>
              {% if c.price and c.grams %}
              <div class="unit-price">₹{{ '%.1f'|format((c.price / c.grams) * 100) }} / 100g</div>
              {% endif %}
            </td>
            <td>
              <div>⭐ {{ c.rating or 'N/A' }} <small class="text-muted">({{ c.reviews or 0 }} rev)</small></div>
              <div style="font-size: 11px; color: #34d399; font-weight: 600; margin-top:2px;">{{ c.est_orders or 'N/A' }}</div>
            </td>
            <td>
              {% if c.live == 1 %}
              <span class="badge badge-live">{{ c.note or 'In Stock' }}</span>
              {% else %}
              <span class="badge badge-off">{{ c.note or 'Out of Stock' }}</span>
              {% endif %}
            </td>
            <td>
              <span style="font-size: 12px; color:#e2e8f0;">{{ c.sku_name or 'All SKUs' }}</span>
            </td>
            {% if is_admin %}
            <td style="text-align: right;">
              <div class="row-actions" style="justify-content: flex-end;">
                <form method="post" action="/competitor/refresh/{{ c.id }}" style="display:inline" title="Refresh competitor price & stock">
                  <button class="sm">🔄</button>
                </form>
                <form method="post" action="/competitor/delete/{{ c.id }}" style="display:inline" onsubmit="return confirm('Delete this competitor?')">
                  <button class="danger sm">✕</button>
                </form>
              </div>
            </td>
            {% endif %}
          </tr>
          {% endfor %}
        </tbody>
      </table>
    </div>
  </div>
  {% endif %}

  <!-- SECTION: ➕ SKU Add/Edit Form Card -->
  {% if is_admin %}
  <div class="card">
    <div class="card-title">
      <span>➕ Add New SKU &amp; Marketplace Links</span>
      <span style="font-size: 12px; font-weight: normal; color: var(--text-muted);">
        Tip: Paste a direct product URL to auto-detect the marketplace and product details.
      </span>
    </div>

    <div id="autoHint" class="auto-hint"></div>

    <form method="post" action="/sku/save" id="skuForm">
      <input type="hidden" name="id" id="skuId">

      <div class="form-grid">
        <div class="input-group">
          <label class="input-label">Product / SKU Naam</label>
          <input name="name" id="skuName" placeholder="e.g. Spice Nest Gochujang Korean Chilli Paste" required oninput="handleNameInput(this)">
        </div>
        <div class="input-group">
          <label class="input-label">Pack Weight (Grams)</label>
          <input name="grams" id="skuGrams" placeholder="e.g. 170" type="number" step="any">
        </div>
      </div>

      <div class="input-label" style="margin-bottom: 6px;">Marketplace Links (enter available links; leave others blank):</div>
      <div class="platform-links-grid">
        {% for p in platforms %}
        <div class="input-group">
          <label class="input-label">
            <span class="tag-{{ p|lower }}">●</span> {{ p }} Link
          </label>
          <input name="{{ p }}" id="link_{{ p }}" placeholder="Paste {{ p }} product URL" onpaste="handleLinkPaste(event, '{{ p }}')">
        </div>
        {% endfor %}
      </div>

      <div style="display: flex; gap: 8px;">
        <button class="primary" type="submit">💾 Save SKU</button>
        <button type="button" onclick="clearForm()">✕ Clear</button>
      </div>
    </form>

    <div style="display:flex; justify-content:space-between; align-items:center; margin-top:16px; padding-top:14px; border-top:1px solid var(--border); font-size:12px; color:var(--text-muted); flex-wrap:wrap; gap:12px;">
      <form method="post" action="/import" enctype="multipart/form-data" style="display:inline-flex; align-items:center; gap:8px;">
        <span>Bulk CSV Import:</span>
        <input type="file" name="file" accept=".csv" style="padding: 4px;">
        <button class="sm">Upload CSV</button>
      </form>
      <a class="btn sm" href="/export.csv">📥 Download CSV Template</a>
    </div>
  </div>
  {% endif %}

  <!-- SECTION: 🚨 Deactivated & Missing Listings Alert Card -->
  <div class="card" style="border: 1px solid rgba(239, 68, 68, 0.45); background: linear-gradient(180deg, #181124 0%, #111827 100%);">
    <div class="card-title">
      <span style="display:flex; align-items:center; gap:8px;">
        <span style="font-size: 20px;">🚨</span> Deactivated / Missing Listings (Out of Stock or Removed)
      </span>
      {% if deactivated_listings %}
      <span class="badge" style="background: rgba(239, 68, 68, 0.2); color: #f87171; border: 1px solid rgba(239, 68, 68, 0.4); padding: 4px 10px; border-radius: 20px; font-weight: 700; font-size: 12px;">
        ● {{ deactivated_listings|length }} Missing / Inactive Detected
      </span>
      {% else %}
      <span class="badge" style="background: rgba(16, 185, 129, 0.2); color: #34d399; border: 1px solid rgba(16, 185, 129, 0.4); padding: 4px 10px; border-radius: 20px; font-weight: 700; font-size: 12px;">
        ✓ All Portals 100% Live
      </span>
      {% endif %}
    </div>

    {% if deactivated_listings %}
    <div class="table-container" style="margin-top: 10px;">
      <table>
        <thead>
          <tr style="background: #1c1022;">
            <th>Product / Listing Name</th>
            <th>Platform</th>
            <th>Status / Issue</th>
            <th>Last Recorded Price</th>
            <th>Last Detected</th>
            <th style="text-align: right;">Action</th>
          </tr>
        </thead>
        <tbody>
          {% for d in deactivated_listings %}
          <tr>
            <td>
              <div style="font-weight: 700; color: #fff;">{{ d.name }}</div>
              {% if d.grams %}
              <span class="sku-grams">{{ '%g'|format(d.grams) }} g</span>
              {% endif %}
            </td>
            <td>
              <span class="badge" style="background: #1e293b; color: {{ d.badge_color }}; font-weight: 700; border: 1px solid #334155;">
                {{ d.platform }}
              </span>
            </td>
            <td>
              <span class="badge" style="background: rgba(239, 68, 68, 0.15); color: #fca5a5; border: 1px solid rgba(239, 68, 68, 0.3);">
                {{ d.reason }}
              </span>
            </td>
            <td>
              {% if d.price %}
              <div style="font-weight: 700; color: #e2e8f0;">₹{{ '%g'|format(d.price) }}</div>
              {% else %}
              <span style="color: var(--text-muted);">-</span>
              {% endif %}
            </td>
            <td>
              <div style="font-size: 12px; color: var(--text-muted);">{{ d.last_seen or 'Recent Scan' }}</div>
            </td>
            <td style="text-align: right;">
              {% if d.url %}
              <a href="{{ d.url }}" target="_blank" class="portal-link" style="color: #fda4af;">Check Link ↗</a>
              {% else %}
              <span style="font-size: 11px; color: var(--text-muted);">No Link</span>
              {% endif %}
            </td>
          </tr>
          {% endfor %}
        </tbody>
      </table>
    </div>
    {% else %}
    <div style="padding: 14px 18px; background: rgba(16, 185, 129, 0.08); border-radius: 8px; border: 1px solid rgba(16, 185, 129, 0.2); font-size: 13px; color: #6ee7b7;">
      ✅ <b>Sabhi listings active hain!</b> Koi bhi SKU ya product kisi portal se deactivated ya out-of-stock nahi hai.
    </div>
    {% endif %}
  </div>

  <!-- SECTION: 📊 SKU Table Card -->
  <div class="card">
    <!-- 🔍 Real-Time Product Search Bar (Sabhi Portal Ke Uper) -->
    <div class="sku-search-bar">
      <div class="search-input-wrap">
        <span class="search-icon-inside">🔍</span>
        <input 
          type="text" 
          id="productSearchInput" 
          placeholder="Search products (e.g. Chilli Oil, Jam, Garlic, 120g, Gochujang)..."
          oninput="applyPortalFilter()"
          autocomplete="off"
        >
        <button 
          id="clearProductSearch" 
          type="button" 
          class="search-clear-btn" 
          onclick="clearProductSearch()" 
          title="Clear search"
        >✕</button>
      </div>

      <div style="display: flex; align-items: center; gap: 8px;">
        <span id="searchMatchCount" class="search-stats-badge">
          Showing all SKUs
        </span>
        <button 
          type="button" 
          onclick="resetAllTableFilters()" 
          id="resetFiltersBtn" 
          style="display: none; font-size: 11px; background: transparent; border: 1px solid var(--border); color: var(--text-muted); padding: 5px 10px; border-radius: 6px; cursor: pointer;" 
          title="Reset search and portal filters"
        >
          ↺ Reset
        </button>
      </div>
    </div>

    <!-- Portal Filter Tabs -->
    <div class="filter-bar">
      <div class="tabs">
        <button class="tab-btn active" onclick="setPortalFilter('all', this)">Sabhi Portals</button>
        <button class="tab-btn" onclick="setPortalFilter('Flipkart', this)">⚡ Sirf Flipkart</button>
        <button class="tab-btn" onclick="setPortalFilter('Amazon', this)">Amazon</button>
        <button class="tab-btn" onclick="setPortalFilter('Meesho', this)">Meesho</button>
        <button class="tab-btn" onclick="setPortalFilter('Blinkit', this)">Blinkit</button>
        <button class="tab-btn" onclick="setPortalFilter('JioMart', this)">JioMart</button>
        <button class="tab-btn" onclick="setPortalFilter('Shopsy', this)">Shopsy</button>
      </div>

      <label style="font-size: 12px; color: var(--text-muted); display:flex; align-items:center; gap:6px; cursor:pointer;">
        <input type="checkbox" id="hideEmpty" onchange="applyPortalFilter()"> Sirf active links dikhao
      </label>
    </div>

    <div class="table-container">
      <table id="skuTable">
        <thead>
          <tr>
            <th style="min-width: 220px;">SKU Product</th>
            {% for p in platforms %}
            <th class="col-{{ p }}">{{ p }}</th>
            {% endfor %}
            {% if is_admin %}
            <th style="text-align: right; width: 140px;">Actions</th>
            {% endif %}
          </tr>
        </thead>
        <tbody>
          {% for s in skus %}
          <tr class="{{ 'mismatch' if s.mismatch }}" data-sku-name="{{ s.name|lower }}" data-sku-grams="{{ '%g'|format(s.grams) }}">
            <td>
              <div class="sku-title">{{ s.name }}</div>
              <span class="sku-grams">{{ '%g'|format(s.grams) }} g</span>
              {% if s.mismatch %}
              <br><span class="mismatch-badge">Price mismatch &gt; {{ pct }}%</span>
              {% endif %}
            </td>

            {% for p in platforms %}
            {% set v = s.latest.get(p) %}
            {% set link = s.links.get(p) %}
            <td class="col-{{ p }}" data-has-portal="{{ '1' if link else '0' }}">
              {% if not link %}
                <span class="badge-none">-</span>
              {% elif not v %}
                <span class="badge-none">⏳ check baaki...</span>
                <br><a href="{{ link }}" target="_blank" class="portal-link">Open {{ p }} ↗</a>
              {% else %}
                {% if v.price %}
                  <div class="price-tag">₹{{ '%g'|format(v.price) }}</div>
                  {% if v.price_change %}
                    {% if v.price_change.type == 'hike' %}
                      <span style="display:inline-block; margin-top:2px; background:rgba(16, 185, 129, 0.2); color:#34d399; border:1px solid rgba(16, 185, 129, 0.4); padding:1px 6px; border-radius:4px; font-size:10px; font-weight:800;" title="Price badhaye: Pehle ₹{{ '%g'|format(v.price_change.old) }} tha">
                        📈 +₹{{ '%g'|format(v.price_change.diff) }} (+{{ v.price_change.pct }}%)
                      </span>
                    {% else %}
                      <span style="display:inline-block; margin-top:2px; background:rgba(244, 63, 94, 0.2); color:#fb7185; border:1px solid rgba(244, 63, 94, 0.4); padding:1px 6px; border-radius:4px; font-size:10px; font-weight:800;" title="Price ghate: Pehle ₹{{ '%g'|format(v.price_change.old) }} tha">
                        📉 -₹{{ '%g'|format(v.price_change.diff) }} (-{{ v.price_change.pct }}%)
                      </span>
                    {% endif %}
                  {% endif %}
                  {% if v.p100 %}
                  <div class="unit-price">₹{{ v.p100 }} / 100g</div>
                  {% endif %}
                {% endif %}

                {% if v.live == 1 %}
                  <span class="badge badge-live">● Live</span>
                {% elif v.live == 0 %}
                  <span class="badge badge-off">● Not Live</span>
                {% else %}
                  <span class="badge badge-off">⚠️ Error</span>
                {% endif %}

                {% if v.note %}
                <div style="font-size: 11px; color: var(--text-muted); margin-top:2px;">{{ v.note }}</div>
                {% endif %}

                <br><a href="{{ link }}" target="_blank" class="portal-link">Open {{ p }} ↗</a>
              {% endif %}
            </td>
            {% endfor %}

            {% if is_admin %}
            <td style="text-align: right;">
              <div class="row-actions" style="justify-content: flex-end;">
                <form method="post" action="/sku/check/{{ s.id }}" style="display:inline" title="Refresh price for this SKU">
                  <button class="sm">🔄</button>
                </form>
                <button type="button" class="sm" onclick='editSku({{ s|tojson }})'>Edit</button>
                <form method="post" action="/sku/delete/{{ s.id }}" style="display:inline" onsubmit="return confirm('Are you sure you want to delete this SKU?')">
                  <button class="danger sm">✕</button>
                </form>
              </div>
            </td>
            {% endif %}
          </tr>
          {% else %}
          <tr>
            <td colspan="{{ platforms|length + (2 if is_admin else 1) }}" style="text-align:center; padding: 32px; color: var(--text-muted);">
              No SKUs available yet.{% if is_admin %} Paste a product URL above and click Save.{% endif %}
            </td>
          </tr>
          {% endfor %}
        </tbody>
      </table>
    </div>
  </div>

  <!-- SECTION: 📈 Price History Trend Card -->
  <div class="card">
    <div class="card-title">📈 Price History Trend</div>
    <div style="display:flex; gap:12px; margin-bottom:16px; flex-wrap:wrap;">
      <select id="skuSelect" onchange="loadChart()">
        {% for s in skus %}
        <option value="{{ s.id }}">{{ s.name }}</option>
        {% endfor %}
      </select>
      <select id="granularity" onchange="loadChart()">
        <option value="day">Din-wise (Daily)</option>
        <option value="month">Mahine-wise (Monthly)</option>
      </select>
    </div>
    <div style="position: relative; height: 260px;">
      <canvas id="historyChart"></canvas>
    </div>
    
    <!-- Daily Price History Table Preview -->
    <div id="dailyHistoryTableContainer" style="margin-top: 18px; max-height: 220px; overflow-y: auto;"></div>
  </div>

  <script>
    window.PRICE_HISTORY = {{ history_map|tojson }};
  </script>

  <script>
    const PLATFORMS = ["Flipkart", "Amazon", "Meesho", "Blinkit", "JioMart", "Shopsy"];
    let chartInstance = null;
    let currentFilter = 'all';
    {% if is_admin %}
    let lastAnalyzedComp = null;

    // --- Competitor Spy Logic ---
    async function runCompetitorSpy() {
      const url = document.getElementById('compUrl').value.trim();
      const skuId = document.getElementById('compTargetSku').value;
      if (!url) {
        alert('Please paste a competitor product URL first.');
        return;
      }

      document.getElementById('spyLoading').style.display = 'block';
      document.getElementById('spyResultBox').style.display = 'none';

      try {
        const resp = await fetch('/api/competitor/spy', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ url: url, sku_id: skuId })
        });
        const data = await resp.json();
        document.getElementById('spyLoading').style.display = 'none';

        if (data.error) {
          alert('Error: ' + data.error);
          return;
        }

        lastAnalyzedComp = data.competitor;
        lastAnalyzedComp.sku_id = skuId;

        // Populate Competitor Side
        const comp = data.competitor;
        document.getElementById('resCompName').innerText = comp.name || 'Competitor Product';
        document.getElementById('resCompBrand').innerText = comp.brand || 'Competitor';
        document.getElementById('resCompPlatform').innerText = comp.platform;
        document.getElementById('resCompPrice').innerText = comp.price ? '₹' + comp.price : 'N/A';
        document.getElementById('resCompP100').innerText = comp.p100 ? '₹' + comp.p100 + ' / 100g (' + (comp.grams || '') + 'g)' : (comp.grams ? comp.grams + 'g' : '');
        
        const stockBadge = document.getElementById('resCompStockBadge');
        if (comp.live === 1) {
          stockBadge.className = 'badge badge-live';
          stockBadge.innerText = comp.stock || 'In Stock';
        } else {
          stockBadge.className = 'badge badge-off';
          stockBadge.innerText = comp.stock || 'Out of Stock';
        }

        document.getElementById('resCompRating').innerText = (comp.rating ? comp.rating + '★' : 'Rating N/A') + (comp.reviews ? ' (' + comp.reviews + ' reviews)' : '');
        document.getElementById('resCompOrders').innerText = comp.est_orders || 'N/A';

        // Populate My SKU Side
        const mySku = data.my_sku || {};
        document.getElementById('resMyName').innerText = mySku.name || 'Spice Nest Product';
        document.getElementById('resMyGrams').innerText = (mySku.grams || 0) + ' g';
        document.getElementById('resMyPrice').innerText = mySku.price ? '₹' + mySku.price : 'N/A';
        const myP100 = (mySku.price && mySku.grams) ? Math.round((mySku.price / mySku.grams) * 1000) / 10 : null;
        document.getElementById('resMyP100').innerText = myP100 ? '₹' + myP100 + ' / 100g' : '';

        if (myP100 && comp.p100) {
          const diff = Math.round((myP100 - comp.p100) * 10) / 10;
          if (diff > 0) {
            document.getElementById('resGapStatus').innerHTML = `<span style="color:#f87171;">Competitor is ₹${diff}/100g cheaper</span>`;
          } else if (diff < 0) {
            document.getElementById('resGapStatus').innerHTML = `<span style="color:#34d399;">You are ₹${Math.abs(diff)}/100g cheaper!</span>`;
          } else {
            document.getElementById('resGapStatus').innerText = 'Both rates are identical';
          }
        } else {
          document.getElementById('resGapStatus').innerText = 'Rate compared';
        }

        // Populate Action Advice
        const adviceContainer = document.getElementById('adviceContainer');
        adviceContainer.innerHTML = '';
        (data.advice || []).forEach(adv => {
          const card = document.createElement('div');
          card.className = 'advice-card';
          card.style.borderLeft = `4px solid ${adv.color || '#3b82f6'}`;
          card.innerHTML = `
            <span class="advice-badge" style="background:${adv.color}22; color:${adv.color};">${adv.badge}</span>
            <div class="advice-title">${adv.title}</div>
            <div class="advice-action">${adv.action}</div>
          `;
          adviceContainer.appendChild(card);
        });

        document.getElementById('spyResultBox').style.display = 'block';
      } catch (e) {
        document.getElementById('spyLoading').style.display = 'none';
        alert('Failed to analyze competitor link: ' + e);
      }
    }

    async function saveAnalyzedCompetitor() {
      if (!lastAnalyzedComp) return;
      try {
        const resp = await fetch('/api/competitor/save', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(lastAnalyzedComp)
        });
        const res = await resp.json();
        if (res.success) {
          alert('✅ ' + res.msg);
          location.reload();
        }
      } catch (e) {
        alert('Save error: ' + e);
      }
    }
    {% endif %}

    // Filter & Search Logic
    function setPortalFilter(portal, btn) {
      currentFilter = portal;
      document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      applyPortalFilter();
    }

    function clearProductSearch() {
      const inp = document.getElementById('productSearchInput');
      if (inp) {
        inp.value = '';
        inp.focus();
      }
      applyPortalFilter();
    }

    function resetAllTableFilters() {
      currentFilter = 'all';
      document.querySelectorAll('.tab-btn').forEach(b => {
        b.classList.remove('active');
        if (b.innerText.includes('Sabhi Portals')) b.classList.add('active');
      });
      const hideEmpty = document.getElementById('hideEmpty');
      if (hideEmpty) hideEmpty.checked = false;
      const inp = document.getElementById('productSearchInput');
      if (inp) inp.value = '';
      applyPortalFilter();
    }

    function applyPortalFilter() {
      const hideEmpty = document.getElementById('hideEmpty') ? document.getElementById('hideEmpty').checked : false;
      const searchInput = document.getElementById('productSearchInput');
      const query = searchInput ? searchInput.value.trim().toLowerCase() : '';
      const clearBtn = document.getElementById('clearProductSearch');
      const resetBtn = document.getElementById('resetFiltersBtn');

      if (clearBtn) {
        clearBtn.style.display = query ? 'block' : 'none';
      }
      if (resetBtn) {
        resetBtn.style.display = (query || currentFilter !== 'all' || hideEmpty) ? 'inline-block' : 'none';
      }

      // Column visibility based on portal filter tab
      PLATFORMS.forEach(p => {
        const th = document.querySelector('th.col-' + p);
        const tds = document.querySelectorAll('td.col-' + p);
        const show = (currentFilter === 'all' || currentFilter === p);
        if (th) th.style.display = show ? '' : 'none';
        tds.forEach(td => td.style.display = show ? '' : 'none');
      });

      let visibleCount = 0;
      let totalCount = 0;

      // Filter rows
      document.querySelectorAll('#skuTable tbody tr').forEach(tr => {
        if (tr.id === 'noSearchMatchRow') return;
        if (tr.children.length <= 1) return;
        totalCount++;

        // 1. Portal filter check
        let portalMatch = true;
        if (hideEmpty && currentFilter !== 'all') {
          const portalTd = tr.querySelector('td.col-' + currentFilter);
          const hasPortal = portalTd && portalTd.getAttribute('data-has-portal') === '1';
          if (!hasPortal) portalMatch = false;
        }

        // 2. Search query check
        let searchMatch = true;
        if (query) {
          const skuName = tr.getAttribute('data-sku-name') || '';
          const skuGrams = tr.getAttribute('data-sku-grams') || '';
          const skuTitle = tr.querySelector('.sku-title')?.textContent?.toLowerCase() || '';
          const fullText = tr.textContent.toLowerCase();
          searchMatch = skuName.includes(query) || skuGrams.includes(query) || skuTitle.includes(query) || fullText.includes(query);
        }

        if (portalMatch && searchMatch) {
          tr.style.display = '';
          visibleCount++;
        } else {
          tr.style.display = 'none';
        }
      });

      // No match row handling
      let noMatchRow = document.getElementById('noSearchMatchRow');
      if (visibleCount === 0 && totalCount > 0) {
        if (!noMatchRow) {
          noMatchRow = document.createElement('tr');
          noMatchRow.id = 'noSearchMatchRow';
          noMatchRow.innerHTML = `
            <td colspan="10" style="text-align: center; padding: 36px 20px; color: #94a3b8;">
              <div style="font-size: 24px; margin-bottom: 8px;">🔍</div>
              <div style="font-size: 14px; font-weight: 600; color: #e2e8f0; margin-bottom: 4px;">No matching products found</div>
              <div style="font-size: 12px; margin-bottom: 12px;">No results matched "<b>${query}</b>".</div>
              <button type="button" onclick="clearProductSearch()" style="background: var(--accent-blue); color: white; border: none; padding: 6px 14px; border-radius: 6px; font-size: 12px; cursor: pointer; font-weight: 600;">Reset Search</button>
            </td>
          `;
          document.querySelector('#skuTable tbody').appendChild(noMatchRow);
        } else {
          noMatchRow.style.display = '';
          const queryBold = noMatchRow.querySelector('b');
          if (queryBold) queryBold.textContent = query;
        }
      } else if (noMatchRow) {
        noMatchRow.style.display = 'none';
      }

      // Update badge count
      const countEl = document.getElementById('searchMatchCount');
      if (countEl) {
        if (query) {
          countEl.innerHTML = `🔍 <b style="color:#38bdf8;">${visibleCount}</b> of ${totalCount} SKUs`;
        } else if (currentFilter !== 'all' && hideEmpty) {
          countEl.innerHTML = `⚡ <b style="color:#38bdf8;">${visibleCount}</b> active on ${currentFilter}`;
        } else {
          countEl.innerHTML = `Showing all <b>${totalCount}</b> SKUs`;
        }
      }
    }

    {% if is_admin %}
    // 1-Click Flipkart JSON File Upload Handler
    function handleFlipkartJsonUpload(input) {
      if (!input.files || !input.files[0]) return;
      const file = input.files[0];
      const formData = new FormData();
      formData.append('file', file);

      const originalTitle = document.title;
      document.title = 'Uploading Flipkart Catalog...';

      fetch('/api/flipkart/upload-json', {
        method: 'POST',
        body: formData,
        headers: { 'Accept': 'application/json' }
      })
      .then(res => res.json())
      .then(data => {
        document.title = originalTitle;
        if (data.status === 'SUCCESS') {
          alert(`🎉 Flipkart Prices Synced!\n\n• Total Products: ${data.total_items}\n• Updated SKUs: ${data.matched_skus}\n\nDashboard refresh ho raha hai.`);
          window.location.reload();
        } else {
          alert('Upload Error: ' + (data.error || 'Failed to process file'));
        }
      })
      .catch(err => {
        document.title = originalTitle;
        alert('Upload failed: ' + err);
      });
    }

    // 1-Click Meesho JSON File Upload Handler
    function handleMeeshoJsonUpload(input) {
      if (!input.files || !input.files[0]) return;
      const file = input.files[0];
      const formData = new FormData();
      formData.append('file', file);

      const originalTitle = document.title;
      document.title = 'Uploading Meesho Catalog...';

      fetch('/api/meesho/upload-json', {
        method: 'POST',
        body: formData,
        headers: { 'Accept': 'application/json' }
      })
      .then(res => res.json())
      .then(data => {
        document.title = originalTitle;
        if (data.status === 'SUCCESS') {
          alert(`🎉 Meesho Prices Synced!\n\n• Total Products: ${data.total_items}\n\nDashboard refresh ho raha hai.`);
          window.location.reload();
        } else {
          alert('Upload Error: ' + (data.error || 'Failed to process file'));
        }
      })
      .catch(err => {
        document.title = originalTitle;
        alert('Upload failed: ' + err);
      });
    }

    // 1-Click Amazon JSON File Upload Handler
    function handleAmazonJsonUpload(input) {
      if (!input.files || !input.files[0]) return;
      const file = input.files[0];
      const formData = new FormData();
      formData.append('file', file);

      const originalTitle = document.title;
      document.title = 'Uploading Amazon Catalog...';

      fetch('/api/amazon/upload-json', {
        method: 'POST',
        body: formData,
        headers: { 'Accept': 'application/json' }
      })
      .then(res => res.json())
      .then(data => {
        document.title = originalTitle;
        if (data.status === 'SUCCESS') {
          alert(`🎉 Amazon Prices Synced!\n\n• Total Products: ${data.total_items}\n• Updated SKUs: ${data.matched_skus}\n\nDashboard refresh ho raha hai.`);
          window.location.reload();
        } else {
          alert('Upload Error: ' + (data.error || 'Failed to process file'));
        }
      })
      .catch(err => {
        document.title = originalTitle;
        alert('Upload failed: ' + err);
      });
    }

    // 1-Click JioMart JSON File Upload Handler
    function handleJiomartJsonUpload(input) {
      if (!input.files || !input.files[0]) return;
      const file = input.files[0];
      const formData = new FormData();
      formData.append('file', file);

      const originalTitle = document.title;
      document.title = 'Uploading JioMart Catalog...';

      fetch('/api/jiomart/upload-json', {
        method: 'POST',
        body: formData,
        headers: { 'Accept': 'application/json' }
      })
      .then(res => res.json())
      .then(data => {
        document.title = originalTitle;
        if (data.status === 'SUCCESS') {
          alert(`🎉 JioMart Prices Synced!\n\n• Total Products: ${data.total_items}\n• Updated SKUs: ${data.matched_skus}\n\nDashboard refresh ho raha hai.`);
          window.location.reload();
        } else {
          alert('Upload Error: ' + (data.error || 'Failed to process file'));
        }
      })
      .catch(err => {
        document.title = originalTitle;
        alert('Upload failed: ' + err);
      });
    }
    {% endif %}

    // Keyboard shortcuts: '/' to search, 'Esc' to clear
    document.addEventListener('keydown', function(e) {
      if (e.key === '/' && document.activeElement.tagName !== 'INPUT' && document.activeElement.tagName !== 'TEXTAREA') {
        const inp = document.getElementById('productSearchInput');
        if (inp) {
          e.preventDefault();
          inp.focus();
        }
      } else if (e.key === 'Escape' && document.activeElement && document.activeElement.id === 'productSearchInput') {
        clearProductSearch();
      }
    });

    {% if is_admin %}
    // Auto-detect URL input
    async function handleNameInput(input) {
      const val = input.value.trim();
      const hint = document.getElementById('autoHint');
      const skuGrams = document.getElementById('skuGrams');
      if (val.startsWith('http://') || val.startsWith('https://')) {
        let pf = null;
        if (val.includes('shopsy')) pf = 'Shopsy';
        else if (val.includes('flipkart')) pf = 'Flipkart';
        else if (val.includes('amazon')) pf = 'Amazon';
        else if (val.includes('meesho')) pf = 'Meesho';
        else if (val.includes('blinkit')) pf = 'Blinkit';
        else if (val.includes('jiomart')) pf = 'JioMart';

        if (pf) {
          const target = document.getElementById('link_' + pf);
          if (target && !target.value) target.value = val;
          hint.style.display = 'block';
          hint.innerHTML = `✨ <b>${pf} link detected!</b> Fetching product name and pack weight...`;
          try {
            const res = await (await fetch('/api/preview_url?url=' + encodeURIComponent(val))).json();
            if (res.name) {
              input.value = res.name;
            }
            if (res.grams && (!skuGrams.value || skuGrams.value === '0')) {
              skuGrams.value = res.grams;
            }
            hint.innerHTML = `✅ Auto-filled: <b>${res.name || input.value}</b> (${res.grams || ''}g). Live price: ₹${res.price || 'N/A'}`;
          } catch(e) {
            hint.innerHTML = `✨ <b>${pf} link set!</b>`;
          }
        }
      }
    }

    async function handleLinkPaste(e, platform) {
      setTimeout(async () => {
        const val = document.getElementById('link_' + platform).value.trim();
        if (val.startsWith('http://') || val.startsWith('https://')) {
          const skuName = document.getElementById('skuName');
          const skuGrams = document.getElementById('skuGrams');
          const hint = document.getElementById('autoHint');
          if (!skuName.value || !skuGrams.value || skuGrams.value === '0') {
            try {
              if (hint) {
                hint.style.display = 'block';
                hint.innerHTML = `🔍 <b>${platform} link detected!</b> Fetching pack weight and details...`;
              }
              const res = await (await fetch('/api/preview_url?url=' + encodeURIComponent(val))).json();
              if (res.name && !skuName.value) {
                skuName.value = res.name;
              }
              if (res.grams && (!skuGrams.value || skuGrams.value === '0')) {
                skuGrams.value = res.grams;
              }
              if (hint) {
                hint.style.display = 'block';
                hint.innerHTML = `✅ <b>Auto-detected:</b> ${res.name || skuName.value} ${res.grams ? '— ' + res.grams + 'g' : ''} ${res.price ? '(₹' + res.price + ')' : ''}`;
              }
            } catch(e) {}
          }
        }
      }, 50);
    }

    function editSku(s) {
      document.getElementById('skuId').value = s.id;
      document.getElementById('skuName').value = s.name;
      document.getElementById('skuGrams').value = s.grams || '';
      PLATFORMS.forEach(p => {
        document.getElementById('link_' + p).value = (s.links && s.links[p]) || '';
      });
      window.scrollTo({ top: 300, behavior: 'smooth' });
    }

    function clearForm() {
      document.getElementById('skuForm').reset();
      document.getElementById('skuId').value = '';
      document.getElementById('autoHint').style.display = 'none';
    }
    {% endif %}

    async function loadChart() {
      const sid = document.getElementById('skuSelect').value;
      if (!sid) return;
      const gr = document.getElementById('granularity').value;
      
      let rows = [];
      if (window.PRICE_HISTORY && window.PRICE_HISTORY[sid]) {
        const rawRows = window.PRICE_HISTORY[sid];
        if (gr === 'month') {
          const mMap = {};
          rawRows.forEach(r => {
            const m = r.d.substring(0, 7);
            const k = m + '_' + r.platform;
            if (!mMap[k]) mMap[k] = { d: m, platform: r.platform, sum: 0, count: 0 };
            mMap[k].sum += r.p;
            mMap[k].count += 1;
          });
          rows = Object.values(mMap).map(x => ({ d: x.d, platform: x.platform, p: Math.round(x.sum / x.count * 100) / 100 }));
        } else {
          rows = rawRows;
        }
      } else {
        try {
          rows = await (await fetch('/api/history?sku=' + sid + '&g=' + gr)).json();
        } catch(e) {
          rows = [];
        }
      }

      const labels = [...new Set(rows.map(r => r.d))];
      const pfs = [...new Set(rows.map(r => r.platform))];

      const colors = {
        'Flipkart': '#3b82f6',
        'Amazon': '#f59e0b',
        'Meesho': '#ec4899',
        'Blinkit': '#eab308',
        'JioMart': '#06b6d4',
        'Shopsy': '#c084fc'
      };

      const datasets = pfs.map(p => ({
        label: p,
        borderColor: colors[p] || '#10b981',
        backgroundColor: colors[p] || '#10b981',
        spanGaps: true,
        tension: 0.3,
        data: labels.map(l => {
          const r = rows.find(x => x.d === l && x.platform === p);
          return r ? Math.round(r.p * 100) / 100 : null;
        })
      }));

      if (chartInstance) chartInstance.destroy();
      const ctx = document.getElementById('historyChart').getContext('2d');
      chartInstance = new Chart(ctx, {
        type: 'line',
        data: { labels, datasets },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          plugins: {
            legend: { labels: { color: '#94a3b8' } }
          },
          scales: {
            x: { grid: { color: '#1e293b' }, ticks: { color: '#94a3b8' } },
            y: {
              grid: { color: '#1e293b' },
              ticks: { color: '#94a3b8' },
              title: { display: true, text: 'Price (₹)', color: '#94a3b8' }
            }
          }
        }
      });

      // Render Daily Price History Table
      const tblContainer = document.getElementById('dailyHistoryTableContainer');
      if (tblContainer) {
        if (rows.length === 0) {
          tblContainer.innerHTML = '<div style="font-size:12px; color:var(--text-muted); text-align:center; padding:12px;">Is SKU ka daily price history data abhi log nahi hua hai.</div>';
        } else {
          let html = '<table style="width:100%; font-size:12px; border-collapse:collapse;">';
          html += '<thead><tr style="background:#0c1427; color:#94a3b8; text-align:left;"><th style="padding:6px 10px;">Date (' + (gr === 'month' ? 'Month' : 'Daily') + ')</th><th style="padding:6px 10px;">Platform</th><th style="padding:6px 10px;">Recorded Price</th><th style="padding:6px 10px;">Status</th></tr></thead><tbody>';
          const sorted = [...rows].reverse();
          sorted.slice(0, 15).forEach(r => {
            html += '<tr style="border-bottom:1px solid #1e293b;">';
            html += '<td style="padding:6px 10px; color:#fff; font-weight:600;">' + r.d + '</td>';
            html += '<td style="padding:6px 10px;"><span class="badge" style="background:#1e293b; color:' + (colors[r.platform] || '#fff') + '; border:1px solid #334155;">' + r.platform + '</span></td>';
            html += '<td style="padding:6px 10px; color:#34d399; font-weight:700;">₹' + r.p + '</td>';
            html += '<td style="padding:6px 10px;"><span class="badge badge-live">● Recorded</span></td>';
            html += '</tr>';
          });
          html += '</tbody></table>';
          tblContainer.innerHTML = html;
        }
      }
    }

    loadChart();
  </script>
  {% include '_gemini_widget.html' %}
  {% if state.running %}
  <script>setTimeout(() => location.reload(), 4000);</script>
  {% endif %}
</body>
</html>
"""

# --------------------------------------------------------------
# CORS & Upload Limits (Registered BEFORE __main__ for run.bat)
# --------------------------------------------------------------
try:
    from flask_cors import CORS
    CORS(app)
except ImportError:
    pass

app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024  # 20 MB limit


def _load_gemini_api_key():
    """Load GEMINI_API_KEY from environment, .env files, or telegram_config.json."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if api_key:
        return api_key
    base_dir = os.path.dirname(os.path.abspath(__file__))
    parent_dir = os.path.dirname(base_dir)
    for env_path in (os.path.join(base_dir, ".env"), os.path.join(parent_dir, ".env")):
        if os.path.exists(env_path):
            try:
                with open(env_path, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line.startswith("GEMINI_API_KEY="):
                            val = line.split("=", 1)[1].strip().strip('"').strip("'")
                            if val:
                                return val
            except Exception:
                pass
    for cfg_path in (os.path.join(base_dir, "telegram_config.json"), os.path.join(parent_dir, "telegram_config.json")):
        if os.path.exists(cfg_path):
            try:
                with open(cfg_path, "r", encoding="utf-8") as f:
                    val = (json.load(f).get("gemini_api_key") or "").strip()
                    if val:
                        return val
            except Exception:
                pass
    return ""


# --------------------------------------------------------------
# GEMINI AI CHAT ENDPOINT
# --------------------------------------------------------------
@app.route("/api/gemini/chat", methods=["POST", "OPTIONS"])
def api_gemini_chat():
    """Direct chat endpoint powered by user's Gemini API key."""
    if request.method == "OPTIONS":
        resp = Response()
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
        return resp

    try:
        data = request.get_json(force=True, silent=True) or {}
        user_prompt = (data.get("prompt") or "").strip()
        history = data.get("history") if isinstance(data.get("history"), list) else []
        if not user_prompt:
            return jsonify({"status": "ERROR", "msg": "Empty prompt"}), 400

        api_key = _load_gemini_api_key()
        if not api_key:
            return jsonify({"status": "ERROR", "msg": "GEMINI_API_KEY not configured in .env"}), 500

        # Live business context from DB
        db_context = ""
        db_context = ""
        try:
            import re as _re
            tokens = [t for t in _re.findall(r"[a-zA-Z0-9]+", user_prompt.lower()) if len(t) >= 3]
            with db() as c:
                # 1. Cross-platform prices from sku + prices
                rows = c.execute("""
                    SELECT s.name, s.grams, p.platform, p.price
                    FROM sku s
                    LEFT JOIN prices p ON p.id = (
                        SELECT id FROM prices WHERE sku_id = s.id AND price IS NOT NULL ORDER BY id DESC LIMIT 1
                    )
                    ORDER BY s.name LIMIT 30
                """).fetchall()
                matched_rows = [
                    r for r in rows
                    if tokens and any(t in (r["name"] or "").lower() for t in tokens)
                ] or rows[:15]
                parts_ctx = []
                if matched_rows:
                    summary = [
                        f"{r['name']} ({int(r['grams']) if r['grams'] else ''}g: ₹{int(r['price']) if r['price'] else 'N/A'} on {r['platform'] or 'N/A'})"
                        for r in matched_rows
                    ]
                    parts_ctx.append("Cross-Platform Prices: " + "; ".join(summary))

                # 2. Live Flipkart Seller Listings + Clean SKU
                try:
                    fk_rows = c.execute("""
                        SELECT l.seller_sku_id, l.product_title, m.clean_sku, l.mrp, l.selling_price, l.bank_settlement, l.listing_status
                        FROM flipkart_seller_listings l
                        LEFT JOIN sku_map m ON m.raw_sku = l.seller_sku_id AND m.product_name = l.product_title
                        WHERE l.is_current=1
                        ORDER BY l.updated_at DESC LIMIT 200
                    """).fetchall()
                    fk_matched = [
                        r for r in fk_rows
                        if tokens and any(
                            t in f"{r['clean_sku'] or ''} {r['product_title'] or ''} {r['seller_sku_id'] or ''}".lower()
                            for t in tokens
                        )
                    ][:10]
                    if fk_matched:
                        fk_summary = [
                            f"{r['clean_sku'] or r['seller_sku_id']} | MRP ₹{int(r['mrp'] or 0)} | Sell ₹{int(r['selling_price'] or 0)} | Settlement ₹{int(r['bank_settlement'] or 0)} ({r['listing_status']})"
                            for r in fk_matched
                        ]
                        parts_ctx.append("Flipkart Seller Listings: " + "; ".join(fk_summary))
                except Exception:
                    pass

                if parts_ctx:
                    db_context = "\n\nLIVE DATABASE DATA:\n" + "\n".join(parts_ctx)
        except Exception:
            pass

        system_instruction = (
            "You are Spice Nest AI, a senior e-commerce pricing & operations analyst for Spice Nest "
            "(Amazon, Flipkart, Meesho, JioMart, Blinkit).\n"
            "RESPONSE RULES:\n"
            "- NEVER start with 'Hello! Main hoon Spice Nest AI...' or generic filler. Start directly with the answer.\n"
            "- Always prioritize and cite the LIVE DATABASE DATA below (exact SKUs, MRP, Selling Price, Bank Settlement, Platform) when relevant.\n"
            "- Use a crisp, professional executive format:\n"
            "  1. **Direct Answer** (1-2 lines)\n"
            "  2. **Data Breakdown** (clean Markdown table or tight bullet points with exact ₹ numbers)\n"
            "  3. **Actionable Recommendation** (1-2 concrete steps)\n"
            "- Match the user's language (clean English or crisp Hinglish) without being chatty."
            f"{db_context}"
        )

        contents = []
        for turn in history[-6:]:
            role = "model" if turn.get("role") == "model" else "user"
            txt = (turn.get("text") or "").strip()
            if txt:
                contents.append({"role": role, "parts": [{"text": txt}]})
        contents.append({"role": "user", "parts": [{"text": user_prompt}]})

        models = [
            "gemini-flash-lite-latest",
            "gemini-3.5-flash-lite",
            "gemini-3.1-flash-lite",
            "gemini-3.5-flash",
            "gemini-3.8-flash",
        ]
        last_error = None
        reply_text = None
        used_model = None

        for model in models:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
            payload = {
                "system_instruction": {"parts": [{"text": system_instruction}]},
                "contents": contents,
                "generationConfig": {
                    "temperature": 0.3,
                    "maxOutputTokens": 1024,
                },
            }
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            try:
                with urllib.request.urlopen(req, timeout=12) as resp:
                    res = json.loads(resp.read().decode("utf-8"))
                    candidates = res.get("candidates") or []
                    if not candidates:
                        last_error = f"{model}: empty candidates"
                        continue
                    parts = (candidates[0].get("content") or {}).get("parts") or []
                    text_chunks = [p.get("text", "") for p in parts if not p.get("thought") and p.get("text")]
                    if not text_chunks:
                        text_chunks = [p.get("text", "") for p in parts if p.get("text")]
                    candidate_text = "\n".join(text_chunks).strip()
                    if candidate_text:
                        reply_text = candidate_text
                        used_model = model
                        break
                    last_error = f"{model}: empty text response"
            except urllib.error.HTTPError as e:
                try:
                    err_body = e.read().decode("utf-8", errors="ignore")[:200]
                except Exception:
                    err_body = ""
                last_error = f"{model}: HTTP {e.code} {err_body}"
                continue
            except Exception as e:
                last_error = f"{model}: {e}"
                continue

        if reply_text:
            resp = jsonify({"status": "OK", "reply": reply_text, "model": used_model})
            resp.headers["Access-Control-Allow-Origin"] = "*"
            return resp, 200
        else:
            resp = jsonify({"status": "ERROR", "msg": f"Gemini Error: {last_error}"})
            resp.headers["Access-Control-Allow-Origin"] = "*"
            return resp, 502

    except Exception as exc:
        resp = jsonify({"status": "ERROR", "msg": str(exc)})
        resp.headers["Access-Control-Allow-Origin"] = "*"
        return resp, 500


@app.post("/api/bot/progress")
def api_bot_progress_post():
    payload = request.get_json(silent=True) or {}
    plat = str(payload.get("platform") or "flipkart")
    done = int(payload.get("done") or 0)
    total = int(payload.get("total") or 0)
    remaining = max(0, total - done)
    current_sku = str(payload.get("current_sku") or "")[:160]
    status = str(payload.get("status") or "RUNNING")
    error = str(payload.get("error") or "")[:500]
    import datetime as _dt
    now_ts = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with sqlite3.connect(DB) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bot_progress (
                platform TEXT PRIMARY KEY,
                done INTEGER,
                total INTEGER,
                remaining INTEGER,
                current_sku TEXT,
                status TEXT,
                error TEXT,
                updated_at TEXT
            )
            """
        )
        conn.execute(
            """
            INSERT INTO bot_progress (platform, done, total, remaining, current_sku, status, error, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(platform) DO UPDATE SET
                done=excluded.done, total=excluded.total, remaining=excluded.remaining,
                current_sku=excluded.current_sku, status=excluded.status,
                error=excluded.error, updated_at=excluded.updated_at
            """,
            (plat, done, total, remaining, current_sku, status, error, now_ts),
        )
        conn.commit()
    return jsonify({"status": "OK", "done": done, "total": total, "remaining": remaining})


@app.get("/api/bot/progress")
def api_bot_progress_get():
    with sqlite3.connect(DB) as conn:
        conn.row_factory = sqlite3.Row
        try:
            rows = [dict(r) for r in conn.execute("SELECT * FROM bot_progress").fetchall()]
        except sqlite3.OperationalError:
            rows = []
    return jsonify({"progress": rows})


@app.route("/monitor")
def monitor_dashboard():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS automation_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_at TEXT,
            platform TEXT,
            status TEXT,
            detail TEXT
        )
        """
    )

    def _stats(table: str, ts_col: str = "updated_at"):
        try:
            cnt = cur.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            last_ts = cur.execute(f"SELECT MAX({ts_col}) FROM {table}").fetchone()[0]
            return cnt, (last_ts or "Never")
        except Exception:
            return 0, "Never"

    fk_cnt, fk_ts = _stats("flipkart_catalog", "updated_at")
    ms_cnt, ms_ts = _stats("meesho_public_catalog", "updated_at")
    az_cnt, az_ts = _stats("amazon_catalog", "updated_at")
    az_w_cnt, _ = _stats("amazon_watchlist", "updated_at")

    stats_map = {
        "flipkart": {"label": "Flipkart", "count": fk_cnt, "catalog_ts": fk_ts},
        "meesho": {"label": "Meesho", "count": ms_cnt, "catalog_ts": ms_ts},
        "amazon": {"label": "Amazon", "count": az_cnt + az_w_cnt, "catalog_ts": az_ts},
    }

    cards = []
    for plat in ("flipkart", "meesho", "amazon"):
        row = cur.execute(
            "SELECT run_at, status, detail FROM automation_runs WHERE platform=? ORDER BY id DESC LIMIT 1",
            (plat,),
        ).fetchone()
        cnt = stats_map[plat]["count"]
        cards.append(
            {
                "label": stats_map[plat]["label"],
                "count": cnt,
                "catalog_ts": stats_map[plat]["catalog_ts"],
                "scrape_ok": cnt > 0,
                "status": row["status"] if row else "IDLE",
                "last_run": row["run_at"] if row else "Never",
                "detail": row["detail"] if row else "Waiting for 8:00 AM bot run",
            }
        )

    def _day_status(offset_days: int):
        modifier = f"{offset_days} day" if offset_days != 0 else "0 days"
        rows = cur.execute(
            "SELECT run_at, status, detail FROM automation_runs WHERE date(run_at) = date('now', ?, 'localtime') ORDER BY id DESC",
            (modifier,),
        ).fetchall()
        if not rows:
            return {"status": "MISSED", "time": "No run recorded", "detail": "Bot did not run"}
        errs = [r for r in rows if r["status"] != "OK"]
        if errs:
            return {"status": "ERROR", "time": errs[0]["run_at"], "detail": errs[0]["detail"]}
        return {"status": "RAN", "time": rows[0]["run_at"], "detail": f"{len(rows)} platform sync(s) OK"}

    yesterday_run = _day_status(-1)
    today_run = _day_status(0)

    # Live Gemini API health check
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    gemini_health = {"status": "ERROR", "detail": "GEMINI_API_KEY not set"}
    if _is_admin() and gemini_key:
        try:
            import urllib.request
            import json as _json
            req = urllib.request.Request(
                f"https://generativelanguage.googleapis.com/v1beta/models?key={gemini_key}",
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                if resp.status == 200:
                    gemini_health = {"status": "WORKING", "detail": "Connected & responding (HTTP 200)"}
                else:
                    gemini_health = {"status": "ERROR", "detail": f"HTTP {resp.status}"}
        except Exception as exc:
            gemini_health = {"status": "ERROR", "detail": str(exc)}

    logs, bot_progress = [], []
    if _is_admin():
        logs = cur.execute(
            "SELECT run_at, platform, status, detail FROM automation_runs ORDER BY id DESC LIMIT 30"
        ).fetchall()
        try:
            bot_progress = [dict(r) for r in cur.execute("SELECT * FROM bot_progress ORDER BY updated_at DESC").fetchall()]
        except sqlite3.OperationalError:
            bot_progress = []
    conn.close()
    return render_template(
        "monitor_dashboard.html",
        cards=cards,
        logs=logs,
        gemini=gemini_health,
        yesterday_run=yesterday_run,
        today_run=today_run,
        bot_progress=bot_progress,
    )


# --- Spice Nest Hub 2.0 Modular Blueprints (Optional: set SPICE_NEST_V2_ENABLED=1 to enable) ---
prepare_inventory(DB)
app.config["DB_PATH"] = DB
app.secret_key = os.environ.get("FLASK_SECRET_KEY") or secrets.token_hex(32)
app.config.update(SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_HTTPONLY=True)

_AUTOMATION_ROUTES = {
    "/api/flipkart/upload-json", "/api/meesho/upload-json", "/api/amazon/upload-json",
    "/api/amazon/watchlist/check", "/api/bot/progress",
}


# Protect all URL aliases of each download, including HEAD requests.
_ADMIN_READ_ENDPOINTS = {
    "export", "clv_export", "flipkart_export", "meesho_export",
    "api_flipkart_sku_map_export", "api_amazon_sku_map_export",
    "download_flipkart_catalog_json", "download_meesho_catalog_json",
    "download_meesho_tracker_excel", "api_buyer_monitor_export_csv",
    "api_buyer_monitor_export_history_csv", "api_bot_progress_get",
}


@app.after_request
def prevent_admin_cache(response):
    if response.mimetype == "text/html" or "Content-Disposition" in response.headers or request.endpoint in _ADMIN_READ_ENDPOINTS:
        response.cache_control.private = True
        response.cache_control.no_store = True
    return response


@app.before_request
def authorize_changes():
    if request.endpoint in _ADMIN_READ_ENDPOINTS and request.method in {"GET", "HEAD"}:
        if not _is_admin():
            return jsonify(status="ERROR", message="Admin login required"), 403
        return
    if request.method in ("GET", "HEAD", "OPTIONS") or not request.endpoint:
        return
    if request.blueprint or request.endpoint in {"admin_uploads_page", "api_gemini_chat"}:
        return
    token = os.environ.get("SPICE_NEST_AUTOMATION_TOKEN", "").strip()
    if request.path in _AUTOMATION_ROUTES and token and secrets.compare_digest(
        request.headers.get("Authorization", "").encode(), ("Bearer " + token).encode()
    ):
        return
    if not _is_admin():
        return jsonify(status="ERROR", message="Admin login required"), 403
    if request.headers.get("Sec-Fetch-Site") == "cross-site" or (
        request.origin and urllib.parse.urlsplit(request.origin).netloc != request.host
    ):
        return jsonify(status="ERROR", message="Cross-origin change rejected"), 403


if os.environ.get("SPICE_NEST_V2_ENABLED", "0") == "1":
    try:
        from db_migrations import run_migrations as _run_v2_migrations
        from auth import auth_bp as _auth_bp
        from decisions import decisions_bp as _decisions_bp
        from analytics import analytics_bp as _analytics_bp
        from reports import reports_bp as _reports_bp

        app.register_blueprint(_auth_bp)
        app.register_blueprint(_decisions_bp)
        app.register_blueprint(_analytics_bp)
        app.register_blueprint(_reports_bp)
        _run_v2_migrations(DB)
    except Exception as _v2_err:
        print(f"Warning: Spice Nest 2.0 blueprint init failed: {_v2_err}")


@app.get("/health")
def health_check():
    return jsonify({"status": "OK", "service": "spice-nest-hub"})


def _build_platform_comparison():
    """Join uploaded marketplace listings by normalized Clean SKU."""
    import sku_cleaner
    from jiomart_catalog import read_catalog

    groups = {}

    def _norm_part(part: str) -> str:
        # Ignore extra spaces, hyphens, and case so "Garlic Pickle - 200g" == "Garlic Pickle-200g"
        return "".join(ch for ch in (part or "").lower() if ch.isalnum())

    def _norm_key(clean_sku: str) -> str:
        # Order-independent exact combo key: "A + B" == "B + A", never mixes with "A" or "A + B + C"
        parts = [_norm_part(p) for p in (clean_sku or "").split("+") if _norm_part(p)]
        return "+".join(sorted(parts))

    def _ensure_group(clean_sku: str):
        k = _norm_key(clean_sku)
        if k not in groups:
            groups[k] = {
                "clean_sku": clean_sku.strip(),
                "flipkart": [],
                "meesho": [],
                "amazon": [],
                "jiomart": [],
            }
        return groups[k]

    with sqlite3.connect(DB) as conn:
        from meesho_catalog_sync import install_meesho_views
        install_meesho_views(conn)
        conn.row_factory = sqlite3.Row
        sku_cleaner.ensure_sku_map_table(conn)

        # 1. Flipkart Seller Listings
        try:
            import urllib.parse as _up
            for r in conn.execute(
                """
                SELECT l.seller_sku_id, l.listing_id, l.product_title, l.listing_status, l.mrp,
                       l.selling_price, l.prev_selling_price, l.bank_settlement, l.new_final_price, l.new_settlement,
                       m.clean_sku
                FROM flipkart_seller_listings l
                INNER JOIN sku_map m
                  ON m.raw_sku = l.seller_sku_id AND m.product_name = l.product_title
                WHERE l.is_current=1 AND m.clean_sku IS NOT NULL AND m.clean_sku != '' AND m.clean_sku NOT LIKE 'UNKNOWN:%'
                """
            ).fetchall():
                d = dict(r)
                lid = (d.get("listing_id") or "").strip()
                if lid.startswith("LST") and len(lid) >= 19:
                    pid = lid[3:19]
                    d["flipkart_url"] = f"https://www.flipkart.com/product/p/itme?pid={pid}&lid={lid}"
                elif lid:
                    d["flipkart_url"] = f"https://www.flipkart.com/product/p/itme?pid={lid}"
                else:
                    q = _up.quote_plus((d.get("product_title") or d.get("seller_sku_id") or "")[:70])
                    d["flipkart_url"] = f"https://www.flipkart.com/search?q={q}"
                g = _ensure_group(r["clean_sku"])
                g["flipkart"].append(d)
        except sqlite3.OperationalError:
            pass

        # 2. Meesho Active Catalog
        try:
            for r in conn.execute(
                """
                SELECT l.product_id, l.name, l.price, l.mrp, l.prev_price, l.product_url, m.clean_sku
                FROM verified_meesho_public_catalog l
                INNER JOIN sku_map m
                  ON m.raw_sku = l.product_id AND m.product_name = l.name
                WHERE l.in_stock = 1
                  AND m.clean_sku IS NOT NULL AND m.clean_sku != '' AND m.clean_sku NOT LIKE 'UNKNOWN:%'
                """
            ).fetchall():
                g = _ensure_group(r["clean_sku"])
                g["meesho"].append(dict(r))
        except sqlite3.OperationalError:
            pass

        # 3. Amazon Seller Inventory
        try:
            for r in conn.execute(
                """
                SELECT l.sku, l.asin, l.price, l.prev_price, l.business_price, l.quantity, m.clean_sku
                FROM amazon_seller_listings l
                INNER JOIN sku_map m
                  ON m.raw_sku = l.sku AND m.product_name = l.sku
                WHERE l.is_current=1 AND m.clean_sku IS NOT NULL AND m.clean_sku != '' AND m.clean_sku NOT LIKE 'UNKNOWN:%'
                """
            ).fetchall():
                g = _ensure_group(r["clean_sku"])
                g["amazon"].append(dict(r))
        except sqlite3.OperationalError:
            pass

        for product in read_catalog(conn):
            if product["clean_sku"]:
                _ensure_group(product["clean_sku"])["jiomart"].append(product)

        # Use recorded marketplace prices before seller uploads started.
        history = {}
        for platform, date_field in (("meesho", "scraped_at"), ("amazon", "snapshot_date"),
                                     ("flipkart", "snapshot_date")):
            table = platform + "_snapshots"
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
                if platform == "meesho":
                    table = "verified_meesho_snapshots"
                for pid, day, price in conn.execute(
                    f"SELECT product_id, substr({date_field},1,10), price FROM {table} "
                    f"WHERE price > 0 AND {date_field} IS NOT NULL ORDER BY id"
                ):
                    history.setdefault((platform, pid), {})[day] = price
        seller_history = {}
        for platform, sku, day, price in conn.execute(
            "SELECT platform, sku, day, price FROM hub_price_history ORDER BY day DESC"
        ):
            seller_history.setdefault((platform, sku), {})[day] = price

    rows = []
    for g in groups.values():
        for platform, key in (("flipkart", "seller_sku_id"), ("amazon", "sku"), ("meesho", "product_id")):
            for item in g[platform]:
                pid = item.get("product_id") or item.get("asin") or item.get("listing_id") or ""
                if platform == "flipkart" and pid.startswith("LST"):
                    pid = pid[3:19]
                daily = {**history.get((platform, pid), {}), **seller_history.get((platform, item[key]), {})}
                item["history"] = sorted(daily.items(), reverse=True)
                if platform == "meesho" and not re.match(r"^https?://", item["product_url"] or "", re.I):
                    item["product_url"] = ""
        fk_prices = [
            float(x["new_final_price"]) if x.get("new_final_price") is not None else float(x["selling_price"])
            for x in g["flipkart"]
            if (x.get("new_final_price") is not None or x.get("selling_price") is not None)
        ]
        ms_prices = [float(x["price"]) for x in g["meesho"] if x.get("price") is not None]
        az_prices = [float(x["price"]) for x in g["amazon"] if x.get("price") is not None]

        jm_prices = [item["price"] for item in g["jiomart"]
                     if item["price"] is not None and item["in_stock"] != 0]

        all_p = []
        if fk_prices:
            all_p.append(("Flipkart", min(fk_prices)))
        if ms_prices:
            all_p.append(("Meesho", min(ms_prices)))
        if az_prices:
            all_p.append(("Amazon", min(az_prices)))
        if jm_prices:
            all_p.append(("JioMart", min(jm_prices)))

        platforms_count = len(all_p)
        min_p = min(all_p, key=lambda t: t[1]) if all_p else None
        max_p = max(all_p, key=lambda t: t[1]) if all_p else None
        spread = round(max_p[1] - min_p[1], 1) if (min_p and max_p and len(all_p) >= 2) else 0.0

        rows.append(
            {
                "clean_sku": g["clean_sku"],
                "flipkart": g["flipkart"],
                "meesho": g["meesho"],
                "amazon": g["amazon"],
                "jiomart": g["jiomart"],
                "platforms_count": platforms_count,
                "lowest_platform": min_p[0] if min_p else None,
                "lowest_price": min_p[1] if min_p else None,
                "highest_platform": max_p[0] if max_p else None,
                "highest_price": max_p[1] if max_p else None,
                "spread": spread,
            }
        )

    rows.sort(key=lambda r: (-r["platforms_count"], r["clean_sku"].lower()))
    return rows


def _is_admin():
    return bool(session.get("is_admin") and os.environ.get("SPICE_NEST_ADMIN_PIN", "").strip()
                and os.environ.get("FLASK_SECRET_KEY"))


@app.context_processor
def inject_admin_mode():
    return {"is_admin": _is_admin()}


@app.route("/admin-uploads", methods=["GET", "POST"])
def admin_uploads_page():
    admin_pin = os.environ.get("SPICE_NEST_ADMIN_PIN", "").strip()
    if not admin_pin or not os.environ.get("FLASK_SECRET_KEY"):
        return render_template("admin_uploads.html", is_admin=False,
                               error="Set SPICE_NEST_ADMIN_PIN and FLASK_SECRET_KEY to enable admin access."), 503
    error = ""
    if request.method == "POST":
        entered = (request.form.get("pin") or "").strip()
        if secrets.compare_digest(entered.encode(), admin_pin.encode()):
            session["is_admin"] = True
            return redirect("/admin-uploads")
        error = "Wrong Admin PIN. Please try again."
    return render_template("admin_uploads.html", is_admin=_is_admin(), error=error)


@app.get("/admin-logout")
def admin_logout():
    session.clear()
    return redirect("/")


@app.get("/")
@app.get("/compare")
def compare_hub_page():
    rows = _build_platform_comparison()
    fk_listings = sum(len(r["flipkart"]) for r in rows)
    fk_discounted = sum(1 for r in rows for x in r["flipkart"] if x.get("new_final_price") is not None and x.get("selling_price") is not None and 0 <= x["new_final_price"] < x["selling_price"])
    az_listings = sum(len(r["amazon"]) for r in rows)
    az_in_stock = sum(1 for r in rows for x in r["amazon"] if (x.get("quantity") or 0) > 0)
    summary = {
        "total_clean_skus": len(rows),
        "all_four": sum(r["platforms_count"] == 4 for r in rows),
        "jiomart_listings": sum(len(r["jiomart"]) for r in rows),
        "jiomart_skus": sum(bool(r["jiomart"]) for r in rows),
        "all_three": sum(1 for r in rows if r["platforms_count"] == 3),
        "two_platforms": sum(1 for r in rows if r["platforms_count"] == 2),
        "one_platform": sum(1 for r in rows if r["platforms_count"] == 1),
        "flipkart_skus": sum(1 for r in rows if r["flipkart"]),
        "flipkart_listings": fk_listings,
        "flipkart_discounted": fk_discounted,
        "flipkart_regular": fk_listings - fk_discounted,
        "meesho_skus": sum(1 for r in rows if r["meesho"]),
        "meesho_listings": sum(len(r["meesho"]) for r in rows),
        "amazon_skus": sum(1 for r in rows if r["amazon"]),
        "amazon_listings": az_listings,
        "amazon_in_stock": az_in_stock,
        "amazon_out_of_stock": sum(1 for r in rows for x in r["amazon"] if x.get("quantity") == 0),
    }
    return render_template("compare_hub.html", rows=rows, summary=summary,
                           snapshot_time=now() if request.environ.get("hub.static_export") else None,
                           snapshot_css=request.environ.get("hub.static_export"))


@app.get("/api/compare")
def api_compare_hub():
    q = (request.args.get("q") or "").strip().lower()
    rows = _build_platform_comparison()
    if q:
        rows = [r for r in rows if q in r["clean_sku"].lower()]
    return jsonify({"status": "SUCCESS", "total": len(rows), "items": rows})


@app.get("/ready")
def readiness_check():
    try:
        with sqlite3.connect(DB) as c:
            c.execute("SELECT 1").fetchone()
        return jsonify({"status": "READY", "db": "connected"})
    except Exception as exc:
        return jsonify({"status": "NOT_READY", "error": str(exc)}), 503


@app.errorhandler(Exception)
def handle_api_exception(exc):
    from werkzeug.exceptions import HTTPException
    if isinstance(exc, HTTPException):
        return exc
    if request.path.startswith("/api/"):
        return jsonify({"status": "ERROR", "message": str(exc)}), 500
    raise exc


try:
    init()
except Exception as _init_err:
    print(f"Warning: startup init() failed: {_init_err}")


if __name__ == "__main__":
    # Start randomized 24-hour scheduler daemon thread
    threading.Thread(target=randomized_24h_loop, daemon=True).start()
    port = int(os.environ.get("PORT", 5000))
    print(f"Dashboard: http://0.0.0.0:{port}")
    app.run(host="0.0.0.0", port=port)

