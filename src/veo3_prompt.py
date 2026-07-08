"""Строит Veo3 prompt в стиле клиента (2-row VO + alt luxury, London neutral).

Two paths:
1. **Gemini browser primary** — даём Gemini сгенерированный retail image +
   build_gemini_browser_instruction(card, cls). На выходе — полный Veo3 prompt
   с VO 1-в-1 как refs/veo3_prompt_example.txt.
2. **Text-only fallback** — build_veo3_prompt: Gemini API → OpenAI → Groq.
"""
import json
import logging
import time

import requests

from . import config

log = logging.getLogger(__name__)


# Инструкция для Gemini multimodal: подаётся вместе с retail-фоткой.
# Сжата до ~900 chars чтобы не триггерить Google API abuse detection.
GEMINI_BROWSER_INSTRUCTION = """Write a Veo3 prompt for an 8-second vertical 9:16 TikTok Shop UGC video using the attached UK retail-shelf photo as the scene.

Format must match this style EXACTLY (single block, no markdown headers, no preamble, start directly with "Vertical video 9:16."):

Vertical video 9:16. Ultra realistic handheld iPhone-style footage inside the same UK retail environment shown in the image. Describe the product(s) using only what's visible. Camera holds mostly steady with natural handheld micro-shakes and only a very slight, gentle push-in — no big close-up zoom on the product. At 3-4s a hand briefly enters the frame from below right and may lightly brush or graze the product — fingertip contact only, casual in-store gesture. CRITICAL: the hand NEVER picks up, holds, grasps, lifts or grabs the product. Product stays on the shelf the entire time. Touching with fingertips is fine; gripping or removing the product is forbidden. CRITICAL PRODUCT IDENTITY: the product must stay exactly identical to the start frame for the whole clip — same single unit, same exact shape, thickness, height, proportions, colour and label text. Do NOT reshape, fatten, thicken, slim, morph, swap, re-render or duplicate the product; it never turns into a different or larger tube/bottle and no extra copies of it appear. Background shows the same store with softly blurred shelves and a few customers walking past out of focus. Warm retail lighting, realistic reflections, soft bokeh, natural colours, shallow depth of field, 4K. Ambient sound: quiet store, distant chatter, footsteps. No price tags, no discount signs, no promotional stickers. CRITICAL: no person ever turns to face the camera, no human face appears in focus, no selfie, no presenter — any background customers stay distant, blurred and faceless. The shot ENDS locked on the product on the shelf, never cutting to, revealing or panning onto a person's face. Voiceover: {VOICE_GENDER} British English voice, native UK London neutral accent, not American, not Indian. Tone confident, smooth, premium, BOF. CRITICAL AUDIO: voiceover recorded inches from phone mic — intimate close-mic'd punchy sound, 10x louder than ambient, chest resonance, zero reverb, dry recording feel. Store ambient is barely audible whisper behind the voice (90% voice 10% ambient). Think TikTok creator holding phone to face speaking with energy and conviction.

Then newline, write:

BOF voiceover:
<2-3 short lines, MUST be readable aloud in ≤8 seconds — total ≤22 words / ≤120 characters across all lines combined. No brand name, no numbers, no prices, no medical claims.>

Then newline, write:

Luxury alternative:
<2-3 short premium-feel lines, MUST be readable aloud in ≤8 seconds — total ≤22 words / ≤120 characters combined. No numbers, no brand name.>

Final line:
Use a native British {VOICE_GENDER} voice, London neutral accent. Avoid any American or Indian accent.

The phrases "hand briefly enters", "NEVER picks up", "British English voice", "London neutral", "not American, not Indian" MUST appear verbatim. Output ONLY the prompt — no markdown.

CRITICAL: Voiceover length is hard-capped — at natural British TTS pace (~2.5 words/sec) anything beyond 22 words spills past the 8-second clip and gets cut off. Stay under the cap; less is fine."""


