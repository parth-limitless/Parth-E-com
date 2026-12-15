// ==============================================================================
// 🌶️ SPICE NEST - HUMAN-LIKE FLIPKART PACK-OF + GRAM VARIANT SCRAPER
// ==============================================================================
(async () => {
  console.clear();
  console.log("%c🌶️ SPICE NEST FLIPKART DEEP VARIANT CRAWLER STARTED", "color: #2874f0; font-weight: bold; font-size: 16px;");

  const humanSleep = () => new Promise((r) => setTimeout(r, 400 + Math.floor(Math.random() * 500)));
  const items = new Map();
  const queuedUrls = new Map();

  const getPid = (url, fallback = "") => {
    const m = (url || "").match(/[?&]pid=([A-Z0-9_-]+)/i) || (url || "").match(/\/p\/([a-zA-Z0-9_-]+)/);
    return (fallback || (m && m[1]) || "").trim();
  };

  const extractPriceMrp = (text) => {
    const clean = (text || "").replace(/₹\s*[\d,]+(?:\.\d+)?\s*\/\s*[\d.]*\s*(?:g|gm|kg|ml|l|unit|pc)/gi, "");
    const nums = [...clean.matchAll(/₹\s*([\d,]+(?:\.\d+)?)/g)]
      .map((m) => parseFloat(m[1].replace(/,/g, "")))
      .filter((n) => !isNaN(n) && n > 0);
    if (!nums.length) return null;
    const price = nums[0];
    const mrp = nums.find((n, i) => i > 0 && n >= price) || price;
    return { price, mrp };
  };

  const findCard = (a) => {
    let el = a;
    for (let i = 0; i < 6 && el && el.parentElement; i++) {
      if ((el.innerText || "").includes("₹") && el.querySelectorAll("a[href*='/p/']").length <= 3) return el;
      el = el.parentElement;
    }
    return a.closest("[data-id]") || a;
  };

  const parseListingDoc = (doc, highlight = false) => {
    let added = 0;
    for (const a of doc.querySelectorAll("a[href*='/p/'], a[href*='pid=']")) {
      const href = a.href || a.getAttribute("href") || "";
      const product_url = new URL(href, location.origin).href;
      const product_id = getPid(product_url);
      if (!product_id || queuedUrls.has(product_id)) continue;

      const card = findCard(a);
      const rawText = (card.innerText || card.textContent || "").replace(/\s+/g, " ").trim();
      const pm = extractPriceMrp(rawText);
      if (!pm) continue;

      const img = card.querySelector("img");
      const image_url = img ? (img.currentSrc || img.getAttribute("src") || "") : "";
      let name = (a.getAttribute("title") || (img && img.getAttribute("alt")) || "").replace(/\s+/g, " ").trim();
      if (!name) {
        const lines = rawText.split("|").map((s) => s.trim()).filter((s) => s.length > 6 && !s.includes("₹"));
        name = lines[0] || "Spice Nest Product";
      }

      queuedUrls.set(product_id, product_url);
      items.set(product_id, {
        product_id,
        name,
        price: pm.price,
        mrp: pm.mrp,
        rating: 4.2,
        review_count: 0,
        product_url,
        image_url,
        in_stock: !/(out of stock|currently unavailable|sold out)/i.test(rawText),
      });
      added++;
      if (highlight) {
        try { card.style.outline = "3px solid #10b981"; } catch (e) {}
      }
    }
    return added;
  };

  const parsePdpHtml = (html, url, fallbackPid) => {
    const doc = new DOMParser().parseFromString(html, "text/html");
    const product_id = getPid(url, fallbackPid);

    let ld = null;
    for (const s of doc.querySelectorAll('script[type="application/ld+json"]')) {
      try {
        const parsed = JSON.parse(s.textContent);
        const arr = Array.isArray(parsed) ? parsed : [parsed];
        const prod = arr.find((x) => x && x["@type"] === "Product");
        if (prod) { ld = prod; break; }
      } catch (_) {}
    }

    const bodyText = (doc.body ? doc.body.textContent : "").replace(/\s+/g, " ");
    const qtyMatch = bodyText.match(/Selected Quantity:\s*([0-9x×.\s]+(?:g|gm|kg|ml|l))/i);
    const packMatch = bodyText.match(/Selected Pack of:\s*(\d+)/i);
    const selectedQty = qtyMatch ? qtyMatch[1].trim() : "";
    const selectedPack = packMatch ? `Pack of ${packMatch[1].trim()}` : "";

    let name = (ld && ld.name) || (doc.querySelector("h1") || {}).textContent || (doc.title || "").split("Price in India")[0] || "";
    name = name.replace(/\s+/g, " ").trim();
    if (selectedQty && name && !name.toLowerCase().includes(selectedQty.toLowerCase().replace(/\s+/g, ""))) {
      name = `${name} (${selectedQty})`;
    }
    if (selectedPack && name && !name.toLowerCase().includes(selectedPack.toLowerCase())) {
      name = `${name} [${selectedPack}]`;
    }

    const offer = ld && ld.offers ? (Array.isArray(ld.offers) ? ld.offers[0] : ld.offers) : null;
    let price = offer && offer.price ? parseFloat(offer.price) : 0;
    if (!price) {
      const pm = extractPriceMrp(bodyText);
      if (pm) price = pm.price;
    }
    const mrp = price;
    const rating = ld && ld.aggregateRating && ld.aggregateRating.ratingValue ? parseFloat(ld.aggregateRating.ratingValue) : 4.2;
    const review_count = ld && ld.aggregateRating && (ld.aggregateRating.ratingCount || ld.aggregateRating.reviewCount)
      ? parseInt(ld.aggregateRating.ratingCount || ld.aggregateRating.reviewCount, 10) : 0;
    const image_url = (ld && ld.image ? (Array.isArray(ld.image) ? ld.image[0] : ld.image) : "") || "";
    const in_stock = offer && offer.availability
      ? !/OutOfStock/i.test(offer.availability)
      : !/(currently out of stock|sold out|currently unavailable)/i.test(bodyText);

    // Follow BOTH Quantity/Gram links (340g, 370g, 740g, 1kg) AND Pack-of links (1, 2, 3, 4)
    const siblingLinks = [];
    for (const a of doc.querySelectorAll("a[href*='/p/'][href*='pid=']")) {
      const txt = (a.textContent || "").replace(/\s+/g, " ").trim();
      const isQty = /^\d+(?:\.\d+)?\s*(?:[x×]\s*\d+(?:\.\d+)?)?\s*(?:g|gm|kg|ml|l)\b/i.test(txt);
      const isPack = /^(?:pack\s*of\s*)?[1-9]\d?$/i.test(txt);
      if (isQty || isPack) {
        const href = new URL(a.getAttribute("href"), location.origin).href;
        const spid = getPid(href);
        if (spid) siblingLinks.push({ pid: spid, url: href });
      }
    }

    return {
      item: (product_id && name && price > 0)
        ? { product_id, name, price, mrp, rating, review_count, product_url: url, image_url, in_stock }
        : null,
      siblingLinks,
    };
  };

  console.log("🚀 Step 1: Scanning listing pages...");
  parseListingDoc(document, true);
  const curPage = parseInt(new URL(location.href).searchParams.get("page") || "1", 10);
  for (let p = 1; p <= 5; p++) {
    if (p === curPage) continue;
    const u = new URL(location.href);
    u.searchParams.set("page", String(p));
    try {
      const resp = await fetch(u.href, { credentials: "include" });
      if (!resp.ok) break;
      const doc = new DOMParser().parseFromString(await resp.text(), "text/html");
      const added = parseListingDoc(doc, false);
      if (added === 0 && p > curPage) break;
    } catch (_) { break; }
  }

  const streamOneItem = async (item, done, total, errorMsg = "") => {
    for (const hub of ["https://parth-e-com.onrender.com", "http://localhost:5000"]) {
      try {
        if (item) {
          await fetch(`${hub}/api/flipkart/upload-json`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify([item]),
          });
        }
        await fetch(`${hub}/api/bot/progress`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            platform: "flipkart",
            done,
            total,
            current_sku: item ? `${item.product_id} - ${item.name.slice(0, 60)}` : "Completed",
            status: errorMsg ? "ERROR" : (done >= total ? "DONE" : "RUNNING"),
            error: errorMsg,
          }),
        });
        break;
      } catch (_) {}
    }
  };

  console.log(`🔍 Step 2: Human-like live streaming scan of ${queuedUrls.size} base products...`);
  const visited = new Set();
  const queue = Array.from(queuedUrls.entries());
  while (queue.length > 0) {
    const [pid, url] = queue.shift();
    if (visited.has(pid)) continue;
    visited.add(pid);
    try {
      const resp = await fetch(url, { credentials: "include" });
      if (resp.ok) {
        const { item, siblingLinks } = parsePdpHtml(await resp.text(), url, pid);
        if (item) {
          items.set(item.product_id, item);
          await streamOneItem(item, visited.size, queuedUrls.size);
        }
        for (const s of siblingLinks) {
          if (!visited.has(s.pid) && !queuedUrls.has(s.pid)) {
            queuedUrls.set(s.pid, s.url);
            queue.push([s.pid, s.url]);
          }
        }
      }
    } catch (e) {
      await streamOneItem(null, visited.size, queuedUrls.size, String(e));
    }
    if (visited.size % 10 === 0 || queue.length === 0) {
      console.log(`⏳ Live stream: ${visited.size}/${queuedUrls.size} | Total SKUs: ${items.size}`);
    }
    await humanSleep();
  }

  const allItems = Array.from(items.values());
  const todayStr = new Date().toISOString().split("T")[0];
  const fileName = `flipkart_all_variants_${allItems.length}_products_${todayStr}.json`;
  const link = document.createElement("a");
  link.href = URL.createObjectURL(new Blob([JSON.stringify(allItems, null, 2)], { type: "application/json" }));
  link.download = fileName;
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);

  let syncedUrl = "";
  for (const hub of ["https://parth-e-com.onrender.com", "http://localhost:5000"]) {
    try {
      const res = await fetch(`${hub}/api/flipkart/upload-json`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(allItems),
      });
      if (res.ok) { syncedUrl = hub; break; }
    } catch (_) {}
  }

  alert(`✅ DONE!\n• Total ${allItems.length} exact SKUs (Pack-of + Gram variants) captured!\n• Downloaded: ${fileName}\n${syncedUrl ? `• Synced to ${syncedUrl}` : "• Hub par Upload JSON se file upload kar dein"}`);
})();
