"""Gemini browser image-to-image gen — Stock Chrome via CDP.

Один Workspace Ultra акк (automation-account), одна Stock Chrome :9222, прокся одна
(Webshare static residential). Tab gemini.google.com/app, режим "Create image".

Public API: generate(prompt: str, ref_image_path: Path | None, out_path: Path) -> Path

UI sequence (validated 27.04.2026 на Camoufox, перенесено на Stock Chrome):
1. Open / reuse https://gemini.google.com/app tab
2. Force "New chat" — иначе предыдущая беседа влияет на ответ
3. Upload reference (если есть): + button → menu → set_files
4. Click "Create image" pill (если её нет — pill уже активен или нужен другой триггер)
5. Type prompt (rich-textarea contenteditable)
6. Submit
7. Poll Stop button (стрим начался → закончился)
8. Extract: canvas drawImage → toDataURL → base64 → bytes

CORS: fetch(blob:) блочится в evaluate, потому канвас. Validated quality 1:1.
"""
from __future__ import annotations

import base64
import logging
import re
import time
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

log = logging.getLogger(__name__)

CDP_URL = __import__("os").getenv("FLOW_CDP_URL", "http://127.0.0.1:9555")
GEMINI_URL = "https://gemini.google.com/app"


def _open_page(ctx) -> Page:
    """Reuse существующий /app tab или открой новый."""
    for p in ctx.pages:
        if "gemini.google.com" in p.url:
            return p
    p = ctx.new_page()
    p.goto(GEMINI_URL, wait_until="domcontentloaded", timeout=60000)
    p.wait_for_timeout(5000)
    return p


def _dismiss_consent(page: Page) -> None:
    """Жмёт 'Accept all' на consent.google.com если оно показалось.

    UK IP триггерит EU GDPR consent перед заходом в Gemini. Без agreed-cookie
    rich-textarea не появится.
    """
    if "consent.google.com" not in page.url:
        return
    log.info("consent screen detected — clicking Accept all")
    for label in ("Accept all", "I agree", "Принимаю", "Согласен"):
        btn = page.locator(f'button:has-text("{label}")').first
        if btn.count() and btn.is_visible():
            btn.click()
            page.wait_for_timeout(4000)
            return
    log.warning("consent screen but no Accept button found")


def _force_fresh_chat(page: Page) -> None:
    """Открывает чистый /app — сбрасывает контекст предыдущей беседы.
    ВСЕГДА делает goto, чтобы dismiss любые открытые modals/overlay'и от
    прошлых генераций (cdk-overlay-backdrop блокирует upload-кнопку иначе).
    """
    target = "https://gemini.google.com/app"
    page.goto(target, wait_until="domcontentloaded", timeout=30000)
    page.wait_for_timeout(4000)
    _dismiss_consent(page)
    # Закрыть любые residual overlays (Esc + клик в нейтральную область)
    try:
        page.keyboard.press("Escape")
        page.wait_for_timeout(500)
    except Exception:
        pass
    if "consent.google.com" not in page.url:
        page.locator('rich-textarea, [contenteditable="true"][role="textbox"]').first.wait_for(
            state="visible", timeout=15000
        )


def _attach_ref(page: Page, ref_path: Path) -> None:
    """Upload reference image. Сначала открываем "+" menu, потом expect_file_chooser
    обёртываем ТОЛЬКО клик "Upload file" submenu. Иначе timeout — file chooser
    появляется только после второго клика, не первого.
    """
    btn = page.locator(
        'button[aria-label="Open upload file menu"], '
        'button[aria-label="Открыть меню загрузки файлов"]'
    ).first
    btn.wait_for(state="visible", timeout=10000)
    btn.click()
    page.wait_for_timeout(1500)  # menu fade-in animation

    # Теперь expect_file_chooser охватывает ТОЛЬКО "Upload file" submenu click
    with page.expect_file_chooser(timeout=15000) as fc_info:
        clicked = False
        for label in ("Upload file", "Upload from device", "Upload files",
                      "Upload from computer"):
            opt = page.locator(
                f'button:has-text("{label}"), [role="menuitem"]:has-text("{label}")'
            ).first
            if opt.count() and opt.is_visible():
                opt.click()
                clicked = True
                break
        if not clicked:
            # menu не показалось — click на input[type=file] напрямую
            inp = page.locator('input[type="file"]').first
            if inp.count():
                # input может быть hidden — ставим files напрямую без chooser
                page.wait_for_timeout(500)
                raise RuntimeError("menu absent, will use direct input fallback")
            raise RuntimeError("Upload file menu item not found")
    fc = fc_info.value
    fc.set_files(str(ref_path))
    log.info("attached ref: %s", ref_path.name)
    page.wait_for_timeout(3500)