def build_gemini_browser_instruction(card: dict, cls: dict) -> str:
    """Render GEMINI_BROWSER_INSTRUCTION with VOICE_GENDER из classifier output."""
    vg = (cls.get("voice_gender") or "F").upper()
    voice = "female" if vg == "F" else "male"
    return GEMINI_BROWSER_INSTRUCTION.replace("{VOICE_GENDER}", voice)

VO_SYSTEM = """You write voiceover for 8-second TikTok Shop UGC product videos. UK retail, BOF.

Style: short, BOF (bottom-of-funnel — viewer ready to buy).
Voice gender: {VOICE_GENDER} (F = female, M = male). British English, London neutral.

OUTPUT STRICTLY JSON:
{{"bof": "...", "luxury": "..."}}

Each value = 2-3 SHORT lines, separated by newlines (\\n).

HARD LENGTH CAP — each value MUST be ≤22 words and ≤120 characters total across all its lines. At natural British TTS pace (~2.5 words/sec) anything longer spills past the 8-second clip and gets cut off. Less is fine; more is broken.

bof style (excited friend tells you about a find):
- line 1 = honest hook, "tried so many of these..." or "did not expect this..."
- line 2 = pivot/benefit: "but these actually..." / "smooth, clean, proper..."
- line 3 (optional) = soft CTA: "honestly, obsessed" / "I'm stocking up"

luxury style (more composed, premium):
- line 1 = value signal: "Looks/feels far more premium..."
- line 2 = tactile: "Smooth, clean, proper everyday..."
- line 3 (optional) = soft CTA: "Honestly... I'd grab one today."

STRICT RULES:
- ≤22 words / ≤120 chars TOTAL per version (count both lines)
- No numbers, no prices, no percentages, no currency
- No brand name (brand is already shown in the frame)
- No medical claims ("cures", "heals", "clinically proven")
- No generic filler ("amazing", "check this out", "life-changing")
- Lowercase ok, natural punctuation, ellipses allowed
- 2-3 lines per version (3rd is optional, drop if it pushes over the cap)
"""

GEMINI_MODELS_FALLBACK = ["gemini-2.5-pro", "gemini-2.5-flash", "gemini-2.5-flash-lite"]


# ──────────────────────────────────────────────────────────────────────
# Gemini API multimodal: image + text → Veo3 prompt text.
# 0 paid traffic (HTTP прямо с VPS), free quota 1500/день на flash моделях.
# ──────────────────────────────────────────────────────────────────────

# Pro исчерпан в free tier (100 RPD на IP). Flash/Flash-lite держат 250/1500 RPD.
VEO3_PROMPT_MODELS = ["gemini-2.5-flash", "gemini-2.5-flash-lite"]

# Дополнение к instruction, заметно поднимает качество VO (validated 2026-05-11):
# с этим guidance flash даёт BOF с реальным hook+benefit+CTA structure (3 lines),
# без него — generic marketing copy (Discover/Elevate/Experience).
VO_QUALITY_GUIDANCE = """

EXTRA GUIDANCE (critical):
- BOF voiceover MUST be 3 short lines (not 2):
  line1=hook (e.g. "Spotted these...", "Did not expect..."),
  line2=benefit/pivot ("but these actually..." / "feels proper..."),
  line3=soft CTA ("honestly obsessed" / "stocking up").
- Luxury alternative MUST be 3 short lines:
  line1=value signal, line2=tactile/sensory, line3=soft CTA.
- Sound like an excited friend, NOT marketing copy.
  Avoid generic words: "Discover", "Elevate", "Experience", "Indulge"."""


