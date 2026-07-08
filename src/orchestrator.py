"""Оркестратор: pending → classifying → image_gen → prompt_build → video_gen → uploading → done.

Запускается воркером (worker.py) в одиночном процессе. Flow-шаг строго sequential.
"""
import json
import logging
import os
from pathlib import Path

from . import config, db
from .classifier import classify
from .image_gen import generate as gen_image
from .image_prompt import build_image_prompt
from .veo3_prompt import build_veo3_prompt

log = logging.getLogger("orchestrator")


def _slug_dir(slug: str) -> Path:
    p = config.GENERATED / slug
    p.mkdir(parents=True, exist_ok=True)
    return p


def _save_card(job: dict) -> Path:
    d = _slug_dir(job["slug"])
    card_path = d / "card.json"
    card_path.write_text(job["card_json"])
    return card_path


def _save_cover(job: dict, card: dict) -> Path:
    """Сохраняет cover из kalodata в папку слага. Сначала пробуем reuse уже
    скачанный collector'ом cover_path (нет сетевого запроса). Иначе качаем по URL.
    """
    import shutil
    import requests
    d = _slug_dir(job["slug"])
    cover = d / "cover.png"
    if cover.exists() and cover.stat().st_size > 0:
        return _normalize_cover(cover)
    # Try local cover_path (from kalodata_collector)
    local = card.get("cover_path")
    if local and Path(local).exists() and Path(local).stat().st_size > 0:
        shutil.copy(local, cover)
        return _normalize_cover(cover)
    urls = card.get("images", [])
    if not urls:
        raise RuntimeError(f"no cover url in card for {job['slug']}")
    r = requests.get(urls[0], timeout=60)
    r.raise_for_status()
    cover.write_bytes(r.content)
    return _normalize_cover(cover)


def _normalize_cover(cover: Path) -> Path:
    """TikTok CDN иногда отдаёт WebP под именем cover.png → Flow отвергает upload
    (cover attach failed). Перекодируем любой не-(PNG/JPEG) в настоящий PNG.
    Идемпотентно: PNG/JPEG не трогаем."""
    try:
        from PIL import Image
        Image.MAX_IMAGE_PIXELS = None  # TikTok отдаёт огромные webp (14k px) — не DOS
        with Image.open(cover) as im:
            fmt = (im.format or "").upper()
            oversized = max(im.size) > 4096
            if fmt in ("PNG", "JPEG", "JPG", "MPO") and not oversized:
                return cover
            rgb = im.convert("RGB")
            m = max(rgb.size)
            if m > 2048:
                k = 2048 / m
                rgb = rgb.resize((int(rgb.size[0] * k), int(rgb.size[1] * k)))
        rgb.save(cover, format="PNG")
        log.info("cover normalized %s %s → PNG", fmt or "?", "(resized)" if oversized else "")
    except Exception as e:
        log.warning("cover normalize failed (%s) — leaving as-is", str(e)[:80])
    return cover


# ─── STEPS ─────────────────────────────────────────────────────────────

def step_classify(job: dict) -> None:
    db.update_job(job["job_id"], step="classifying")
    card = json.loads(job["card_json"])
    cls = classify(card)
    db.update_job(job["job_id"], classifier_json=json.dumps(cls, ensure_ascii=False))
    d = _slug_dir(job["slug"])
    (d / "classifier.json").write_text(json.dumps(cls, ensure_ascii=False, indent=2))
    log.info("classified %s → %s/%s", job["slug"], cls.get("category"), cls.get("voice_gender"))


