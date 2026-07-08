"""TikTok Shop UK источник товаров (замена Kalodata) — НЕЖНЫЙ человеческий скрейп.

Залогиненная Camoufox-сессия на shop.tiktok.com/gb. Перехватываем JSON-ответы
витрины (products_by_component и сородичи), парсим в card-формат, ранжируем по
sold_count. АНТИ-БАН: один профиль, человеческий скролл/паузы, малый объём.

Поля API товара: product_id, title, image{uri}, product_price_info{...},
rate_info{score,review_count}, sold_info{sold_count}, seller_info{shop_name},
seo_url{canonical_url}, brand_info{brand_name}.
"""
from __future__ import annotations
import json, random, re, time
from src.tiktok_browser import tiktok_session, human_pause, human_browse, is_logged_in

API_RE = re.compile(r"/api/shop/.*(product|goods|item|recommend|feed|rank|sell)", re.I)


def _price_fields(ppi):
    """Из product_price_info → (price, original_price, discount). Точная структура
    TikTok Shop: sale_price_decimal=реальная цена, origin_price_decimal=старая,
    discount_format='20%', reduce_price_format='Saving £X' (НЕ цена!), currency_symbol='£'."""
    if not isinstance(ppi, dict):
        return "", "", ""
    sym = ppi.get("currency_symbol") or "£"
    sale = (ppi.get("sale_price_decimal") or ppi.get("sale_price_format")
            or ppi.get("single_product_price_decimal") or "")
    orig = ppi.get("origin_price_decimal") or ppi.get("origin_price_format") or ""
    disc = ppi.get("discount_format") or ""
    price = f"{sym}{sale}" if sale else ""
    original = f"{sym}{orig}" if orig else ""
    return price, original, disc


def parse_product(p: dict) -> dict | None:
    pid = str(p.get("product_id") or p.get("productId") or p.get("id") or "")
    title = (p.get("title") or p.get("product_title") or "").strip()
    if not pid or not title:
        return None
    rate = p.get("rate_info") or {}
    sold = p.get("sold_info") or {}
    seller = p.get("seller_info") or {}
    brand = p.get("brand_info") or {}
    seo = p.get("seo_url") or {}
    img = p.get("image") or {}
    sold_count = sold.get("sold_count")
    try:
        sold_n = int(sold_count) if sold_count is not None else 0
    except Exception:
        sold_n = 0
    price, original, discount = _price_fields(p.get("product_price_info"))
    return {
        "product_id": pid,
        "title": title,
        "price": price,
        "original_price": original,
        "discount": discount,
        "sold_count": sold_n,
        "rating": rate.get("score"),
        "review_count": rate.get("review_count"),
        "brand": brand.get("brand_name") or "",
        "shop_name": seller.get("shop_name") or "",
        "url": seo.get("canonical_url") or f"https://shop.tiktok.com/view/product/{pid}",
        "cover_url": (img.get("url_list") or [""])[0] if isinstance(img, dict) else "",
        "image_uri": img.get("uri") if isinstance(img, dict) else "",
        "country": "GB",
    }


