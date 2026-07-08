"""Behavior dispersion — открывает random Google service tab между Flow submit'ами.

Цель: разбавить monothematic Flow-only сессию шумом из других Google продуктов
(YouTube, Gmail, Drive, News, Maps, Photos), чтобы Welford-variance ML не видел
доминантный Flow-pattern. Это эмулирует реальное поведение клиента — у него в
браузере параллельно открыты другие Google-сервисы → noise floor разбавляет
automation signal.

V2 (09.05.2026): использует src.human_motion для realistic mouse trajectory
(Bezier+Gaussian via OxyMouse, ghost_cursor для clicks, idle_jitter для дрожи).
Кроме scroll — теперь умеет реально CLICK на видео в YouTube, search в Google
(human typing), open article в News. Это выглядит как реальный юзер.
"""
from __future__ import annotations

import logging
import random
import time

log = logging.getLogger("disperse")

CDP_URL = __import__("os").getenv("FLOW_CDP_URL", "http://127.0.0.1:9555")

GOOGLE_SERVICES = [
    # YouTube/Gmail заблокированы Workspace policy реселлера → исключены 09.05.2026
    ("Search",   "https://www.google.com/?hl=en"),
    ("Drive",    "https://drive.google.com/drive/recent"),
    ("News",     "https://news.google.com/"),
    ("Maps",     "https://www.google.com/maps"),
    ("Photos",   "https://photos.google.com/"),
    ("Calendar", "https://calendar.google.com/"),
]

SEARCH_QUERIES = [
    "best wireless earbuds 2026 review",
    "espresso coffee beans dark roast",
    "weekend trip ideas europe",
    "how to fix slow wifi router",
    "healthy lunch recipes 30 min",
    "best budget laptop 2026",
    "running shoes for flat feet",
    "minimalist desk setup ideas",
]


def _human_pause(a: float = 1.5, b: float = 4.0) -> None:
    time.sleep(random.uniform(a, b))


def _human_scroll(page, sec: float, label: str = "") -> None:
    """Realistic scroll с easing + occasional re-read up + idle pauses."""
    end = time.time() + sec
    while time.time() < end:
        try:
            r = random.random()
            if r < 0.45:
                # Easing momentum scroll down
                page.evaluate("""
                    () => {
                        let v = 22 + Math.random() * 28;
                        const target = 200 + Math.random() * 300;
                        let d = 0;
                        const id = setInterval(() => {
                            window.scrollBy(0, v); d += v; v *= 0.92;
                            if (d > target || v < 1) clearInterval(id);
                        }, 16);
                    }
                """)
            elif r < 0.7:
                # Mouse move (human-like via human_motion)
                from . import human_motion
                tx = random.randint(150, 950)
                ty = random.randint(150, 650)
                human_motion.human_move(page, tx, ty)
            elif r < 0.85:
                # Re-read scroll up
                page.evaluate("""
                    () => {
                        let v = -(15 + Math.random() * 20);
                        const target = -(80 + Math.random() * 150);
                        let d = 0;
                        const id = setInterval(() => {
                            window.scrollBy(0, v); d += v; v *= 0.92;
                            if (d < target || Math.abs(v) < 1) clearInterval(id);
                        }, 16);
                    }
                """)
            # else: idle pause
        except Exception:
            pass
        time.sleep(random.uniform(1.5, 4.5))


def _action_search(page) -> None:
    """Type query in search box + click first result."""
    try:
        from . import human_motion
        box = page.locator('textarea[name="q"], input[name="q"]').first
        if box.count() and box.is_visible():
            query = random.choice(SEARCH_QUERIES)
            human_motion.human_type(page, query, locator=box)
            _human_pause(0.8, 1.6)
            page.keyboard.press("Enter")
            page.wait_for_load_state("domcontentloaded", timeout=15000)
            _human_pause(3, 5)
            log.info("Search results: %s", page.url[:80])
            _human_scroll(page, 8, "search-results")
            # Click first organic result
            link = page.locator('a:has(h3)').first
            if link.count() and link.is_visible():
                human_motion.human_click(page, link)
                page.wait_for_load_state("domcontentloaded", timeout=15000)
                _human_pause(3, 5)
                log.info("Reading result: %s", page.url[:80])
    except Exception as e:
        log.debug("Search action: %s", str(e)[:80])


def _action_news(page) -> None:
    """Open first article."""
    try:
        from . import human_motion
        page.wait_for_timeout(3500)
        art = page.locator('article a').first
        if art.count() and art.is_visible():
            human_motion.human_click(page, art)
            _human_pause(3, 5)
            log.info("News article: %s", page.url[:80])
    except Exception as e:
        log.debug("News action: %s", str(e)[:80])


SERVICE_ACTIONS = {
    "Search":  _action_search,
    "News":    _action_news,
}


def disperse(seconds: int = 120, sample_size: int = 2) -> bool:
    """Открывает sample_size random Google-сервисов, делает реальные действия
    (click видео, search query, click результат) + scroll/jitter.

    Args:
        seconds: общее время разрядки (делится между tabs).
        sample_size: сколько разных сервисов открыть (1-3 разумно).

    Returns:
        True если disperse прошёл (или skipped по env=0).
        False при connection errors.
    """
    if seconds <= 0:
        log.info("disperse: disabled (seconds=%d)", seconds)
        return True

    try:
        from rebrowser_playwright.sync_api import sync_playwright
    except Exception as e:
        log.warning("disperse: rebrowser-playwright import failed (%s) — skip", e)
        return False

    sample_size = max(1, min(sample_size, len(GOOGLE_SERVICES)))
    services = random.sample(GOOGLE_SERVICES, sample_size)
    per_service = max(25, seconds // sample_size)

    try:
        with sync_playwright() as pw:
            try:
                browser = pw.chromium.connect_over_cdp(CDP_URL, timeout=15000)
            except Exception as e:
                log.warning("disperse: CDP connect failed (%s) — skip", e)
                return False

            ctx = browser.contexts[0] if browser.contexts else None
            if not ctx:
                log.warning("disperse: no browser context — skip")
                return False

            log.info("disperse: %ds total across %d services: %s",
                     seconds, sample_size, [s[0] for s in services])
            t0 = time.time()

            for name, url in services:
                page = None
                try:
                    page = ctx.new_page()
                    page.goto(url, wait_until="domcontentloaded", timeout=30000)
                    _human_pause(2.5, 4.5)
                    page.bring_to_front()
                    log.info("disperse: → %s (%ds)", name, per_service)

                    # Real action if available (click video, search, etc)
                    action_fn = SERVICE_ACTIONS.get(name)
                    if action_fn:
                        action_fn(page)

                    # Then scroll / jitter for remaining time
                    elapsed = (time.time() - t0)
                    remaining_for_service = max(10, per_service - 30)
                    _human_scroll(page, remaining_for_service, name)
                except Exception as e:
                    log.warning("disperse: %s open/run error (%s)", name, str(e)[:120])
                finally:
                    try:
                        if page:
                            page.close()
                    except Exception:
                        pass

            log.info("disperse: DONE %ds total", int(time.time() - t0))
            return True
    except Exception as e:
        log.warning("disperse: unexpected error (%s) — skip", e)
        return False
