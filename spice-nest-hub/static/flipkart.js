const panel = document.querySelector("#sellerPanel");
const table = panel.querySelector("table");
const rows = Array.from(table.tBodies[0].rows);
const search = panel.querySelector("input[type=search]");
const discount = panel.querySelector("select");
const expand = panel.querySelector("#expandListings");

function filterListings() {
  const query = search.value.trim().toLowerCase();
  let count = 0;
  for (const row of rows) {
    const text = row.cells[0].textContent + " " +
      (row.querySelector(".clean-sku-text")?.textContent || "");
    row.hidden = !text.toLowerCase().includes(query) ||
      (discount.value !== "all" && (row.dataset.hasDiscount === "1") !== (discount.value === "discounted"));
    if (!row.hidden) count++;
  }
  panel.querySelector("output").textContent = count + " of " + rows.length + " listings";
  panel.querySelector("#noListings").hidden = count > 0;
  panel.querySelector(".fk-scroll").scrollTop = 0;
}
search.addEventListener("input", filterListings);
discount.addEventListener("change", filterListings);
filterListings();

const headers = [...table.tHead.rows[0].cells];
headers.forEach((header, index) => {
  header.querySelector("button").addEventListener("click", () => {
    const ascending = header.getAttribute("aria-sort") !== "ascending";
    headers.forEach(h => h.setAttribute("aria-sort", "none"));
    header.setAttribute("aria-sort", ascending ? "ascending" : "descending");
    const value = row => index < 2 ? row.cells[index].textContent.trim() : row.cells[index].dataset.amount;
    rows.sort((a, b) => {
      const x = value(a), y = value(b);
      if (!x || !y) return Number(!x) - Number(!y);
      return (ascending ? 1 : -1) * (index < 2 ? x.localeCompare(y, "en", {numeric:true}) : Number(x) - Number(y));
    });
    table.tBodies[0].append(...rows);
    panel.querySelector(".fk-scroll").scrollTop = 0;
  });
});

function setExpanded(active) {
  panel.classList.toggle("expanded", active);
  document.body.classList.toggle("fk-expanded", active);
  expand.setAttribute("aria-pressed", String(active));
  expand.querySelector("span").textContent = active ? "Exit full screen" : "Full screen";
}
expand.addEventListener("click", async () => {
  if (document.fullscreenElement === document.documentElement) return document.exitFullscreen();
  if (panel.classList.contains("expanded")) return setExpanded(false);
  setExpanded(true);
  try { await document.documentElement.requestFullscreen?.(); } catch { /* Keep the viewport-sized layout. */ }
});
document.addEventListener("fullscreenchange", () => setExpanded(document.fullscreenElement === document.documentElement));
document.addEventListener("keydown", e => {
  if (e.key === "Escape" && !document.fullscreenElement) setExpanded(false);
});