def _activate_image_mode(page: Page) -> bool:
    """Click "Create image" pill — переключает Gemini в Imagen mode.

    Без этого ответ будет TEXT (анализ изображения), а не сгенерированная картинка.
    Returns True если pill найден и нажат.
    """
    selectors = [
        'button:has-text("Create image")',
        'button[aria-label*="Create image" i]',
        '[role="button"]:has-text("Create image")',
        # русский локаль
        'button:has-text("Создать изображение")',
    ]
    for sel in selectors:
        el = page.locator(sel).first
        if el.count() and el.is_visible():
            el.click()
            log.info("activated 'Create image' via %s", sel)
            page.wait_for_timeout(1000)
            return True
    log.warning("'Create image' pill not found — may already be active или UI поменялся")
    return False


def _type_prompt(page: Page, prompt: str) -> None:
    text = re.sub(r"\s+", " ", prompt).strip()
    if not text:
        raise RuntimeError("empty prompt")
    editor = page.locator('rich-textarea [contenteditable="true"]').first
    editor.click()
    page.wait_for_timeout(200)
    page.keyboard.press("Control+a")
    page.keyboard.press("Delete")
    page.wait_for_timeout(150)
    page.keyboard.insert_text(text)
    page.wait_for_timeout(500)


def _submit(page: Page) -> None:
    btn = page.locator(
        'button[aria-label="Send message"], '
        'button[aria-label="Отправить сообщение"]'
    ).first
    btn.wait_for(state="visible", timeout=10000)
    btn.click()
    page.wait_for_timeout(2000)


def _wait_image(page: Page, timeout: float = 180) -> None:
    """Ждём пока стрим начнётся-закончится И появится blob:<img>."""
    deadline = time.time() + timeout
    saw_stop = False
    # Phase 1: Stop button появляется
    while time.time() < deadline:
        n = page.locator(
            'button[aria-label*="Stop" i], button[aria-label*="top generating" i], '
            'button[aria-label*="Остан" i], button[aria-label*="Прерв" i]'
        ).count()
        if n:
            saw_stop = True
            break
        page.wait_for_timeout(500)
    if not saw_stop:
        log.warning("never saw Stop button — может рефуз или быстрый ответ")
    # Phase 2: Stop button пропадает + blob image в DOM
    while time.time() < deadline:
        stop_n = page.locator(
            'button[aria-label*="Stop" i], button[aria-label*="top generating" i], '
            'button[aria-label*="Остан" i], button[aria-label*="Прерв" i]'
        ).count()
        blob_n = page.evaluate(
            """() => [...document.querySelectorAll('img')]
                .filter(i => i.naturalWidth > 400 && i.src.startsWith('blob:')).length"""
        )
        if stop_n == 0 and blob_n > 0:
            page.wait_for_timeout(1500)
            return
        page.wait_for_timeout(800)
    raise TimeoutError(f"Gemini image gen timeout {timeout}s")


