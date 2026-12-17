"""Hybrid SKU-name cleaner and strict QA checker for Spice Nest.

1. Looks up (raw_sku, product_name) in SQLite `sku_map` (zero LLM calls on cache hit).
2. Applies deterministic Python rules for known patterns.
3. Calls local Qwen via Ollama only for new/unknown SKUs (cleaner + strict QA at temp 0).
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import re
import sqlite3
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

OLLAMA_BASE_URL = os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/")
DEFAULT_MODEL = os.environ.get("SPICE_NEST_SKU_MODEL", "qwen2.5:7b-instruct")

CLEANER_SYSTEM_PROMPT = """You are a SKU-name cleaner for "Spice Nest", an Indian e-commerce seller (Meesho, Flipkart, Amazon, Blinkit, JioMart).

TASK
For each input line (a raw SKU code and/or a marketplace product title), return ONE clean SKU name. Return ONLY the clean names, one per line, in the same order as the input. No explanation, no numbering, no extra text.

OUTPUT FORMAT
- Single product:  "<Product> - <size>"            e.g. "Garlic Pickle - 200g"
- Pack of N (N>=2): "<Product> - <size> (Pack of N)" e.g. "Garlic Pickle - 200g (Pack of 3)"
- "Pack of 1" is never written. Drop it.
- Combo / two different items: join with " + "     e.g. "Mix Pickle - 200g + Garlic Pickle - 500g"
- Sizes: grams as "200g", "500g", "750g", "370g"; 1000g as "1 Kg"; liquids as "250ml" / "1 Ltr".
- Title Case product names. Fix typos and spacing.
- Remove marketing words (Spice Nest, Premium, Authentic, Homemade, Pure, Fresh, Jar, Bottle, Pouch, by spice nest, etc.).

PRODUCT NAMES TO USE (canonical)
Gochujang Paste (170g, 400g) | Schezwan Sauce (250g) | Mellony Sauce (320g) |
Red Chilli Oil (120g, 450g) | 2x Spicychilli Oil (120g, 450g) | Green Chilli Oil (120g, 450g) |
Garlic Pickle (200g, 500g, 1 Kg) | Mix Pickle (200g, 500g) | Green Chilli Pickle (200g, 500g) |
Lemon Pickle (from "Sweet Lemon Pickle") | Mango Pickle (from "Sweet Mango Pickle") | Hot Mango Pickle | Red Chilli Pickle |
Ginger Garlic Paste (200g, 500g, 750g, 1 Kg) | Ginger Paste | Garlic Paste - 1 Kg |
Pineapple Jam | Strawberry Jam | Apricot Jam | Raspberry Jam | Mix Fruit Jam (370g, 450g, 1 Kg) |
Dark Soy Sauce | Green Chilli Sauce | Red Green Soya Sauce - 220g | Lemon Juice | Chilli Garlic Chutney |
Pindi Chole - 300g | Paneer Tikka Masala - 300g

SPECIAL RULES
- "SN - Chilli Oil 120G" and "Hot & Spicy Chilli Oil 120gm" -> "Red Chilli Oil - 120g"
- "SN-SCHEZWAN-250" -> "Schezwan Sauce - 250g"
- "SN - MELLODY SAUCE - 250G" -> "Mellony Sauce - 250g"
- "Red, green, soya combo 220g" -> "Red Green Soya Sauce - 220g"
- "Garlic pickle combo 700g (500g+200g)" -> "Garlic Pickle Combo - 700g"
- When the raw SKU is a random code (e.g. "ouzXnoAN") or unclear, use the PRODUCT TITLE to decide, and trust the size written in the title.
- If the title and SKU disagree, trust the TITLE.
- If you cannot identify the product with confidence, output exactly: UNKNOWN: <original text>
  Never guess a product or size.

EXAMPLES
garlic pickle200gm(p1)                          -> Garlic Pickle - 200g
Garlic Pickle 200gm (Pack of 3)                 -> Garlic Pickle - 200g (Pack of 3)
SN-SCHEZWAN-250                                 -> Schezwan Sauce - 250g
red_chilli_oil2x_450gm                          -> 2x Spicychilli Oil - 450g
Redchili120GM_GG_paste_200GM                    -> Red Chilli Oil - 120g + Ginger Garlic Paste - 200g
Garlic Pickle 500gm With Mix pickle 200gm Combo -> Mix Pickle - 200g + Garlic Pickle - 500g
Sweet Lemon Pickle 500gm (Pack of 2)            -> Lemon Pickle - 500g (Pack of 2)
370gm strawberry jam by spice nest              -> Strawberry Jam - 370g"""

QA_SYSTEM_PROMPT = """You are a strict QA checker for Spice Nest SKU cleaning.

