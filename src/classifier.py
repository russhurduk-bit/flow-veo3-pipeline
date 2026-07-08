"""LLM classifier: card.json → параметры сцены (category, voice, shop, aisle ...).

Primary: OpenRouter Llama-4 (~free). Fallback: Claude Haiku. Возвращает dict, валидный для
подстановки в master_prompt_v3 и Veo3-промпт в стиле клиента.
"""
import json
import os
import time
from typing import Any

import requests

from . import config

SYSTEM = """You classify a TikTok Shop product card into scene parameters for a UGC retail video.

Output STRICTLY JSON, no prose, schema:
{
  "category": "one of: oral-care | skincare | makeup | beauty-tools | haircare | perfume-men | perfume-women | supplements | food | gaming-tech | home-appliance | kitchen | homeware | apparel | other",
  "subcategory": "short string",
  "vibe": "one of: premium | practical | trendy | clinical | cozy | utility | luxury | cheeky",
  "voice_gender": "F | M",
  "shop_type": "e.g. UK Boots drugstore | UK Perfume Shop | UK Superdrug | UK Tesco Extra",
  "aisle_name": "e.g. oral-care wellness | men fragrance | skincare active",
  "aisle_sign": "short sign text visible on the aisle",
  "brand_exact": "pixel-exact spelling of the brand as written on packaging",
  "product_short": "2-4 words, human readable",
  "stand_description": "what the display stand looks like, 1 sentence",
  "secondary_sku_hint": "if product has variants/companion SKUs, name them, else empty",
  "adjacent_category_products": "what sits on neighbouring shelves, 3-5 items csv",
  "hand_side": "right | left",
  "sensory_benefits": ["3 short sensory words or phrases"]
}

Rules:
- voice_gender: female for skincare/makeup/beauty/haircare/kitchen/women's apparel/kids/wellness;
  male for men's grooming/fragrance/tech/gadgets/tools/car/sport.
- shop_type must be a real UK retail chain matching the category.
- aisle_sign: short text that would physically print above the aisle, never price/percent.
- brand_exact: preserve case and punctuation of the brand from title.
- sensory_benefits: tactile/visual (feels/looks/sounds), NOT medical claims.
"""


def _groq_keys() -> list[str]:
    pool = list(getattr(config, "GROQ_KEYS", []) or [])
    if not pool and config.GROQ_API_KEY:
        pool = [config.GROQ_API_KEY]
    return pool


def _call_groq(prompt: str, model: str = "meta-llama/llama-4-scout-17b-16e-instruct") -> str:
    """Ротация по всему пулу Groq-ключей: 429/rate → следующий ключ."""
    url = "https://api.groq.com/openai/v1/chat/completions"
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.2,
        "max_tokens": 800,
        "response_format": {"type": "json_object"},
    }
    keys = _groq_keys()
    if not keys:
        raise RuntimeError("no Groq keys")
    last = None
    for key in keys:
        try:
            r = requests.post(url, headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
            }, json=body, timeout=60)
            if r.status_code in (429, 401, 403):
                last = f"{r.status_code} {r.text[:60]}"
                continue
            r.raise_for_status()
            return r.json()["choices"][0]["message"]["content"]
        except requests.HTTPError as e:
            last = str(e)[:80]
            continue
    raise RuntimeError(f"all Groq keys failed: {last}")


def _call_gemini(prompt: str) -> str:
    """Ротация по пулу Gemini-ключей (config.GEMINI_KEYS)."""
    import google.generativeai as genai
    keys = list(getattr(config, "GEMINI_KEYS", []) or [])
    if not keys and config.GEMINI_API_KEY:
        keys = [config.GEMINI_API_KEY]
    last = None
    for key in keys:
        try:
            genai.configure(api_key=key)
            model = genai.GenerativeModel("gemini-2.5-flash")
            resp = model.generate_content(
                f"{SYSTEM}\n\n{prompt}",
                generation_config={"temperature": 0.2, "max_output_tokens": 800,
                                   "response_mime_type": "application/json"},
            )
            if resp.text:
                return resp.text
        except Exception as e:
            last = str(e)[:80]
            continue
    raise RuntimeError(f"all Gemini keys failed: {last}")