def step_image_gen(job: dict) -> None:
    """Image generation для start frame.

    Если у нас уже есть cover.png от пользователя (manual photo intake)
    и она достаточно большая — используем её напрямую как start frame, не
    дёргая Flow Nano Banana / OpenAI. Это покрывает кейс когда клиент кидает
    готовое фото товара в TG бот.
    """
    db.update_job(job["job_id"], step="image_gen")
    card = json.loads(job["card_json"])
    cls = json.loads(job["classifier_json"])
    d = _slug_dir(job["slug"])
    cover_existing = d / "cover.png"
    out = d / "start_frame.png"

    # Если manual intake — cover уже скачан и достаточно большой → reuse
    if (cover_existing.exists()
            and cover_existing.stat().st_size > 50_000
            and card.get("source") == "manual_tg"):
        log.info("manual intake — using user photo as start frame: %s", cover_existing)
        import shutil
        shutil.copy(cover_existing, out)
        db.update_job(job["job_id"], start_frame_path=str(out))
        return

    # Иначе — генерим через Flow Nano Banana Pro c cover как reference (image-to-image)
    prompt = build_image_prompt(card, cls)
    (d / "image_prompt.txt").write_text(prompt)
    cover = _save_cover(job, card)

    # USE_EXTENSION=1 — ТОЛЬКО юзеровский Chrome через ext_bridge.
    # CDP fallback ОТКЛЮЧЁН (2026-05-11): второй fingerprint от того же клиент
    # acc выглядит подозрительно для Google ML, плюс рендер с VPS Chrome
    # не даёт trust transfer benefits. Если extension fails — raise → job
    # будет marked failed_image_gen, ничего не подменяется.
    if os.getenv("USE_EXTENSION", "0") == "1":
        from . import ext_bridge_client
        if not ext_bridge_client.is_available():
            raise RuntimeError("USE_EXTENSION=1 but bridge/extension not connected")
        from .image_gen import _NO_PRICES_PREAMBLE
        full_prompt = _NO_PRICES_PREAMBLE + prompt
        result_path = ext_bridge_client.request_image(
            job_id=job["job_id"], slug=job["slug"],
            prompt=full_prompt, timeout_sec=480,
        )
        log.info("ext_bridge image OK: %s (%d bytes)", result_path,
                  Path(result_path).stat().st_size)
    else:
        gen_image(prompt, cover, out)  # legacy CDP path (only when USE_EXTENSION=0)

    db.update_job(job["job_id"], start_frame_path=str(out))
    log.info("image gen done %s (%d bytes)", job["slug"], out.stat().st_size)


VO_REQUIRED_PHRASES = [
    "hand briefly enters",
    "NEVER picks up",
    "British English voice",
    "London neutral",
    "not American, not Indian",
]

# Hard cap на VO длину: 8-сек клип × 2.5 слов/сек британской TTS = ~20 слов.
# Берём 22 как safety. Если Gemini отдаёт длиннее — речь обрезается в видео,
# клиент требовал укорачивать (validated 28.04 на SmartTag-видео).
VO_MAX_WORDS = 22


def _extract_vo_section(prompt: str, header: str) -> str:
    """Достаёт текст между `{header}:` и следующим заголовком/концом блока."""
    import re
    m = re.search(rf'{re.escape(header)}\s*:\s*\n(.*?)(?=\n\s*(?:[A-Z][a-z]+\s+(?:alternative|voiceover|fix)|Use a native|Фикс|"|$))',
                  prompt, flags=re.IGNORECASE | re.DOTALL)
    return (m.group(1).strip() if m else "")


def _validate_vo_length(prompt: str) -> None:
    """Падает если BOF или Luxury VO длиннее VO_MAX_WORDS — иначе речь
    обрежется в 8-секундном клипе. Эмитит warning, не raise — VO можно потом
    обрезать вручную, лучше иметь длинный prompt чем валить весь pipeline.
    """
    for header in ("BOF voiceover", "Luxury alternative"):
        block = _extract_vo_section(prompt, header)
        if not block:
            continue
        words = block.split()
        if len(words) > VO_MAX_WORDS:
            log.warning("VO '%s' = %d words (cap %d) — TTS обрежется в видео. Block: %r",
                        header, len(words), VO_MAX_WORDS, block[:200])