INPUT: a JSON list. Each item has:
  "id", "raw_sku", "product_name" (marketplace title), "clean_sku" (cleaned by a previous step)

TASK: For every item, decide if clean_sku is correct for the product_name.
Check ALL of these:
1. PRODUCT: same product as in product_name (e.g. Garlic Pickle is not Mix Pickle; Lemon Pickle is the "Sweet Lemon Pickle").
2. SIZE: the size in clean_sku equals the size written in product_name (200g / 500g / 1 Kg / 370g / 250ml ...).
3. PACK: "(Pack of N)" matches the pack written in product_name. "Pack of 1" must NOT appear.
4. COMBO: if product_name has two products, clean_sku must have both joined with " + ". If product_name has one product, clean_sku must not have " + ".
5. FORMAT: "<Product> - <size>", Title Case, no marketing words, no typos.
6. If product_name and raw_sku disagree, product_name wins.

OUTPUT: ONLY a JSON array, same order, no other text. One object per item:
{"id": <id>, "status": "OK" | "WRONG" | "UNSURE", "correct_sku": "<fixed name if WRONG, else same as clean_sku>", "reason": "<max 12 words, empty if OK>"}

Rules:
- Never mark OK if even one check fails.
- Use UNSURE (not a guess) when product_name has no clear size/product to verify against.
- Do not invent products or sizes that are not in product_name."""


# Ordered most-specific first so "Ginger Garlic Paste" matches before "Garlic Paste",
# "2x Spicychilli Oil" before "Red Chilli Oil", "Hot Mango Pickle" before "Mango Pickle", etc.
CANONICAL_PRODUCTS: List[Tuple[str, str]] = [
    (r"\b(?:2x\s*spicy\s*chill?i\s*oil|red[_\s-]*chill?i[_\s-]*oil[_\s-]*2x|2x[_\s-]*chill?i[_\s-]*oil)\b", "2x Spicychilli Oil"),
    (r"\b(?:green\s*chill?i\s*oil)\b", "Green Chilli Oil"),
    (r"\b(?:red\s*chill?i\s*oil|hot\s*&?\s*spicy\s*chill?i\s*oil|sn\s*-\s*chill?i\s*oil)\b", "Red Chilli Oil"),
    (r"\b(?:gochujang(?:\s*paste)?)\b", "Gochujang Paste"),
    (r"\b(?:schezwan(?:\s*sauce)?)\b", "Schezwan Sauce"),
    (r"\b(?:mellon?y\s*sauce|mellody\s*sauce)\b", "Mellony Sauce"),
    (r"\b(?:ginger\s*garlic\s*paste|gg[_\s-]*paste)\b", "Ginger Garlic Paste"),
    (r"\b(?:ginger\s*paste)\b", "Ginger Paste"),
    (r"\b(?:garlic\s*paste)\b", "Garlic Paste"),
    (r"\b(?:hot\s*mango\s*pickle)\b", "Hot Mango Pickle"),
    (r"\b(?:sweet\s*mango\s*pickle|mango\s*pickle)\b", "Mango Pickle"),
    (r"\b(?:sweet\s*lemon\s*pickle|lemon\s*pickle)\b", "Lemon Pickle"),
    (r"\b(?:green\s*chill?i\s*pickle)\b", "Green Chilli Pickle"),
    (r"\b(?:red\s*chill?i\s*pickle)\b", "Red Chilli Pickle"),
    (r"\b(?:mix(?:ed)?\s*pickle)\b", "Mix Pickle"),
    (r"\b(?:garlic\s*pickle)\b", "Garlic Pickle"),
    (r"\b(?:mix(?:ed)?\s*fruit\s*jam)\b", "Mix Fruit Jam"),
    (r"\b(?:pineapple\s*jam)\b", "Pineapple Jam"),
    (r"\b(?:strawberry\s*jam)\b", "Strawberry Jam"),
    (r"\b(?:apricot\s*jam)\b", "Apricot Jam"),
    (r"\b(?:raspberry\s*jam)\b", "Raspberry Jam"),
    (r"\b(?:red[,\s]+green[,\s]+soya?\s*(?:sauce|combo))\b", "Red Green Soya Sauce"),
    (r"\b(?:dark\s*soya?\s*sauce)\b", "Dark Soy Sauce"),
    (r"\b(?:green\s*chill?i\s*sauce)\b", "Green Chilli Sauce"),
    (r"\b(?:chill?i\s*garlic\s*chutney)\b", "Chilli Garlic Chutney"),
    (r"\b(?:lemon\s*juice)\b", "Lemon Juice"),
    (r"\b(?:pindi\s*chole)\b", "Pindi Chole"),
    (r"\b(?:paneer\s*tikka\s*masala)\b", "Paneer Tikka Masala"),
]


def ensure_sku_map_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sku_map (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            raw_sku TEXT NOT NULL,
            product_name TEXT NOT NULL,
            clean_sku TEXT,
            status TEXT NOT NULL,
            reason TEXT,
            verified_by TEXT,
            updated_at TEXT,
            UNIQUE(raw_sku, product_name)
        )
        """
    )


