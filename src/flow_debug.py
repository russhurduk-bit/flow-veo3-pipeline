"""Debug helpers для Flow UI automation.

При падении любого UI шага — сохраняем screenshot + DOM + URL + console logs
в logs/flow_debug/. Декоратор @debug_step("name") оборачивает функцию.

Использование:
    @debug_step("attach_start_frame")
    def _attach_start_frame(page, ...):
        ...

При exception: создаёт logs/flow_debug/{timestamp}_{step}/{screenshot,dom,info}.{ext}
"""
from __future__ import annotations

import functools
import json
import logging
import time
from pathlib import Path
from typing import Any, Callable

from . import config

log = logging.getLogger(__name__)

DEBUG_DIR = config.LOGS / "flow_debug"


def _ts() -> str:
    return time.strftime("%Y%m%d_%H%M%S", time.gmtime())


def dump_state(page: Any, step: str, suffix: str = "fail") -> Path | None:
    """Снимает screenshot + DOM + URL + console logs.
    Возвращает путь к dir с дампом."""
    DEBUG_DIR.mkdir(parents=True, exist_ok=True)
    out = DEBUG_DIR / f"{_ts()}_{step}_{suffix}"
    out.mkdir(parents=True, exist_ok=True)
    info: dict[str, Any] = {"step": step, "suffix": suffix, "ts": _ts()}
    try:
        info["url"] = page.url
    except Exception as e:
        info["url_error"] = str(e)
    try:
        page.screenshot(path=str(out / "screenshot.png"), timeout=10000)
    except Exception as e:
        info["screenshot_error"] = str(e)[:200]
    try:
        html = page.content()
        (out / "dom.html").write_text(html[:1_000_000])  # cap 1MB
    except Exception as e:
        info["dom_error"] = str(e)[:200]
    try:
        body_text = page.evaluate("() => document.body ? document.body.innerText.slice(0, 5000) : ''")
        (out / "body.txt").write_text(body_text)
    except Exception as e:
        info["body_error"] = str(e)[:200]
    try:
        # Все видимые buttons + their text/coords — для построения site-map
        buttons = page.evaluate("""() => {
            return [...document.querySelectorAll('button, [role="button"], a[href]')]
                .filter(el => el.offsetParent !== null)
                .map(el => {
                    const r = el.getBoundingClientRect();
                    return {
                        tag: el.tagName,
                        text: (el.innerText||el.title||el.getAttribute('aria-label')||'').trim().slice(0, 80),
                        href: el.getAttribute('href') || '',
                        x: Math.round(r.left), y: Math.round(r.top),
                        w: Math.round(r.width), h: Math.round(r.height),
                    };
                })
                .filter(o => o.text || o.href)
                .slice(0, 200);
        }""")
        (out / "buttons.json").write_text(json.dumps(buttons, ensure_ascii=False, indent=2))
    except Exception as e:
        info["buttons_error"] = str(e)[:200]
    (out / "info.json").write_text(json.dumps(info, ensure_ascii=False, indent=2))
    log.warning("debug dump → %s", out)
    return out


def debug_step(step_name: str):
    """Декоратор: при exception — сохранить state. Page — первый аргумент."""
    def deco(fn: Callable):
        @functools.wraps(fn)
        def wrap(*args, **kwargs):
            page = args[0] if args else kwargs.get("page")
            t0 = time.time()
            log.info("→ %s", step_name)
            try:
                result = fn(*args, **kwargs)
                log.info("✓ %s (%.1fs)", step_name, time.time() - t0)
                return result
            except Exception as e:
                log.exception("✗ %s (%.1fs): %s", step_name, time.time() - t0, e)
                if page is not None:
                    try:
                        dump_state(page, step_name, suffix="fail")
                    except Exception as de:
                        log.warning("dump_state itself failed: %s", de)
                raise
        return wrap
    return deco


def detect_failure_toast(page: Any) -> tuple[str | None, str]:
    """Возвращает (текст_ошибки, тип) или (None, '').

    Тип:
    - "flag" → account-level lockdown ("unusual activity"), нужно retire project
    - "rate" → temporary rate-limit ("too quickly"), нужно подождать и retry
    - "" → ничего
    """
    try:
        markers = page.evaluate("""() => {
            const out = [];
            // EN паттерны — не трогать. RU добавлены 01.07.2026: Flow работает в
            // ru-локали (/fx/ru/), анти-фрод/лимит тайлы рендерятся по-русски и
            // раньше НЕ распознавались → generation молча уходила в timeout.
            const re = /(unusual activity|rate limit|too many requests|try again later|requesting generations too quickly|please wait|oops, something went wrong|something went wrong|generation failed|failed to generate|подозрительн|необычн|слишком быстро|подождите|попробуйте позже|попробуйте ещё раз|попробуйте еще раз|что-то пошло не так|не удалось (создать|сгенерировать)|не получилось)/i;
            document.querySelectorAll('div, span, p').forEach(el => {
                if (el.offsetParent === null) return;
                const t = (el.innerText || '').trim();
                if (!t || t.length > 400) return;
                if (re.test(t)) out.push(t.slice(0, 240));
            });
            return [...new Set(out)].slice(0, 3);
        }""")
        if not markers:
            return (None, "")
        text = " | ".join(markers)
        low = text.lower()
        # Rate limit (temporary): "too quickly", "please wait" / RU "слишком быстро", "подождите"
        if any(kw in low for kw in ("too quickly", "please wait", "rate limit", "too many requests",
                                    "слишком быстро", "подождите")):
            return (text, "rate")
        # Account flag (permanent-ish) / RU "подозрительную активность", "необычн"
        if any(kw in low for kw in ("unusual activity", "try again later",
                                    "подозрительн", "необычн")):
            return (text, "flag")
        # Generic render fail (transient — content-moderation/timing/quota) / RU эквиваленты
        if any(kw in low for kw in ("oops", "something went wrong", "generation failed", "failed to generate",
                                    "что-то пошло не так", "не удалось", "не получилось", "попробуйте")):
            return (text, "transient")
        return (text, "flag")  # default to flag
    except Exception:
        pass
    return (None, "")