def collect(scrolls: int = 8, save_sample: str | None = "/tmp/tt_product_sample.json") -> list[dict]:
    raw = {}        # pid -> raw product dict
    sample_saved = {"done": False}

    def on_resp(resp):
        try:
            if "json" not in (resp.headers.get("content-type", "") or "").lower():
                return
            if not API_RE.search(resp.url):
                return
            j = resp.json()
        except Exception:
            return

        def walk(o, depth=0):
            if depth > 7:
                return
            if isinstance(o, list) and o and isinstance(o[0], dict):
                if {"product_id", "productId", "id"} & set(o[0].keys()):
                    for it in o:
                        pid = str(it.get("product_id") or it.get("productId") or it.get("id") or "")
                        if pid and pid not in raw and isinstance(it, dict) and it.get("title"):
                            raw[pid] = it
                            if save_sample and not sample_saved["done"]:
                                try:
                                    open(save_sample, "w").write(json.dumps(it, ensure_ascii=False, indent=1))
                                    sample_saved["done"] = True
                                except Exception:
                                    pass
            if isinstance(o, dict):
                for v in o.values():
                    walk(v, depth + 1)
            elif isinstance(o, list):
                for v in o[:50]:
                    walk(v, depth + 1)
        walk(j)

    with tiktok_session(headless=False) as page:
        page.on("response", on_resp)
        import os as _os
        _shop_url = _os.getenv("TT_SHOP_URL", "https://shop.tiktok.com/gb")
        page.goto(_shop_url, wait_until="domcontentloaded", timeout=60000)
        human_pause(page, 3, 5)
        print("logged_in:", is_logged_in(page), "| url:", page.url, flush=True)
        for i in range(scrolls):
            human_browse(page)
            page.evaluate(f"window.scrollBy(0, {random.randint(500, 1000)})")
            human_pause(page, 2, 4)
            if (i + 1) % 3 == 0:
                print(f"  ...scroll {i+1}, raw products so far: {len(raw)}", flush=True)
        page.screenshot(path="/tmp/tt_shop_collect.png", full_page=False)

    cards = [c for c in (parse_product(p) for p in raw.values()) if c]
    cards.sort(key=lambda c: c["sold_count"], reverse=True)
    return cards


def _num(price: str) -> float:
    m = re.search(r"[\d.]+", (price or "").replace(",", ""))
    return float(m.group(0)) if m else 0.0


CARDS_DIR = __import__("pathlib").Path("./cards")


def _download_cover(pid: str, cover_url: str) -> str | None:
    """Качает обложку TikTok (webp) → cards/{pid}/cover.jpg (конверт в RGB jpg как
    у Kalodata, чтобы image_gen её подхватил). Возвращает путь или None."""
    if not cover_url or not cover_url.startswith("http"):
        return None
    import urllib.request, io
    from PIL import Image
    dest_dir = CARDS_DIR / pid
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / "cover.jpg"
    if dest.exists() and dest.stat().st_size > 1000:
        return str(dest)
    try:
        req = urllib.request.Request(cover_url, headers={
            "User-Agent": "Mozilla/5.0", "Referer": "https://shop.tiktok.com/"})
        data = urllib.request.urlopen(req, timeout=20).read()
        Image.open(io.BytesIO(data)).convert("RGB").save(str(dest), "JPEG", quality=90)
        return str(dest)
    except Exception as e:
        log_msg = f"cover dl fail {pid}: {e}"
        print(log_msg) if __name__ == "__main__" else None
        return None


def save_to_pool(cards: list[dict], db_path: str) -> dict:
    """Пишет TikTok-карточки в таблицу cards (схема Kalodata) → существующий
    pipeline берёт их pick_cards без изменений. passes_filter=1, country=GB.
    UPSERT по product_id (обновляет sold/last_seen если уже есть)."""
    import sqlite3, datetime as dt
    try:
        from .niche_filter import is_niche
    except Exception:
        def is_niche(_t): return True
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    db = sqlite3.connect(db_path, timeout=20)
    new, upd = 0, 0
    for c in cards:
        pid = c["product_id"]
        # Ниша клиента (29.06): не-нишу (швабры/одежда/электроника) НЕ отдаём в /generate.
        _pf = 1 if is_niche(c.get("title") or "") else 0
        _reason = None if _pf else "off_niche"
        up = _num(c.get("price"))
        rev_num = up * c.get("sold_count", 0)
        raw = json.dumps(c, ensure_ascii=False)
        cover_path = _download_cover(pid, c.get("cover_url"))
        exists = db.execute("SELECT 1 FROM cards WHERE product_id=?", (pid,)).fetchone()
        if exists:
            # обновляем свежими TikTok-данными (цена £, продажи, рейтинг, обложка),
            # НЕ трогаем used_at/country (резервацию и регион оставляем как есть)
            db.execute(
                "UPDATE cards SET last_seen_at=?, seen_count=seen_count+1, title=?, "
                "brand=?, sale=?, unit_price=?, unit_price_num=?, revenue=?, revenue_num=?, "
                "product_rating=?, cover_url=?, cover_path=COALESCE(?,cover_path), "
                "raw_json=?, passes_filter=?, filter_reason=? WHERE product_id=?",
                (now, c["title"], c.get("brand") or "", c.get("sold_count", 0),
                 c.get("price") or "", up, f"£{rev_num:.0f}", rev_num, c.get("rating"),
                 c.get("cover_url"), cover_path, raw, _pf, _reason, pid))
            upd += 1
        else:
            db.execute(
                "INSERT INTO cards (product_id,title,brand,country,revenue,sale,unit_price,"
                "launch_date,delivery_type,product_rating,creator_num,revenue_grouping_rate,"
                "cover_url,cover_path,raw_json,first_seen_at,last_seen_at,seen_count,used_at,"
                "revenue_num,unit_price_num,passes_filter,filter_reason) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (pid, c["title"], c.get("brand") or "", "GB",
                 f"£{rev_num:.0f}", c.get("sold_count", 0), c.get("price") or "",
                 "", "", c.get("rating"), None, "",
                 c.get("cover_url"), cover_path, raw, now, now, 1, None,
                 rev_num, up, _pf, _reason))
            new += 1
    db.commit(); db.close()
    return {"new": new, "updated": upd, "total": len(cards)}