def _extract_image(page: Page, out_path: Path) -> Path:
    """Canvas drawImage → toDataURL → base64 → bytes на диск.

    fetch(blob:) блокируется CORS Gemini, потому канвас (тот же origin = OK).
    """
    data = page.evaluate(
        """() => {
            const imgs = [...document.querySelectorAll('img')]
                .filter(i => i.naturalWidth > 400 && i.src.startsWith('blob:'));
            if (!imgs.length) return null;
            const img = imgs[imgs.length - 1];
            const c = document.createElement('canvas');
            c.width = img.naturalWidth;
            c.height = img.naturalHeight;
            c.getContext('2d').drawImage(img, 0, 0);
            return {w: img.naturalWidth, h: img.naturalHeight,
                    dataUrl: c.toDataURL('image/png')};
        }"""
    )
    if not data or not data.get("dataUrl"):
        raise RuntimeError("no blob image found in DOM")
    b64 = data["dataUrl"].split(",", 1)[1]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(base64.b64decode(b64))
    log.info("extracted %dx%d → %s (%d bytes)",
             data["w"], data["h"], out_path, out_path.stat().st_size)
    return out_path


GEMINI_PROFILE_DIR = "./profiles/gemini_camoufox"
# клиент'овы account-level cookies для Gemini (validated 28.04 — Camoufox profile cookies
# обнулились, использую backup от 08:42 UTC). Только .google.com / myaccount.google.com
# — labs.google cookies не нужны для gemini.google.com.
CLIENT_COOKIES_BACKUP = "./profiles/flow_session_cookies.json.bak.client_20260428_084234"


def _load_client_cookies_for_gemini() -> list[dict]:
    """Loads клиент'овы Google account cookies (account-level only — для Gemini).
    Возвращает в формате Playwright add_cookies."""
    import json
    try:
        raw = json.loads(open(CLIENT_COOKIES_BACKUP).read())
    except Exception as e:
        log.warning("Client cookies backup unreadable: %s", e)
        return []
    out = []
    for c in raw:
        dom = c.get("domain", "")
        # фильтр: только Google account-level — пропускаем labs.google
        if "labs.google" in dom:
            continue
        if not c.get("name"):
            continue
        d = {
            "name": c["name"],
            "value": c["value"],
            "path": c.get("path", "/"),
            "secure": bool(c.get("secure", False)),
            "httpOnly": bool(c.get("httpOnly", False)),
        }
        if dom:
            d["domain"] = dom
        exp = c.get("expirationDate")
        if exp and not c.get("session"):
            d["expires"] = int(exp)
        ss = c.get("sameSite")
        if ss in ("strict", "lax", "no_restriction", "none"):
            d["sameSite"] = {"strict": "Strict", "lax": "Lax",
                             "no_restriction": "None", "none": "None"}[ss]
        out.append(d)
    return out


