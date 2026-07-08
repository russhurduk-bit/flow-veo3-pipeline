"""Telegram bot — client-facing interface.

Команды:
  /start            — приветствие
  /generate         — inline [1] [5] [10] [Cancel]
  /status           — что в работе
  /history          — последние 10 готовых
  /cancel           — отменить pending в текущем батче

Бот только принимает заказы и кладёт в очередь. Реальную работу делает worker.py.
Общение — через SQLite + TG notify вызовы.
"""
import asyncio
import json
import logging
from datetime import datetime

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from . import config, db
from . import filters_sheet, kalodata

import os
import uuid

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("bot")

router = Router()

DRIVE_ROOT_URL = f"https://drive.google.com/drive/folders/{config.DRIVE_ROOT_ID}"


def _kb_sizes() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="1", callback_data="gen:1"),
        InlineKeyboardButton(text="5", callback_data="gen:5"),
        InlineKeyboardButton(text="10", callback_data="gen:10"),
        InlineKeyboardButton(text="20", callback_data="gen:20"),
    ], [
        InlineKeyboardButton(text="✖ Cancel", callback_data="gen:0"),
    ]])


async def _auth_guard(msg_or_cb) -> bool:
    uid = msg_or_cb.from_user.id
    if not db.is_allowed(uid):
        text = "⛔ У тебя нет доступа к этому боту."
        if isinstance(msg_or_cb, Message):
            await msg_or_cb.answer(text)
        else:
            await msg_or_cb.answer(text, show_alert=True)
        return False
    return True


@router.message(Command("start"))
async def cmd_start(msg: Message):
    if not await _auth_guard(msg):
        return
    await msg.answer(
        "👋 Привет!\n\n"
        "Я генерирую UGC-видео для TikTok Shop UK.\n"
        "Сам нахожу трендовые товары в TikTok Shop, исключаю дубли, "
        "делаю реалистичное фото + Veo3 видео и заливаю на Drive.\n\n"
        f"📁 Drive: {DRIVE_ROOT_URL}\n\n"
        "Команды:\n"
        "/generate — заказать видео (1/5/10/20)\n"
        "/filters — настройки поиска TikTok Shop\n"
        "/status — что в работе\n"
        "/history — последние готовые",
    )


@router.message(Command("generate"))
async def cmd_generate(msg: Message):
    if not await _auth_guard(msg):
        return
    await msg.answer("Сколько видео сделать?", reply_markup=_kb_sizes())