def step_veo3_prompt(job: dict) -> None:
    """Veo3 prompt build.

    Primary: Gemini browser (Playwright CDP) — даём сгенерированный retail image
    (start_frame.png) + инструкцию клиента, Gemini пишет полный Veo3 prompt с VO.

    Fallback: text-only build_veo3_prompt (Gemini API → OpenAI → Groq) — если
    browser упал или результат не прошёл валидацию VO_REQUIRED_PHRASES.
    """
    db.update_job(job["job_id"], step="prompt_build")
    card = json.loads(job["card_json"])
    cls = json.loads(job["classifier_json"])
    d = _slug_dir(job["slug"])
    prompt = None
    vo = {}

    start_frame = d / "start_frame.png"
    if start_frame.exists() and start_frame.stat().st_size > 5_000:
        from .veo3_prompt import (build_gemini_browser_instruction,
                                   build_veo3_prompt_via_api)
        instr = build_gemini_browser_instruction(card, cls)

        # Primary: Gemini browser (Camoufox + клиент Ultra — same profile as image_gen).
        # клиент правило: prompt пишется в том же месте где и картинка генерируется
        # (Gemini Pro 2.5 vision, разговорный стиль ~1500 chars output).
        try:
            from . import gemini_browser
            log.info("calling Gemini browser (Camoufox клиент Ultra)")
            response = gemini_browser.generate(str(start_frame), instr, timeout=120)
            missing = [p for p in VO_REQUIRED_PHRASES if p not in response]
            if not missing:
                prompt = response
                log.info("Gemini browser OK: %d chars", len(prompt))
            else:
                log.warning("Gemini browser response missing %s — fallback to API", missing)
        except Exception as e:
            log.warning("Gemini browser failed (%s) — fallback to API", e)

        # Fallback: Gemini API multimodal — если browser упал.
        if not prompt:
            try:
                log.info("calling Gemini API direct VPS (fallback)")
                response = build_veo3_prompt_via_api(str(start_frame), instr, timeout=90)
                if response:
                    missing = [p for p in VO_REQUIRED_PHRASES if p not in response]
                    if not missing:
                        prompt = response
                        log.info("Gemini API OK: %d chars", len(prompt))
                    else:
                        log.warning("Gemini API response missing %s", missing)
            except Exception as e:
                log.warning("Gemini API failed (%s)", e)

    if not prompt:
        log.info("falling back to text-only build_veo3_prompt")
        prompt, vo = build_veo3_prompt(card, cls)

    missing = [p for p in VO_REQUIRED_PHRASES if p not in prompt]
    if missing:
        raise RuntimeError(f"Veo3 prompt missing Client-required phrases: {missing}")

    # VO length sanity check — клиент требует чтобы речь умещалась в 8с клипа.
    _validate_vo_length(prompt)

    (d / "veo3_prompt.txt").write_text(prompt)
    if vo:
        (d / "vo.json").write_text(json.dumps(vo, ensure_ascii=False, indent=2))
    db.update_job(job["job_id"], veo3_prompt=prompt)
    log.info("veo3 prompt built %s", job["slug"])