def _auto_login(page) -> None:
    """Re-login клиент'а через Google sign-in. Handles 3 cases:
    1. Fresh signin form (no cookies)
    2. Account chooser (cookies present but signed out — click acc → password)
    3. Already in myaccount (cookie still valid for parent acc, just Gemini lost session)
    """
    from . import config
    log.info("auto_login: navigate accounts.google.com")
    page.goto("https://accounts.google.com/", wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(5000)

    # Case 2: account chooser — click on клиент'ов account
    chooser_acc = page.locator(
        f'div[data-email="{config.FLOW_ACCOUNT_EMAIL}"], '
        f'[data-identifier="{config.FLOW_ACCOUNT_EMAIL}"], '
        f'li:has-text("{config.FLOW_ACCOUNT_EMAIL}"), '
        f'div[role="link"]:has-text("{config.FLOW_ACCOUNT_EMAIL}")'
    ).first
    if chooser_acc.count() and chooser_acc.is_visible():
        log.info("auto_login: account chooser — click %s", config.FLOW_ACCOUNT_EMAIL)
        chooser_acc.click()
        page.wait_for_timeout(5000)
    else:
        # Case 1: Fresh signin form
        email_field = page.locator('input[name="identifier"], input[type="email"]').first
        if email_field.count() and email_field.is_visible():
            log.info("auto_login: fresh signin form")
            email_field.fill(config.FLOW_ACCOUNT_EMAIL)
            page.locator('#identifierNext button').first.click(timeout=8000)
            page.wait_for_timeout(5000)

    # Password (skip if landed already)
    if "signin" in page.url or "challenge" in page.url:
        pw_field = page.locator('input[name="Passwd"], input[type="password"]').first
        try:
            pw_field.wait_for(state="visible", timeout=15000)
            pw_field.fill(config.FLOW_ACCOUNT_PASSWORD)
            page.locator('#passwordNext button').first.click(timeout=8000)
            page.wait_for_timeout(8000)
        except Exception as e:
            log.warning("auto_login: password step skipped (%s)", e)

    # Wait for redirect to myaccount or non-signin URL
    for _ in range(20):
        page.wait_for_timeout(2000)
        if "myaccount" in page.url or "/signin" not in page.url:
            log.info("auto_login: reached %s", page.url[:120])
            break

    page.goto(GEMINI_URL, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(5000)
    log.info("auto_login: back to Gemini, URL=%s", page.url[:120])


def _clear_stale_locks(profile_dir: str) -> None:
    """Firefox/Camoufox lock cleanup. Если предыдущий browser был killили
    жёстко — остаются stale `lock` (symlink) и `.parentlock`, блокируют
    новый launch (silent fail в wait_for'ах).
    """
    import os
    from datetime import datetime, timezone
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    for name in ("lock", ".parentlock"):
        p = os.path.join(profile_dir, name)
        if os.path.lexists(p):
            try:
                os.rename(p, f"{p}.bak.{ts}")
                log.info("cleared stale %s in %s", name, profile_dir)
            except OSError as e:
                log.warning("failed to clear %s: %s", name, e)


def generate(prompt: str, ref_image_path: Path | None, out_path: Path,
             timeout: float = 180) -> Path:
    """Image gen via Gemini browser в standalone Camoufox (Firefox stealth)
    залогиненном в клиент'ов Workspace Ultra acc.

    Stock Chrome :9222 теперь принадлежит Flow video (the primary account Pro), там нет
    "Create image" pill. Camoufox с отдельным profile (gemini_camoufox/) —
    клиент'ов Ultra session, full Imagen access. Validated архитектурно 27.04.

    ref_image_path=None → text-to-image. ref_image_path=Path → image-to-image.
    """
    import os
    from camoufox.sync_api import Camoufox
    log.info("Gemini image gen (Camoufox): prompt=%d chars, ref=%s",
             len(prompt), ref_image_path.name if ref_image_path else "none")
    _clear_stale_locks(GEMINI_PROFILE_DIR)
    os.environ.setdefault("DISPLAY", ":99")
    with Camoufox(
        persistent_context=True,
        user_data_dir=GEMINI_PROFILE_DIR,
        humanize=True,
        os=("windows",),
        i_know_what_im_doing=True,
        headless=False,
    ) as ctx:
        page = _open_page(ctx)
        # Detect logged-out → auto re-login. Browserforge может ротировать
        # fingerprint между launches → Google инвалидирует session.
        body = page.locator("body").inner_text(timeout=5000)
        if "Войти" in body or ("Sign in" in body and "to Google" in body):
            log.warning("Gemini logged out, auto re-login")
            _auto_login(page)
        _force_fresh_chat(page)
        if ref_image_path is not None:
            if not ref_image_path.exists():
                raise FileNotFoundError(ref_image_path)
            _attach_ref(page, ref_image_path)
        _activate_image_mode(page)
        _type_prompt(page, prompt)
        _submit(page)
        _wait_image(page, timeout=timeout)
        return _extract_image(page, out_path)


if __name__ == "__main__":
    import sys
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if len(sys.argv) < 3:
        print("usage: python3 -m src.gemini_image <prompt_file> <out.png> [<ref_image>]")
        sys.exit(1)
    prompt = Path(sys.argv[1]).read_text()
    out = Path(sys.argv[2])
    ref = Path(sys.argv[3]) if len(sys.argv) > 3 else None
    res = generate(prompt, ref, out)
    print(f"OK {res} ({res.stat().st_size} bytes)")
