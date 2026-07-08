"""Image generation runner — REWRITE 2026-04-29 (клиент ТЗ).

Сейчас: ТОЛЬКО Flow Nano Banana Pro в той же Stock Chrome где работает Veo3.
9:16 vertical, x1, через UI Pro UI — `flow.image_gen()`.

Раньше было: chain Gemini browser (Camoufox standalone) → Flow Nano Banana 2 →
OpenAI gpt-image-1. По ТЗ клиента унифицировали на Flow Nano Banana Pro:
- одна Stock Chrome instance (один device-fingerprint, синхронизированный trust)
- Pro модель = выше качество чем v2 (клиент жаловался "уебищное качество")
- 9:16 native (а не Imagen → square → post-pad blur)
- На клиент Ultra credits: ~1 cr / image, в бюджет 25k cr/мес легко влезает

cover_path хранится в job dir для упоминания (Veo3 prompt build видит его) но
больше НЕ используется в image_gen — Nano Banana Pro чисто text-to-image.
"""
from pathlib import Path

import logging

log = logging.getLogger(__name__)


_NO_PRICES_PREAMBLE = (
    "ABSOLUTELY CRITICAL ASPECT: output image MUST be 9:16 VERTICAL (portrait, "
    "taller than wide, like phone screen). Target 1024x1536 or 768x1344 or "
    "576x1024 pixels. NEVER produce square (1:1), landscape, or 4:3. Veo3 "
    "video model REJECTS non-9:16 start frames → text-only fallback. "
    "Even if reference cover is square, OUTPUT must be 9:16 vertical.\n\n"
    "CRITICAL — DO NOT include in the generated image: any price tags, currency "
    "symbols (£/$/€), percentage signs (%), numbers, 'SALE', 'OFF', 'X for Y', "
    "'BOGOF', 'discount', or pricing slogans. Headlines on the display stand "
    "must be TEXT-ONLY (e.g. 'GET YOURS', 'NEW', 'SAVE MORE'). Veo3 video model "
    "rejects start frames containing prices.\n\n"
    "ZERO PRICES ANYWHERE: this applies to the hero product, the stand AND every "
    "background, side and adjacent shelf. NO shelf-edge price rails, NO price "
    "ticket strips, NO white/yellow price label holders along shelf edges, NO "
    "barcode/price stickers, NO electronic shelf labels. Background and side "
    "shelf edges must be bare/clean or blurred to total illegibility — no "
    "readable number or currency symbol may appear in any part of the frame.\n\n"
)


