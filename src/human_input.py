"""Human-like input emulation для Playwright + Stock Chrome (CDP).

ЗАЧЕМ: Google ML палит CDP-driven clicks. Validated 2026-05-05 — manual VNC
submit на ровно том же стеке (Tor US, Stock Chrome, the primary account Pro) проходит,
автоматизация через page.mouse падает с "unusual activity".

Корень: page.mouse под капотом использует CDP Input.dispatchMouseEvent — те же
synthetic events что и locator.click. Реально hardware-like события идут только
через X11 (когда юзер двигает мышь в VNC, или мы делаем xdotool на :99 display).

Поэтому ДВЕ функции:
- xdo_click   — xdotool через DISPLAY=:99 (X11 hardware events). RECOMMENDED.
- human_click — fallback на page.mouse с Bezier (CDP-based, для случаев когда
                xdotool недоступен — не Stock-Chrome stack).

Usage:
    from .human_input import xdo_click
    xdo_click(page, locator)
"""
import logging
import math
import os
import random
import subprocess
import time
from typing import Any

log = logging.getLogger(__name__)


_LAST_POS: dict[int, tuple[float, float]] = {}


def _bezier_points(x0: float, y0: float, x1: float, y1: float, steps: int = 24):
    """Quadratic Bezier с randomized control point — natural arc движение мыши."""
    # Control point: midpoint + perpendicular jitter
    mx, my = (x0 + x1) / 2, (y0 + y1) / 2
    dx, dy = x1 - x0, y1 - y0
    dist = max(math.hypot(dx, dy), 1.0)
    # Perpendicular vector (rotated 90deg)
    px, py = -dy / dist, dx / dist
    # Jitter offset proportional to dist (кривая может быть с одной или другой стороны)
    jitter = random.uniform(-0.25, 0.25) * dist
    cx, cy = mx + px * jitter, my + py * jitter

    pts = []
    for i in range(steps + 1):
        t = i / steps
        # B(t) = (1-t)^2 * P0 + 2*(1-t)*t * C + t^2 * P1
        bx = (1 - t) ** 2 * x0 + 2 * (1 - t) * t * cx + t ** 2 * x1
        by = (1 - t) ** 2 * y0 + 2 * (1 - t) * t * cy + t ** 2 * y1
        # Microjitter ±1px
        bx += random.uniform(-0.7, 0.7)
        by += random.uniform(-0.7, 0.7)
        pts.append((bx, by))
    return pts


def human_move(page: Any, target_x: float, target_y: float, *,
               steps: int | None = None, settle_ms: int = 0) -> None:
    """Move mouse from last-known position to (target_x, target_y) along
    a Bezier arc with microjitter. Если last position не известна — стартуем
    с пограничной точки (random edge)."""
    pid = id(page)
    if pid not in _LAST_POS:
        # Random edge entry point
        _LAST_POS[pid] = (random.randint(50, 200), random.randint(50, 200))
    x0, y0 = _LAST_POS[pid]
    dist = math.hypot(target_x - x0, target_y - y0)
    n = steps or max(12, min(40, int(dist / 18)))  # ~18px per step
    pts = _bezier_points(x0, y0, target_x, target_y, steps=n)
    try:
        for x, y in pts:
            page.mouse.move(x, y)
            # Variable speed — slower начало/конец, быстрее середина (ease)
            page.wait_for_timeout(random.randint(8, 22))
        _LAST_POS[pid] = (target_x, target_y)
        if settle_ms > 0:
            page.wait_for_timeout(settle_ms)
    except Exception as e:
        log.warning("human_move failed: %s — fallback direct", str(e)[:100])
        try:
            page.mouse.move(target_x, target_y)
            _LAST_POS[pid] = (target_x, target_y)
        except Exception:
            pass