def _normalize_size(num_str: str, unit_str: str) -> str:
    num = float(num_str)
    u = unit_str.lower().strip()
    if u in ("g", "gm", "gms", "gram", "grams"):
        if num == 1000:
            return "1 Kg"
        return f"{int(num) if num.is_integer() else num}g"
    if u in ("kg", "kgs", "kilogram", "kilograms"):
        return f"{int(num) if num.is_integer() else num} Kg"
    if u in ("ml", "mls"):
        if num == 1000:
            return "1 Ltr"
        return f"{int(num) if num.is_integer() else num}ml"
    if u in ("l", "ltr", "ltrs", "litre", "litres", "liter", "liters"):
        return f"{int(num) if num.is_integer() else num} Ltr"
    return f"{int(num) if num.is_integer() else num}{u}"


def _extract_pack_and_size(text: str) -> Tuple[Optional[str], int]:
    """Extract normalized size and pack count from text.

    Handles patterns like:
    - "(3 x 200 g)" or "3x200g" -> size="200g", pack=3
    - "(Pack of 3)" or "(p3)" or "Pack of 2" -> pack=3 / 2
    - "200gm", "1 Kg", "250ml", "1 Ltr"
    """
    pack = 1
    size: Optional[str] = None

    # Check "N x SIZE" (e.g., "3 x 200 g", "2x500gm")
    m_nx = re.search(
        r"\b([2-9]|1[0-9])\s*[xX×]\s*(\d+(?:\.\d+)?)\s*(kg|kgs|gm|gms|g|ml|ltr|l)\b",
        text,
        re.IGNORECASE,
    )
    if m_nx:
        pack = int(m_nx.group(1))
        size = _normalize_size(m_nx.group(2), m_nx.group(3))
    else:
        # Check explicit pack count: "Pack of N" or "(pN)"
        m_pack = re.search(r"\bpack\s*of\s*(\d+)\b", text, re.IGNORECASE)
        if not m_pack:
            m_pack = re.search(r"\(\s*p\s*(\d+)\s*\)", text, re.IGNORECASE)
        if m_pack:
            pack = int(m_pack.group(1))

        # Extract size
        m_size = re.search(
            r"(\d+(?:\.\d+)?)\s*(kg|kgs|gm|gms|grams?|g|ml|ltrs?|litres?|liters?|l)\b",
            text,
            re.IGNORECASE,
        )
        if m_size:
            size = _normalize_size(m_size.group(1), m_size.group(2))

    return size, pack


def _match_canonical_product(text: str) -> Tuple[Optional[str], str]:
    for pattern, canonical in CANONICAL_PRODUCTS:
        m = re.search(pattern, text, re.IGNORECASE)
        if m:
            # Remove matched product substring so e.g. "2x" in "2x Spicychilli Oil" isn't read as Pack of 2
            remainder = text[: m.start()] + " " + text[m.end() :]
            return canonical, remainder
    return None, text