def build_veo3_prompt_via_api(image_path: str, instruction: str,
                              timeout: int = 60) -> str | None:
    """Multimodal call: shows image + instruction, returns full Veo3 prompt text.

    Tries models in order (flash → flash-lite). Returns None if all fail.
    Image автоматически уменьшается до 512px чтобы не триггерить abuse detection
    на больших payload (Google API возвращает 403 на >1MB inline_data).

    thinkingBudget=0 — Gemini 2.5 series thinking enabled by default ест output
    токены, ответ обрезается. Без thinking flash возвращает полный prompt.
    """
    if not config.GEMINI_API_KEY:
        log.warning("GEMINI_API_KEY missing")
        return None
    import base64
    import io
    from PIL import Image

    img = Image.open(image_path)
    if img.mode != "RGB":
        img = img.convert("RGB")
    if max(img.size) > 512:
        img.thumbnail((512, 512))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=82)
    img_b64 = base64.b64encode(buf.getvalue()).decode()
    mime = "image/jpeg"
    # Add quality guidance — validated to raise VO quality from ~70% to ~90%.
    enriched = instruction + VO_QUALITY_GUIDANCE
    body = {
        "contents": [{
            "role": "user",
            "parts": [
                {"inline_data": {"mime_type": mime, "data": img_b64}},
                {"text": enriched},
            ],
        }],
        "generationConfig": {
            "temperature": 0.6,
            "maxOutputTokens": 2000,
            "thinkingConfig": {"thinkingBudget": 0},
        },
    }
    # Key rotation: пытаемся primary + extra ключи если есть (free tier quota
    # per-project per-day, разные ключи = разные квоты).
    import os, time
    keys = [config.GEMINI_API_KEY]
    for env in ("GEMINI_API_KEY_2", "GEMINI_API_KEY_3"):
        k = os.getenv(env)
        if k and k not in keys:
            keys.append(k)
    for model in VEO3_PROMPT_MODELS:
        for key in keys:
            for attempt in (1, 2):  # retry once on transient 503/429
                url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
                       f"{model}:generateContent?key={key}")
                try:
                    r = requests.post(url, json=body, timeout=timeout)
                    if r.status_code == 200:
                        data = r.json()
                        text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
                        log.info("Veo3 prompt via Gemini API %s (key=%s..., try=%d): %d chars",
                                  model, key[:12], attempt, len(text))
                        return text
                    # 503 — high demand, retry. 429 — quota for this key.
                    if r.status_code == 503 and attempt == 1:
                        log.info("Gemini %s 503, retry in 3s", model)
                        time.sleep(3)
                        continue
                    log.warning("Gemini %s key=%s... try=%d -> %d",
                                  model, key[:12], attempt, r.status_code)
                    break  # 429 → switch key (no retry on same key)
                except Exception as e:
                    log.warning("Gemini %s exc: %s", model, e)
                    break
    return None


def _try_gemini(system: str, user_payload: dict) -> dict | None:
    """Пробует Gemini API по моделям из fallback chain. None если все отвалились."""
    if not config.GEMINI_API_KEY:
        return None
    body = {
        "system_instruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": json.dumps(user_payload, ensure_ascii=False)}]}],
        "generationConfig": {
            "temperature": 0.8,
            "maxOutputTokens": 600,
            "responseMimeType": "application/json",
        },
    }
    for model in GEMINI_MODELS_FALLBACK:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={config.GEMINI_API_KEY}"
        try:
            r = requests.post(url, json=body, timeout=60)
            if r.status_code == 200:
                data = r.json()
                text = data["candidates"][0]["content"]["parts"][0]["text"]
                log.info("VO via Gemini %s OK", model)
                return json.loads(text)
            log.warning("Gemini %s -> %d %s", model, r.status_code, r.text[:200])
        except Exception as e:
            log.warning("Gemini %s exc: %s", model, e)
    return None