def human_click(page: Any, locator: Any, *,
                hover_ms_min: int = 180,
                hover_ms_max: int = 520,
                button: str = "left",
                timeout_ms: int = 10000) -> None:
    """Move-then-click через mouse API: arc movement → hover → press → release.

    Падает в обычный locator.click() если не смогли получить bounding_box
    (offscreen / not rendered).
    """
    deadline = time.time() + timeout_ms / 1000.0
    box = None
    while time.time() < deadline:
        try:
            box = locator.bounding_box()
            if box and box.get("width", 0) > 1 and box.get("height", 0) > 1:
                break
        except Exception:
            pass
        page.wait_for_timeout(150)
    if not box:
        log.warning("human_click: no bounding_box → fallback locator.click")
        locator.click(timeout=timeout_ms)
        return

    # Целимся в случайную точку внутри центральных 60% bbox
    cx = box["x"] + box["width"] * random.uniform(0.25, 0.75)
    cy = box["y"] + box["height"] * random.uniform(0.30, 0.70)

    human_move(page, cx, cy, settle_ms=random.randint(hover_ms_min, hover_ms_max))
    try:
        page.mouse.down(button=button)
        page.wait_for_timeout(random.randint(45, 110))  # human press duration
        page.mouse.up(button=button)
    except Exception as e:
        log.warning("human_click mouse.down/up failed (%s) — fallback locator.click", str(e)[:100])
        locator.click(timeout=timeout_ms)


def _xdo(args: list[str], display: str = ":99", timeout: float = 5.0) -> bool:
    """Run xdotool with DISPLAY env. Returns True если rc=0."""
    env = os.environ.copy()
    env["DISPLAY"] = display
    try:
        r = subprocess.run(["xdotool", *args], env=env,
                           timeout=timeout, capture_output=True, text=True)
        if r.returncode != 0:
            log.warning("xdotool %s rc=%d stderr=%r",
                        args[0], r.returncode, (r.stderr or "")[:120])
            return False
        return True
    except Exception as e:
        log.warning("xdotool %s exception: %s", args[0], str(e)[:120])
        return False


def _viewport_offset(page: Any) -> tuple[int, int]:
    """Возвращает (offset_x, offset_y) — смещение viewport content area
    относительно screen origin (Xvfb display) в SCREEN px.

    На HiDPI (dpr != 1) outerW/H — в screen px, innerW/H — в CSS/logical px.
    decor_y = outerH (screen) - innerH * dpr (screen). Без множителя на dpr
    разница может быть отрицательной (innerH > outerH) и off_y=0 → клики
    улетают в Chrome chrome bar.
    """
    try:
        off = page.evaluate("""
            () => ({
                cx: window.screenX || 0,
                cy: window.screenY || 0,
                outerH: window.outerHeight || 0,
                innerH: window.innerHeight || 0,
                outerW: window.outerWidth || 0,
                innerW: window.innerWidth || 0,
                dpr: window.devicePixelRatio || 1,
            })
        """)
        dpr = float(off.get("dpr") or 1.0)
        inner_h_screen = (off.get("innerH", 0) or 0) * dpr
        decor_y = max(0, (off.get("outerH", 0) or 0) - inner_h_screen)
        return (int(off.get("cx", 0)), int((off.get("cy", 0) or 0) + decor_y))
    except Exception as e:
        log.warning("viewport_offset eval failed (%s) — using (0, 80)", str(e)[:80])
        return (0, 80)


def _screen_geometry(display: str = ":99") -> tuple[int, int]:
    """xdotool getdisplaygeometry → (w, h). Fallback (1024, 640)."""
    env = os.environ.copy()
    env["DISPLAY"] = display
    try:
        r = subprocess.run(["xdotool", "getdisplaygeometry"], env=env,
                           timeout=3, capture_output=True, text=True)
        if r.returncode == 0:
            w, h = r.stdout.strip().split()
            return int(w), int(h)
    except Exception:
        pass
    return 1024, 640


