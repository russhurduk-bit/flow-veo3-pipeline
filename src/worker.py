"""Worker loop: вытаскивает pending из queue, прогоняет через orchestrator, шлёт notify.

AUTO-CLOSE policy (cost optimization):
- Пока есть pending job → flow-proxy + flow-stock-chrome.service запущены
- Очередь пустая >IDLE_STOP_SECONDS (default 600 = 10 мин) → останавливаем оба сервиса
  Webshare прокси перестаёт жечься (Stock Chrome тоже стоит — никаких heartbeat'ов к Google)
- Новый pending job → перед обработкой стартуем сервисы + ждём ~12 sec до CDP ready
- Camoufox для Gemini/Kalodata НЕ трогаем (direct VPS, 0 paid traffic, можно держать always)

Запускать отдельным процессом (systemd).
"""
import asyncio
import json
import logging
import os
import random
import subprocess
import time
from datetime import datetime, timezone, timedelta

from . import config, db
from .bot import notify_batch_done, notify_done, notify_failed
from .orchestrator import process_job

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("worker")

POLL_INTERVAL = 5
# Стоп сервисов после N сек без работы. Default 600 (10 мин, cost-saving).
# Можно переопределить через env IDLE_STOP_SECONDS — например 86400 (24h)
# чтобы Chrome не выключался: каждый restart инвалидирует session-token и
# Google требует новый 2FA challenge на the primary account Pro.
import os as _os
IDLE_STOP_SECONDS = int(_os.getenv("IDLE_STOP_SECONDS", "600"))

# 2026-05-18: Chrome remote via SSH tunnel — don't start local Chrome
FLOW_SERVICES = []  # was ["flow-stock-chrome.service", "tor-flow.service"]


def _svc_active(name: str) -> bool:
    r = subprocess.run(["systemctl", "is-active", name], capture_output=True, text=True)
    return r.stdout.strip() == "active"


# ── Per-account pause (нет кредитов) ──────────────────────────────────
# Маппинг CDP-порт → systemd-сервис воркера (для авто-паузы шарда без кредитов).
_CDP_TO_SVC = {"9555": "flow-worker.service", "9556": "flow-worker-acc2.service"}
_PAUSED_FILE = os.path.join(os.path.dirname(__file__), "..", "db", "paused_services")


def _svc_for_cdp(cdp_url: str) -> str | None:
    for port, svc in _CDP_TO_SVC.items():
        if port in (cdp_url or ""):
            return svc
    return None


def _paused_services() -> set:
    """Сервисы на ручной/авто-паузе (db/paused_services, по строке на сервис)."""
    try:
        with open(_PAUSED_FILE) as f:
            return {ln.strip() for ln in f if ln.strip()}
    except FileNotFoundError:
        return set()


def _pause_service(svc: str) -> None:
    """Добавить сервис в paused_services (идемпотентно). Watchdog его не поднимает,
    воркер этого сервиса уходит в idle, второй воркер забирает оба шарда."""
    if not svc or svc in _paused_services():
        return
    os.makedirs(os.path.dirname(_PAUSED_FILE), exist_ok=True)
    with open(_PAUSED_FILE, "a") as f:
        f.write(svc + "\n")
    log.error("⛔ %s добавлен в paused_services (нет кредитов) — шард на паузе", svc)


def services_started() -> bool:
    return all(_svc_active(n) for n in FLOW_SERVICES)


def services_start() -> None:
    if services_started():
        return
    log.info("starting Flow services (pending job arrived)")
    subprocess.run(["systemctl", "start", "tor-flow.service"], check=False)
    time.sleep(5)  # Tor circuit bootstrap
    subprocess.run(["systemctl", "start", "flow-stock-chrome.service"], check=False)
    time.sleep(12)  # CDP :9222 ready
    log.info("Flow services up: %s", services_started())


def services_stop() -> None:
    if not services_started():
        return
    log.info("stopping Flow services (idle %ds)", IDLE_STOP_SECONDS)
    subprocess.run(["systemctl", "stop", "flow-stock-chrome.service"], check=False)
    # tor-flow.service оставляем running — Tor бесплатный, нет смысла стопать.
    # Но Chrome стопнем чтобы не было heartbeat'ов к Google в idle.
    log.info("Flow Chrome down (tor-flow остаётся active for fast resume)")


