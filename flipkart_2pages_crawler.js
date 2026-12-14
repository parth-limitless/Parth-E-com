// Spice Nest Hub - Flipkart ALL Pages + ALL Size Variants Deep Scraper (F12 Console)
// Open any Spice Nest Flipkart brand page (page=1 or page=2), press F12 -> Console -> paste -> Enter.
// Captures every listing card across all pages + visits each PDP in background to capture all size/quantity variants (~73+ SKUs).
(async () => {
  const HUB_API = "http://localhost:5000/api/flipkart/upload-json";
  const MAX_PAGES = 10;
  const DELAY_MS = 250; // polite delay between background PDP fetches
  const sleep = ms => new Promise(r => setTimeout(r, ms));

  const items = new Map();       // pid -> product object
  const queuedUrls = new Map();  // pid -> pdp url to inspect for variants

  const getPid = (url, fallback = "") => {
    const m = (url || "").match(/[?&]pid=([A-Z0-9_-]+)/i) || (url || "").match(/\/p\/([a-zA-Z0-9_-]+)/);
    return (fallback || (m && m[1]) || "").trim();
  };

  const extractPriceMrp = (text) => {
    const clean = (text || "").replace(/₹\s*[\d,]+(?:\.\d+)?\s*\/\s*[\d.]*\s*(?:g|gm|kg|ml|l|unit|pc)/gi, "");
    const nums = [...clean.matchAll(/₹\s*([\d,]+(?:\.\d+)?)/g)]
      .map(m => parseFloat(m[1].replace(/,/g, "")))
      .filter(n => !isNaN(n) && n > 0);
    if (!nums.length) return null;
    const price = nums[0];
    const mrp = nums.find((n, i) => i > 0 && n >= price) || price;
    return { price, mrp };
  };

  const parseListingDoc = (doc, highlight) => {
    let added = 0;
    let cards = Array.from(doc.querySelectorAll("div[data-id]"));
    if (!cards.length) {
      cards = Array.from(new Set(
        Array.from(doc.querySelectorAll("a[href*='/p/'], a[href*='pid=']"))
          .map(a => a.closest("div._1AtVbE, div._2kHMtA, div._4ddWXP, div._1sdMkc") || a.parentElement)
          .filter(Boolean)
      ));
    }
    for (const card of cards) {
      const link = card.querySelector("a[href*='/p/'], a[href*='pid=']");
      if (!link) continue;
      const product_url = new URL(link.getAttribute("href"), location.origin).href;
      const product_id = getPid(product_url, card.getAttribute("data-id"));
      if (!product_id || items.has(product_id)) continue;

      const rawText = (card.innerText || card.textContent || "").replace(/\s+/g, " ").trim();
      const pm = extractPriceMrp(rawText);
      if (!pm) continue;

      const img = card.querySelector("img");
      const image_url = img ? (img.currentSrc || img.getAttribute("src") || "") : "";
      const titleEl = card.querySelector("a[title], div._4rR01T, div.KzDlHZ, a.s1Q9rs, a.wjcEIp, a.IRpwTa");
      let name = ((titleEl && (titleEl.getAttribute("title") || titleEl.textContent)) || (img && img.getAttribute("alt")) || "")
        .replace(/\s+/g, " ").trim();
      if (!name || name.length < 3) continue;

      const wMatch = rawText.match(/\b(\d+\s*[x×]\s*\d+\s*(?:g|gm|kg|ml|l)|\d+(?:\.\d+)?\s*(?:g|gm|kg|ml|l))\b/i);
      if (wMatch && !name.toLowerCase().includes(wMatch[1].toLowerCase().replace(/\s+/g, ""))) {
        name = `${name} (${wMatch[1].replace(/\s+/g, " ")})`;
      }

      const ratingEl = card.querySelector("div.XQDdHH, div._3LWZlK");
      const rMatch = (ratingEl ? ratingEl.textContent : rawText).match(/\b([1-5](?:\.\d)?)\b/);
      const revMatch = rawText.match(/\(([\d,]+)\)/) || rawText.match(/([\d,]+)\s*(?:Ratings|Reviews)/i);

      items.set(product_id, {
        product_id,
        name,
        price: pm.price,
        mrp: pm.mrp,
        rating: rMatch ? parseFloat(rMatch[1]) : 4.2,
        review_count: revMatch ? parseInt(revMatch[1].replace(/,/g, ""), 10) : 0,
        product_url,
        image_url,
        in_stock: !/(out of stock|currently unavailable|sold out)/i.test(rawText)
      });
      queuedUrls.set(product_id, product_url);
      added++;
      if (highlight) {
        card.style.outline = "3px solid #10b981";
        card.style.borderRadius = "6px";
      }
    }
    return added;
  };

  const parsePdpHtml = (html, url, fallbackPid) => {
    const doc = new DOMParser().parseFromString(html, "text/html");
    const product_id = getPid(url, fallbackPid);

    // 1. Try Schema.org JSON-LD Product block (most accurate title, price, rating, image)
    let ld = null;
    for (const s of doc.querySelectorAll('script[type="application/ld+json"]')) {
      try {
        const parsed = JSON.parse(s.textContent);
        const arr = Array.isArray(parsed) ? parsed : [parsed];
        const prod = arr.find(x => x && x["@type"] === "Product");
        if (prod) { ld = prod; break; }
      } catch (_) {}
    }

    const bodyText = (doc.body ? doc.body.textContent : "").replace(/\s+/g, " ");
    const qtyMatch = bodyText.match(/Selected Quantity:\s*([0-9x×.\s]+(?:g|gm|kg|ml|l))/i);
    const selectedQty = qtyMatch ? qtyMatch[1].trim() : "";

    let name = (ld && ld.name) ||
      (doc.querySelector("h1, span.VU-ZEz, span.B_NuCI") || {}).textContent ||
      (doc.title || "").split("Price in India")[0] || "";
    name = name.replace(/\s+/g, " ").trim();
    if (selectedQty && name && !name.toLowerCase().includes(selectedQty.toLowerCase().replace(/\s+/g, ""))) {
      name = `${name} (${selectedQty})`;
    }

    const offer = ld && ld.offers ? (Array.isArray(ld.offers) ? ld.offers[0] : ld.offers) : null;
    let price = offer && offer.price ? parseFloat(offer.price) : 0;

    // Extract MRP & fallback price from DOM price area
    const priceEl = doc.querySelector("div.Nx9bqj.CxhGGd, div._30jeq3._16Jk6d, div.Nx9bqj, div._30jeq3");
    const mrpEl = doc.querySelector("div.yRaY8j.A68aAq, div._3I9_wc._2p6lqe, div.yRaY8j, div._3I9_wc, del");
    if (!price && priceEl) {
      const pm = extractPriceMrp(priceEl.textContent);
      if (pm) price = pm.price;
    }
    let mrp = price;
    if (mrpEl) {
      const mm = extractPriceMrp(mrpEl.textContent);
      if (mm && mm.price >= price) mrp = mm.price;
    }

    const rating = ld && ld.aggregateRating && ld.aggregateRating.ratingValue
      ? parseFloat(ld.aggregateRating.ratingValue)
      : 4.2;
    const review_count = ld && ld.aggregateRating && (ld.aggregateRating.ratingCount || ld.aggregateRating.reviewCount)
      ? parseInt(ld.aggregateRating.ratingCount || ld.aggregateRating.reviewCount, 10)
      : 0;
    const image_url = (ld && ld.image ? (Array.isArray(ld.image) ? ld.image[0] : ld.image) : "") ||
      (doc.querySelector("img.DByuf4, img._396cs4, img._2r_T1I") || {}).src || "";
    const in_stock = offer && offer.availability
      ? !/OutOfStock/i.test(offer.availability)
      : !/(currently out of stock|sold out|currently unavailable)/i.test(bodyText);

    // 2. Discover sibling quantity/size variant links (e.g., 120 g, 2x160 g, 2x285 g)
    const siblingLinks = [];
    for (const a of doc.querySelectorAll("a[href*='/p/'][href*='pid=']")) {
      const txt = (a.textContent || "").replace(/\s+/g, " ").trim();
      if (/^\d+(?:\.\d+)?\s*(?:[x×]\s*\d+(?:\.\d+)?)?\s*(?:g|gm|kg|ml|l)\b/i.test(txt)) {
        const href = new URL(a.getAttribute("href"), location.origin).href;
        const spid = getPid(href);
        if (spid) siblingLinks.push({ pid: spid, url: href });
      }
    }

    return {
      item: (product_id && name && price > 0)
        ? { product_id, name, price, mrp, rating, review_count, product_url: url, image_url, in_stock }
        : null,
      siblingLinks
    };
  };

  // STEP 1: Scrape ALL listing pages (always starts from page=1..N even if you are on page=2)
  console.log("🚀 Step 1: Scanning all Flipkart listing pages...");
  const curPage = parseInt(new URL(location.href).searchParams.get("page") || "1", 10);
  parseListingDoc(document, true);
  console.log(`✅ Current page (${curPage}) scanned: ${items.size} base products`);

  for (let p = 1; p <= MAX_PAGES; p++) {
    if (p === curPage) continue;
    const u = new URL(location.href);
    u.searchParams.set("page", String(p));
    try {
      const resp = await fetch(u.href, { credentials: "include" });
      if (!resp.ok) break;
      const doc = new DOMParser().parseFromString(await resp.text(), "text/html");
      const added = parseListingDoc(doc, false);
      console.log(`📄 Listing Page ${p}: +${added} base products (Total: ${items.size})`);
      if (added === 0 && p > curPage) break;
    } catch (e) {
      console.warn(`⚠️ Listing Page ${p} stopped:`, e.message);
      break;
    }
  }

  // STEP 2: Visit each PDP in background to expand ALL size/quantity variants (~73+ total)
  console.log(`🔍 Step 2: Checking ${queuedUrls.size} products for hidden size variants (120g / 200g / 500g / 1kg / combos)...`);
  const visitedPids = new Set();
  const queue = Array.from(queuedUrls.entries()); // [pid, url]

  while (queue.length > 0) {
    const [pid, url] = queue.shift();
    if (visitedPids.has(pid)) continue;
    visitedPids.add(pid);

    try {
      const resp = await fetch(url, { credentials: "include" });
      if (resp.ok) {
        const { item, siblingLinks } = parsePdpHtml(await resp.text(), url, pid);
        if (item) items.set(item.product_id, item); // upgrade listing entry with exact PDP price/title/MRP
        for (const s of siblingLinks) {
          if (!visitedPids.has(s.pid) && !queuedUrls.has(s.pid)) {
            queuedUrls.set(s.pid, s.url);
            queue.push([s.pid, s.url]);
          }
        }
      }
    } catch (_) {}

    if (visitedPids.size % 10 === 0 || queue.length === 0) {
      console.log(`⏳ Deep scan progress: ${visitedPids.size}/${queuedUrls.size} checked | Total exact SKUs: ${items.size}`);
    }
    await sleep(DELAY_MS);
  }

  const data = Array.from(items.values());
  console.table(data.slice(0, 20).map(({ product_id, name, price, mrp, rating, review_count, in_stock }) => ({
    product_id, name: name.slice(0, 50), price, mrp, rating, review_count, in_stock
  })));

  // STEP 3: Download JSON backup
  const today = new Date().toISOString().slice(0, 10);
  const fileName = `flipkart_all_variants_${data.length}_products_${today}.json`;
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: "application/json" }));
  a.download = fileName;
  document.body.appendChild(a);
  a.click();
  a.remove();

  // STEP 4: Auto-sync to Spice Nest Hub (localhost:5000)
  try {
    const res = await fetch(HUB_API, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(data)
    });
    const out = await res.json();
    if (res.ok && out.status === "SUCCESS") {
      console.log("🚀 Synced to Spice Nest Hub:", out);
      alert(`✅ Done! Total ${data.length} exact products & size variants scraped, downloaded (${fileName}), & synced to localhost:5000/flipkart-seller!`);
    } else {
      alert(`✅ ${data.length} products downloaded (${fileName}). Upload manually on localhost:5000/flipkart-seller.`);
    }
  } catch (err) {
    alert(`✅ ${data.length} products downloaded (${fileName}). Start localhost:5000 to auto-sync.`);
  }
})();