def _call_openai(prompt: str) -> str:
    """Фолбэк на OpenAI клиента (дешёвая gpt-4o-mini, ~$0.0003/classify)."""
    url = "https://api.openai.com/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {config.OPENAI_API_KEY}",
        "Content-Type": "application/json",
    }
    body = {
        "model": "gpt-4o-mini",
        "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.2,
        "max_tokens": 800,
        "response_format": {"type": "json_object"},
    }
    r = requests.post(url, headers=headers, json=body, timeout=60)
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"]


def _call_gemini_browser(prompt: str, card: dict) -> str:
    """Крайний фолбэк: Gemini в браузере (cover товара + инструкция → JSON).
    Используется только когда ВСЕ API-ключи легли. Тяжёлый и медленный (~20-90с),
    может конфликтовать с gen-сессией — поэтому строго последний."""
    from pathlib import Path
    cover = card.get("cover_path")
    if not cover or not Path(cover).is_file():
        raise RuntimeError("no cover image for browser fallback")
    from . import gemini_browser
    instruction = (
        f"{SYSTEM}\n\nProduct card data:\n{prompt}\n\n"
        f"Output ONLY the JSON object, no prose."
    )
    text = gemini_browser.generate(str(cover), instruction, timeout=90)
    if not text:
        raise RuntimeError("gemini_browser empty response")
    return text


def classify(card: dict) -> dict[str, Any]:
    """card = kalodata product card dict → classifier output dict."""
    user_msg = json.dumps({
        "title": card.get("title"),
        "brand": card.get("brand"),
        "category": card.get("category"),
        "subcategory": card.get("subcategory"),
        "description": card.get("description"),
        "features": card.get("features", []),
        "tags": card.get("tags", []),
    }, ensure_ascii=False, indent=2)

    raw = None
    errors = []
    # Ретрай с бэкоффом: 429 у Groq/Gemini/OpenAI — это поминутные лимиты (особенно когда
    # оба шарда долбят ключи одновременно). Раньше один проход ронял весь джоб в failed_classifying.
    # Теперь до 3 попыток с паузой — за это время Groq восстанавливается.
    _BACKOFF = (0, 30, 60)
    for attempt, wait in enumerate(_BACKOFF):
        if wait:
            time.sleep(wait)
        if _groq_keys():
            try:
                raw = _call_groq(user_msg)
            except Exception as e:
                errors.append(f"groq#{attempt}: {e}")
        if raw is None and (getattr(config, "GEMINI_KEYS", None) or config.GEMINI_API_KEY):
            try:
                raw = _call_gemini(user_msg)
            except Exception as e:
                errors.append(f"gemini#{attempt}: {e}")
        if raw is None and config.OPENAI_API_KEY:
            try:
                raw = _call_openai(user_msg)
            except Exception as e:
                errors.append(f"openai#{attempt}: {e}")
        if raw is not None:
            break
    if raw is None:
        # Крайний крайний вариант: Gemini в браузере (когда все API-ключи легли).
        try:
            raw = _call_gemini_browser(user_msg, card)
        except Exception as e:
            errors.append(f"gemini_browser: {e}")
    if raw is None:
        raise RuntimeError(f"all classifier calls failed: {errors}")

    # Некоторые модели вокруг JSON пишут ``` — срежем
    raw = raw.strip()
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]
    return json.loads(raw.strip())


if __name__ == "__main__":
    import sys
    card_path = sys.argv[1] if len(sys.argv) > 1 else "cards/example/card.json"
    with open(card_path) as f:
        card = json.load(f)
    print(json.dumps(classify(card), ensure_ascii=False, indent=2))
