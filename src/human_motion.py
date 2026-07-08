"""Human-realistic mouse motion / scroll / typing wrappers (sync, для Playwright).

Использует OxyMouse (Bezier/Gaussian/Perlin paths) для движения мыши и
ghost_cursor.playwright_sync для clicks. Назначение — заменить ровные
page.mouse.move(steps=N) которые Google ML классифицирует как automation.

Drop-in: импортится опционально, при ImportError fallback к page.mouse.move().
Используется ТОЛЬКО из behavior_disperse.py / prewarm.py — flow.py НЕ трогается.

Validated 2026-05-09 research:
- OxyMouse Bezier — заканчивается точно на target, ~60 точек, естественные кривые
- OxyMouse Gaussian — random walk, тоже точно на target
- OxyMouse Perlin — фрактальный jerk, но НЕ заканчивается на target (требует scale)
- ghost_cursor.playwright_sync — Bezier+Fitts для clicks (длинный путь = больше overshoot)
"""
from __future__ import annotations

import logging
import random
import time

log = logging.getLogger("human_motion")

try:
    from oxymouse import OxyMouse
    _MOUSE_BEZIER = OxyMouse(algorithm="bezier")
    _MOUSE_GAUSSIAN = OxyMouse(algorithm="gaussian")
    _OXY_OK = True
except Exception as e:
    log.warning("oxymouse unavailable (%s) — fallback to page.mouse.move", e)
    _OXY_OK = False

try:
    from python_ghost_cursor.playwright_sync import create_cursor as _create_cursor
    _GHOST_OK = True
except Exception as e:
    log.warning("python_ghost_cursor unavailable (%s) — fallback to locator.click", e)
    _GHOST_OK = False


def human_move(page, target_x: int, target_y: int, start_x: int = None, start_y: int = None,
               algo: str = "bezier") -> None:
    """Human-realistic mouse move с фрактальной траекторией.

    Если start_x/start_y не заданы — берём last position из window.__last_xy
    (track между вызовами через JS variable на page).
    Fallback: если OxyMouse недоступен — page.mouse.move(steps=20).
    """
    if not _OXY_OK:
        try:
            page.mouse.move(target_x, target_y, steps=random.randint(15, 28))
        except Exception:
            pass
        return

    if start_x is None or start_y is None:
        try:
            last = page.evaluate(
                "() => [window.__hm_last_x || 500, window.__hm_last_y || 400]"
            )
            start_x = int(last[0])
            start_y = int(last[1])
        except Exception:
            start_x, start_y = 500, 400

    try:
        gen = _MOUSE_BEZIER if algo == "bezier" else _MOUSE_GAUSSIAN
        coords = gen.generate_coordinates(int(start_x), int(start_y),
                                            int(target_x), int(target_y))
        for x, y in coords:
            try:
                page.mouse.move(int(x), int(y))
            except Exception:
                break
            # Tiny random per-step delay (~5-12ms) — human jitter
            time.sleep(random.uniform(0.005, 0.014))
        page.evaluate(
            f"window.__hm_last_x={int(target_x)}; window.__hm_last_y={int(target_y)};"
        )
    except Exception as e:
        log.debug("human_move fail (%s) — fallback", str(e)[:80])
        try:
            page.mouse.move(target_x, target_y, steps=random.randint(15, 28))
        except Exception:
            pass


def human_click(page, locator):
    """Click with Bezier+Fitts trajectory via ghost_cursor.

    Fallback: locator.click(force=True). НЕ raise — только лог.
    """
    if _GHOST_OK:
        try:
            cursor = _create_cursor(page)
            cursor.click(locator)
            return True
        except Exception as e:
            log.debug("ghost_cursor click fail (%s) — fallback", str(e)[:80])
    try:
        bb = locator.bounding_box(timeout=4000)
        if bb:
            cx = bb["x"] + bb["width"] / 2 + random.uniform(-12, 12)
            cy = bb["y"] + bb["height"] / 2 + random.uniform(-4, 4)
            human_move(page, int(cx), int(cy))
            time.sleep(random.uniform(0.3, 1.2))
            page.mouse.click(cx, cy)
            return True
        locator.click(force=True, timeout=5000)
        return True
    except Exception as e:
        log.warning("human_click fully failed: %s", str(e)[:100])
        return False


def idle_jitter(page, seconds: float = 8.0) -> None:
    """Micro-mouse-twitches + occasional inertia scroll — имитация реального юзера
    который читает страницу (рука дрожит, иногда крутит колесо)."""
    end = time.time() + seconds
    while time.time() < end:
        try:
            r = random.random()
            if r < 0.5:
                # 1-3px jitter (дрожь руки)
                last = page.evaluate(
                    "() => [window.__hm_last_x || 500, window.__hm_last_y || 400]"
                )
                lx, ly = int(last[0]), int(last[1])
                dx = random.gauss(0, 1.8)
                dy = random.gauss(0, 1.5)
                page.mouse.move(lx + dx, ly + dy, steps=2)
                page.evaluate(
                    f"window.__hm_last_x={lx + int(dx)}; window.__hm_last_y={ly + int(dy)};"
                )
            elif r < 0.85:
                # easing scroll (momentum + decay)
                page.evaluate("""
                    () => {
                        let v = 18 + Math.random() * 25;
                        const target = 200 + Math.random() * 250;
                        let d = 0;
                        const id = setInterval(() => {
                            window.scrollBy(0, v); d += v; v *= 0.92;
                            if (d > target || v < 1) clearInterval(id);
                        }, 16);
                    }
                """)
            # else: idle pause
        except Exception:
            pass
        time.sleep(random.uniform(0.7, 2.6))


def human_type(page, text: str, locator=None, wpm: int = 65, typo_rate: float = 0.012) -> None:
    """Human-realistic typing с burst+pause паттерном и occasional typo+correction.

    Если locator передан — кликаем туда сначала через ghost_cursor.
    Fallback: page.keyboard.type(delay=random_uniform).
    """
    if locator is not None:
        human_click(page, locator)
        time.sleep(random.uniform(0.3, 0.8))

    base_delay_ms = int(60_000 / (wpm * 5))  # ~5 chars per word
    for i, ch in enumerate(text):
        try:
            # Occasional typo (neighbor key) → backspace → correct
            if random.random() < typo_rate and ch.isalpha():
                wrong = random.choice('abcdefghijklmnoprstuvwxyz')
                page.keyboard.type(wrong, delay=random.randint(80, 200))
                time.sleep(random.uniform(0.2, 0.6))
                page.keyboard.press("Backspace")
                time.sleep(random.uniform(0.1, 0.3))

            d = max(40, int(random.gauss(base_delay_ms, base_delay_ms * 0.4)))
            page.keyboard.type(ch, delay=d)

            # Burst+pause: иногда длинная пауза (думает)
            if random.random() < 0.06:
                time.sleep(random.uniform(0.35, 1.1))
        except Exception:
            break