def step_video_gen(job: dict) -> None:
    """Veo3 video generation через Flow (Playwright CDP).

    Если video_gen падает из-за soft-flag/UI issues — создаём `prompt_pack`
    (zip с prompt.txt + start_frame.png) для ручного использования клиентом.
    Pipeline продолжит на degraded mode: manual paste в Flow.
    """
    db.update_job(job["job_id"], step="video_gen")
    from . import flow
    from .veo3_prompt import extract_single_vo
    d = _slug_dir(job["slug"])
    out = d / "video.mp4"
    # Veo3 читает И BOF, И Luxury за 8с — Luxury обрезается на полуслове
    # (validated 28.04 Whisper). В Flow идёт single-VO версия (BOF default).
    # veo3_prompt.txt в archive остаётся полный (для клиент'а manual pickup).
    flow_prompt = extract_single_vo(job["veo3_prompt"], variant="BOF")
    (d / "_veo3_prompt_video.txt").write_text(flow_prompt)

    # USE_EXTENSION=1 — ТОЛЬКО юзеровский Chrome через ext_bridge.
    # CDP fallback ОТКЛЮЧЁН (2026-05-11): второй fingerprint от того же клиент
    # acc выглядит подозрительно для Google ML + не даёт trust transfer.
    # Если extension fails → создаём prompt_pack для ручного запуска клиентом.
    if os.getenv("USE_EXTENSION", "0") == "1":
        from . import ext_bridge_client
        if not ext_bridge_client.is_available():
            raise RuntimeError("USE_EXTENSION=1 but bridge/extension not connected")
        try:
            result_path = ext_bridge_client.request_video(
                job_id=job["job_id"], slug=job["slug"],
                prompt=flow_prompt, timeout_sec=1100,
            )
            _clean_ai_traces(out, result_path, job=job)
            db.update_job(job["job_id"], video_path=str(out))
            log.info("ext_bridge video OK: %s (%d bytes)", result_path,
                      Path(result_path).stat().st_size)
            return
        except Exception as e:
            log.warning("ext_bridge video failed (%s) — creating prompt_pack", str(e)[:200])
            _make_prompt_pack(job, d, e)
            return

    # Legacy CDP path (only когда USE_EXTENSION=0). Tor rotate + retry + prompt_pack.
    last_err = None
    e = None
    for _attempt in range(config.VIDEO_GEN_ATTEMPTS):
        if _attempt > 0:
            err_text = str(last_err or "").lower()
            recoverable = (
                "generation timeout" in err_text
                or "unusual activity" in err_text
                or "we noticed" in err_text
                or "soft-flag" in err_text
            )
            if not recoverable:
                break
            from . import antifraud_recovery
            log.warning("video_gen soft-flag/timeout (%s) — applying antifraud recipe", str(last_err)[:120])
            # 2026-05-21: do_relogin=False — timeout = Google queue delay, not auth issue.
            # Re-login бесполезен и может сломать 2FA сессию.
            is_timeout = "generation timeout" in err_text
            if not antifraud_recovery.apply_recipe(retry_origin="video_gen", do_relogin=not is_timeout):
                log.warning("antifraud recipe rate-limited — skip retry")
                break
            log.info("antifraud recipe applied — video_gen retry")
        try:
            flow.generate(
                start_frame=Path(job["start_frame_path"]),
                prompt_text=flow_prompt,
                out_path=out,
            )
            _clean_ai_traces(out, job=job)
            db.update_job(job["job_id"], video_path=str(out))
            log.info("video gen done %s", job["slug"])
            return
        except Exception as exc:
            # Нет кредитов — не ретраим, не делаем prompt_pack, не спамим клиенту.
            # Пробрасываем наверх → process_job/worker реквьюят на здоровый акк + пауза шарда.
            if "OUT_OF_CREDITS" in str(exc):
                log.error("video_gen: OUT_OF_CREDITS — пробрасываю наверх (job %s)", job["slug"])
                raise
            last_err = exc
            e = exc
            log.warning("video_gen attempt %d failed: %s", _attempt + 1, str(exc)[:200])

    if e is not None:
        _make_prompt_pack(job, d, e)


def _make_prompt_pack(job: dict, d: Path, e: Exception) -> None:
    """Создаёт prompt_pack для manual run клиентом когда автоматика упала."""
    log.warning("creating prompt_pack for manual run (err=%s)", e)
    pack_dir = d / "prompt_pack"
    pack_dir.mkdir(exist_ok=True)
    import shutil
    shutil.copy(Path(job["start_frame_path"]), pack_dir / "start_frame.png")
    (pack_dir / "veo3_prompt.txt").write_text(job["veo3_prompt"])
    (pack_dir / "INSTRUCTIONS.md").write_text(
        f"# Veo3 Manual Run\n\n"
        f"Auto-submit failed: {e}\n\n"
        f"## Шаги для клиента\n\n"
        f"1. Открой https://labs.google/fx/tools/flow\n"
        f"2. Создай новый Video project (или открой существующий)\n"
        f"3. В prompt bar внизу — нажми Start, загрузи `start_frame.png`\n"
        f"4. В поле prompt вставь содержимое `veo3_prompt.txt`\n"
        f"5. Submit (стрелка справа)\n"
        f"6. Жди 3-10 мин, скачай готовое видео в 720p\n"
    )
    db.update_job(job["job_id"], video_path=str(pack_dir), error=f"manual_pack: {e}"[:500])
    log.info("prompt_pack ready for manual run: %s", pack_dir)