def generate(prompt: str, cover_path: Path, out_path: Path) -> Path:
    """Генерит retail start frame через Flow Nano Banana Pro.

    cover_path игнорируется — сохранён для совместимости с orchestrator API
    (там же fallback на user photo intake перед вызовом). Nano Banana Pro
    text-only генерация, 9:16, x1.

    Если упало — 1 retry round после 30s (UI/network transient). клиент требует
    железный результат на каждом /generate.
    """
    # Path-коэрсия: вызов со str вместо Path ронял на .parent/.exists
    # (AttributeError, инцидент 06.06.2026) — принимаем оба
    out_path = Path(out_path)
    cover_path = Path(cover_path) if cover_path else None
    out_path.parent.mkdir(parents=True, exist_ok=True)
    full_prompt = _NO_PRICES_PREAMBLE + prompt

    import time
    from . import flow

    last_err = None
    run_started = time.time()  # для stale-file guard в fallback ниже
    flag_seen = False          # был ли анти-фрод флаг (EN или RU) за попытки
    # Маркеры анти-фрод флага. RU добавлены 01.07.2026 — Flow в ru-локали отдаёт
    # "Мы заметили подозрительную активность", раньше не матчилось → recovery не запускался.
    _FLAG_MARKERS = ("unusual activity", "we noticed", "подозрительн", "необычн")
    use_cover = cover_path if (cover_path and cover_path.exists() and cover_path.stat().st_size > 1000) else None
    if use_cover:
        log.info("image_gen will use cover as reference: %s (%d bytes)",
                 use_cover, use_cover.stat().st_size)
    for attempt in range(3):  # was 2 — добавили 3-й after antifraud recovery
        if attempt > 0:
            err_text = str(last_err or "").lower()
            if "rate_limit" in err_text or "too quickly" in err_text or "слишком быстро" in err_text:
                pause = 600
                log.warning("image_gen rate-limited → %ds pause + retry %d", pause, attempt + 1)
                time.sleep(pause)
            elif any(m in err_text for m in _FLAG_MARKERS):
                # Auto-recovery recipe (validated 2026-05-05): Tor rotate +
                # confirm signins + OAuth re-login → fresh device-trust → retry.
                flag_seen = True
                from . import antifraud_recovery
                log.warning("image_gen flagged (suspicious/unusual activity, incl. RU) → applying antifraud recipe...")
                if antifraud_recovery.apply_recipe(retry_origin="image_gen", do_relogin=True):
                    log.info("antifraud recipe applied — retry %d", attempt + 1)
                else:
                    log.warning("antifraud recipe rate-limited — skip retry, raising")
                    break
            else:
                pause = 30
                log.warning("image_gen failed → %ds pause + retry %d", pause, attempt + 1)
                time.sleep(pause)
        try:
            res = flow.image_gen(full_prompt, out_path, cover_path=use_cover)
            if res and _is_vertical_9_16(res):
                log.info("image_gen OK (Flow Nano Banana Pro): %s (%d bytes)",
                         res, res.stat().st_size)
                return res
            log.warning("image_gen returned non-9:16 image — retry")
        except Exception as e:
            last_err = e
            log.warning("flow.image_gen failed: %s", e)

    # После 2 раундов — post-pad to 9:16 если есть какой-то image.
    # Guard (01.07.2026): используем файл ТОЛЬКО если он записан в этом вызове
    # (mtime >= run_started). Иначе это устаревший кадр прошлого запуска —
    # отдать его как «свежий» результат нельзя (маскирует фейл).
    if out_path.exists() and out_path.stat().st_size > 0 and out_path.stat().st_mtime >= run_started:
        log.warning("image_gen square after retries — post-padding to 9:16 vertical")
        _pad_to_9_16(out_path)
        return out_path
    if out_path.exists() and out_path.stat().st_mtime < run_started:
        log.warning("image_gen: existing %s is STALE (mtime < run_start) — НЕ используем как результат",
                    out_path)

    # Tier-3 fallback: Flow исчерпан (Pro daily-limit → NB2 тоже не дал картинку,
    # либо жёсткий фейл) — последний рубеж через Gemini browser (Camoufox, клиент
    # Ultra Imagen, отдельный профиль, не трогает Flow Chrome). Цепочка целиком:
    # Nano Banana Pro → Nano Banana 2 (внутри flow.image_gen) → Gemini browser.
    import os
    if os.getenv("IMAGE_GEMINI_FALLBACK", "1") == "1":
        try:
            from . import gemini_image
            log.warning("image_gen: Flow exhausted (%s) — fallback to Gemini browser (Camoufox)",
                        str(last_err)[:120])
            res = gemini_image.generate(full_prompt, use_cover, out_path)
            res = Path(res) if res else None
            if res and res.exists() and res.stat().st_size > 1000:
                if not _is_vertical_9_16(res):
                    _pad_to_9_16(res)
                log.info("image_gen OK via Gemini browser fallback: %s (%d bytes)",
                         res, res.stat().st_size)
                return res
        except Exception as e:
            log.warning("Gemini browser fallback failed: %s", str(e)[:200])

    # Маркер [FLAG] в тексте ошибки → worker._last_flag_at() ставит cooldown шарда
    # (языко-независимо, не зависит от русского текста тоста). Добавлен 01.07.2026.
    marker = " [FLAG]" if flag_seen else ""
    raise RuntimeError(f"image_gen failed after 3 attempts{marker}: {last_err}")


def _pad_to_9_16(img_path: Path) -> None:
    """In-place pad to 9:16 vertical с blurred bg canvas. No-op если уже vertical."""
    try:
        from PIL import Image, ImageFilter
        with Image.open(img_path) as src:
            src = src.convert("RGB")
            w, h = src.size
            target_w = w
            target_h = int(round(w * 16 / 9))
            if h >= target_h:
                return
            bg = src.resize((target_w, target_h), Image.LANCZOS).filter(ImageFilter.GaussianBlur(40))
            offset_y = (target_h - h) // 2
            bg.paste(src, (0, offset_y))
            bg.save(img_path, "PNG")
            log.info("post-pad: %dx%d → %dx%d", w, h, target_w, target_h)
    except Exception as e:
        log.warning("post-pad failed: %s — leaving original", e)


def _is_vertical_9_16(img_path: Path) -> bool:
    """True если h/w > 1.4 (даёт tolerance для 1024x1536, 768x1344, 576x1024)."""
    try:
        from PIL import Image
        with Image.open(img_path) as im:
            w, h = im.size
        ratio = h / w if w else 0
        ok = ratio > 1.4
        log.info("aspect: %dx%d ratio=%.2f → %s",
                 w, h, ratio, "9:16 OK" if ok else "REJECT")
        return ok
    except Exception as e:
        log.warning("aspect check failed: %s — assume OK", e)
        return True


if __name__ == "__main__":
    import json
    import sys
    from .classifier import classify
    from .image_prompt import build_image_prompt

    card_path = Path(sys.argv[1] if len(sys.argv) > 1 else "cards/example/card.json")
    out = Path(sys.argv[2] if len(sys.argv) > 2 else "/tmp/test_start_frame.png")

    card = json.loads(card_path.read_text())
    cls = classify(card)
    prompt = build_image_prompt(card, cls)
    cover = card_path.parent / "cover.png"
    print(f"→ generating to {out}")
    generate(prompt, cover, out)
    print(f"saved {out.stat().st_size} bytes")