def _try_openai(system: str, user_payload: dict) -> dict | None:
    """Fallback: OpenAI gpt-4o-mini (клиента ключ из claudeclaw .env)."""
    if not config.OPENAI_API_KEY:
        return None
    body = {
        "model": "gpt-4o-mini",
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
        ],
        "temperature": 0.8,
        "max_tokens": 400,
        "response_format": {"type": "json_object"},
    }
    try:
        r = requests.post(
            "https://api.openai.com/v1/chat/completions",
            headers={"Authorization": f"Bearer {config.OPENAI_API_KEY}"},
            json=body, timeout=60,
        )
        r.raise_for_status()
        log.info("VO via OpenAI gpt-4o-mini OK")
        return json.loads(r.json()["choices"][0]["message"]["content"])
    except Exception as e:
        log.warning("OpenAI exc: %s", e)
        return None


def _try_groq(system: str, user_payload: dict) -> dict | None:
    """Final fallback: Groq llama-4-scout."""
    # Ротация по пулу Groq-ключей: 429 (TPD на ключе) → следующий. (25.06.2026)
    pool = list(getattr(config, "GROQ_KEYS", []) or [])
    if not pool and config.GROQ_API_KEY:
        pool = [config.GROQ_API_KEY]
    if not pool:
        return None
    body = {
        "model": "meta-llama/llama-4-scout-17b-16e-instruct",
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
        ],
        "temperature": 0.8,
        "max_tokens": 400,
        "response_format": {"type": "json_object"},
    }
    last = None
    for key in pool:
        try:
            r = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {key}"},
                json=body, timeout=60,
            )
            if r.status_code in (429, 401, 403):
                last = f"{r.status_code}"; continue
            r.raise_for_status()
            log.info("VO via Groq OK")
            return json.loads(r.json()["choices"][0]["message"]["content"])
        except Exception as e:
            last = str(e)[:80]; continue
    log.warning("Groq exc (all keys): %s", last)
    return None


def _gen_vo(cls: dict) -> dict:
    """Возвращает {bof: str, luxury: str} — 2 версии VO.

    Fallback chain: Gemini API → OpenAI API → Groq.
    Gemini UI (gemini_browser) не используется для VO — overkill (25s vs 5s),
    нужен только для image→prompt анализа в pipeline (image_prompt.py).
    """
    system = VO_SYSTEM.replace("{VOICE_GENDER}", cls.get("voice_gender", "F"))
    user_payload = {
        "product": cls.get("product_short"),
        "category": cls.get("category"),
        "vibe": cls.get("vibe"),
        "sensory_benefits": cls.get("sensory_benefits", []),
    }
    # Ретрай с бэкоффом: 429 у провайдеров — поминутные лимиты (оба шарда долбят одновременно).
    # Раньше один проход ронял джоб в failed_prompt_build; теперь до 3 попыток с паузой.
    out = None
    for wait in (0, 30, 60):
        if wait:
            time.sleep(wait)
        out = (_try_gemini(system, user_payload)
               or _try_openai(system, user_payload)
               or _try_groq(system, user_payload))
        if out is not None:
            break
    if out is None:
        raise RuntimeError("VO generation failed: Gemini, OpenAI and Groq all unavailable")
    for k in ("bof", "luxury"):
        if k in out and isinstance(out[k], str):
            lines = [ln.strip() for ln in out[k].split("\n") if ln.strip()]
            out[k] = "\n".join(lines)
    return out


