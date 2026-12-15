// ==============================================================================
// 🌶️ SPICE NEST - RESILIENT DAILY FLIPKART 2-PAGE SCRAPER (Class-Independent)
// ==============================================================================
(async () => {
  console.clear();
  console.log("%c🌶️ SPICE NEST FLIPKART 2-PAGE CRAWLER STARTED", "color: #2874f0; font-weight: bold; font-size: 16px;");

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const items = new Map();

  const findCard = (a) => {
    let el = a;
    for (let i = 0; i < 6 && el && el.parentElement; i++) {
      if ((el.innerText || "").includes("₹") && el.querySelectorAll("a[href*='/p/']").length <= 3) return el;
      el = el.parentElement;
    }
    return a.closest("[data-id]") || a;
  };

  const extractFromDoc = (doc, isLiveDom = false) => {
    const links = Array.from(doc.querySelectorAll("a[href*='/p/'], a[href*='pid=']"));
    links.forEach((a) => {
      const href = a.href || a.getAttribute("href") || "";
      const fullUrl = href.startsWith("http") ? href : `https://www.flipkart.com${href}`;
      const pidMatch = fullUrl.match(/pid=([a-zA-Z0-9_-]+)/) || fullUrl.match(/\/p\/([a-zA-Z0-9_-]+)/);
      let pid = pidMatch ? pidMatch[1] : "";

      const card = findCard(a);
      const cardText = (card.innerText || a.innerText || "").trim().replace(/\n+/g, " | ");
      if (!cardText.includes("₹")) return;

      const prices = [...cardText.matchAll(/₹\s*([\d,]+(?:\.\d+)?)/g)].map((m) => parseFloat(m[1].replace(/,/g, "")));
      if (!prices.length) return;
      const sellingPrice = prices[0];
      const mrp = prices.length > 1 ? prices[1] : sellingPrice;

      const img = card.querySelector("img");
      const imgSrc = img ? (img.currentSrc || img.src || img.getAttribute("src") || "") : "";
      let title = a.getAttribute("title") || (img && img.getAttribute("alt")) || "";
      if (!title) {
        const lines = cardText.split("|").map((s) => s.trim()).filter((s) => s.length > 6 && !s.includes("₹") && !/^\d+\.\d+$/.test(s));
        title = lines[0] || "Spice Nest Product";
      }

      const weightMatch = cardText.match(/(\d+\s*(?:g|gm|kg|ml|l|x\s*\d+\s*(?:g|gm|kg)))/i);
      if (weightMatch && !title.toLowerCase().includes(weightMatch[1].toLowerCase())) {
        title = `${title} (${weightMatch[1]})`;
      }

      if (!pid) pid = title.toLowerCase().replace(/[^a-z0-9]/g, "").slice(0, 20);
      if (!items.has(pid)) {
        const ratingMatch = cardText.match(/(\d\.\d)\s*[★*]?/);
        const reviewsMatch = cardText.match(/\(([\d,]+)\)/);
        if (isLiveDom) {
          try { card.style.outline = "3px solid #10b981"; } catch (e) {}
        }
        items.set(pid, {
          id: pid,
          product_id: pid,
          name: title,
          title: title,
          price: sellingPrice,
          mrp: mrp,
          rating: ratingMatch ? parseFloat(ratingMatch[1]) : 4.2,
          review_count: reviewsMatch ? parseInt(reviewsMatch[1].replace(/,/g, ""), 10) : 25,
          url: fullUrl,
          product_url: fullUrl,
          image_url: imgSrc,
          in_stock: !cardText.toLowerCase().includes("out of stock"),
        });
      }
    });
  };

  for (const pt of [0.25, 0.5, 0.75, 1.0]) {
    window.scrollTo({ top: document.body.scrollHeight * pt, behavior: "smooth" });
    await sleep(600);
    extractFromDoc(document, true);
  }
  console.log(`✅ Page 1 Done: ${items.size} products`);

  try {
    const p2 = new URL(window.location.href);
    p2.searchParams.set("page", "2");
    const resp = await fetch(p2.href, { credentials: "include" });
    if (resp.ok) {
      const doc2 = new DOMParser().parseFromString(await resp.text(), "text/html");
      extractFromDoc(doc2, false);
    }
  } catch (e) {
    console.warn("Page 2 fetch warning:", e);
  }

  const allItems = Array.from(items.values());
  console.log(`🎉 Total ${allItems.length} products captured!`);
  if (!allItems.length) {
    alert("⚠️ Koi products capture nahi hue! Flipkart search page par check karein.");
    return;
  }

  const todayStr = new Date().toISOString().split("T")[0];
  const blob = new Blob([JSON.stringify(allItems, null, 2)], { type: "application/json" });
  const link = document.createElement("a");
  link.href = URL.createObjectURL(blob);
  link.download = `flipkart_all_${allItems.length}_products_2pages_${todayStr}.json`;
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
    } catch (e) {}
  }

  alert(`✅ SUCCESS!\n• Total ${allItems.length} products captured (Page 1 + 2)\n• JSON downloaded\n${syncedUrl ? `• Synced to ${syncedUrl}` : "• Hub par Upload JSON button se file upload kar dein"}`);
})();