@router.callback_query(F.data.startswith("gen:"))
async def cb_generate(cb: CallbackQuery):
    # Acknowledge callback IMMEDIATELY — TG callback queries expire in ~15-30s
    # and sweep can take 60+ s. Без раннего answer'а юзер ловит "query is too old".
    try: await cb.answer()
    except Exception: pass

    if not await _auth_guard(cb):
        return
    n = int(cb.data.split(":")[1])
    if n == 0:
        try: await cb.message.edit_text("Отменил.")
        except Exception: pass
        return

    try: await cb.message.edit_text(f"🔎 Беру {n} новых товаров из базы TikTok Shop...")
    except Exception: pass

    # Берём из локальной DB (наполняется cron sweep'ом, проходящие фильтр клиента)
    from . import kalodata_collector
    new = kalodata_collector.pick_cards(n=n, country="GB")
    new = db.filter_new(new)  # доп.чек: ещё не processed/in-queue

    # В winners-only режиме инлайн-сбор с TikTok Shop БЕСПОЛЕЗЕН: он льёт сырые
    # off-niche карточки, которые winners-only фильтр всё равно не служит. Пул винеров
    # пополняет отдельный крон kalo_select (07:30 UTC), а cyclic-reuse крутит их по
    # кругу — «нет свежих» тут возникнуть не должно. Поэтому свип только в НЕ-winners.
    _winners_only = os.getenv("VEO3_WINNERS_ONLY", "1") == "1"

    if len(new) < n and not _winners_only:
        try: await cb.message.edit_text(
            f"🔎 В базе свежих {len(new)}/{n}. Собираю свежие с TikTok Shop, ~1-3 мин..."
        )
        except Exception: pass

        sweep_ok = False
        sweep_err: str | None = None
        try:
            # Источник карточек — TikTok Shop (acc1 UK, профиль tiktok_camoufox),
            # НЕ Kalodata. tiktok_shop_source --save пишет в ту же локальную базу
            # kalodata_cards.db (table cards), откуда берёт pick_cards.
            proc = await asyncio.create_subprocess_exec(
                "python3", "-m", "src.tiktok_shop_source", "--save",
                "--db", str(config.ROOT / "db" / "kalodata_cards.db"),
                cwd=str(config.ROOT),
                env={**os.environ, "DISPLAY": ":99"},
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            try:
                await asyncio.wait_for(proc.communicate(), timeout=240)
                sweep_ok = (proc.returncode == 0)
                if not sweep_ok:
                    sweep_err = f"tiktok collect exit={proc.returncode}"
            except asyncio.TimeoutError:
                proc.kill()
                sweep_err = "tiktok collect timeout >4min"
        except Exception as e:
            log.exception("tiktok collect subprocess failed")
            sweep_err = f"subprocess: {e}"

        if not sweep_ok:
            try: await cb.message.edit_text(
                f"⚠️ Сбор с TikTok Shop не отработал ({sweep_err}). Сообщу оператору."
            )
            except Exception: pass
            return

        new = kalodata_collector.pick_cards(n=n, country="GB")
        new = db.filter_new(new)

    if not new:
        # В cyclic winners-only пул сохнет только если ВСЕ топ-товары ПРЯМО СЕЙЧАС в
        # работе (активные job'ы) либо kalo_select ещё не отобрал ни одного винера.
        # Не «лента исчерпана» — карточки есть, просто заняты; надо подождать.
        if _winners_only:
            msg = ("⏳ Все топ-товары сейчас в работе. Как только освободятся — "
                   "повтори /generate (обычно пара минут).")
        else:
            msg = ("⚠️ TikTok Shop не отдаёт свежие карточки даже после сбора.\n"
                   "Возможно лента исчерпана по текущим фильтрам или акк TikTok придушен. Сообщу оператору.")
        try: await cb.message.edit_text(msg)
        except Exception: pass
        return

    if len(new) < n:
        n = len(new)

    batch_id = db.create_batch(cb.from_user.id, cb.message.chat.id, n)
    enq = 0
    for c in new[:n]:
        if db.enqueue(batch_id, cb.from_user.id, cb.message.chat.id, c):
            enq += 1

    await cb.message.answer(
        f"✅ Поставил {enq} в очередь.\n"
        f"Начинаю работу. ~4-6 мин на видео.\n"
        f"Буду присылать каждое как готово.",
    )


@router.message(Command("filters"))
async def cmd_filters(msg: Message):
    if not await _auth_guard(msg):
        return
    if not config.FILTERS_SHEET_ID:
        await msg.answer("Фильтры пока не настроены. Напиши администратору.")
        return
    url = f"https://docs.google.com/spreadsheets/d/{config.FILTERS_SHEET_ID}/edit"
    try:
        f = filters_sheet.load_filters(config.FILTERS_SHEET_ID)
    except Exception as e:
        await msg.answer(f"Не смог прочитать Sheet: {e}")
        return
    summary = "\n".join([
        f"Market: {f['market']} • Period: {f['period']}",
        f"Sort: {f['sort']} • Affiliate: {f['is_affiliate']}",
        f"Price: ${f['price_min']}-${f['price_max']}",
        f"Min revenue: ${f['min_revenue']} • Min comm: {f['min_commission_pct']}%",
        f"Include: {f['categories_include'] or 'все'}",
        f"Exclude: {f['categories_exclude'] or '—'}",
        f"Max per /generate: {f['products_per_generate_max']}",
    ])
    await msg.answer(
        f"📋 Текущие фильтры TikTok Shop:\n\n{summary}\n\n"
        f"Редактируй здесь (сохраняется автоматически):\n{url}",
        disable_web_page_preview=True,
    )


@router.message(Command("status"))
async def cmd_status(msg: Message):
    if not await _auth_guard(msg):
        return
    jobs = db.active_jobs(msg.from_user.id)
    if not jobs:
        await msg.answer("✅ Все в шоколаде, очередь пустая.")
        return
    lines = [f"🔄 В работе: {len(jobs)}\n"]
    for j in jobs:
        card = json.loads(j["card_json"] or "{}")
        lines.append(f"• {card.get('title', j['slug'])[:50]} — {j['step']}")
    await msg.answer("\n".join(lines))


@router.message(Command("history"))
async def cmd_history(msg: Message):
    if not await _auth_guard(msg):
        return
    with db.connect() as c:
        rows = c.execute(
            """SELECT title, drive_video_url, done_at FROM processed
               WHERE status = 'done' ORDER BY done_at DESC LIMIT 10"""
        ).fetchall()
    if not rows:
        await msg.answer("Пока пусто. Жми /generate.")
        return
    lines = ["🎬 Последние готовые:\n"]
    for r in rows:
        ts = r["done_at"][:10] if r["done_at"] else ""
        lines.append(f"• {ts} — {(r['title'] or '')[:50]}\n  {r['drive_video_url']}")
    await msg.answer("\n".join(lines), disable_web_page_preview=True)


@router.message(F.photo)
async def on_photo_intake(msg: Message):
    """Photo intake — debug/test handler (owner role only, not client).

    The client doesn't need this — they use /generate and receive finished videos.
    Owners (operators/testers) can drop a photo to debug the pipeline.
    """
    if not await _auth_guard(msg):
        return
    # Owner role only — the client does not see this handler
    with db.connect() as c:
        row = c.execute("SELECT role FROM allowed_users WHERE user_id=?", (msg.from_user.id,)).fetchone()
    if not row or row["role"] != "owner":
        return  # silently ignore
    caption = (msg.caption or "").strip()
    if "|" in caption:
        brand, title = (s.strip() for s in caption.split("|", 1))
    else:
        brand = ""
        title = caption or f"manual-{uuid.uuid4().hex[:6]}"

    # Скачиваем фото в card folder
    bot = Bot(token=config.TG_BOT_TOKEN)
    try:
        biggest = msg.photo[-1]
        slug_dir = config.GENERATED / db.slugify(title, brand)
        slug_dir.mkdir(parents=True, exist_ok=True)
        cover_path = slug_dir / "cover.png"
        await bot.download(biggest, destination=cover_path)
    finally:
        await bot.session.close()

    product_id = f"manual-{uuid.uuid4().hex[:10]}"
    card = {
        "product_id": product_id,
        "source": "manual_tg",
        "source_url": "",
        "market": "UK",
        "title": title,
        "brand": brand or "",
        "images": [],
    }
    batch_id = db.create_batch(msg.from_user.id, msg.chat.id, 1)
    db.enqueue(batch_id, msg.from_user.id, msg.chat.id, card)
    await msg.answer(
        f"📸 Принял фото товара.\n"
        f"Brand: {brand or '—'}\n"
        f"Title: {title}\n\n"
        f"Поставил в очередь, начинаю работу."
    )


@router.message(Command("cancel"))
async def cmd_cancel(msg: Message):
    if not await _auth_guard(msg):
        return
    with db.connect() as c:
        n = c.execute(
            "UPDATE queue SET step = 'failed_cancelled' WHERE user_id = ? AND step = 'pending'",
            (msg.from_user.id,),
        ).rowcount
    await msg.answer(f"Отменил {n} pending задач. Что уже в работе — доделаю.")


# ─── PUBLIC: вызывается из worker.py при готовности видео ──────────────

_NAME_PROMO = {'official','shop','store','new','product','arrival','hot','sale','buy','get',
               'free','gift','exclusive','limited','bundle','flash','deal','preorder','launch','kol'}


def clean_product_name(t: str) -> str:
    """Чистое искабельное имя из сырого Kalodata-заголовка, СОХРАНЯЯ бренд из скобок.
    '[medicube Official Shop] Zero Pore Pads...' → 'medicube Zero Pore Pads'.
    Сырой заголовок не бьётся в поиске TikTok Shop; бренд в []/【】 важен для поиска (08.06)."""
    import re as _re
    if not t:
        return t or ""
    # вытащить бренд из 【】/[] (убрать коды GA/WD33, даты 6.6, промо-слова)
    brand = ""
    for m in _re.findall(r'【([^】]*)】|\[([^\]]*)\]', t):
        seg = (m[0] or m[1]).strip()
        if _re.fullmatch(r'[A-Z]{1,3}\d{0,3}', seg) or _re.fullmatch(r'\d+(\.\d+)?', seg):
            continue
        words = [w for w in _re.split(r'[\s|]+', seg) if w and w.lower() not in _NAME_PROMO]
        if words and _re.search(r'[A-Za-z]', ' '.join(words[:2])):
            brand = ' '.join(words[:2])
            break
    body = _re.sub(r'【[^】]*】|\[[^\]]*\]', ' ', t)
    body = _re.sub(r'(?i)\b(SHOP|NEW PRODUCT|NEW ARRIVAL|HOT SALE|BUY \d+ GET \d+|KOL|FREE GIFT|EXCLUSIVE|LIMITED|BUNDLE OF \d+|FLASH SALE|PREORDER)\b', ' ', body)
    body = _re.sub(r'^[^A-Za-z0-9]+', '', body)
    body = _re.sub(r'\s{2,}', ' ', body).strip(' |,-–•')
    name = body if (brand and brand.lower() in body.lower()) else (f"{brand} {body}".strip() if brand else body)
    core = ' '.join(name.split()[:8]).strip()
    return core or t.strip()


async def notify_done(chat_id: int, slug: str, card: dict, cls: dict, drive_url: str,
                      video_path: str | None = None, pack_dir: str | None = None,
                      job_id: int | None = None,
                      start_frame_path: str | None = None):
    """Sends the FINISHED video to the client as a media group of 3 documents:
    cover (source image) + start_frame (our generated frame) + video.mp4.
    If the video is missing — silently skip (the worker retries).
    """
    from aiogram.types import FSInputFile, InputMediaDocument
    from pathlib import Path
    title = (card.get("title") or slug)[:80]
    bot = Bot(token=config.TG_BOT_TOKEN)  # инстанс нужен и в skip-ветках ниже (был баг: UnboundLocalError)
    if not video_path:
        log.info("notify_done: no video_path → notifying skip to chat %s", chat_id)
        try:
            await bot.send_message(chat_id, f"⚠️ {title} — не получился, пропустил. Беру следующий.")
        except Exception as e:
            log.warning("notify skip send failed: %s", e)
        finally:
            await bot.session.close()  # иначе "Unclosed client session" утечка
        return
    vp = Path(video_path)
    if not (vp.is_file() and vp.suffix == ".mp4" and vp.stat().st_size > 100_000):
        log.info("notify_done: video not ready (%s) → notifying skip to chat %s", vp, chat_id)
        try:
            await bot.send_message(chat_id, f"⚠️ {title} — не получился, пропустил. Беру следующий.")
        except Exception as e:
            log.warning("notify skip send failed: %s", e)
        finally:
            await bot.session.close()
        return

    title = card.get("title", slug)
    category = cls.get("category", "?")
    voice = cls.get("voice_gender", "?")
    market = card.get("market") or card.get("country") or "?"
    unit_price = card.get("unit_price") or "?"
    revenue = card.get("revenue") or "?"
    sale = card.get("sale") if card.get("sale") is not None else "?"
    raw = card.get("raw_json") or {}
    if isinstance(raw, str):
        try: raw = json.loads(raw)
        except Exception: raw = {}
    rating = raw.get("product_rating") or "?"

    # dHash sidecar: written by flow._download_video → flow._validate_first_frame_match
    dhash_str = "?"
    dhash_emoji = ""
    dhash_file = Path(str(vp) + ".dhash")
    if dhash_file.exists():
        try:
            d = int(dhash_file.read_text().strip())
            dhash_str = f"{d}/64"
            dhash_emoji = " ✅" if d <= 14 else (" ⚠️" if d <= 30 else " ❌")
        except Exception:
            pass

    job_label = f"Job {job_id}" if job_id else slug
    clean_name = clean_product_name(title)
    pid = card.get("product_id") or ""
    caption_lines = [
        f"🎬 {job_label} — {category}/{voice} (dHash {dhash_str}{dhash_emoji})",
        "",
        f"📦 {clean_name}",
        f"🌍 {market} | 💰 {unit_price} | 📊 {revenue} | 🛒 {sale} sales | ★ {rating}",
    ]
    if pid:
        caption_lines.append(f"🔗 https://shop.tiktok.com/view/product/{pid}")
    if drive_url:
        caption_lines.append(f"📁 {drive_url}")
    caption = "\n".join(caption_lines)[:1024]  # TG caption limit

    # Build media group: cover + start_frame + video as raw Documents
    # (disable_content_type_detection=True makes Telegram deliver the raw file,
    # no compression and no preview render — the client wants full quality).
    def _doc(fpath: str, *, caption: str | None = None) -> InputMediaDocument:
        return InputMediaDocument(
            media=FSInputFile(fpath),
            caption=caption,
            disable_content_type_detection=True,
        )

    media: list[InputMediaDocument] = []
    cover_path = card.get("cover_path")
    if cover_path and Path(cover_path).is_file():
        media.append(_doc(cover_path))
    if start_frame_path and Path(start_frame_path).is_file():
        media.append(_doc(start_frame_path))
    media.append(_doc(str(vp)))

    try:
        if len(media) >= 2:
            # Caption — на первом элементе группы (Telegram quirk).
            media[0] = _doc(
                media[0].media.path if hasattr(media[0].media, "path") else cover_path,
                caption=caption,
            )
            await bot.send_media_group(chat_id, media)
        else:
            await bot.send_document(
                chat_id, FSInputFile(str(vp)),
                caption=caption,
                disable_content_type_detection=True,
            )
    finally:
        await bot.session.close()


async def notify_failed(chat_id: int, slug: str, card: dict):
    bot = Bot(token=config.TG_BOT_TOKEN)
    try:
        await bot.send_message(
            chat_id,
            f"⚠️ {card.get('title', slug)[:80]} — не получился, пропустил. Беру следующий.",
        )
    finally:
        await bot.session.close()


async def notify_batch_done(chat_id: int, done: int, total: int):
    bot = Bot(token=config.TG_BOT_TOKEN)
    from . import drive
    folder = drive.videos_day_url()  # папка с ВИДЕО за сегодня, не ROOT (там только обложки)
    try:
        await bot.send_message(
            chat_id,
            f"✅ Батч готов: {done}/{total}\n"
            f"Папка с видео: {folder}\n"
            f"Следующий батч: /generate",
        )
    finally:
        await bot.session.close()


async def main():
    if not config.TG_BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN not set in .env")
    db.init_db()
    bot = Bot(token=config.TG_BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(router)
    log.info("bot polling…")
    await dp.start_polling(bot)


if __name__ == "__main__":
    import os as _os, sys as _sys
    # Single-instance guard: один процесс бота (без дублей-поллеров → нет 409-гонок).
    try:
        from .flowlock import instance_lock
        _proj = _os.path.basename(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
        _guard = instance_lock(f"bot_{_proj}")
        if _guard is None:
            log.error("bot instance bot_%s уже запущен — выхожу", _proj)
            _sys.exit(0)
    except SystemExit:
        raise
    except Exception as _e:
        log.warning("bot instance guard пропущен: %s", _e)
    asyncio.run(main())