def xdo_click(page: Any, locator: Any, *,
              hover_ms_min: int = 220,
              hover_ms_max: int = 580,
              press_ms_min: int = 50,
              press_ms_max: int = 110,
              timeout_ms: int = 10000,
              display: str = ":99") -> None:
    """Hardware-like click через xdotool на X11 display (DISPLAY=:99 default).

    Алгоритм:
        1. bounding_box → центр + random offset внутри 30-70% bbox
        2. viewport offset (decoration + toolbar) через DOM
        3. 2-фазный mousemove — intermediate jitter point → target (--sync)
        4. hover delay (220-580ms human pattern)
        5. xdotool click 1 с press delay 50-110ms

    Fallback на locator.click() если xdotool недоступен или bbox пуст.
    """
    deadline = time.time() + timeout_ms / 1000.0
    # Сначала scrollIntoView — гарантирует что button в viewport-области.
    # Без этого bbox может вернуть координаты ВНЕ display (Chrome window > Xvfb).
    try:
        locator.scroll_into_view_if_needed(timeout=timeout_ms / 2)
        page.wait_for_timeout(200)
    except Exception:
        pass

    box = None
    while time.time() < deadline:
        try:
            box = locator.bounding_box()
            if box and box.get("width", 0) > 1 and box.get("height", 0) > 1:
                break
        except Exception:
            pass
        page.wait_for_timeout(150)
    if not box:
        log.warning("xdo_click: no bounding_box → fallback locator.click")
        locator.click(timeout=timeout_ms)
        return

    off_x, off_y = _viewport_offset(page)
    screen_w, screen_h = _screen_geometry(display)
    # devicePixelRatio: bbox is in CSS/logical pixels but xdotool needs physical
    # screen px. На Stock Chrome HiDPI вижу dpr=0.5 (innerW=2046 при window 1024) —
    # без множителя клик улетает за пределы Xvfb screen и фолбэчится на locator.click,
    # который CDP-routed и не доходит до Material UI handlers.
    try:
        dpr = float(page.evaluate("() => window.devicePixelRatio") or 1.0)
    except Exception:
        dpr = 1.0
    target_x = box["x"] + box["width"] * random.uniform(0.30, 0.70)
    target_y = box["y"] + box["height"] * random.uniform(0.32, 0.68)
    abs_x = int(off_x + target_x * dpr)
    abs_y = int(off_y + target_y * dpr)

    # Sanity check: target должен быть внутри screen (Xvfb), иначе xdotool
    # mousemove --sync будет ждать timeout (target outside). При window-size > screen
    # это типичная ситуация — Chrome думает у него 1280x900, а Xvfb 1024x640.
    if not (0 < abs_x < screen_w and 0 < abs_y < screen_h):
        log.warning("xdo_click: target (%d,%d) outside screen %dx%d — fallback locator.click",
                    abs_x, abs_y, screen_w, screen_h)
        locator.click(timeout=timeout_ms)
        return

    # Phase 1: jitter intermediate, но clamp в [5, screen-5]
    inter_x = max(5, min(screen_w - 5, abs_x + random.randint(-130, 130)))
    inter_y = max(5, min(screen_h - 5, abs_y + random.randint(-90, 90)))
    if not _xdo(["mousemove", "--sync", str(inter_x), str(inter_y)], display=display):
        log.warning("xdo_click: mousemove intermediate failed → fallback locator.click")
        locator.click(timeout=timeout_ms)
        return
    time.sleep(random.uniform(0.04, 0.13))

    # Phase 2: target (--sync waits for X server to process)
    if not _xdo(["mousemove", "--sync", str(abs_x), str(abs_y)], display=display):
        log.warning("xdo_click: mousemove target failed → fallback locator.click")
        locator.click(timeout=timeout_ms)
        return

    # Hover delay (human looks at button before click)
    time.sleep(random.uniform(hover_ms_min, hover_ms_max) / 1000.0)

    # Click button 1 (left) с press delay
    press_ms = random.randint(press_ms_min, press_ms_max)
    if not _xdo(["click", "--delay", str(press_ms), "1"], display=display):
        log.warning("xdo_click: click failed → fallback locator.click")
        locator.click(timeout=timeout_ms)
        return

    log.info("xdo_click ✓ at screen=(%d,%d) bbox=(%dx%d) dpr=%.2f hover=%dms press=%dms",
             abs_x, abs_y, int(box["width"]), int(box["height"]), dpr,
             int((time.time() - (deadline - timeout_ms/1000.0)) * 1000), press_ms)


def human_scroll(page: Any, *, total_px: int | None = None,
                 burst_count: int = 3) -> None:
    """Несколько wheel events с переменным delta + idle pauses между.
    Эмулирует естественный скролл (не одно большое событие)."""
    if total_px is None:
        total_px = random.randint(300, 900) * random.choice([-1, 1])
    sign = 1 if total_px > 0 else -1
    remaining = abs(total_px)
    for _ in range(burst_count):
        if remaining <= 0:
            break
        chunk = min(remaining, random.randint(120, 360))
        try:
            page.mouse.wheel(0, chunk * sign)
        except Exception:
            return
        remaining -= chunk
        page.wait_for_timeout(random.randint(120, 380))