def clean_by_rules(raw_sku: str, product_name: str = "") -> Optional[str]:
    """Deterministic cleaner for known Spice Nest SKU / title patterns.

    Returns canonical clean SKU string if confidently matched, else None (fall back to Qwen).
    """
    raw = (raw_sku or "").strip()
    title = (product_name or "").strip()
    combined = title if title else raw

    # Special exact/known combo rules
    if re.search(r"garlic\s*pickle\s*combo\s*700\s*g", combined, re.IGNORECASE) or re.search(
        r"garlic\s*pickle\s*combo\s*700\s*g", raw, re.IGNORECASE
    ):
        return "Garlic Pickle Combo - 700g"

    if re.search(r"red[,\s]+green[,\s]+soya?\s*(?:sauce|combo).*220\s*g", combined, re.IGNORECASE) or re.search(
        r"red[,\s]+green[,\s]+soya?\s*(?:sauce|combo).*220\s*g", raw, re.IGNORECASE
    ):
        return "Red Green Soya Sauce - 220g"

    # Special raw SKU codes when title is absent or matches
    if not title:
        if re.fullmatch(r"SN\s*-\s*SCHEZWAN\s*-\s*250\s*g?", raw, re.IGNORECASE):
            return "Schezwan Sauce - 250g"
        if re.fullmatch(r"SN\s*-\s*MELLODY\s+SAUCE\s*-\s*250\s*G", raw, re.IGNORECASE):
            return "Mellony Sauce - 250g"
        if re.fullmatch(r"SN\s*-\s*Chilli\s+Oil\s+120\s*G", raw, re.IGNORECASE):
            return "Red Chilli Oil - 120g"

    # Defer multi-product combos to Qwen so it can split & order accurately
    if re.search(r"\bcombo\b|\+|(?<!made\s)\bwith\b", combined, re.IGNORECASE):
        return None
    if not title and "_" in raw and re.search(r"paste|pickle|oil|sauce|jam", raw, re.IGNORECASE):
        # e.g. Redchili120GM_GG_paste_200GM -> check if multiple sizes exist
        sizes = re.findall(r"\d+\s*(?:kg|gm|g|ml|ltr)", raw, re.IGNORECASE)
        if len(sizes) > 1:
            return None

    # Trust product_name when present; fall back to raw_sku
    source = title if title else raw
    # Separate letters glued to digits (e.g. "pickle200gm" -> "pickle 200gm") and underscores
    norm_source = re.sub(r"(?<=[a-zA-Z])(?=\d)", " ", source.replace("_", " "))
    product, remainder = _match_canonical_product(norm_source)
    if not product and title:
        # If title didn't match a canonical name, don't override with raw_sku blindly; let Qwen handle it
        return None
    if not product:
        return None

    size, pack = _extract_pack_and_size(remainder)
    if not size:
        return None

    result = f"{product} - {size}"
    if pack >= 2:
        result += f" (Pack of {pack})"
    return result