def _clean_ai_traces(out: Path, result_path: str | None = None, job: dict | None = None) -> None:
    """Снять C2PA/AI-метаданные с сгенерённого видео ПЕРЕД отдачей клиенту.

    Чистит локальный файл in-place — так и в Drive, и в TG (send_document)
    уходит видео без AI-следов (плашка "AI" не вешается).
    Не критично: при ошибке оставляет оригинал и пайплайн продолжает.
    Шаг 0: overvoice — замена родного голоса Veo на FOMO-овервойс (ElevenLabs,
    ротация голоса). До strip/uniqueize, чтобы наложенный звук тоже уникализировался.
    Шаг 1: strip_ai_metadata — C2PA/метаданные. Шаг 2: uniqueize — контентная
    трансформация пикселей/звука против SynthID (оператор 30.06, TikTok палил ~50%).
    """
    import os
    from . import clean_video
    target = out if out.is_file() else (Path(result_path) if result_path else out)
    # Шаг 0: овервойс (fail-safe — при ошибке остаётся родной голос Veo)
    if job is not None:
        try:
            from . import overvoice
            cls = json.loads(job.get("classifier_json") or "{}")
            overvoice.apply(target, cls, slug_dir=_slug_dir(job["slug"]))
        except Exception as e:  # noqa: BLE001
            log.warning("_clean_ai_traces overvoice failed (%s) — родной голос", str(e)[:200])
    # Шаг 0.5: снять видимую плашку Veo (bottom-right) — uniqueize её не убирает.
    # ВЫКЛ по умолчанию: на Ultra-акках Veo НЕ ставит видимую вотермарку (только
    # невидимый SynthID), проверено 30.06 на сырых видео с акка клиента — угол чистый.
    # delogo по чистому углу = замазка зря, портит кадр. Включить: VEO3_STRIP_WATERMARK=1.
    if os.getenv("VEO3_STRIP_WATERMARK", "0").strip().lower() in ("1", "true", "on", "yes"):
        try:
            clean_video.strip_visible_watermark(target)
        except Exception as e:  # noqa: BLE001
            log.warning("_clean_ai_traces watermark strip failed (%s)", str(e)[:200])
    try:
        clean_video.strip_ai_metadata(target)
    except Exception as e:  # noqa: BLE001
        log.warning("_clean_ai_traces strip failed (%s) — отдаём как есть", str(e)[:200])
    # Контентная уникализация (SynthID). Env VEO3_UNIQUEIZE: off|soft|med|hard (дефолт med).
    mode = os.getenv("VEO3_UNIQUEIZE", "med").strip().lower()
    if mode != "off":
        try:
            clean_video.uniqueize(target, strength=mode)
        except Exception as e:  # noqa: BLE001
            log.warning("_clean_ai_traces uniqueize failed (%s) — отдаём без уника", str(e)[:200])


def step_upload(job: dict) -> str:
    """Upload результат в Drive.

    Если video_path — directory (pack_dir, manual case) — пропускаем video upload,
    но загружаем start_frame и cover в Drive (клиент потом руками сделает видео).
    """
    db.update_job(job["job_id"], step="uploading")
    from . import drive
    vp = Path(job["video_path"]) if job.get("video_path") else None
    sf = Path(job["start_frame_path"]) if job.get("start_frame_path") else None
    cover = _slug_dir(job["slug"]) / "cover.png"
    try:
        if vp and vp.is_file() and vp.suffix == ".mp4":
            url = drive.upload_batch(slug=job["slug"], video=vp, start_frame=sf, cover=cover)
        else:
            # Manual pack mode — uploadим только start_frame + cover, video URL пустой
            log.info("step_upload: pack mode, no video file — skipping video upload")
            url = ""
            try:
                from . import drive as drive_mod
                svc = drive_mod._svc()
                if sf and sf.exists():
                    photos_slug = drive_mod._ensure_folder(svc, job["slug"], config.DRIVE_PHOTOS_ID)
                    drive_mod._upload(svc, sf, "start_frame.png", photos_slug, "image/png")
                if cover.exists():
                    cards_slug = drive_mod._ensure_folder(svc, job["slug"], config.DRIVE_CARDS_ID)
                    drive_mod._upload(svc, cover, "cover.png", cards_slug, "image/png")
            except Exception as e:
                log.warning("step_upload partial: %s", e)
        db.update_job(job["job_id"], drive_url=url)
        # NB: cleanup перенесён в process_job ПОСЛЕ notify — иначе notify_done
        # не находит локальный video.mp4 и шлёт клиенту "не получился" (баг 06.06).
        return url
    except Exception as e:
        log.warning("step_upload failed (%s) — continuing without Drive URL", e)
        db.update_job(job["job_id"], drive_url="")
        return ""