# --- Нишевый фильтр (acc2 US): только beauty / добавки / похудение ---
# Включается env TT_NICHE_FILTER (acc1/UK его НЕ ставит → берёт всё, как раньше).
_NICHE_KW = (
    # beauty / skincare / hair / makeup
    "beauty", "skin", "serum", "cream", "lip", "makeup", "mascara", "foundation",
    "concealer", "blush", "powder", "hair", "lash", "brow", "nail", "glow", "cleanser",
    "moistur", "sunscreen", "spf", "fragrance", "perfume", "cologne", "edge control",
    "wig", "lotion", "facial", "mask", "toner", "retinol", "essence", "balm", "gloss",
    "tint", "shampoo", "conditioner", "exfoliat", "acne", "pore", "wax", "eyeliner",
    "self tan", "collagen", "peptide", "hyaluron", "niacinamide", "eyeshadow", "primer",
    "eye cream", "under eye", "elixir", "wrinkle", "anti-aging", "anti aging", "dark spot",
    # supplements / wellness
    "supplement", "vitamin", "capsule", "gummies", "gummy", "probiotic", "enzyme",
    "omega", "biotin", "ashwagandha", "magnesium", "protein", "creatine", "fiber",
    "greens", "electrolyte", "melatonin", "turmeric", "fish oil", "multivitamin",
    "digestive", "gut", "immune", "nad+", "nmn",
    # weight loss / похудение
    "slim", "weight", "fat burn", "fatburn", "detox", "metabolism", "appetite",
    "keto", "waist", "sauna", "slimming", "tummy", "bloat", "cellulite",
)


def _niche_match(c: dict) -> bool:
    t = ((c.get("title") or "") + " " + (c.get("brand") or "")).lower()
    return any(k in t for k in _NICHE_KW)


if __name__ == "__main__":
    import sys, os
    cards = collect()
    if os.getenv("TT_NICHE_FILTER"):
        _b = len(cards)
        cards = [c for c in cards if _niche_match(c)]
        print(f"niche filter (beauty/supplement/weight): {_b} -> {len(cards)}", flush=True)
    open("/tmp/tt_cards.json", "w").write(json.dumps(cards, ensure_ascii=False, indent=1))
    if "--save" in sys.argv:
        dbp = sys.argv[sys.argv.index("--db") + 1] if "--db" in sys.argv else "./db/kalodata_cards.db"
        res = save_to_pool(cards, dbp)
        print(f"SAVED to {dbp}: {res}", flush=True)
    print(f"\n=== COLLECTED {len(cards)} cards (sorted by sold_count) ===", flush=True)
    for c in cards[:12]:
        print(f"  {c['sold_count']:>6} sold | {c['price']:>8} | {c['title'][:46]:46} | {c['brand'][:16]}", flush=True)
    print("\nsaved /tmp/tt_cards.json + /tmp/tt_product_sample.json", flush=True)
