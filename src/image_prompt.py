"""Строит image prompt из card + classifier output, используя master_prompt_v3.txt.

master_prompt_v3.txt содержит placeholders типа {BRAND}, {PRODUCT_SHORT}, {SHOP_TYPE}, ...
Мы подставляем значения из classifier + card.
"""
import logging
from pathlib import Path

from . import config

log = logging.getLogger(__name__)


def _describe_product(cover_path) -> str:
    """Vision (Groq Llama-4 Scout): точное описание ФОРМЫ/упаковки товара по обложке.
    Критично для стилизованных промо-обложек (пакетик/саше/необычная форма) — без
    этого NBP придумывает дженерик. Игнорит наградные бейджи/промо/фон. Пусто при сбое."""
    import base64
    import io
    import requests
    p = Path(cover_path) if cover_path else None
    if not getattr(config, "GROQ_API_KEY", None) or not (p and p.is_file()):
        return ""
    try:
        # Ресайз до 512px перед vision: полноразмерный cover (до 2.4MB / 14k px)
        # стоит ~15-25k токенов и выжигает дневной TPD-лимит Groq (500k/день) за
        # ~25 картинок → 429 на всю ферму. 512px хватает для описания формы/упаковки
        # и режет расход в ~10 раз. (25.06.2026)
        try:
            from PIL import Image
            im = Image.open(p)
            im.thumbnail((512, 512))
            buf = io.BytesIO()
            im.convert("RGB").save(buf, format="JPEG", quality=72)
            b64 = base64.b64encode(buf.getvalue()).decode()
        except Exception:
            b64 = base64.b64encode(p.read_bytes()).decode()  # fallback
        body = {
            "model": "meta-llama/llama-4-scout-17b-16e-instruct",
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": (
                    "Describe ONLY the product's physical packaging so an artist can recreate it EXACTLY: "
                    "form factor (bottle / tube / jar / sachet / pouch / box / stick / dropper / can etc), "
                    "shape, proportions, colours, and the exact brand and label text printed on it. "
                    "One concise sentence. IGNORE award badges, 'winner' medallions, promo stickers "
                    "('3 for £15'), floating fruit, clouds, backgrounds and hands. No marketing words.")},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}]}],
            "temperature": 0.2, "max_tokens": 160,
        }
        # Ротация по пулу Groq-ключей: 429 (дневной TPD на ключе) → следующий.
        # Раньше бил ТОЛЬКО в config.GROQ_API_KEY[0] → при его выжигании весь describe
        # падал в fail-open (дженерик-картинки). 6 ключей = 3M TPD/день. (25.06.2026)
        pool = list(getattr(config, "GROQ_KEYS", []) or [])
        if not pool and getattr(config, "GROQ_API_KEY", None):
            pool = [config.GROQ_API_KEY]
        r = None
        for key in pool:
            r = requests.post("https://api.groq.com/openai/v1/chat/completions",
                              headers={"Authorization": f"Bearer {key}",
                                       "Content-Type": "application/json"}, json=body, timeout=60)
            if r.status_code in (429, 401, 403):
                continue
            break
        if r is None or r.status_code in (429, 401, 403):
            log.warning("_describe_product: все Groq-ключи выжжены (429) — без vision-описания")
            return ""
        r.raise_for_status()
        return (r.json()["choices"][0]["message"]["content"] or "").strip()
    except Exception as e:
        log.warning("_describe_product failed (%s) — без vision-описания", str(e)[:120])
        return ""


def _extract_template(raw: str) -> str:
    """master_prompt_v3.txt содержит документационные секции вокруг шаблона
    (=== MASTER PROMPT v3 ===, --- МАППИНГ ---, --- ЛОКАЛЬНО ---).
    Берём ТОЛЬКО блок между '--- ШАБЛОН' и следующим '---' маркером.
    """
    import re
    m = re.search(
        r"^---\s*ШАБЛОН[^\n]*\n(.*?)(?=^\s*---\s*[^\n]*\n)",
        raw, re.MULTILINE | re.DOTALL,
    )
    if not m:
        return raw  # fallback — return as-is
    return m.group(1).strip()


def build_image_prompt(card: dict, cls: dict, cover_path=None) -> str:
    raw = config.MASTER_IMAGE_PROMPT.read_text()
    template = _extract_template(raw)

    # Vision-описание формы товара (анти-дженерик на стилизованных обложках).
    # Сам резолвим обложку из card id, если cover_path не передан.
    if not cover_path:
        pid = str(card.get("id") or card.get("product_id") or "")
        cand = Path(f"cards/{pid}/cover.jpg")
        cover_path = cand if cand.is_file() else None
    vision_desc = _describe_product(cover_path) if cover_path else ""
    product_vision = vision_desc or "the exact product shown in the attached reference photo"

    # Собираем полное описание товара со всеми надписями и лейблами
    features_str = ", ".join(card.get("features", [])[:8])
    product_full = card.get("title", "")
    if features_str:
        product_full += f". Key labels visible on packaging: {features_str}."

    stand_desc = cls.get("stand_description") or \
        f"A branded display stand themed around {cls.get('category', 'the product')}"

    secondary = cls.get("secondary_sku_hint") or \
        f"additional {cls.get('product_short', 'product')} units stacked neatly"

    mapping = {
        "{PRODUCT_VISION_DESC}": product_vision,
        "{BRAND}": cls.get("brand_exact", card.get("brand", "")),
        "{BRAND_EXACT_SPELLING}": cls.get("brand_exact", card.get("brand", "")),
        "{PRODUCT_SHORT}": cls.get("product_short", card.get("title", "")[:40]),
        "{PRODUCT_FULL_DESCRIPTION_WITH_ALL_LABELS}": product_full,
        "{SHOP_TYPE}": cls.get("shop_type", "UK Boots drugstore"),
        "{AISLE_NAME}": cls.get("aisle_name", "wellness"),
        "{AISLE_SIGN}": cls.get("aisle_sign", ""),
        "{STAND_DESCRIPTION}": stand_desc,
        "{SECONDARY_ITEM_PLACEMENT}": secondary,
        "{ADJACENT_STOCK_BELOW_SHELF}": "additional stock units sitting on the shelf below",
        "{ADJACENT_CATEGORY_PRODUCTS}": cls.get("adjacent_category_products", ""),
    }

    out = template
    for k, v in mapping.items():
        out = out.replace(k, str(v))

    # Чистим мусорные двойные пробелы после пустых placeholder'ов
    import re
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()


if __name__ == "__main__":
    import json
    import sys
    from .classifier import classify

    card_path = sys.argv[1] if len(sys.argv) > 1 else "cards/example/card.json"
    with open(card_path) as f:
        card = json.load(f)
    cls = classify(card)
    print(build_image_prompt(card, cls))