def _ollama_chat(system_prompt: str, user_prompt: str, model: str, temperature: float = 0.0) -> str:
    url = f"{OLLAMA_BASE_URL}/api/chat"
    payload = {
        "model": model,
        "stream": False,
        "options": {"temperature": temperature},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        body = json.loads(resp.read().decode("utf-8"))
        return (body.get("message") or {}).get("content", "").strip()


def clean_with_qwen(items: List[Dict[str, str]], model: str = DEFAULT_MODEL) -> List[str]:
    """Call local Qwen cleaner for a batch of unknown items."""
    if not items:
        return []
    lines = []
    for it in items:
        raw = it.get("raw_sku", "")
        title = it.get("product_name", "")
        lines.append(f"SKU: {raw} | TITLE: {title}" if title else raw)
    user_prompt = "\n".join(lines)
    raw_out = _ollama_chat(CLEANER_SYSTEM_PROMPT, user_prompt, model=model, temperature=0.1)
    out_lines = [ln.strip() for ln in raw_out.splitlines() if ln.strip()]
    # Pad or trim to match input length safely
    while len(out_lines) < len(items):
        out_lines.append(f"UNKNOWN: {items[len(out_lines)].get('raw_sku', '')}")
    return out_lines[: len(items)]


def qa_check_with_qwen(items: List[Dict[str, Any]], model: str = DEFAULT_MODEL) -> List[Dict[str, Any]]:
    """Call local Qwen strict QA checker (temperature=0) and parse JSON array."""
    if not items:
        return []
    user_prompt = json.dumps(items, ensure_ascii=False)
    raw_out = _ollama_chat(QA_SYSTEM_PROMPT, user_prompt, model=model, temperature=0.0)

    # Extract JSON array even if wrapped in markdown fences
    match = re.search(r"\[.*\]", raw_out, re.DOTALL)
    json_str = match.group(0) if match else raw_out
    parsed = json.loads(json_str)
    if not isinstance(parsed, list):
        raise ValueError("QA output is not a JSON list")
    return parsed


def process_listings_skus(
    conn: sqlite3.Connection,
    rows: List[Tuple[str, str]],
    model: Optional[str] = None,
    *, commit: bool = True,
) -> Dict[str, int]:
    """Process uploaded (raw_sku, product_name) pairs.

    1. Look up in `sku_map` first (no LLM call if found).
    2. For new rows: try deterministic Python rules.
    3. For remaining unknown rows: Qwen cleaner -> Qwen QA (temp 0).
    4. Save OK / AUTO_FIXED / NEEDS_REVIEW into `sku_map`.
    """
    ensure_sku_map_table(conn)
    active_model = model or DEFAULT_MODEL
    now_ts = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # Deduplicate input pairs while preserving count
    total = len(rows)
    already_known = 0
    newly_cleaned = 0
    auto_fixed = 0
    needs_review = 0

    unknown_for_llm: List[Dict[str, Any]] = []
    seen_new: set[Tuple[str, str]] = set()

    for raw_sku, product_name in rows:
        raw_sku = (raw_sku or "").strip()
        product_name = (product_name or "").strip()
        if not raw_sku and not product_name:
            continue

        existing = conn.execute(
            "SELECT clean_sku, status FROM sku_map WHERE raw_sku=? AND product_name=?",
            (raw_sku, product_name),
        ).fetchone()
        if existing:
            already_known += 1
            continue

        pair = (raw_sku, product_name)
        if pair in seen_new:
            already_known += 1
            continue
        seen_new.add(pair)

        rule_clean = clean_by_rules(raw_sku, product_name)
        if rule_clean:
            conn.execute(
                """
                INSERT OR REPLACE INTO sku_map
                (raw_sku, product_name, clean_sku, status, reason, verified_by, updated_at)
                VALUES (?, ?, ?, 'OK', '', 'rule', ?)
                """,
                (raw_sku, product_name, rule_clean, now_ts),
            )
            newly_cleaned += 1
        else:
            unknown_for_llm.append(
                {
                    "id": len(unknown_for_llm) + 1,
                    "raw_sku": raw_sku,
                    "product_name": product_name,
                }
            )

    if unknown_for_llm:
        try:
            cleaned_names = clean_with_qwen(unknown_for_llm, model=active_model)
            qa_input = []
            for item, clean_name in zip(unknown_for_llm, cleaned_names):
                qa_input.append(
                    {
                        "id": item["id"],
                        "raw_sku": item["raw_sku"],
                        "product_name": item["product_name"],
                        "clean_sku": clean_name,
                    }
                )
            qa_results = qa_check_with_qwen(qa_input, model=active_model)
            qa_by_id = {r.get("id"): r for r in qa_results if isinstance(r, dict)}

            for item, clean_name in zip(unknown_for_llm, cleaned_names):
                qa = qa_by_id.get(item["id"], {})
                qa_status = str(qa.get("status") or "UNSURE").upper()
                correct_sku = str(qa.get("correct_sku") or clean_name).strip()
                reason = str(qa.get("reason") or "").strip()

                if clean_name.startswith("UNKNOWN:") or correct_sku.startswith("UNKNOWN:") or qa_status == "UNSURE":
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO sku_map
                        (raw_sku, product_name, clean_sku, status, reason, verified_by, updated_at)
                        VALUES (?, ?, ?, 'NEEDS_REVIEW', ?, 'qwen_qa', ?)
                        """,
                        (item["raw_sku"], item["product_name"], clean_name, reason or "Needs manual review", now_ts),
                    )
                    needs_review += 1
                elif qa_status == "WRONG" and correct_sku:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO sku_map
                        (raw_sku, product_name, clean_sku, status, reason, verified_by, updated_at)
                        VALUES (?, ?, ?, 'AUTO_FIXED', ?, 'qwen_qa', ?)
                        """,
                        (item["raw_sku"], item["product_name"], correct_sku, reason, now_ts),
                    )
                    newly_cleaned += 1
                    auto_fixed += 1
                else:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO sku_map
                        (raw_sku, product_name, clean_sku, status, reason, verified_by, updated_at)
                        VALUES (?, ?, ?, 'OK', '', 'qwen_qa', ?)
                        """,
                        (item["raw_sku"], item["product_name"], clean_name, now_ts),
                    )
                    newly_cleaned += 1
        except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
            # Ollama offline or invalid response: queue for manual review without failing upload
            err_msg = f"Ollama error: {exc}"[:120]
            for item in unknown_for_llm:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO sku_map
                    (raw_sku, product_name, clean_sku, status, reason, verified_by, updated_at)
                    VALUES (?, ?, ?, 'NEEDS_REVIEW', ?, 'qwen_qa', ?)
                    """,
                    (item["raw_sku"], item["product_name"], "", err_msg, now_ts),
                )
                needs_review += 1

    if commit:
        conn.commit()
    return {
        "total": total,
        "already_known": already_known,
        "newly_cleaned": newly_cleaned,
        "auto_fixed": auto_fixed,
        "needs_review": needs_review,
    }