def build_veo3_prompt(card: dict, cls: dict) -> tuple[str, dict]:
    """→ (prompt_text, vo_dict). vo_dict = {"bof": ..., "luxury": ...}."""
    vo = _gen_vo(cls)
    gender = cls.get("voice_gender", "F")
    gender_word = "female" if gender == "F" else "male"
    ad_context = "UK beauty/pharmacy advert" if gender == "F" else "UK fragrance/tech advert"

    brand = cls.get("brand_exact", card.get("brand", ""))
    product_short = cls.get("product_short", card.get("title", "")[:40])
    shop = cls.get("shop_type", "UK Boots drugstore")
    aisle = cls.get("aisle_name", "wellness")

    prompt = f"""Vertical video 9:16.

Ultra realistic handheld footage inside a modern {shop} ({aisle} section).

Two {brand} {product_short} units are displayed neatly on a premium retail shelf at eye level, with matching packaging placed beside and below them.

Camera holds mostly steady with natural handheld iPhone-style micro-shakes and only a very slight push-in — no big close-up zoom on the product. At around 3-4s a hand briefly enters the frame from below right and may lightly brush or graze the products — fingertip contact only, casual in-store gesture. CRITICAL: the hand NEVER picks up, holds, grasps, lifts or grabs the product. Product stays on the shelf throughout. CRITICAL PRODUCT IDENTITY: the product stays exactly identical to the start frame — same single unit, exact shape, thickness, proportions, colour and label. Do NOT reshape, fatten, morph, swap, re-render or duplicate it into a different or larger tube/bottle.

The products are centered naturally, slightly imperfectly aligned to feel like a real in-store phone recording, not a staged commercial shoot.

Background shows a real UK {aisle} store environment with softly blurred shelves, warm lighting, premium displays, and a few customers walking past out of focus.

Lighting is warm retail lighting with realistic reflections on the packaging, natural shadows, soft bokeh.

No price tags, no discount signs, no promotional stickers.

CRITICAL: no person ever turns to face the camera, no human face in focus, no selfie, no presenter — background customers stay blurred and faceless. The shot ends locked on the product on the shelf, never revealing or panning onto a person's face.

Cinematic realism, shallow depth of field, natural colours, slight motion blur, 4K.

Ambient sound: quiet store atmosphere, distant chatter, footsteps.

Voiceover: {gender_word} British English voice, native UK London neutral accent, not American, not Indian. Tone confident, smooth, premium, slightly persuasive, bottom-of-funnel style.

BOF voiceover:
{vo["bof"]}

Более luxury-вариант:
{vo["luxury"]}

Фикс акцента:
Use a native British {gender_word} voice, London neutral accent, similar to a {ad_context}. Avoid any American or Indian accent.

"{brand}" must be pixel-perfect exactly as in the start frame.
"""
    return prompt, vo


def extract_single_vo(full_prompt: str, variant: str = "BOF") -> str:
    """Срезает второй VO из готового prompt'a — Veo3 пытается читать оба
    (BOF + Luxury alternative) подряд за 8с и обрезает Luxury на полуслове.
    Validated 28.04.2026 через Whisper транскрипцию: BOF договаривает, Luxury срезано.

    variant="BOF" (default): остаётся BOF + Final line, удаляется Luxury alternative
    variant="Luxury": остаётся Luxury + Final line, удаляется BOF voiceover
    """
    import re
    if variant == "BOF":
        # Удаляем блок "Luxury alternative:..." до:
        #   - "Final line:" header (классический клиент template)
        #   - "Use a native British/male" — Gemini browser format без header
        #   - конца строки (если нет следующего блока)
        cleaned = re.sub(
            r"\n*Luxury alternative:.*?(?=\n\s*(?:Final line:|Use a native|Use a male)|\Z)",
            "\n",
            full_prompt,
            flags=re.DOTALL,
        )
    elif variant == "Luxury":
        # удаляем блок "BOF voiceover:..." до "Luxury alternative:"
        cleaned = re.sub(
            r"\n*BOF voiceover:.*?(?=\n\s*Luxury alternative:)",
            "\n",
            full_prompt,
            flags=re.DOTALL,
        )
    else:
        raise ValueError(f"unknown variant: {variant}")
    # collapse multiple blank lines
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip() + "\n"
    return cleaned


if __name__ == "__main__":
    import sys
    from .classifier import classify

    card_path = sys.argv[1] if len(sys.argv) > 1 else "cards/example/card.json"
    with open(card_path) as f:
        card = json.load(f)
    cls = classify(card)
    prompt, vo = build_veo3_prompt(card, cls)
    print(prompt)
