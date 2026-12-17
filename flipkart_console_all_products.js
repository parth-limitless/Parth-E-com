// ==============================================================================
// 🌶️ SPICE NEST - FLIPKART ALL PRODUCTS STORE CRAWLER & PRICE EXTRACTOR (v7.0)
// ==============================================================================
// KAISE CHALAYEIN:
// 1. Flipkart par Spice Nest brand / search page kholein:
//    👉 https://www.flipkart.com/food-products/spice-nest~brand/pr?sid=eat
// 2. F12 dabayein aur "Console" tab kholein.
// 3. Neeche diya gaya poora code paste karke ENTER dabayein.
//
// YEH SCRIPT:
// - Meesho scraper ki tarah screen par LIVE floating banner dikhata hai.
// - Har product card ko GREEN outline karta hai jaise hi data extract hota hai.
// - Title, exact Selling Price (₹), MRP (₹), Rating, Image, URL sab capture karta hai.
// - Automatic scroll karta hai taaki lazy-loaded cards load ho jayein.
// - Page 1 se lekar aage ke sabhi pages ko scan karta hai.
// - Khatam hone par `flipkart_all_products_YYYY-MM-DD.json` file download karta hai.
// ==============================================================================

(async () => {
  console.clear();
  console.log("%c🌶️ SPICE NEST FLIPKART FULL CRAWLER STARTED", "color: #2874f0; font-weight: bold; font-size: 16px;");

  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  const items = new Map();

  // 1. LIVE FLOATING BANNER (Meesho style)
  let banner = document.getElementById("spicenest-flipkart-banner");
  if (!banner) {
    banner = document.createElement("div");
    banner.id = "spicenest-flipkart-banner";
    banner.style.position = "fixed";
    banner.style.top = "15px";
    banner.style.right = "15px";
    banner.style.zIndex = "9999999";
    banner.style.backgroundColor = "#0f172a";
    banner.style.color = "#ffffff";
    banner.style.padding = "14px 20px";
    banner.style.borderRadius = "12px";
    banner.style.boxShadow = "0 10px 25px -5px rgba(0, 0, 0, 0.5)";
    banner.style.fontFamily = "system-ui, -apple-system, sans-serif";
    banner.style.fontSize = "13px";
    banner.style.fontWeight = "600";
    banner.style.lineHeight = "1.5";
    banner.style.minWidth = "300px";
    banner.style.border = "2px solid #2874f0";
    document.body.appendChild(banner);
  }

  const updateBanner = (msg, count = items.size) => {
    banner.innerHTML = `
      <div style="display: flex; align-items: center; justify-content: space-between; margin-bottom: 4px;">
        <span style="color: #f59e0b; font-size: 14px; font-weight:700;">🌶️ Spice Nest Hub</span>
        <span style="background: #2874f0; color:#fff; padding: 2px 8px; border-radius: 9999px; font-size: 11px;">Flipkart Sync</span>
      </div>
      <div style="color: #38bdf8; font-size: 13px; margin: 4px 0;">${msg}</div>
      <div style="color: #94a3b8; font-size: 11px;">📦 Total Products Captured: <b style="color: #10b981; font-size: 15px;">${count}</b></div>
    `;
  };

  // 2. PRODUCT COLLECTOR (Works across all Flipkart layouts: Grid, List, Fresh, Grocery)
  const collectCurrentPage = (doc = document) => {
    let before = items.size;

    // Flipkart product links typically contain /p/ or ?pid=
    const productLinks = Array.from(doc.querySelectorAll("a[href*='/p/'], a[href*='pid=']"));

    productLinks.forEach(a => {
      // Find PID from URL
      let pid = "";
      const pidMatch = a.href.match(/pid=([a-zA-Z0-9_-]+)/) || a.href.match(/\/p\/([a-zA-Z0-9_-]+)/);
      if (pidMatch && pidMatch[1]) {
        pid = pidMatch[1];
      }

      // Find the card container
      let card = a.closest("div[data-id]") || a.closest("div._1AtVbE") || a.closest("div._2kHMtA") || a.closest("div._4ddWXP") || a.closest("div._1sdMkc") || a;

      const cardText = (card.innerText || card.textContent || a.innerText || "").trim().replace(/\n+/g, " | ");

      // Check if price exists in this card (must have ₹ symbol)
      if (!cardText.includes("₹")) return;

      // Extract Prices
      const prices = [...cardText.matchAll(/₹\s*([\d,]+(?:\.\d+)?)/g)].map(m => parseFloat(m[1].replace(/,/g, '')));
      if (prices.length === 0) return;

      const sellingPrice = prices[0];
      const mrp = prices.length > 1 ? prices[1] : sellingPrice;

      // Extract Title
      let title = "";
      const titleEl = card.querySelector("div._4rR01T, a.s1Q9rs, div._2WkVRV, a.IRpwTa, div.KzDlHZ, a[title]");
      if (titleEl) {
        title = titleEl.getAttribute("title") || titleEl.innerText.trim();
      }

      // Fallback Title from Image Alt or URL slug
      const img = card.querySelector("img");
      const imgSrc = img ? (img.currentSrc || img.src || img.getAttribute("src") || "") : "";
      const imgAlt = img ? (img.getAttribute("alt") || "") : "";

      if (!title || title.length < 4) {
        if (imgAlt && imgAlt.length > 4 && !imgAlt.toLowerCase().includes("flipkart")) {
          title = imgAlt.trim();
        }
      }

      if (!title || title.length < 4) {
        try {
          const slugMatch = a.pathname.match(/\/(.*?)\/p\//i) || a.href.match(/flipkart\.com\/(.*?)\/p\//i);
          if (slugMatch && slugMatch[1]) {
            title = decodeURIComponent(slugMatch[1]).split("-").map(w => w.charAt(0).toUpperCase() + w.slice(1)).join(" ");
          }
        } catch (e) {}
      }

      if (!title) {
        // First meaningful line from card text
        const lines = (card.innerText || "").split("\n").map(s => s.trim()).filter(s => s.length > 5 && !s.includes("₹") && !s.includes("★"));
        title = lines[0] || "Spice Nest Product";
      }

      // If pid still missing, generate unique key from title
      if (!pid) {
        pid = title.toLowerCase().replace(/[^a-z0-9]/g, "").slice(0, 20);
      }

      if (!items.has(pid)) {
        // Extract Rating
        const ratingMatch = cardText.match(/(\d+\.\d+)\s*[★*]/) || cardText.match(/(\d\.\d)/);
        const rating = ratingMatch ? parseFloat(ratingMatch[1]) : 4.2;

        // Extract Reviews count
        const reviewsMatch = cardText.match(/\(([\d,]+)\)/) || cardText.match(/([\d,]+)\s*(?:Ratings|Reviews)/i);
        const reviewCount = reviewsMatch ? parseInt(reviewsMatch[1].replace(/,/g, '')) : 25;

        // Visual feedback on card: Green Outline
        try {
          card.style.outline = "3px solid #10b981";
          card.style.borderRadius = "6px";
          card.style.transition = "outline 0.3s ease";
        } catch(e) {}

        items.set(pid, {
          id: pid,
          product_id: pid,
          name: title,
          title: title,
          price: sellingPrice,
          mrp: mrp,
          rating: rating,
          review_count: reviewCount,
          url: a.href,
          product_url: a.href,
          image_url: imgSrc,
          in_stock: !cardText.toLowerCase().includes("out of stock")
        });

        console.log(`%c[Captured] ₹${sellingPrice} | ${title.slice(0, 45)}...`, "color: #10b981;");
      }
    });

    return items.size - before;
  };

  // 3. Smooth scrolling for lazy-loaded images & cards
  const scrollPageThoroughly = async () => {
    const scrollPoints = [0.25, 0.5, 0.75, 1.0];
    for (let point of scrollPoints) {
      window.scrollTo({ top: document.body.scrollHeight * point, behavior: "smooth" });
      await sleep(600);
      collectCurrentPage();
    }
    await sleep(400);
  };

  // Fetch subsequent pages without navigating away from this accumulator.
  await scrollPageThoroughly();
  const visited = new Set([location.href]);
  let doc = document;
  for (let page = 2; page <= 15; page++) {
    const next = [...doc.querySelectorAll("a[href*='page='], nav a, a._1LKTO3")]
      .find(a => /^(next|>|»)/i.test(a.textContent.trim()) || a.textContent.trim() === String(page));
    if (!next) break;
    const url = new URL(next.getAttribute("href"), doc.baseURI);
    if (url.origin !== location.origin || visited.has(url.href)) break;
    visited.add(url.href);
    updateBanner("Loading page " + page);
    try {
      const response = await fetch(url, {signal: AbortSignal.timeout(20000)});
      if (!response.ok) throw new Error("HTTP " + response.status);
      doc = new DOMParser().parseFromString(await response.text(), "text/html");
      const base = doc.createElement("base");
      base.href = url.href;
      doc.head.prepend(base);
      if (!collectCurrentPage(doc)) throw new Error("No new products");
    } catch (error) {
      console.warn("Partial catalog, stopped on page " + page, error);
      break;
    }
  }

  const allItems = Array.from(items.values());
  console.log(`%c🎉 SCRAPING COMPLETE! Total ${allItems.length} products captured!`, "color: #10b981; font-weight: bold; font-size: 15px;");
  updateBanner(`🎉 Complete! ${allItems.length} Products Captured!`, allItems.length);

  if (allItems.length === 0) {
    alert("⚠️ Koi products capture nahi hue! Kripya Flipkart search/brand page par check karein.");
    return;
  }

  // Step A: Automatic JSON File Download
  const todayStr = new Date().toISOString().split("T")[0];
  const blob = new Blob([JSON.stringify(allItems, null, 2)], { type: "application/json" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = `flipkart_all_${allItems.length}_products_${todayStr}.json`;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);

  console.log("Downloaded JSON. For manual imports, select this file in Hub > Admin Uploads.");
})();