def _run_async(coro):
    """Запускает coroutine в новом event loop — устойчиво к существующим loop'ам."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _notify(job: dict, event: str, payload: dict | None = None):
    try:
        card = json.loads(job["card_json"] or "{}")
        cls = json.loads(job["classifier_json"] or "{}")
        if event == "done":
            payload = payload or {}
            _run_async(notify_done(
                job["chat_id"], job["slug"], card, cls,
                payload.get("drive_url", ""),
                video_path=job.get("video_path"),
                pack_dir=payload.get("pack_dir"),
                job_id=job.get("job_id"),
                start_frame_path=job.get("start_frame_path"),
            ))
        elif event == "failed":
            _run_async(notify_failed(job["chat_id"], job["slug"], card))
    except Exception as e:
        log.warning("notify failed: %s", e)


def _check_batch_completion(batch_id: str, chat_id: int):
    stats = db.batch_stats(batch_id)
    # cancelled — тоже терминальный step: иначе батч с отменёнными jobs
    # никогда не дотягивает done+failed до total и "Батч готов" не приходит
    terminal = (stats["done"] or 0) + (stats["failed"] or 0) + (stats.get("cancelled") or 0)
    if terminal == stats["total"] and stats["total"] > 0:
        try:
            _run_async(notify_batch_done(chat_id, stats["done"], stats["total"]))
        except Exception as e:
            log.warning("batch notify failed: %s", e)


def _videos_in_window(seconds: int) -> int:
    """Считает успешные video_gen за последние N секунд (по queue.video_path)."""
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
    with db.connect() as c:
        row = c.execute(
            "SELECT COUNT(*) FROM queue WHERE video_path LIKE '%.mp4' AND updated_at > ?",
            (cutoff,),
        ).fetchone()
    return row[0] if row else 0


def _last_flag_at() -> float | None:
    """Возвращает unix-ts последнего НАСТОЯЩЕГО Flow-флага ("unusual activity" toast).

    ВНИМАНИЕ (баг найден 24.06): раньше матчили ещё '%rate_limit%' / '%too quickly%'.
    Но ошибка LLM-классификатора/VO содержит Groq'овское "rate_limit_exceeded" (429) —
    и здоровый Flow-акк уходил в ложный 30-мин cooldown на КАЖДОМ всплеске Groq 429.
    Теперь матчим только реальный toast Flow ("unusual activity") и исключаем LLM-шаги.
    """
    # 01.07.2026: Flow в ru-локали отдаёт флаг по-русски ("подозрительную
    # активность") — старый матч только '%unusual activity%' его не видел, cooldown
    # не ставился. Ловим стабильный маркер [FLAG] (пишет image_gen при flag-kind,
    # языко-независимо) + прямой русский тег + прежний английский.
    # В SQLite LIKE скобки [ ] — литеральные символы, спец-значения нет.
    with db.connect() as c:
        row = c.execute(
            "SELECT updated_at FROM queue WHERE "
            "(error LIKE '%unusual activity%' OR error LIKE '%[FLAG]%' OR error LIKE '%подозрительн%') "
            "AND step NOT IN ('failed_classifying', 'failed_prompt_build') "
            "ORDER BY updated_at DESC LIMIT 1"
        ).fetchone()
    if not row or not row[0]:
        return None
    try:
        return datetime.fromisoformat(row[0].replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def _safe_to_proceed() -> tuple[bool, str]:
    """Проверяет лимиты. Возвращает (ok, reason).

    Лимиты:
    - flag cooldown: после "unusual activity" ждём FLOW_FLAG_COOLDOWN_SEC (60 мин)
    - hourly cap: ≤FLOW_HOURLY_CAP видео за последние 60 мин
    - daily cap: ≤FLOW_DAILY_CAP видео за последние 24 ч
    """
    flag_at = _last_flag_at()
    if flag_at:
        age = time.time() - flag_at
        if age < config.FLOW_FLAG_COOLDOWN_SEC:
            wait = int(config.FLOW_FLAG_COOLDOWN_SEC - age)
            return False, f"flag cooldown: ждём ещё {wait}s после 'unusual activity'"
    h = _videos_in_window(3600)
    if h >= config.FLOW_HOURLY_CAP:
        return False, f"hourly cap reached: {h}/{config.FLOW_HOURLY_CAP}"
    d = _videos_in_window(86400)
    if d >= config.FLOW_DAILY_CAP:
        return False, f"daily cap reached: {d}/{config.FLOW_DAILY_CAP}"
    return True, ""


def main_loop(stop_before: str | None = "video_gen"):
    """stop_before=video_gen — пока Flow-акк не готов, работаем до Veo3 не включая.

    Auto-close: если очередь пустая дольше IDLE_STOP_SECONDS — стопаем
    flow-proxy + flow-stock-chrome для экономии Webshare.

    Pacing: между video_gen — рандом из FLOW_BETWEEN_VIDEOS_SEC (10-20 мин).
    Лимиты: hourly_cap, daily_cap, flag_cooldown — см. _safe_to_proceed.
    """
    log.info("worker started, stop_before=%s, idle_stop=%ds, hourly_cap=%d, daily_cap=%d",
             stop_before, IDLE_STOP_SECONDS, config.FLOW_HOURLY_CAP, config.FLOW_DAILY_CAP)
    db.init_db()

    # Параллельные воркеры: каждый берёт ТОЛЬКО свой shard (job_id % nshards == shard).
    # Pin'ится через env (WORKER_SHARD/WORKER_NSHARDS + FLOW_CDP_URL в сервисе).
    _SHARD = os.getenv("WORKER_SHARD")
    _NSHARDS = os.getenv("WORKER_NSHARDS")
    _SHARD = int(_SHARD) if _SHARD not in (None, "") else None
    _NSHARDS = int(_NSHARDS) if _NSHARDS not in (None, "") else None
    if _SHARD is not None and _NSHARDS:
        log.info("PARALLEL worker: shard %d/%d, pinned CDP %s",
                 _SHARD, _NSHARDS, os.getenv("FLOW_CDP_URL", "?"))

    # Orphan recovery (баг 07.06.2026): после crash/stop worker'а job, застрявший в
    # промежуточном step, никогда не подхватывается — next_pending берёт только
    # 'pending'. На старте процесса детей src.flow гарантированно нет (systemd
    # убивает cgroup целиком), так что сброс безопасен.
    # ВАЖНО при шардинге: восстанавливаем ТОЛЬКО свой shard — иначе worker B сбросит
    # в pending задачу, которую worker A прямо сейчас обрабатывает → двойная обработка.
    _intermediate = ("classifying", "image_gen", "prompt_build", "video_gen", "uploading")
    with db.connect() as c:
        marks = ",".join("?" * len(_intermediate))
        if _SHARD is not None and _NSHARDS:
            orphans = c.execute(
                f"UPDATE queue SET step='pending', error=NULL, retries=0, updated_at=? "
                f"WHERE step IN ({marks}) AND job_id % ? = ?",
                (db._now(), *_intermediate, _NSHARDS, _SHARD),
            ).rowcount
        else:
            orphans = c.execute(
                f"UPDATE queue SET step='pending', error=NULL, retries=0, updated_at=? "
                f"WHERE step IN ({marks})",
                (db._now(), *_intermediate),
            ).rowcount
    if orphans:
        log.warning("startup orphan recovery: %d job(s) reset to pending", orphans)
    last_activity = time.time()
    last_video_at = 0.0

    # One-shot startup prewarm flag (большой 5 мин на первом job после restart).
    _prewarm_done = False
    # Mid-batch prewarm counter: после каждых N submits ML decay'ит "prewarm boost"
    # → начинает flagить (validated 08.05.2026: ровно после 3 успешных submits).
    # Делаем мини-prewarm каждые N successful jobs чтобы держать ML score низким.
    _jobs_since_prewarm = 0
    _PREWARM_EVERY_N = int(os.getenv("FLOW_PREWARM_EVERY_N_JOBS", "3"))
    _PREWARM_MID_SEC = int(os.getenv("FLOW_PREWARM_MID_SEC", "90"))
    # Behavior dispersion — открывает random Google services (YouTube/Gmail/Drive/...)
    # между Flow submit'ами, разбавляет monothematic Flow-only сессию шумом → ML
    # Welford-variance не видит доминантный automation pattern.
    # FLOW_DISPERSE_EVERY_N_JOBS=1 → перед каждым job (default), 0 = выкл
    _DISPERSE_EVERY_N = int(os.getenv("FLOW_DISPERSE_EVERY_N_JOBS", "1"))
    _DISPERSE_SEC = int(os.getenv("FLOW_DISPERSE_SEC", "120"))
    _DISPERSE_SAMPLE = int(os.getenv("FLOW_DISPERSE_SAMPLE", "2"))
    _jobs_since_disperse = 0

    # Round-robin Flow accounts: равномерно делим нагрузку между Ultra-аккаунтами
    # (каждый свой Chrome/CDP). Per-job выставляем FLOW_CDP_URL — netns-child
    # (flow.image_gen/video_gen) читает его при старте → генерация уходит на
    # выбранный браузер/аккаунт. Пул из env FLOW_CDP_POOL (comma-list), дефолт 9555+9556.
    _FLOW_CDPS = [u.strip() for u in os.getenv(
        "FLOW_CDP_POOL", "http://127.0.0.1:9555,http://127.0.0.1:9556").split(",") if u.strip()]
    _acc_idx = -1
    log.info("flow account pool (round-robin): %s", _FLOW_CDPS)

    # Свой/соседний сервис воркера (для авто-паузы шарда без кредитов).
    _OWN_SVC = _svc_for_cdp(os.getenv("FLOW_CDP_URL", ""))
    _SIBLING_SVC = next((s for s in _CDP_TO_SVC.values() if s != _OWN_SVC), None)
    log.info("worker svc=%s sibling=%s", _OWN_SVC, _SIBLING_SVC)
    _idle_paused_logged = False

    while True:
        _paused = _paused_services()
        # Свой шард на паузе (нет кредитов / ручная пауза) → idle, ждём снятия.
        if _OWN_SVC and _OWN_SVC in _paused:
            if not _idle_paused_logged:
                log.warning("⏸ %s на паузе (paused_services) — воркер idle, жду снятия", _OWN_SVC)
                _idle_paused_logged = True
            time.sleep(30)
            continue
        _idle_paused_logged = False
        # Сосед на паузе → забираем ОБА шарда (иначе job его шарда зависнет навсегда).
        if _SIBLING_SVC and _SIBLING_SVC in _paused:
            job = db.next_pending(shard=None, nshards=None)
        else:
            job = db.next_pending(shard=_SHARD, nshards=_NSHARDS)
        if not job:
            now = time.time()
            if now - last_activity > IDLE_STOP_SECONDS and services_started():
                services_stop()
                last_activity = now
            time.sleep(POLL_INTERVAL)
            continue

        # Round-robin per-job — ТОЛЬКО в одиночном режиме (без шардинга). При
        # параллельных воркерах CDP пиннится сервисом (FLOW_CDP_URL), не чередуем.
        if _SHARD is None and _FLOW_CDPS:
            _acc_idx = (_acc_idx + 1) % len(_FLOW_CDPS)
            os.environ["FLOW_CDP_URL"] = _FLOW_CDPS[_acc_idx]
            log.info("job %s → Flow CDP %s (acc %d/%d)",
                     job.get("slug", "?"), _FLOW_CDPS[_acc_idx], _acc_idx + 1, len(_FLOW_CDPS))

        # Startup prewarm (5 мин) — на первом job после worker startup.
        if not _prewarm_done:
            _prewarm_sec = int(os.getenv("FLOW_STARTUP_PREWARM_SEC", "0"))
            if _prewarm_sec > 0:
                log.info("first job picked — running %ds startup prewarm before submit", _prewarm_sec)
                try:
                    from . import prewarm
                    prewarm.human_prewarm(_prewarm_sec)
                except Exception as e:
                    log.warning("prewarm error (%s) — proceeding without", e)
            _prewarm_done = True
        # Mid-batch prewarm — каждые N successful jobs (~90с human activity)
        # чтобы ML decay'ил "automation score" и не флагал на 4-м submit подряд.
        elif _jobs_since_prewarm >= _PREWARM_EVERY_N and _PREWARM_EVERY_N > 0 and _PREWARM_MID_SEC > 0:
            log.info("mid-batch prewarm: %d jobs since last — running %ds activity",
                     _jobs_since_prewarm, _PREWARM_MID_SEC)
            try:
                from . import prewarm
                prewarm.human_prewarm(_PREWARM_MID_SEC)
            except Exception as e:
                log.warning("mid prewarm error (%s) — proceeding", e)
            _jobs_since_prewarm = 0

        # Behavior dispersion — открыть random Google service tab (YouTube/Gmail/...)
        # перед каждым (или каждым N-м) job. Разбавляет monothematic Flow-сессию
        # шумом → ML не распознаёт automation pattern (validated research 09.05.2026).
        if (_DISPERSE_EVERY_N > 0 and _DISPERSE_SEC > 0 and
                _jobs_since_disperse >= _DISPERSE_EVERY_N):
            log.info("behavior disperse: %d jobs since last — opening %d Google service tab(s) for %ds",
                     _jobs_since_disperse, _DISPERSE_SAMPLE, _DISPERSE_SEC)
            try:
                from . import behavior_disperse
                behavior_disperse.disperse(_DISPERSE_SEC, _DISPERSE_SAMPLE)
            except Exception as e:
                log.warning("disperse error (%s) — proceeding", e)
            _jobs_since_disperse = 0

        # Лимиты
        ok, reason = _safe_to_proceed()
        if not ok:
            log.warning("waiting on limit: %s — sleeping 60s", reason)
            time.sleep(60)
            continue

        # Pacing между video_gen
        since_last = time.time() - last_video_at
        min_gap, max_gap = config.FLOW_BETWEEN_VIDEOS_SEC
        gap = random.randint(min_gap, max_gap)
        if last_video_at and since_last < gap:
            wait = int(gap - since_last)
            log.info("pacing: sleep %ds before next video (gap target %ds)", wait, gap)
            # Trigger human-like inter-job activity in extension (Gemini tab
            # switching, scrolling) for wait/2 — leaving room for tab to settle.
            if wait >= 90 and os.getenv("USE_EXTENSION", "0") == "1":
                try:
                    import requests
                    bridge_url = os.getenv("EXT_BRIDGE_URL", "http://127.0.0.1:8770")
                    requests.post(f"{bridge_url}/_human_break",
                                    json={"duration_sec": max(60, wait - 30)},
                                    timeout=3)
                    log.info("triggered idle_human in extension for %ds", wait - 30)
                except Exception as e:
                    log.warning("idle_human trigger failed: %s", e)
            time.sleep(wait)

        services_start()
        last_activity = time.time()
        log.info("picked job %s slug=%s", job["job_id"], job["slug"])
        # Guard: process_job ловит свои ошибки сам, но если исключение всё же
        # просочилось (DB locked в _reload, баг в notify-цепочке) — не даём ему
        # убить worker-процесс: job остался бы orphaned, а systemd Restart
        # закрутил бы restart-loop.
        try:
            final = process_job(job, notify=_notify, stop_before=stop_before)
            _check_batch_completion(final["batch_id"], final["chat_id"])
        except Exception as e:
            # Нет кредитов на этом акке: job уже реквьюен в pending (process_job),
            # ставим СВОЙ шард на паузу → second worker заберёт оба шарда. Не failed.
            if "OUT_OF_CREDITS" in str(e):
                log.error("⛔ job %s: нет ИИ-бонусов на акке %s — ставлю шард %s на паузу",
                          job["job_id"], os.getenv("FLOW_CDP_URL", "?"), _OWN_SVC)
                if _OWN_SVC:
                    _pause_service(_OWN_SVC)
                last_activity = time.time()
                continue
            log.exception("process_job crashed unexpectedly (job %s): %s", job["job_id"], e)
            try:
                with db.connect() as c:
                    row = c.execute("SELECT step FROM queue WHERE job_id=?", (job["job_id"],)).fetchone()
                if row and row["step"] != "done" and not row["step"].startswith("failed_") and row["step"] != "cancelled":
                    db.update_job(job["job_id"], step=f"failed_{row['step']}",
                                  error=f"worker guard: {e}"[:500])
            except Exception:
                log.exception("could not mark crashed job %s as failed", job["job_id"])
            time.sleep(10)
        last_activity = time.time()
        last_video_at = time.time()
        # Track for mid-batch prewarm (counts successful processing — обработали
        # job до конца, неважно done или skipped из-за пресыщения).
        _jobs_since_prewarm += 1
        _jobs_since_disperse += 1


if __name__ == "__main__":
    import os, sys as _sys
    # Single-instance guard: один воркер на (проект, шард). Стрей-орфан, переживший
    # рестарт, не возьмётся за очередь параллельно → нет дубль-обработки.
    try:
        from .flowlock import instance_lock
        _shard = os.getenv("WORKER_SHARD", "solo")
        _proj = os.path.basename(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        _guard = instance_lock(f"worker_{_proj}_{_shard}")
        if _guard is None:
            log.error("worker instance worker_%s_%s уже запущен — выхожу", _proj, _shard)
            _sys.exit(0)
    except SystemExit:
        raise
    except Exception as _e:
        log.warning("instance guard пропущен: %s", _e)
    stop = os.getenv("STOP_BEFORE", "video_gen")
    if stop.lower() in ("", "none", "off"):
        stop = None
    main_loop(stop_before=stop)
