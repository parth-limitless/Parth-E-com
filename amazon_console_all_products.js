// Spice Nest Hub - Amazon Storefront ALL Categories + ALL Variants Deep Scraper (F12 Console)
// Open: https://www.amazon.in/stores/page/54C3EB80-81B4-4B00-A314-8F6B1E20955A
// Paste in F12 -> Console -> Enter. Scans all category tabs + expands all Flavour/Pack variants per ASIN.
(async () => {
  const HUB_API = "http://localhost:5000/api/amazon/upload-json";
  const DELAY_MS = 300;
  const sleep = ms => new Promise(r => setTimeout(r, ms));

  const items = new Map();       // asin -> product object
  const queuedAsins = new Set(); // all ASINs to fetch PDP for
  const visitedAsins = new Set();

  const extractAsin = (str) => {
    const m = (str || "").match(/\/dp\/([A-Z0-9]{10})/i) || (str || "").match(/[?&]asin=([A-Z0-9]{10})/i);
    return m ? m[1].toUpperCase() : "";
  };

  const collectAsinsFromDoc = (doc) => {
    let added = 0;
    for (const el of doc.querySelectorAll("[data-asin], a[href*='/dp/']")) {
      const a1 = (el.getAttribute("data-asin") || "").trim().toUpperCase();
      const a2 = extractAsin(el.getAttribute("href") || "");
      const asin = /^[A-Z0-9]{10}$/.test(a1) ? a1 : a2;
      if (asin && !asin.startsWith("000") && !queuedAsins.has(asin)) {
        queuedAsins.add(asin);
        added++;
      }
    }
    return added;
  };

  const parsePrice = (txt) => {
    const m = (txt || "").replace(/,/g, "").match(/₹\s*(\d+(?:\.\d+)?)/) || (txt || "").replace(/,/g, "").match(/(\d+(?:\.\d+)?)/);
    return m ? parseFloat(m[1]) : 0;
  };

  const parsePdpHtml = (html, asin) => {
    const doc = new DOMParser().parseFromString(html, "text/html");
    const titleEl = doc.querySelector("#productTitle, h1#title span, h1 span");
    const name = (titleEl ? titleEl.textContent : "").replace(/\s+/g, " ").trim();

    // Selling Price (buybox / corePrice)
    const priceEl = doc.querySelector(
      "#corePriceDisplay_desktop_feature_div .a-price:not(.a-text-price) .a-offscreen, " +
      "#corePrice_feature_div .a-price:not(.a-text-price) .a-offscreen, " +
      ".apexPriceToPay .a-offscreen, .a-price:not(.a-text-price) .a-offscreen"
    );
    let price = priceEl ? parsePrice(priceEl.textContent) : 0;
    if (!price) {
      const whole = doc.querySelector("#corePriceDisplay_desktop_feature_div .a-price-whole, .a-price-whole");
      if (whole) price = parsePrice(whole.textContent);
    }

    // MRP
    const mrpEl = doc.querySelector(
      "#corePriceDisplay_desktop_feature_div .a-text-price .a-offscreen, " +
      "#corePrice_feature_div .a-text-price .a-offscreen, " +
      ".basisPrice .a-text-price .a-offscreen"
    );
    let mrp = mrpEl ? parsePrice(mrpEl.textContent) : price;
    if (mrp < price) mrp = price;

    // Rating & Reviews
    const rMatch = ((doc.querySelector("#acrPopover, span[data-hook='rating-out-of-text']") || {}).textContent || "").match(/(\d\.\d)/);
    const rating = rMatch ? parseFloat(rMatch[1]) : 4.2;
    const revMatch = ((doc.querySelector("#acrCustomerReviewText") || {}).textContent || "").match(/([\d,]+)/);
    const review_count = revMatch ? parseInt(revMatch[1].replace(/,/g, ""), 10) : 0;

    // Image & Stock
    const imgEl = doc.querySelector("#landingImage, #imgBlkFront, img[data-old-hires]");
    const img = imgEl ? (imgEl.getAttribute("data-old-hires") || imgEl.getAttribute("src") || "") : "";
    const availTxt = ((doc.querySelector("#availability") || {}).textContent || "").toLowerCase();
    const in_stock = !/(currently unavailable|out of stock|sold out)/i.test(availTxt);

    // Discover sibling Flavour + Pack Size ASINs from dimensionToAsinMap & #twister
    const siblings = new Set();
    const mapMatch = html.match(/"dimensionToAsinMap"\s*:\s*(\{[^}]+\})/);
    if (mapMatch) {
      for (const m of mapMatch[1].matchAll(/"([A-Z0-9]{10})"/g)) siblings.add(m[1]);
    }
    for (const el of doc.querySelectorAll("#twister [data-csa-c-asin], #twister [data-dp-url], #twister a[href*='/dp/']")) {
      const a1 = (el.getAttribute("data-csa-c-asin") || "").trim().toUpperCase();
      const a2 = extractAsin(el.getAttribute("data-dp-url") || el.getAttribute("href") || "");
      if (/^[A-Z0-9]{10}$/.test(a1)) siblings.add(a1);
      if (a2) siblings.add(a2);
    }

    return {
      item: (name && price > 0) ? {
        id: asin, product_id: asin, asin, name, price, mrp, rating, review_count,
        url: `https://www.amazon.in/dp/${asin}`, img, in_stock
      } : null,
      siblings: Array.from(siblings)
    };
  };

  // STEP 1: Collect ASINs from current Storefront page + all category tabs
  console.log("🚀 Step 1: Scanning Amazon Storefront categories...");
  collectAsinsFromDoc(document);

  const catUrls = new Set([location.href]);
  for (const a of document.querySelectorAll("a[href*='/stores/page/']")) {
    const href = new URL(a.getAttribute("href"), location.origin).href;
    catUrls.add(href.split("#")[0]);
  }
  console.log(`📂 Found ${catUrls.size} Storefront category/page URLs`);

  for (const catUrl of catUrls) {
    if (catUrl === location.href.split("#")[0]) continue;
    try {
      const resp = await fetch(catUrl, { credentials: "include" });
      if (resp.ok) {
        const doc = new DOMParser().parseFromString(await resp.text(), "text/html");
        const added = collectAsinsFromDoc(doc);
        console.log(`📄 Category scanned: +${added} ASINs (Total queued: ${queuedAsins.size})`);
      }
    } catch (_) {}
    await sleep(200);
  }

  // STEP 2: Fetch each ASIN's PDP in background & expand all Flavour/Pack Size variants
  console.log(`🔍 Step 2: Fetching ${queuedAsins.size} base ASINs & expanding all size/flavour variants...`);
  const queue = Array.from(queuedAsins);

  while (queue.length > 0) {
    const asin = queue.shift();
    if (visitedAsins.has(asin)) continue;
    visitedAsins.add(asin);

    try {
      const resp = await fetch(`https://www.amazon.in/dp/${asin}?th=1&psc=1`, { credentials: "include" });
      if (resp.ok) {
        const { item, siblings } = parsePdpHtml(await resp.text(), asin);
        if (item) items.set(item.asin, item);
        for (const s of siblings) {
          if (!visitedAsins.has(s) && !queuedAsins.has(s)) {
            queuedAsins.add(s);
            queue.push(s);
          }
        }
      }
    } catch (_) {}

    if (visitedAsins.size % 5 === 0 || queue.length === 0) {
      console.log(`⏳ Progress: ${visitedAsins.size}/${queuedAsins.size} ASINs checked | Exact products captured: ${items.size}`);
    }
    await sleep(DELAY_MS);
  }

  const data = Array.from(items.values());
  if (!data.length) {
    alert("⚠️ 0 products captured. Make sure you are logged in / on the Spice Nest Amazon Storefront.");
    return;
  }

  console.table(data.slice(0, 20).map(({ asin, name, price, mrp, rating, in_stock }) => ({
    asin, name: name.slice(0, 50), price, mrp, rating, in_stock
  })));

  // STEP 3: Download JSON
  const today = new Date().toISOString().slice(0, 10);
  const fileName = `amazon_all_variants_${data.length}_products_${today}.json`;
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: "application/json" }));
  a.download = fileName;
  document.body.appendChild(a);
  a.click();
  a.remove();

  // STEP 4: Auto-sync to Spice Nest Hub (/amazon-seller)
  try {
    const res = await fetch(HUB_API, {
      method: "POST",
      headers: { "Content-Type": "application/json", "Accept": "application/json" },
      body: JSON.stringify(data)
    });
    if (res.ok) {
      alert(`🎉 Done! ${data.length} Amazon products & variants scraped, downloaded (${fileName}), & synced to localhost:5000/amazon-seller!`);
    } else {
      alert(`✅ ${data.length} products downloaded (${fileName}). Upload manually on localhost:5000/amazon-seller.`);
    }
  } catch (_) {
    alert(`✅ ${data.length} products downloaded (${fileName}). Upload manually on localhost:5000/amazon-seller.`);
  }
})();