def _cleanup_local(slug: str) -> None:
    """Remove heavy local files (video, images) after Drive upload. Keep card.json and classifier.json."""
    import shutil
    d = config.GENERATED / slug
    if not d.exists():
        return
    keep = {"card.json", "classifier.json", "veo3_prompt.txt", "image_prompt.txt"}
    removed = 0
    for f in d.iterdir():
        if f.name in keep:
            continue
        try:
            if f.is_file():
                size = f.stat().st_size
                f.unlink()
                removed += size
        except OSError as e:
            log.warning("cleanup %s: %s", f.name, e)
    if removed:
        log.info("cleanup %s: freed %d bytes", slug, removed)


# ─── DRIVER ────────────────────────────────────────────────────────────

def process_job(job: dict, notify=None, stop_before: str | None = None) -> dict:
    """Прогоняет 1 джоб через все шаги.
    notify(job, event, payload=None) — колбек на каждый успешный шаг.
    stop_before — не делать этот шаг и дальше (для теста до Flow)."""
    try:
        if job["step"] == "pending":
            if stop_before == "classify": return job
            step_classify(job)
            # строго СВОЙ job по id — next_pending(step="classifying") мог схватить
            # чужой застрявший в classifying job (orphan от старого crash)
            job = _reload(job["job_id"])

        if job["step"] in ("classifying",):
            if stop_before == "image_gen": return _reload(job["job_id"])
            step_image_gen(job := _reload(job["job_id"]))

        if stop_before == "prompt_build": return _reload(job["job_id"])
        step_veo3_prompt(job := _reload(job["job_id"]))

        if stop_before == "video_gen":
            log.info("stopping before video_gen (Flow not ready)")
            return _reload(job["job_id"])
        step_video_gen(job := _reload(job["job_id"]))

        if stop_before == "upload": return _reload(job["job_id"])
        drive_url = step_upload(job := _reload(job["job_id"]))

        db.update_job(job["job_id"], step="done", drive_url=drive_url)
        final = _reload(job["job_id"])
        db.mark_processed(final, status="done", drive_video_url=drive_url)
        if notify: notify(final, "done", {"drive_url": drive_url})
        # Cleanup local files ТОЛЬКО после доставки клиенту (notify читает локальные файлы)
        if drive_url:
            _cleanup_local(job["slug"])
        return final

    except Exception as e:
        # Нет кредитов на этом акке: НЕ помечаем failed, НЕ шлём клиенту «не получился».
        # Реквьюим job в pending (здоровый воркер заберёт оба шарда) и пробрасываем
        # наверх → worker ставит свой шард на паузу.
        if "OUT_OF_CREDITS" in str(e):
            log.error("job %s: OUT_OF_CREDITS — реквью в pending, шард на паузу (без notify)",
                      job.get("slug"))
            db.update_job(job["job_id"], step="pending", error=None, retries=0)
            raise
        log.exception("job %s failed: %s", job.get("slug"), e)
        current = _reload(job["job_id"])
        failed_step = f"failed_{current['step']}"
        db.update_job(job["job_id"], step=failed_step, error=str(e)[:500])
        final = _reload(job["job_id"])
        # Возвращаем карточку в пул kalodata_collector — чтобы можно было повторно подобрать
        try:
            from . import kalodata_collector
            card = json.loads(final.get("card_json") or "{}")
            pid = card.get("product_id")
            if pid:
                kalodata_collector.release_card(pid)
                log.info("released kalodata card %s back to pool", pid)
        except Exception as re:
            log.warning("release_card failed: %s", re)
        if notify: notify(final, "failed", {"error": str(e)})
        return final


def _reload(job_id: int) -> dict:
    with db.connect() as c:
        row = c.execute("SELECT * FROM queue WHERE job_id = ?", (job_id,)).fetchone()
    return dict(row)
