"""Google Flow runner — Playwright + CDP к Stock Chrome.

Архитектура:
  • Stock Chrome работает в netns vpn с --remote-debugging-port=9222
  • flow_projects.py держит state одного long-living project (ротация только при
    flag или CAP). НЕ создаём project на каждый job.
  • Image и Video режимы — в одном проекте, переключаются через mode pill.
  • Каждый UI шаг обёрнут @debug_step — при exception сохраняет screenshot/DOM.

Public API:
  • flow.image_gen(prompt, out_path)             — Image mode (Nano Banana 2)
  • flow.video_gen(start_frame, prompt, out)     — Video mode (Veo 3.1)
  • flow.generate(...)                           — alias к video_gen (legacy)

Запускать только в netns vpn (worker.service использует ip netns exec vpn).
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path

try:
    from playwright.sync_api import (
        BrowserContext, Locator, Page, TimeoutError as PWTimeout, sync_playwright,
    )
except ImportError:
    from rebrowser_playwright.sync_api import (
        BrowserContext, Locator, Page, TimeoutError as PWTimeout, sync_playwright,
    )

from . import config, flow_debug, flow_projects
from .flow_debug import debug_step, detect_failure_toast, dump_state
from .human_input import human_click, human_move, human_scroll, xdo_click

log = logging.getLogger(__name__)

CDP_URL = os.getenv("FLOW_CDP_URL", "http://127.0.0.1:9555")
NETNS_NAME = "vpn"

# Web Scout (разведчик UI): при падении UI-шагов снимаем состояние страницы и
# алертим оператора. Detached, fire-and-forget — НИКОГДА не влияет на пайплайн.
_SCOUT_TARGETS = {
    "9555": "flow_acc1", "9556": "flow_acc2", "9666": "flow_ugc",
}


def _scout_alert(reason: str) -> None:
    try:
        import subprocess as _sp
        cdp = os.getenv("FLOW_CDP_URL", CDP_URL)
        port = cdp.rsplit(":", 1)[-1].strip("/")
        target = _SCOUT_TARGETS.get(port)
        if not target:
            return
        logf = open("./logs/hook.log", "a")
        _sp.Popen(["python3", "-m", "scout.cli", "capture", target, reason],
                  cwd=".", stdout=logf, stderr=logf,
                  start_new_session=True)
    except Exception:
        pass  # разведчик не имеет права ронять генерацию
FLOW_LANDING_URL = "https://labs.google/fx/ru/tools/flow"
FLOW_PROJECT_URL_TMPL = "https://labs.google/fx/ru/tools/flow/project/{pid}"

# trpc API
API_CREATE_PROJECT = "/fx/api/trpc/project.createProject"
API_DELETE_PROJECT = "/fx/api/trpc/project.deleteProject"
TOOL_PINHOLE = "PINHOLE"


class FlowError(RuntimeError):
    pass


class FlowOutOfCredits(FlowError):
    """Аккаунт Flow исчерпал ИИ-бонусы (кредиты) — видео не запускается.
    Сообщение содержит маркер OUT_OF_CREDITS для распознавания в orchestrator/worker
    через границу дочернего процесса (str(exc))."""
    pass


# ─── CDP attach/detach ─────────────────────────────────────────────────

def _human_pause(page: Page, min_s: float = 2.0, max_s: float = 5.0) -> None:
    """Случайная пауза + реалистичные mouse/scroll события. Google ML-модели
    смотрят на:
    - gap между actions (нет 0-2s повторов)
    - mouse trail (curves, не straight lines)
    - scroll velocity natural (~50-300 px/wheel event)
    - dwell time (mouse останавливается на 100-500ms между движениями)

    FLOW_FAST_MODE=1: no-op (Ultra acc с историей не нуждается в паузах).
    """
    if os.getenv("FLOW_FAST_MODE", "0") == "1":
        return
    import random
    total_pause_ms = int(random.uniform(min_s, max_s) * 1000)
    consumed_ms = 0

    # 1-3 mouse moves (curves) + optional scroll
    moves = random.randint(1, 3)
    for _ in range(moves):
        if consumed_ms >= total_pause_ms:
            break
        try:
            # Bezier-like path through random midpoint
            target_x = random.randint(150, 1100)
            target_y = random.randint(150, 700)
            # 2-4 mid-points для curve effect
            steps = random.randint(15, 40)
            page.mouse.move(target_x, target_y, steps=steps)
            # Dwell at target
            dwell = random.randint(200, 600)
            page.wait_for_timeout(dwell)
            consumed_ms += dwell + steps * 4  # rough estimate
        except Exception:
            pass

    # 0-2 scroll wheels
    if random.random() < 0.6:
        try:
            for _ in range(random.randint(1, 3)):
                if consumed_ms >= total_pause_ms:
                    break
                dy = random.choice([-200, -150, -80, 80, 150, 250])
                page.mouse.wheel(0, dy)
                small = random.randint(150, 500)
                page.wait_for_timeout(small)
                consumed_ms += small + 50
        except Exception:
            pass

    # Remaining idle
    remaining = total_pause_ms - consumed_ms
    if remaining > 100:
        page.wait_for_timeout(remaining)


_STEALTH_INIT_SCRIPT = r"""
// === navigator.webdriver = undefined ===
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});

// === chrome.runtime stub (Google Anti-Bot проверяет наличие) ===
if (!window.chrome) window.chrome = {};
if (!window.chrome.runtime) {
  window.chrome.runtime = {
    OnInstalledReason: {INSTALL: 'install', UPDATE: 'update'},
    OnRestartRequiredReason: {APP_UPDATE: 'app_update'},
    PlatformOs: {LINUX: 'linux', MAC: 'mac', WIN: 'win'},
    PlatformArch: {ARM: 'arm', X86_32: 'x86-32', X86_64: 'x86-64'},
    PlatformNaclArch: {ARM: 'arm', X86_32: 'x86-32', X86_64: 'x86-64'},
    RequestUpdateCheckStatus: {NO_UPDATE: 'no_update', THROTTLED: 'throttled', UPDATE_AVAILABLE: 'update_available'},
  };
  window.chrome.app = {InstallState: {DISABLED: 'disabled', INSTALLED: 'installed', NOT_INSTALLED: 'not_installed'}};
  window.chrome.csi = function() {};
  window.chrome.loadTimes = function() { return {}; };
}

// === Platform: Win32 (UA уже Windows) ===
Object.defineProperty(navigator, 'platform', {get: () => 'Win32'});

// === Plugins: typical Chrome on Win ===
Object.defineProperty(navigator, 'plugins', {
  get: () => [
    {name: 'PDF Viewer', filename: 'internal-pdf-viewer'},
    {name: 'Chrome PDF Viewer', filename: 'internal-pdf-viewer'},
    {name: 'Chromium PDF Viewer', filename: 'internal-pdf-viewer'},
    {name: 'Microsoft Edge PDF Viewer', filename: 'internal-pdf-viewer'},
    {name: 'WebKit built-in PDF', filename: 'internal-pdf-viewer'},
  ]
});

// === Languages ===
Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en', 'ru']});

// === Hardware specs typical desktop ===
Object.defineProperty(navigator, 'hardwareConcurrency', {get: () => 8});
Object.defineProperty(navigator, 'deviceMemory', {get: () => 8});
Object.defineProperty(navigator, 'maxTouchPoints', {get: () => 0});

// === Screen: typical 1920x1080 desktop ===
Object.defineProperty(screen, 'width', {get: () => 1920});
Object.defineProperty(screen, 'height', {get: () => 1080});
Object.defineProperty(screen, 'availWidth', {get: () => 1920});
Object.defineProperty(screen, 'availHeight', {get: () => 1040});  // taskbar
Object.defineProperty(screen, 'colorDepth', {get: () => 24});
Object.defineProperty(screen, 'pixelDepth', {get: () => 24});

// === WebGL fingerprint spoof — самый critical signal ===
// Реальный Chrome через swiftshader возвращает 'Google Inc.' / 'Google SwiftShader'
// что мгновенно палит как server-rendered. Подменяем на NVIDIA GTX 1660.
const originalGetParameter = WebGLRenderingContext.prototype.getParameter;
WebGLRenderingContext.prototype.getParameter = function(parameter) {
  // UNMASKED_VENDOR_WEBGL = 37445, UNMASKED_RENDERER_WEBGL = 37446
  if (parameter === 37445) return 'Google Inc. (NVIDIA)';
  if (parameter === 37446) return 'ANGLE (NVIDIA, NVIDIA GeForce GTX 1660 Direct3D11 vs_5_0 ps_5_0, D3D11)';
  // VENDOR = 7936, RENDERER = 7937
  if (parameter === 7936) return 'WebKit';
  if (parameter === 7937) return 'WebKit WebGL';
  return originalGetParameter.call(this, parameter);
};
if (typeof WebGL2RenderingContext !== 'undefined') {
  const originalGetParameter2 = WebGL2RenderingContext.prototype.getParameter;
  WebGL2RenderingContext.prototype.getParameter = function(parameter) {
    if (parameter === 37445) return 'Google Inc. (NVIDIA)';
    if (parameter === 37446) return 'ANGLE (NVIDIA, NVIDIA GeForce GTX 1660 Direct3D11 vs_5_0 ps_5_0, D3D11)';
    if (parameter === 7936) return 'WebKit';
    if (parameter === 7937) return 'WebKit WebGL';
    return originalGetParameter2.call(this, parameter);
  };
}

// === Canvas fingerprint slight noise (anti-deterministic detection) ===
const origToDataURL = HTMLCanvasElement.prototype.toDataURL;
HTMLCanvasElement.prototype.toDataURL = function(...args) {
  const ctx = this.getContext('2d');
  if (ctx) {
    // Add 1px of imperceptible noise — different fingerprint each session
    const w = this.width, h = this.height;
    if (w > 0 && h > 0) {
      try {
        const imgData = ctx.getImageData(0, 0, Math.min(w,1), Math.min(h,1));
        if (imgData && imgData.data.length >= 4) {
          imgData.data[0] = (imgData.data[0] + 1) & 0xFF;
          ctx.putImageData(imgData, 0, 0);
        }
      } catch(e) {}
    }
  }
  return origToDataURL.apply(this, args);
};

// === permissions API stub ===
if (navigator.permissions && navigator.permissions.query) {
  const originalQuery = navigator.permissions.query.bind(navigator.permissions);
  navigator.permissions.query = (params) => (
    params.name === 'notifications' ?
      Promise.resolve({state: Notification.permission}) :
      originalQuery(params)
  );
}

// === Document.hidden / visibility — always visible ===
Object.defineProperty(document, 'hidden', {get: () => false});
Object.defineProperty(document, 'visibilityState', {get: () => 'visible'});
"""


def _apply_stealth(ctx: BrowserContext) -> None:
    """Применяет init script на context. Вызывать после _attach() ОДИН раз
    на context — Playwright auto-применит ко всем frames на всех pages.
    Уже-открытые pages не получат скрипт; для них вызываем page.evaluate напрямую."""
    try:
        ctx.add_init_script(_STEALTH_INIT_SCRIPT)
    except Exception as e:
        log.warning("add_init_script failed: %s", e)
    # Для уже открытых pages — eval напрямую
    for p in ctx.pages:
        try:
            p.evaluate(_STEALTH_INIT_SCRIPT)
        except Exception:
            pass


def _force_dpr1(page, ctx) -> None:
    """Принудительно ставит dpr=1 + screen 1024×640 через CDP Emulation override.

    На Stock Chrome 146 + Xvfb innerW=2046 при window-size=1024 (dpr=0.5) — все
    page.locator().click() в logical px не попадают в Material UI. Override
    выравнивает CSS px к screen px → CDP click работает напрямую без xdo_click.

    Override per CDP Page session, сбрасывается при navigate. Регистрируем
    framenavigated listener чтобы re-apply после каждого goto/redirect.
    """
    def _apply():
        try:
            cdp = ctx.new_cdp_session(page)
            cdp.send("Emulation.setDeviceMetricsOverride", {
                "width": 1024, "height": 640,
                "deviceScaleFactor": 1,
                "mobile": False, "screenWidth": 1024, "screenHeight": 640,
            })
            return True
        except Exception as e:
            log.warning("setDeviceMetricsOverride failed: %s", str(e)[:80])
            return False

    if _apply():
        log.info("CDP Emulation override: 1024x640 dpr=1 set on page (will re-apply on navigate)")

    def on_navigated(frame):
        # Только main frame; subframes не нужны
        try:
            if frame == page.main_frame:
                _apply()
        except Exception:
            pass
    try:
        page.on("framenavigated", on_navigated)
    except Exception as e:
        log.warning("framenavigated listener attach failed: %s", str(e)[:80])


def _attach():
    """Подключается к Stock Chrome через CDP. Возвращает (pw, browser, ctx, page).

    Auto-применяет stealth init script на context. Caller обязан вызвать _detach.
    """
    pw = sync_playwright().start()
    # CDP connect ретраится: при contention (видео+фото гонят один Chrome)
    # connect_over_cdp зависает на target-enumerate → TimeoutError. Один длинный
    # таймаут хуже короткого с повтором. Таймаут растёт 30→45→60s, бэкофф 2/4s.
    _CDP_TIMEOUT_MS = int(os.getenv("FLOW_CDP_CONNECT_TIMEOUT_MS", "60000"))
    _attempts = [min(30000, _CDP_TIMEOUT_MS), min(45000, _CDP_TIMEOUT_MS), _CDP_TIMEOUT_MS]
    browser = None
    for _i, _to in enumerate(_attempts):
        try:
            browser = pw.chromium.connect_over_cdp(CDP_URL, timeout=_to)
            break
        except Exception as _e:
            if _i == len(_attempts) - 1:
                pw.stop()
                raise
            log.warning("CDP connect %s timeout=%dms attempt %d/%d: %s — retry",
                        CDP_URL, _to, _i + 1, len(_attempts), str(_e)[:80])
            time.sleep(2 * (_i + 1))
    if not browser.contexts:
        try: browser.close()
        except Exception: pass
        pw.stop()
        raise FlowError("CDP: no contexts")
    ctx = browser.contexts[0]
    _apply_stealth(ctx)
    pages = ctx.pages
    page = next((p for p in pages if "labs.google" in p.url), pages[0] if pages else ctx.new_page())
    # _force_dpr1 disabled: CDP setDeviceMetricsOverride через connect_over_cdp не
    # держится через Flow page navigates, а framenavigated listener создавал новые
    # CDP sessions на каждый redirect → "Target page, context or browser has been closed".
    # dpr=0.5 теперь handled через xdo_click multiplier + Xvfb 1280×1024 дает
    # достаточный screen size чтобы UI элементы попадали в viewport.
    return pw, browser, ctx, page


def _is_authenticated(page: Page) -> bool:
    """True если page = workspace (project list / project view), не landing/signin.

    Маркеры landing public page: "Receive 100 credits free of charge",
    "Get Started" + "Create with Flow" — Flow promo для logged-out юзеров.
    Маркеры workspace: "/tools/flow" в URL И НЕ landing маркеры в body.

    Также детектим Google account chooser body markers (после backend redirect):
    "Sign in with Google", "Choose an account", "Signed out" — это middle-state когда
    URL ещё не успел сменится на accounts.google.com.

    И отдельно — Flow no-access splash: "It looks like you don't have access to Flow"
    (после anti-fraud lockout).
    """
    try:
        url = page.url
        if "labs.google/fx" not in url:
            return False
        if "/api/auth/" in url or "signin" in url or "accountchooser" in url:
            return False
        body = page.locator("body").inner_text(timeout=3000)
        if "Receive 100 credits free" in body:
            return False
        if "Get Started" in body[:600] and "Create with Flow" in body[:600]:
            return False
        # Google account chooser body markers (URL не успел смениться на accounts.google)
        if "Sign in with Google" in body[:400]:
            return False
        if "Choose an account" in body[:400] and "Signed out" in body[:600]:
            return False
        # Flow no-access splash (anti-fraud temp lockout)
        if "you don't have access to Flow" in body[:600]:
            return False
        # Workspace ServiceNotAllowed (Google detected scripted access → block)
        if "access.workspace.google.com" in url or "ServiceNotAllowed" in url:
            return False
        if "ServiceNotAllowed" in body[:300] or "Service is not allowed" in body[:300]:
            return False
        return True
    except Exception as e:
        log.warning("_is_authenticated check error: %s", e)
        return False


def _human_type_kb(page: Page, text: str) -> None:
    """Печатает в активный input с человеческими delays (для anti-fraud)."""
    import random
    for ch in text:
        page.keyboard.type(ch, delay=random.randint(80, 200))
        if random.random() < 0.05:
            page.wait_for_timeout(random.randint(200, 500))


@debug_step("oauth_login")
def _oauth_login(page: Page, email: str, password: str) -> None:
    """Полный OAuth handshake: NextAuth /api/auth/signin → Google → callback.

    Используется когда _is_authenticated(page) = False. клиент'ов acc БЕЗ 2FA.
    the primary account имеет 2FA (Galaxy S23) — для него нужен manual relogin через VNC.
    """
    if not password:
        raise FlowError(f"_oauth_login: no password configured for {email} (manual relogin via VNC required)")

    log.info("oauth login starting for %s", email)
    # 1. NextAuth signin chooser
    page.goto("https://labs.google/fx/api/auth/signin", wait_until="domcontentloaded", timeout=30000)
    page.wait_for_timeout(2000)
    # 2. Submit form action /signin/google
    submitted = page.evaluate("""
        () => {
            const f = [...document.querySelectorAll('form')].find(f => (f.getAttribute('action')||'').includes('/signin/google'));
            if (f) { f.submit(); return true; }
            return false;
        }
    """)
    if not submitted:
        raise FlowError("oauth_login: NextAuth Google form not found")
    page.wait_for_timeout(4000)
    # 3. accountchooser fallback
    try:
        another = page.locator('text=Use another account').first
        if another.count() and another.is_visible():
            another.click(timeout=3000)
            page.wait_for_timeout(1500)
    except Exception:
        pass
    # 4. Email input — v3 signin использует input[name="identifier"] (RAG '28.04')
    page.wait_for_selector('input[name="identifier"]:visible, input[type="email"]:visible', timeout=20000)
    e_in = page.locator('input[name="identifier"]:visible').first
    if not e_in.count():
        e_in = page.locator('input[type="email"]:visible').first
    e_in.click()
    page.wait_for_timeout(700)
    _human_type_kb(page, email)
    page.wait_for_timeout(1000)
    page.locator('#identifierNext, button:has-text("Next"), button:has-text("Далее")').first.click()
    log.info("oauth: email submitted")
    # 5. Password input — v3 signin использует input[name="Passwd"]
    page.wait_for_selector('input[name="Passwd"]:visible, input[type="password"]:visible',
                           timeout=25000, state='visible')
    page.wait_for_timeout(1500)
    p_in = page.locator('input[name="Passwd"]:visible').first
    if not p_in.count():
        p_in = page.locator('input[type="password"]:visible').first
    p_in.click()
    page.wait_for_timeout(500)
    _human_type_kb(page, password)
    page.wait_for_timeout(1000)
    page.locator('#passwordNext, button:has-text("Next"), button:has-text("Далее")').first.click()
    log.info("oauth: password submitted")

    # 5b. Device verification challenge — "Was this you?" / "это вы вошли с нового адреса?"
    # клиент БЕЗ 2FA, но Google показывает device-verify когда login с нового IP/fingerprint.
    # Кликаем "Yes, it was me" / "Continue" / "Это я" — auto-confirm own login.
    challenge_deadline = time.time() + 25
    while time.time() < challenge_deadline:
        url = page.url
        if "/tools/flow" in url and "auth" not in url and "signin" not in url:
            break
        # Detect challenge by URL or body
        is_challenge = any(k in url for k in ("/challenge/", "/oauth/consent", "/v3/signin/confirmidentifier"))
        if is_challenge or any(k in (page.locator('body').inner_text(timeout=2000) or '')
                                for k in ("Was this you", "Verify it's you",
                                          "Did you just sign in", "это вы",
                                          "Это вы", "новом адресе", "Confirm it's you",
                                          "Хотите подтвердить",
                                          "Continue to AI Test Kitchen",
                                          "Sign in to AI Test Kitchen")):
            for txt in ("Yes, it was me", "Yes, this was me", "I recognise",
                        "Это я", "Да, это я", "Подтвердить",
                        "Continue", "Allow", "Confirm", "Продолжить",
                        "Allow access", "Разрешить"):
                try:
                    btn = page.locator(f'button:has-text("{txt}")').first
                    if btn.count() and btn.is_visible():
                        btn.click(timeout=3000)
                        log.info("oauth: clicked challenge button: %s", txt)
                        page.wait_for_timeout(3000)
                        break
                except Exception:
                    continue
        page.wait_for_timeout(2000)

    # 6. Wait redirect back to Flow workspace (NOT /api/auth/signin error page)
    deadline = time.time() + 120
    while time.time() < deadline:
        url = page.url
        if "labs.google" in url and "auth" not in url and "signin" not in url:
            page.wait_for_timeout(3000)
            break
        if "challenge/dp" in url or "challenge/2sv" in url or "challenge/ootp" in url:
            # 2FA tap-to-approve. Не падаем — ждём что юзер сам тапнет на телефоне
            # (или ботом отправится и юзер ловит push). Logs/progress видны через VNC.
            # FLOW_2FA_WAIT_SEC default 300 (5 мин) — достаточно чтобы человек разблокировать
            # телефон, найти Gmail/Google app push, тапнуть Yes + ввести код.
            wait_sec = int(os.getenv("FLOW_2FA_WAIT_SEC", "300"))
            log.warning("oauth: 2FA challenge — WAITING %ds для tap-to-approve на телефоне (URL=%s)",
                        wait_sec, url[:100])
            tap_deadline = time.time() + wait_sec
            while time.time() < tap_deadline:
                page.wait_for_timeout(3000)
                cur = page.url
                if "labs.google" in cur and "auth" not in cur and "signin" not in cur:
                    log.info("oauth: 2FA approved! redirected to %s", cur[:100])
                    page.wait_for_timeout(2000)
                    break
                if "challenge" not in cur and "signin" not in cur:
                    log.info("oauth: challenge cleared, URL=%s", cur[:100])
                    break
            else:
                raise FlowError(f"oauth_login: 2FA не подтверждён за {wait_sec}s — попроси юзера тапнуть на телефоне")
            continue  # назад в основной wait-redirect loop
        page.wait_for_timeout(2000)
    # 7. Force navigate to /tools/flow if landed elsewhere (e.g. labs.google/)
    if "/tools/flow" not in page.url:
        log.info("oauth: post-login URL=%s, navigating to /tools/flow", page.url[:100])
        page.goto("https://labs.google/fx/ru/tools/flow", wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(5000)

    # 8. Onboarding модалки (RAG: '4 модалки — Welcome, Marketing, Privacy scroll-to-end, Terms')
    # Auto-click через accept-кнопки. Privacy требует scroll до конца перед Accept.
    log.info("oauth: trying to dismiss onboarding modals (best-effort)")
    for attempt in range(8):
        clicked_any = False
        # Сначала scroll внутри Privacy modal до конца если есть
        try:
            scroll = page.locator('[role="dialog"] [class*="scroll" i], [role="dialog"] section').first
            if scroll.count() and scroll.is_visible():
                scroll.evaluate("e => e.scrollTop = e.scrollHeight")
                page.wait_for_timeout(500)
        except Exception:
            pass
        for txt in ("I agree", "Accept all", "Accept", "I accept", "Got it",
                    "Continue", "Done", "Next", "Got It", "Allow",
                    "Принимаю", "Принять", "Согласен", "Готово", "Продолжить"):
            try:
                btn = page.locator(f'[role="dialog"] button:has-text("{txt}"):visible').first
                if not btn.count():
                    btn = page.locator(f'button:has-text("{txt}"):visible').first
                if btn.count() and btn.is_visible() and btn.is_enabled():
                    btn.click(timeout=3000)
                    log.info("oauth: dismissed modal via '%s'", txt)
                    clicked_any = True
                    page.wait_for_timeout(1500)
                    break
            except Exception:
                continue
        if not clicked_any:
            break

    log.info("oauth login OK, URL=%s", page.url[:100])


def _dump_trusted_cookies(ctx: BrowserContext) -> int:
    """После OAuth login сохраняем live cookies (labs.google + .google.com + accounts)
    в FLOW_COOKIES_PATH чтобы child-процессы / следующий restart инжектили их через
    _inject_session_cookies без UI-handshake.

    Возвращает кол-во сохранённых cookies."""
    try:
        all_c = ctx.cookies()
        keep = [
            c for c in all_c
            if any(d in (c.get("domain") or "") for d in
                   ("labs.google", "google.com", "accounts.google.com"))
        ]
        FLOW_COOKIES_PATH.parent.mkdir(parents=True, exist_ok=True)
        FLOW_COOKIES_PATH.write_text(json.dumps(keep, indent=2, ensure_ascii=False))
        log.info("dumped %d trusted cookies → %s", len(keep), FLOW_COOKIES_PATH)
        return len(keep)
    except Exception as e:
        log.warning("dump_trusted_cookies failed: %s", e)
        return 0


def _prewarm_session(page: Page, min_sec: int = 15, max_sec: int = 25) -> None:
    """Human-like session warmup перед submit. Уменьшает anti-fraud trigger
    rate на fresh device (RAG: 'unusual activity' блок).

    Делает: scroll grid вверх-вниз, hover проектов, idle pauses.
    Без clicks (чтобы не открыть случайно проект). Bounded by FLOW_PREWARM_SEC env.

    Skip через FLOW_PREWARM_DISABLED=1.
    """
    if os.getenv("FLOW_PREWARM_DISABLED"):
        return
    import random
    duration = int(os.getenv("FLOW_PREWARM_SEC", str(random.randint(min_sec, max_sec))))
    log.info("prewarm session ~%ds (human-like browsing)", duration)
    deadline = time.time() + duration
    try:
        page.mouse.move(640, 400)
        page.wait_for_timeout(800)
        while time.time() < deadline:
            # Random scroll
            delta = random.choice([400, -300, 600, -200, 500])
            page.mouse.wheel(0, delta)
            page.wait_for_timeout(random.randint(1500, 3500))
            # Hover random spot
            x = random.randint(300, 1100)
            y = random.randint(200, 700)
            page.mouse.move(x, y, steps=random.randint(8, 15))
            page.wait_for_timeout(random.randint(800, 2200))
    except Exception as e:
        log.warning("prewarm: %s", str(e)[:100])


def _ensure_authenticated(page: Page, ctx: BrowserContext | None = None) -> None:
    """Гарантирует что page залогинен в Flow workspace.

    Алгоритм:
      1. Открыть Flow URL если не на нём
      2. _is_authenticated → если True, return
      3. Попытка cookie inject (если flow_session_cookies.json есть и свежий) → reload → recheck
      4. Если всё ещё нет — _oauth_login (config.FLOW_ACCOUNT_EMAIL/PASSWORD)
      5. После успешного OAuth — _dump_trusted_cookies(ctx) для следующего раза

    Бросает FlowError если login не удался.

    ESCAPE HATCH: FLOW_SKIP_AUTH_CHECK=1 в env → trust caller, no checks, no OAuth.
    Используется для testing когда page уже на live залогиненной Flow вкладке
    (chrome_stock_warsaw 24/7 service) — лишний OAuth = новый login event для Google ML.
    """
    if os.getenv("FLOW_SKIP_AUTH_CHECK", "0") == "1":
        log.info("_ensure_authenticated: SKIPPED (FLOW_SKIP_AUTH_CHECK=1)")
        return
    # Если page не на Flow вообще ИЛИ застряла в /edit/<media_id> подмаршруте
    # (контролы предыдущего видео, не main workspace) — navigate на корневой
    # /tools/flow, чтобы _is_authenticated проверял main view markers.
    _on_flow = "labs.google/fx/tools/flow" in page.url
    _on_subroute = "/edit/" in page.url or "/api/auth/" in page.url
    if (not _on_flow) or _on_subroute:
        page.goto("https://labs.google/fx/ru/tools/flow", wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(5000)

    # Stale-cookies check: если cookies file старше FLOW_SESSION_MAX_AGE_HOURS —
    # форсим OAuth re-login чтобы обновить SIDCC/SIDTS (Google ML палит stale signed
    # continuation cookies). Validated 2026-05-05: после OAuth fresh login submit
    # проходит, на 24ч-старых cookies — anti-fraud reject.
    # 0 (default) = check disabled, поведение неизменно.
    _max_age_h = float(os.getenv("FLOW_SESSION_MAX_AGE_HOURS", "0") or "0")
    if _max_age_h > 0 and ctx is not None and FLOW_COOKIES_PATH.exists():
        age_h = (time.time() - FLOW_COOKIES_PATH.stat().st_mtime) / 3600.0
        if age_h > _max_age_h:
            log.warning("session cookies %.1fh old > %.1fh threshold — forcing OAuth re-login",
                        age_h, _max_age_h)
            try:
                _oauth_login(page, config.FLOW_ACCOUNT_EMAIL, config.FLOW_ACCOUNT_PASSWORD)
            except Exception as e:
                # Если форма signin не появилась — Google САМ распознал нас как
                # залогиненных и redirect'нул на /tools/flow. Это нормальное поведение,
                # не считаем сессию протухшей. Сверяемся через _is_authenticated.
                log.warning("stale-refresh OAuth raised (%s) — checking if we're already authed", str(e)[:120])
                if _is_authenticated(page):
                    log.info("Google already recognised us — session was actually fresh")
                    # Touch cookies file чтобы не форсить refresh каждый job
                    try: FLOW_COOKIES_PATH.touch()
                    except Exception: pass
                    return
                log.warning("stale-refresh OAuth failed AND not authenticated — falling through")
            else:
                if _is_authenticated(page):
                    log.info("re-authenticated successfully (refreshed device-trust signal)")
                    _dump_trusted_cookies(ctx)
                    return
                log.warning("stale-refresh OAuth completed but check failed — falling through")

    if _is_authenticated(page):
        return

    # Step 3: try cookie inject if file exists (cheap, no fresh device record)
    if ctx is not None and FLOW_COOKIES_PATH.exists():
        log.info("not authenticated — trying cookie inject from %s", FLOW_COOKIES_PATH.name)
        if _inject_session_cookies(ctx):
            page.goto("https://labs.google/fx/ru/tools/flow", wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(5000)
            if _is_authenticated(page):
                log.info("authenticated via cookie inject")
                return
            log.warning("cookie inject did not authenticate (likely stale token) — fallback to OAuth")

    # Step 4: OAuth login (fresh device record — anti-fraud will need warm-up)
    log.warning("not authenticated (URL=%s) — running OAuth login", page.url[:120])
    _oauth_login(page, config.FLOW_ACCOUNT_EMAIL, config.FLOW_ACCOUNT_PASSWORD)
    if not _is_authenticated(page):
        raise FlowError(f"_ensure_authenticated: still not authed after _oauth_login (URL={page.url[:120]})")
    log.info("authenticated successfully via OAuth")

    # Step 5: dump fresh cookies for future inject
    if ctx is not None:
        _dump_trusted_cookies(ctx)


def _detach(pw, browser):
    try: browser.close()
    except Exception: pass
    try: pw.stop()
    except Exception: pass


# ─── Cookie injection (правильное решение anti-fraud — Validated 27.04) ──
#
# Google привязывает Veo3 device-trust к session-token. Login через UI создаёт
# НОВЫЙ device-record с нулевой историей → флаги. Импорт user-cookies из
# доверенного клиентова браузера → trusted device → проходит за 60с без флагов.
# См. RAG: "Flow Veo3 — корневая причина anti-fraud (device-trust в session_token)"

FLOW_COOKIES_PATH = Path("./profiles/flow_session_cookies.json")


def _convert_cookie_editor(c: dict) -> dict | None:
    """Cookie-Editor JSON → Playwright add_cookies формат."""
    if not c.get("name"):
        return None
    out = {
        "name": c["name"],
        "value": c["value"],
        "path": c.get("path", "/"),
        "secure": bool(c.get("secure", False)),
        "httpOnly": bool(c.get("httpOnly", False)),
    }
    dom = c.get("domain")
    if dom:
        out["domain"] = dom
    exp = c.get("expirationDate")
    if exp and not c.get("session"):
        out["expires"] = int(exp)
    ss = c.get("sameSite")
    if ss in ("strict", "lax", "no_restriction", "none"):
        out["sameSite"] = {"strict": "Strict", "lax": "Lax",
                           "no_restriction": "None", "none": "None"}[ss]
    return out


def _inject_session_cookies(ctx: BrowserContext) -> bool:
    """Грузит трастед session-token клиента в Stock Chrome context.

    КРИТИЧНО: НЕ делаем clear_cookies() — он стирает .google.com куки Gemini
    (validated 27.04 — Gemini logout после flow video_gen). Просто add_cookies:
    Playwright перетирает same-name+domain автоматически.

    2026-05-21: FLOW_SKIP_COOKIE_INJECT=1 — Chrome уже залогинен вручную (2FA),
    cookie injection из файла перезаписывает живые cookies и ломает сессию.
    Возвращает True если cookie файл найден и загружен.
    """
    if os.getenv("FLOW_SKIP_COOKIE_INJECT", "0") == "1":
        log.info("cookie inject SKIPPED (FLOW_SKIP_COOKIE_INJECT=1)")
        return True
    if not FLOW_COOKIES_PATH.exists():
        log.warning("flow_session_cookies.json missing — fallback to UI relogin")
        return False
    try:
        raw = json.loads(FLOW_COOKIES_PATH.read_text())
    except Exception as e:
        log.warning("flow_session_cookies.json parse fail: %s", e)
        return False
    new = [c for c in (_convert_cookie_editor(x) for x in raw) if c]
    if not new:
        return False
    ctx.add_cookies(new)
    log.info("injected %d session cookies (no clear, preserves Gemini)", len(new))
    return True


# ─── Re-login (UI fallback — НЕ предпочитаемый, но если cookies протухли) ─

@debug_step
def _relogin(page: Page) -> None:
    """Полный logout → login сценарием 'click anti veo' → fill password.

    Сбрасывает risk-score сессии: stale-сессия с накопленной автоматикой ловит
    'unusual activity' на video submit, fresh login = нулевой score → проходит.
    Validated 2026-04-27 на Vorboss London + Ultra acc.
    """
    email = config.FLOW_ACCOUNT_EMAIL
    pw_str = config.FLOW_ACCOUNT_PASSWORD
    display = config.FLOW_ACCOUNT_DISPLAY

    page.goto("https://accounts.google.com/Logout", wait_until="domcontentloaded", timeout=30000)
    page.wait_for_timeout(4000)
    page.goto(FLOW_LANDING_URL, wait_until="domcontentloaded", timeout=30000)
    page.wait_for_timeout(6000)

    # Sign in кнопка (если labs.google показал её)
    for label in ("Sign in", "Sign in with Google", "Войти"):
        b = page.locator(f'text="{label}"').first
        if b.count() and b.is_visible():
            b.click(); break
    page.wait_for_timeout(5000)

    # Account chooser → click 'anti veo' direct OR 'Use another account'
    if 'accountchooser' in page.url:
        clicked = False
        for label in (display, email):
            el = page.locator(f'text="{label}"').first
            if el.count() and el.is_visible():
                el.click(); clicked = True; break
        if not clicked:
            for label in ("Использовать другой аккаунт", "Use another account"):
                el = page.locator(f'text="{label}"').first
                if el.count() and el.is_visible():
                    el.click(); break
            page.wait_for_timeout(4000)
            inp = page.locator('input[type="email"]:visible').first
            inp.wait_for(state='visible', timeout=10000)
            inp.fill(email)
            page.locator('button:has-text("Next"), button:has-text("Далее"), #identifierNext button').first.click()
        page.wait_for_timeout(8000)

    # Password challenge
    if 'challenge/pwd' in page.url:
        pwi = page.locator('input[type="password"]:visible').first
        pwi.wait_for(state='visible', timeout=10000)
        pwi.fill(pw_str)
        page.wait_for_timeout(700)
        page.locator('button:has-text("Next"), button:has-text("Далее"), #passwordNext button').first.click()
        page.wait_for_timeout(15000)

    if 'labs.google/fx' not in page.url:
        raise FlowError(f"relogin failed, ended at {page.url[:200]}")

    body = page.locator("body").inner_text(timeout=5000)
    if 'ULTRA' not in body and 'New project' not in body and 'Новый проект' not in body:
        raise FlowError(f"relogin: Flow body не содержит ULTRA/New project: {body[:300]}")

    # Persist last_login_at
    flow_projects.set_last_login()
    log.info("relogin OK — fresh session, risk-score reset")


def _get_credits_balance(page: Page) -> int | None:
    """Парсит остаток credits из Flow UI. Возвращает int или None если не нашли.

    Flow показывает balance в верхнем правом углу рядом с avatar — обычно
    кнопка/ссылка с числом + иконкой "💎" / "credits".
    """
    try:
        # Flow UI: credits отображаются рядом с avatar/profile pill в header.
        # Текст: "1100 credits", "760 credits", "24230" или просто число рядом с monogram.
        body = page.evaluate("() => document.body.innerText")
        import re
        # Шаблон: число (3-6 цифр) + слово credits/cr/кредит, или сразу после "PRO"/"ULTRA"
        for pat in (
            r"(?:PRO|ULTRA|Pro|Ultra)\s*[\n\s]*([0-9]{2,6})\b",
            r"\b([0-9]{2,6})\s*(?:credits|кредит|cr)\b",
            r"(?:Credits|Кредиты|Balance|Баланс)[^0-9]{0,20}([0-9]{2,6})",
        ):
            m = re.search(pat, body, re.IGNORECASE)
            if m:
                n = int(m.group(1))
                if 0 <= n <= 999999:
                    log.info("credits balance detected: %d (via %s)", n, pat[:40])
                    return n
    except Exception as e:
        log.debug("credit balance parse failed: %s", e)
    return None


def _login_account(page: Page, email: str, password: str | None, display: str) -> None:
    """Универсальный logout → login через CDP automation.
    Если password=None → raise (manual login required, fallback наверх).
    """
    if not password:
        raise FlowError(f"no password for {email} — manual login via VNC required")

    page.goto("https://accounts.google.com/Logout", wait_until="domcontentloaded", timeout=30000)
    page.wait_for_timeout(4000)
    page.goto(FLOW_LANDING_URL, wait_until="domcontentloaded", timeout=30000)
    page.wait_for_timeout(6000)

    for label in ("Sign in", "Sign in with Google", "Войти"):
        b = page.locator(f'text="{label}"').first
        if b.count() and b.is_visible():
            b.click(); break
    page.wait_for_timeout(5000)

    if 'accountchooser' in page.url:
        clicked = False
        for label in (display, email):
            el = page.locator(f'text="{label}"').first
            if el.count() and el.is_visible():
                el.click(); clicked = True; break
        if not clicked:
            for label in ("Использовать другой аккаунт", "Use another account"):
                el = page.locator(f'text="{label}"').first
                if el.count() and el.is_visible():
                    el.click(); break
            page.wait_for_timeout(4000)
            inp = page.locator('input[type="email"]:visible').first
            inp.wait_for(state='visible', timeout=10000)
            inp.fill(email)
            page.locator('button:has-text("Next"), button:has-text("Далее"), #identifierNext button').first.click()
        page.wait_for_timeout(8000)

    if 'challenge/pwd' in page.url:
        pwi = page.locator('input[type="password"]:visible').first
        pwi.wait_for(state='visible', timeout=10000)
        pwi.fill(password)
        page.wait_for_timeout(700)
        page.locator('button:has-text("Next"), button:has-text("Далее"), #passwordNext button').first.click()
        page.wait_for_timeout(15000)

    if 'challenge/dp' in page.url:
        raise FlowError(f"login {email}: device prompt 2FA required — manual approval needed via VNC")

    if 'labs.google/fx' not in page.url:
        raise FlowError(f"login {email} failed, ended at {page.url[:200]}")

    flow_projects.set_last_login()
    log.info("login OK: %s", email)


def _swap_to_next_account(page: Page) -> dict | None:
    """Переключает на следующий по приоритету acc. Возвращает acc dict или None
    если все исчерпаны. Caller должен пометить current acc как exhausted.
    """
    state = flow_projects._load()
    current_email = state.get("current_account_email") or config.FLOW_ACCOUNT_EMAIL
    exhausted = set(state.get("exhausted_accounts", []))
    exhausted.add(current_email)

    accounts = sorted(config.FLOW_ACCOUNTS, key=lambda a: a["priority"])
    next_acc = None
    for acc in accounts:
        if acc["email"] not in exhausted:
            next_acc = acc
            break
    if not next_acc:
        log.error("all accounts exhausted: %s", exhausted)
        state["exhausted_accounts"] = list(exhausted)
        flow_projects._save(state)
        return None

    log.warning("swapping account: %s → %s", current_email, next_acc["email"])
    try:
        _login_account(page, next_acc["email"], next_acc.get("password"), next_acc.get("display", ""))
    except FlowError as e:
        log.error("auto-login %s failed: %s — manual login required via VNC", next_acc["email"], e)
        raise

    state["current_account_email"] = next_acc["email"]
    state["exhausted_accounts"] = list(exhausted)
    state["active_project"] = None  # fresh project per acc
    flow_projects._save(state)
    return next_acc


def _check_credits_or_swap(page: Page) -> None:
    """Перед video_gen submit: если credits <= FLOW_CREDIT_LOW → swap acc."""
    cr = _get_credits_balance(page)
    if cr is None:
        log.info("could not parse credits balance — proceeding without swap check")
        return
    if cr > config.FLOW_CREDIT_LOW:
        return
    log.warning("credits=%d ≤ threshold %d — triggering account swap",
                cr, config.FLOW_CREDIT_LOW)
    _swap_to_next_account(page)


def _relogin_if_stale(page: Page) -> bool:
    """Если последний логин старше FLOW_RELOGIN_TTL_SEC — делает _relogin.

    Возвращает True если делал re-login.
    """
    last = flow_projects.get_last_login()
    age = time.time() - last if last else 1e9
    if age < config.FLOW_RELOGIN_TTL_SEC:
        log.info("relogin skipped (session age %ds < TTL %ds)", int(age), config.FLOW_RELOGIN_TTL_SEC)
        return False
    log.info("relogin triggered (session age %ds ≥ TTL %ds)", int(age) if last else -1, config.FLOW_RELOGIN_TTL_SEC)
    _relogin(page)
    return True


# ─── Project lifecycle (createProject / deleteProject) ─────────────────

def _cookies_str(ctx: BrowserContext, url: str = "https://labs.google") -> str:
    """Извлекает cookies из CDP browser context для прямых HTTP запросов."""
    cookies = ctx.cookies(url)
    return "; ".join(f"{c['name']}={c['value']}" for c in cookies)


def _api_call(ctx: BrowserContext, path: str, body: dict, timeout: int = 30) -> dict:
    """Прямой POST через requests с куками из CDP browser. Bypasses Playwright HTTP
    client (который имеет странные timeouts на этом setup)."""
    import requests
    cookie = _cookies_str(ctx)
    if not cookie:
        raise FlowError("no labs.google cookies in browser context")
    r = requests.post(
        f"https://labs.google{path}",
        json=body,
        headers={"content-type": "application/json", "cookie": cookie},
        timeout=timeout,
    )
    if r.status_code != 200:
        raise FlowError(f"API {path} status={r.status_code}: {r.text[:300]}")
    return r.json()


def _api_create_project(ctx: BrowserContext, title: str) -> dict:
    """trpc createProject → {id, title}.

    ⚠️ Использовать только в исключительных случаях. Direct API call detected
    Google по TLS JA3 mismatch + missing SAPISIDHASH from UI session — мгновенный
    soft-flag. Предпочтительно `_ui_create_project` через клик "+ New project".
    """
    j = _api_call(ctx, API_CREATE_PROJECT,
                  {"json": {"projectTitle": title, "toolName": TOOL_PINHOLE}})
    pid = (((j.get("result") or {}).get("data") or {}).get("json") or {}).get("result", {}).get("projectId")
    if not pid:
        raise FlowError(f"createProject: no projectId in: {str(j)[:300]}")
    return {"id": pid, "title": title}


@debug_step("ui_create_project")
def _ui_create_project(page: Page, title: str = "") -> dict:
    """Создаёт project через UI. Возвращает {id, title}.

    2026-05-22: новый Flow UI изменил кнопку 'Создать проект' — теперь это
    hover-overlay на card. Вместо поиска кнопки навигируем на landing и ищем
    любой clickable 'Создать проект' / '+ New project' текст.
    """
    page.goto(FLOW_LANDING_URL, wait_until="domcontentloaded", timeout=30000)
    page.wait_for_timeout(3000)
    _dismiss_overlays(page)

    # Try multiple selectors for create button (new + old UI)
    for sel in [
        'button:has-text("New project")',
        'button:has-text("Новый проект")',
        'button:has-text("Создать проект")',
        'text=Создать проект',
        'text=New project',
        ':text-is("Создать проект")',
    ]:
        try:
            btn = page.locator(sel).first
            if btn.count() and btn.is_visible():
                btn.scroll_into_view_if_needed(timeout=3000)
                page.wait_for_timeout(800)
                btn.click(timeout=8000, force=True)
                page.wait_for_timeout(5000)
                if "/project/" in page.url:
                    pid = page.url.rstrip("/").split("/")[-1]
                    if pid and len(pid) > 20:
                        log.info("created project via '%s': %s", sel, pid)
                        return {"id": pid, "title": title or "ui-" + pid[:8]}
        except Exception:
            continue

    # Fallback: API create
    raise FlowError("_ui_create_project: no create button found in new UI")


def _api_delete_project(ctx: BrowserContext, project_id: str) -> None:
    """trpc deleteProject. Schema: {json: {projectToDeleteId: ..., toolName: PINHOLE}}."""
    _api_call(ctx, API_DELETE_PROJECT,
              {"json": {"projectToDeleteId": project_id, "toolName": TOOL_PINHOLE}}, timeout=20)


def _create_project_factory(page: Page, ctx: BrowserContext):
    """Factory для flow_projects.get_active. Создаёт project через UI click —
    direct API detected Google и palit. Closure захватывает page (для UI click)
    и ctx (на случай fallback API)."""
    def create_fn(_page=None):
        ts = int(time.time())
        try:
            return _ui_create_project(page, f"client-{ts}")
        except Exception as e:
            log.warning("UI createProject failed (%s) — fallback to API (risky)", e)
            return _api_create_project(ctx, f"client-{ts}")
    return create_fn


# ─── UI primitives ──────────────────────────────────────────────────────

def _dismiss_onboarding(page: Page) -> bool:
    """Lightweight check + dismiss onboarding/privacy modals. Возвращает True
    если был dismiss. Вызывать перед каждым critical click — модалка показывается
    на каждый navigate в /project, Google не сохраняет consent permanently.

    Обрабатывает ДВЕ модалки последовательно:
    1. "Experience and shape AI tools for creativity" (marketing/research checkboxes + Next)
    2. "Review our privacy policy / Your data and Google Flow" (Continue button)
    """
    dismissed = False
    try:
        for _ in range(15):  # privacy notice has multi-step wizard
            body = page.evaluate("() => document.body.innerText")
            modal_kind = None
            # 2026-06 Flow update: модалка "Примечание" про права на загружаемые
            # изображения — ВСПЛЫВАЕТ НА КАЖДЫЙ upload/cover-attach, перехватывает клик
            # (intercepts pointer events). Жмём "Принимаю". Особенно на новых акках.
            if ("необходимые права" in body
                    or ("Примечание" in body and "Принимаю" in body)
                    or "необходимые разрешения" in body):
                modal_kind = "note"
            elif "Experience and shape AI tools" in body or "shape AI tools for creativity" in body:
                modal_kind = "onboarding"
            elif "Review our privacy policy" in body or "Your data and Google Flow" in body:
                modal_kind = "privacy"
            if not modal_kind:
                break

            if modal_kind == "note":
                clicked = False
                for label in ("Принимаю", "Accept", "I accept", "I agree", "Agree"):
                    btn = page.locator(f'button:has-text("{label}")').first
                    if btn.count() and btn.is_visible():
                        try:
                            btn.click(force=True, timeout=2500)
                            page.wait_for_timeout(400)
                            log.info("note (upload rights) modal dismissed (%s)", label)
                            dismissed = True
                            clicked = True
                            break
                        except Exception:
                            continue
                if not clicked:
                    break
            elif modal_kind == "onboarding":
                cbs = page.locator('button[role="checkbox"]')
                for i in range(cbs.count()):
                    try:
                        if (cbs.nth(i).get_attribute("aria-checked") or "false").lower() == "false":
                            cbs.nth(i).click(force=True, timeout=2000)
                            page.wait_for_timeout(200)
                    except Exception:
                        continue
                clicked = False
                for label in ("Next", "Далее", "Continue", "Got it", "Готово"):
                    btn = page.locator(f'button:has-text("{label}")').first
                    if btn.count() and btn.is_visible():
                        try:
                            btn.click(force=True, timeout=2500)
                            page.wait_for_timeout(400)
                            log.info("onboarding modal dismissed (cbs+%s)", label)
                            dismissed = True
                            clicked = True
                            break
                        except Exception:
                            continue
                if not clicked:
                    break
            elif modal_kind == "privacy":
                # Continue button disabled пока user не scroll до конца notice.
                # Scroll контейнер с privacy text → button enable → click.
                try:
                    page.evaluate("""() => {
                        const all = Array.from(document.querySelectorAll('*'));
                        for (const el of all) {
                            const t = (el.innerText || '').slice(0, 200);
                            if (t.includes('Review our privacy') || t.includes('Your data and Google Flow')) {
                                let s = el;
                                for (let i=0; i<10 && s; i++) {
                                    const cs = getComputedStyle(s);
                                    if (s.scrollHeight > s.clientHeight && (cs.overflowY === 'auto' || cs.overflowY === 'scroll')) {
                                        s.scrollTop = s.scrollHeight;
                                        return;
                                    }
                                    s = s.parentElement;
                                }
                            }
                        }
                    }""")
                    page.wait_for_timeout(300)
                except Exception:
                    pass
                clicked = False
                for label in ("Continue", "Accept", "I agree", "Согласен", "Продолжить"):
                    btn = page.locator(f'button:has-text("{label}")').first
                    if btn.count() and btn.is_visible():
                        # Skip if disabled
                        try:
                            if (btn.get_attribute("aria-disabled") or "").lower() == "true":
                                continue
                            if btn.is_disabled():
                                continue
                        except Exception:
                            pass
                        try:
                            btn.click(force=True, timeout=2500)
                            page.wait_for_timeout(400)
                            log.info("privacy modal dismissed (%s)", label)
                            dismissed = True
                            clicked = True
                            break
                        except Exception:
                            continue
                if not clicked:
                    break
        return dismissed
    except Exception:
        return False


@debug_step("dismiss_overlays")
def _dismiss_overlays(page: Page) -> None:
    """Закрывает баннеры (Nano Banana announcement, cookie consent), и onboarding
    модалку "Experience and shape AI tools for creativity" (показывается на новых
    Google акках при первом входе в Flow и иногда повторно после redirect).
    Без этого click 'New project' bounces в overlay вместо button."""
    # Onboarding modal — tick checkboxes (marketing+research) + Next.
    # Чекбоксы это <button role="checkbox">, не <input>. Click переключает
    # aria-checked. Только после click обоих + Next Google сохраняет consent
    # на server и модалка не появляется снова.
    try:
        body = page.evaluate("() => document.body.innerText")
        if "Experience and shape AI tools" in body or "shape AI tools for creativity" in body:
            cbs = page.locator('button[role="checkbox"]')
            n_cb = cbs.count()
            ticked = 0
            for i in range(n_cb):
                try:
                    before = cbs.nth(i).get_attribute("aria-checked") or "false"
                    if before.lower() == "false":
                        cbs.nth(i).click(force=True, timeout=3000)
                        page.wait_for_timeout(400)
                        ticked += 1
                except Exception:
                    continue
            log.info("onboarding: ticked %d/%d checkboxes", ticked, n_cb)
            for label in ("Next", "Далее", "Got it", "Continue", "Готово"):
                btn = page.locator(f'button:has-text("{label}")').first
                if btn.count() and btn.is_visible():
                    try:
                        btn.click(force=True, timeout=3000)
                        page.wait_for_timeout(500)
                        log.info("dismissed onboarding modal via '%s'", label)
                        break
                    except Exception:
                        continue
    except Exception:
        pass
    # What's-new модалка "Последнее обновление Flow" (кнопка "Начать") — появляется
    # после релизов Flow в свежем табе, блочит ВСЕ клики (data-state=open overlay
    # перехватывает pointer events; инцидент 11.06.2026: ensure_mode timeout).
    # Селектор scoped на открытый dialog — не зацепит другие "Начать" по странице.
    for sel in ['[data-state="open"] button:has-text("Начать")',
                '[data-state="open"] button:has-text("Get started")',
                'button:has-text("OK, got it")', 'button:has-text("close")', 'button[aria-label="Close"]']:
        try:
            btn = page.locator(sel).first
            if btn.count():
                btn.click(timeout=2000)
                page.wait_for_timeout(200)
        except Exception:
            pass


@debug_step("ensure_landing_ready")
def _ensure_landing_ready(page: Page, timeout: int = 60000) -> None:
    """Гарантирует что page на /flow landing и готов (видна кнопка New project).

    Url check — exact landing, не startswith (project URLs тоже совпадают по prefix).
    """
    if page.url.rstrip("/") != FLOW_LANDING_URL.rstrip("/"):
        page.goto(FLOW_LANDING_URL, wait_until="domcontentloaded", timeout=30000)
    page.wait_for_timeout(500)
    _dismiss_overlays(page)
    # Кнопка "New project" (en) / "Новый проект" (ru) — поддерживаем оба языка
    page.locator('button:has-text("New project"), button:has-text("Новый проект"), button:has-text("Создать проект")').first.wait_for(state="visible", timeout=timeout)


@debug_step("wait_prompt_bar")
def _wait_prompt_bar(page: Page, timeout: int = 90000) -> None:
    """Ждёт пока prompt bar (с aspect pill) появится. Flow rendering ~5-30s.

    Flow выкатил режим «Агент» (Omni) на ОБА аккаунта Client — проекты открываются
    в agent-режиме: справа панель агента, нижний bar без inline crop_9_16 pill,
    иногда модалка-оффер «Принять / Нет, спасибо». Нам нужен КЛАССИЧЕСКИЙ режим.

    Возврат в классику (повтор до 3 раз):
      1. Гасим оффер агента — клик «Нет, спасибо» (decline → остаёмся в классике).
      2. Закрываем правую агент-панель (Инструкции/чат: close X в правом верху) + Escape.
      3. Кликаем тумблер «Агент» в prompt bar → режим Агент→классика.
      4. Ждём inline crop pill.
    Это ровно то, что оператор имел в виду «не жми кнопку агент».
    """
    crop = 'button:has-text("crop_9_16"), button:has-text("crop_16_9")'

    def _recover_client_error() -> bool:
        """Google Flow периодически крашит проект client-side:
        «Application error: a client-side exception has occurred while loading
        labs.google». Классический pill при этом НИКОГДА не появится — нужен reload.
        Лечится F5: до 2 reload с ожиданием. Возвращает True если ошибка была
        детектирована (и сделан reload), иначе False. (25.06: ~16 фейлов/день.)"""
        try:
            body = (page.inner_text("body", timeout=2500) or "")
        except Exception:
            return False
        if "Application error" not in body and "client-side exception" not in body:
            return False
        log.warning("wait_prompt_bar: Flow client-side crash — reload проекта")
        for _ in range(2):
            try:
                page.reload(wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(3500)
                b2 = (page.inner_text("body", timeout=2500) or "")
                if "Application error" not in b2 and "client-side exception" not in b2:
                    return True
            except Exception as e:
                log.warning("wait_prompt_bar: reload fail: %s", str(e)[:80])
        return True

    # fast path: классический проект — pill сразу
    try:
        page.locator(crop).first.wait_for(state="visible", timeout=min(12000, timeout))
        page.wait_for_timeout(400)
        return
    except Exception:
        pass

    # Flow client-side crash? reload и сразу повторная проверка pill (до agent-логики).
    if _recover_client_error():
        try:
            page.locator(crop).first.wait_for(state="visible", timeout=min(15000, timeout))
            page.wait_for_timeout(400)
            log.info("wait_prompt_bar: pill появился после reload client-error")
            return
        except Exception:
            pass

    log.info("wait_prompt_bar: pill не виден — возвращаю классику из agent-режима")
    each = max(8000, (timeout - 12000) // 3)
    for attempt in range(3):
        # 0. client-side crash мог прийти между попытками — reload и проверка
        if _recover_client_error():
            try:
                page.locator(crop).first.wait_for(state="visible", timeout=each)
                page.wait_for_timeout(400)
                log.info("wait_prompt_bar: pill после reload в цикле (attempt %d)", attempt + 1)
                return
            except Exception:
                pass
        # 1. оффер агента «Принять / Нет, спасибо» → decline (остаёмся в классике)
        for sel in ('button:has-text("Нет, спасибо")', 'button:has-text("No thanks")',
                    'button:has-text("No, thanks")'):
            try:
                b = page.locator(sel).first
                if b.count() and b.is_visible():
                    b.click(timeout=2500); page.wait_for_timeout(600)
                    log.info("wait_prompt_bar: отклонил оффер агента")
            except Exception:
                pass
        # 2. закрыть правую агент-панель (Инструкции/чат) — close X в правом верху
        try:
            closes = page.locator('button[aria-label="Закрыть"], button:has-text("close")')
            for i in range(min(closes.count(), 6)):
                el = closes.nth(i)
                bx = el.bounding_box()
                # окно Chrome 1280px: close-X агент-панели в правом верху ~x1244,
                # старый порог >1400 НИКОГДА не срабатывал на 1280 → панель не закрывалась.
                if bx and bx["x"] > 900 and bx["y"] < 200:
                    el.click(timeout=2500); page.wait_for_timeout(500); break
        except Exception:
            pass
        # 3. тумблер «Агент» → классика
        try:
            ag = page.locator('button:has-text("Агент"), button:has-text("Agent")').first
            if ag.count() and ag.is_visible():
                ag.click(timeout=4000); page.wait_for_timeout(900)
                log.info("wait_prompt_bar: клик тумблер «Агент» (attempt %d)", attempt + 1)
        except Exception as e:
            log.warning("wait_prompt_bar: тумблер «Агент» fail: %s", str(e)[:80])
        # 4. проверка pill
        try:
            page.locator(crop).first.wait_for(state="visible", timeout=each)
            page.wait_for_timeout(400)
            log.info("wait_prompt_bar: классический pill появился (attempt %d)", attempt + 1)
            return
        except Exception:
            log.warning("wait_prompt_bar: pill всё ещё нет (attempt %d/3)", attempt + 1)
    _scout_alert("wait_prompt_bar_fail")
    raise FlowError("wait_prompt_bar: classic pill не появился после 3 попыток (agent-режим)")


@debug_step("back_to_grid")
def _back_to_grid(page: Page) -> None:
    """Если page в /edit/<id>/<gen-id>/ player view — возвращаемся в grid."""
    if "/edit/" not in page.url:
        return
    try:
        page.locator('button:has-text("Done"), button:has-text("Готово")').first.click(timeout=5000)
        page.wait_for_timeout(500)
    except Exception:
        page.keyboard.press("Escape")
        page.wait_for_timeout(300)


@debug_step("setup_video_pill_v2")
def _setup_video_pill_v2(page: Page, *, model: str = "Fast", aspect: str = "9:16",
                         count: str = "1x") -> None:
    """Pro UI 2026-05: pill открывается одним кликом и содержит ВСЕ output settings:
    input mode (Изображение/Видео/Кадры/Образцы), aspect (9:16/16:9), count (1x..x4),
    и model row "Veo 3.1 - Fast" с arrow_drop_down (открывает submenu Lite/Fast/Quality).

    Эта функция делает ВСЁ за один сеанс открытия pill: input mode "Видео" (через
    'play_circle' icon), aspect, count, и model через submenu. Заменяет цепочку
    _ensure_mode + _ensure_video_model + _ensure_aspect_9_16 + _ensure_output_count
    + _ensure_video_duration (которые открывали pill отдельно и часто оставляли
    state в подвешенном виде → submit ловил wrong gen mode).

    Idempotent: если pill уже показывает 'Видео crop_9_16 1x' и нужная модель —
    не делает лишних кликов.
    """
    _dismiss_onboarding(page)
    pill = page.locator('button:has-text("crop_")').first
    if not pill.count():
        log.warning("pill not found — skip setup_video_pill_v2")
        return

    pill_text = pill.inner_text(timeout=2000) or ""
    log.info("pill state: %r", pill_text[:80])

    # Open pill popover (force=True — bypass Playwright actionability; CDP click
    # send trusted event, Material UI accepts).
    try:
        pill.click(force=True, timeout=8000)
    except Exception as e:
        log.warning("pill click failed: %s", e)
        return
    page.wait_for_timeout(500)

    menu = page.locator('[role="menu"][data-state="open"]').first
    if menu.count() == 0:
        log.warning("pill popover did not open — skip rest of v2 setup")
        return

    # 1) Top-level mode tab: Image / Video. Pro UI 2026-05-07 — radix tablist
    # с stable id pattern 'radix-:rXX:-trigger-VIDEO'. Locale changed RU→EN
    # (was "Видео", now "Video"). Используем id-selector — locale-independent.
    try:
        video_tab = menu.locator('button[role="tab"][id$="-trigger-VIDEO"]').first
        if video_tab.count() == 0:
            # fallback by text (covers RU and EN)
            video_tab = menu.locator('button[role="tab"]').filter(has_text=re.compile(r"^(Видео|Video)$", re.I)).first
        if video_tab.count():
            video_tab.click(force=True, timeout=4000)
            page.wait_for_timeout(300)
            log.info("v2: clicked Video input mode")
    except Exception as e:
        log.warning("v2 video tab click: %s", e)

    # 1b) Sub-tab inside Video: VIDEO_FRAMES (image-to-video) | VIDEO_REFERENCES
    # Frames is default. Click ensures it's active even if user previously chose Ingredients.
    try:
        frames_tab = menu.locator('button[role="tab"][id$="-trigger-VIDEO_FRAMES"]').first
        if frames_tab.count() and frames_tab.get_attribute("aria-selected") != "true":
            frames_tab.click(force=True, timeout=3000)
            page.wait_for_timeout(200)
            log.info("v2: selected VIDEO_FRAMES sub-tab")
    except Exception as e:
        log.warning("v2 frames sub-tab: %s", e)

    # 2) Aspect — id$="-trigger-PORTRAIT" (9:16) / "-trigger-LANDSCAPE" (16:9).
    # Note: '$=' suffix match — иначе "trigger-PORTRAIT" совпадёт с "trigger-PORTRAIT_3_4".
    try:
        aspect_id = {"9:16": "PORTRAIT", "16:9": "LANDSCAPE", "1:1": "SQUARE",
                     "3:4": "PORTRAIT_3_4", "4:3": "LANDSCAPE_4_3"}.get(aspect, "PORTRAIT")
        a = menu.locator(f'button[role="tab"][id$="-trigger-{aspect_id}"]').first
        if a.count() == 0:
            a = menu.locator('button').filter(has_text=aspect).first
        if a.count():
            a.click(force=True, timeout=3000)
            page.wait_for_timeout(200)
            log.info("v2: aspect %s", aspect)
    except Exception as e:
        log.warning("v2 aspect click: %s", e)

    # 3) Count — id$="-trigger-1" (1x). $= т.к. "trigger-1" иначе подходит к
    # "LANDSCAPE_4_3-...-trigger-1". count parameter values: "1x"|"x2"|"x3"|"x4".
    try:
        count_n = "1" if count == "1x" else count.replace("x", "")
        c = menu.locator(f'button[role="tab"][id$="-trigger-{count_n}"]').first
        # filter: только count tablist (текст "1x"/"x2"/"x3"/"x4"). Если попался
        # aspect или duration с тем же id-suffix — отсеиваем по тексту.
        if c.count():
            c_text = (c.inner_text() or "").strip()
            if c_text not in ("1x", "x2", "x3", "x4"):
                # not the count button — fallback to text filter
                c = menu.locator('button[role="tab"]').filter(has_text=count).first
        else:
            c = menu.locator('button[role="tab"]').filter(has_text=count).first
        if c.count():
            c.click(force=True, timeout=3000)
            page.wait_for_timeout(200)
            log.info("v2: count %s", count)
    except Exception as e:
        log.warning("v2 count click: %s", e)

    # 4) Model — click row "Veo 3.1 - Fast / arrow_drop_down" → opens submenu
    try:
        model_label = menu.locator('button').filter(has_text="Veo 3.1").first
        if model_label.count():
            model_label.click(force=True, timeout=3000)
            page.wait_for_timeout(500)
            # submenu opens as separate [role=menu]
            submenus = page.locator('[role="menu"][data-state="open"]')
            target_text = f"Veo 3.1 - {model}"
            picked = False
            for i in range(submenus.count()):
                sm = submenus.nth(i)
                opt = sm.locator('button').filter(has_text=target_text).first
                if opt.count() and opt.is_visible():
                    try:
                        opt.click(force=True, timeout=3000)
                        log.info("v2: selected %s", target_text)
                        picked = True
                        page.wait_for_timeout(200)
                        break
                    except Exception:
                        continue
            if not picked:
                log.warning("v2: %s not found in submenu", target_text)
    except Exception as e:
        log.warning("v2 model click: %s", e)

    # Close everything
    page.keyboard.press("Escape")
    page.wait_for_timeout(200)
    page.keyboard.press("Escape")
    page.wait_for_timeout(300)

    # Verify final pill state — pill text contains "Video" (EN) or "Видео" (RU)
    after_text = pill.inner_text(timeout=2000) if pill.count() else ""
    log.info("pill AFTER setup_v2: %r", after_text[:80])
    if not re.search(r"Видео|Video", after_text):
        log.warning("v2: pill not showing Video/Видео — submit may default to image gen!")


@debug_step("ensure_video_model")
def _ensure_video_model(page: Page, model_name: str) -> None:
    """[LEGACY] Заменено _setup_video_pill_v2. Оставлено для совместимости imports."""
    _dismiss_onboarding(page)
    pill = page.locator('button:has-text("Видео"), button:has-text("Video"), button:has-text("Veo")').last
    if pill.count() == 0:
        log.warning("model pill not found, skip ensure_video_model")
        return
    try:
        pill.click(force=True, timeout=5000)
    except Exception as e:
        log.warning("model pill click failed: %s", e)
        return
    page.wait_for_timeout(400)
    opt = page.locator(
        f'button:has-text("{model_name}"), [role="menuitem"]:has-text("{model_name}"), '
        f'[role="option"]:has-text("{model_name}")'
    ).first
    if opt.count() and opt.is_visible():
        try:
            sel_attr = opt.get_attribute("aria-checked") or opt.get_attribute("data-state") or ""
            if "checked" in sel_attr or "true" in sel_attr.lower():
                log.info("video model already %s — no click needed", model_name)
                page.keyboard.press("Escape")
                return
            opt.click(timeout=3000)
            log.info("selected Veo 3.1 %s", model_name)
            page.wait_for_timeout(300)
        except Exception as e:
            log.warning("%s option click failed: %s", model_name, e)
            page.keyboard.press("Escape")
    else:
        log.warning("%s option not visible — closing dropdown", model_name)
        page.keyboard.press("Escape")


# Backward-compat shim — старое имя продолжает работать (если кто-то импортирует)
def _ensure_model_fast(page: Page) -> None:
    _ensure_video_model(page, "Fast")


@debug_step("ensure_image_model")
def _ensure_image_model(page: Page, model_name: str) -> None:
    """Принудительно выбирает Image модель — config.FLOW_IMAGE_MODEL.

    Default = "Nano Banana Pro" (выше качество чем Nano Banana 2). Варианты в
    Pro UI: "Nano Banana 2", "Nano Banana Pro", иногда "Imagen". Идемпотентна.
    """
    _dismiss_onboarding(page)
    # Pill в Image mode показывает "🍌 Nano Banana 2" / "Nano Banana Pro" / "Imagen" / "Нано Банан"
    pill = page.locator('button:has-text("Nano Banana"), button:has-text("Нано Банан"), button:has-text("Imagen")').last
    if pill.count() == 0:
        log.warning("image model pill not found, skip ensure_image_model")
        return
    # Russian model name mapping
    ru_model_map = {"Nano Banana Pro": "Нано Банан Про", "Nano Banana 2": "Нано Банан 2"}
    ru_name = ru_model_map.get(model_name, "")
    try:
        pill_text = pill.text_content() or ""
        if model_name in pill_text or (ru_name and ru_name in pill_text):
            log.info("image model already %s — no click needed", model_name)
            return
    except Exception:
        pass
    try:
        pill.click(force=True, timeout=5000)
    except Exception as e:
        log.warning("image model pill click failed: %s", e)
        return
    page.wait_for_timeout(500)  # dropdown render

    # Multiple selectors — pill itself тоже matches has-text если он "Nano Banana 2".
    # Берём ВИДИМЫЕ menuitem/option/button в dropdown (исключая pill arrow_drop_down).
    # Try both EN and RU model names
    names_to_try = [model_name] + ([ru_name] if ru_name else [])
    selectors = []
    for nm in names_to_try:
        selectors += [
            f'[role="menuitem"]:has-text("{nm}"):visible',
            f'[role="option"]:has-text("{nm}"):visible',
            f'div[role="menu"] button:has-text("{nm}"):visible',
            f'div[role="dialog"] button:has-text("{nm}"):visible',
            f'button:has-text("{nm}"):not(:has-text("arrow_drop_down")):visible',
        ]
    clicked = False
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.count() and loc.is_visible():
                loc.click(timeout=3000)
                log.info("selected image model: %s via %s", model_name, sel[:80])
                page.wait_for_timeout(300)
                clicked = True
                break
        except Exception as e:
            log.debug("%s failed: %s", sel[:60], str(e)[:100])
    if not clicked:
        # Fallback — найти ВСЕ visible elements text=model_name через JS evaluate
        try:
            target = page.evaluate("""
                (names) => {
                    const candidates = Array.from(document.querySelectorAll(
                        '[role="menuitem"], [role="option"], button'));
                    const visible = candidates.filter(b => {
                        const r = b.getBoundingClientRect();
                        return r.height > 0 && r.width > 0;
                    });
                    const m = visible.find(b => {
                        const t = (b.innerText || '').trim();
                        return names.some(n => t.includes(n)) && !t.includes('arrow_drop_down');
                    });
                    if (m) {
                        m.scrollIntoView({block: 'center'});
                        m.click();
                        return true;
                    }
                    return false;
                }
            """, names_to_try)
            if target:
                log.info("selected image model: %s via JS fallback", model_name)
                page.wait_for_timeout(300)
                clicked = True
        except Exception as e:
            log.warning("JS fallback failed: %s", str(e)[:100])
    if not clicked:
        log.warning("image model %s option not visible (tried %d selectors + JS)",
                    model_name, len(selectors))
        page.keyboard.press("Escape")


@debug_step("ensure_output_count")
def _ensure_output_count(page: Page, target: int) -> None:
    """Устанавливает количество outputs (x1, x2, x4). Pro UI Pill = combined
    "Mode | crop_X | xN" — один pill открывается, в нём count selector.
    Делегирует в _ensure_pill_settings.
    """
    _ensure_pill_settings(page, want_count=target)


@debug_step("ensure_mode")
def _ensure_mode(page: Page, target_mode: str) -> None:
    """Гарантирует что project в нужном mode (Image|Video). Кликает в pill →
    выбирает Image/Video tab в settings panel → закрывает panel.

    Pro UI panel структура (29.04.2026):
      [Image] [Video]  ← tabs (role=tab)
      Aspects: 16:9 / 4:3 / 1:1 / 3:4 / 9:16
      Counts: 1x / x2 / x3 / x4
      Model dropdown: Nano Banana Pro / Veo 3.1 Lite / etc
    """
    if target_mode not in ("image", "video"):
        raise FlowError(f"unknown mode: {target_mode}")

    pill = page.locator('button:has-text("crop_9_16"), button:has-text("crop_16_9"), button:has-text("crop_square"), button:has-text("crop_3_4"), button:has-text("crop_4_3")').first
    if pill.count() == 0:
        raise FlowError("model pill not found")
    pill_text = pill.text_content() or ""
    in_image = "Nano Banana" in pill_text or "Imagen" in pill_text
    in_video = "Veo" in pill_text or "Video" in pill_text or "Видео" in pill_text
    if (target_mode == "image" and in_image) or (target_mode == "video" and in_video):
        log.info("ensure_mode: already in %s", target_mode)
        return

    # Try up to 3 attempts — UI sometimes ignores first click during animation
    for attempt in range(3):
        pill.click()
        page.wait_for_timeout(400)

        # Pro UI 29.04: Image/Video — это tabs (role="tab"), как на скрине клиента.
        # Старый UI имел buttons. Пробуем сначала role=tab, потом fallback button.
        tab_label = "Image" if target_mode == "image" else "Video"
        ru_label = "Изображение" if target_mode == "image" else "Видео"
        clicked = False
        for sel in (
            f'[role="tab"]:has-text("{tab_label}"):visible',
            f'[role="tab"]:has-text("{ru_label}"):visible',
            f'button[role="tab"]:has-text("{tab_label}"):visible',
            f'button:has-text("{tab_label}"):visible',
            f'button:has-text("{ru_label}"):visible',
        ):
            loc = page.locator(sel).first
            if loc.count() and loc.is_visible():
                try:
                    loc.click(timeout=4000)
                    log.info("ensure_mode attempt %d: clicked '%s' via %s", attempt+1, tab_label, sel)
                    clicked = True
                    break
                except Exception as e:
                    log.warning("click '%s' fail: %s", sel, e)
        if not clicked:
            log.warning("ensure_mode attempt %d: no clickable tab found", attempt+1)

        page.wait_for_timeout(400)
        # Закрыть popup через Escape (raster-safe). Раньше был page.mouse.click(1400, 300)
        # который на viewport 1024 промахивается в media thumbnail = автo-open edit-view.
        page.keyboard.press("Escape")
        page.wait_for_timeout(300)
        if "/edit/" in page.url:
            log.info("ensure_mode auto-opened %s, returning to grid", page.url)
            _back_to_grid(page)

        # Verify
        pill2 = page.locator('button:has-text("crop_9_16"), button:has-text("crop_16_9"), button:has-text("crop_square"), button:has-text("crop_3_4"), button:has-text("crop_4_3")').first
        new_text = (pill2.text_content() or "") if pill2.count() else ""
        new_in_video = "Veo" in new_text or "Video" in new_text or "Видео" in new_text
        new_in_image = "Nano Banana" in new_text or "Нано Банан" in new_text or "Imagen" in new_text
        ok = (target_mode == "video" and new_in_video) or (target_mode == "image" and new_in_image)
        if ok:
            log.info("ensure_mode verified after attempt %d: pill='%s'", attempt+1, new_text[:60])
            return
        log.warning("ensure_mode attempt %d: pill still '%s', retrying", attempt+1, new_text[:80])

    _scout_alert("ensure_mode_fail")
    raise FlowError(f"ensure_mode failed after 3 attempts: target={target_mode}, pill still '{new_text[:80]}'")


@debug_step("upload_to_library")
def _upload_to_library(page: Page, start_frame: Path) -> None:
    """Загружает file в asset library через top-toolbar 'Add Media' button.

    Это ВАЖНО — не использовать `+ Create` (add_2) в prompt bar, тот triggers
    auto-generation с uploaded как reference (видно в DOM как "warning Failed
    delete_forever Delete image 99%" — failed image gen).

    Add Media в top toolbar (x=925, y=22) — это чистый upload в library без gen.
    После upload asset виден в "drive_folder_upload" (View uploaded media).
    """
    fname = start_frame.name
    add_media = page.locator(
        'button:has-text("add"):has-text("Add Media"), button[aria-label="Add Media"], '
        'button:has-text("Добавить медиаконтент"), button[aria-label="Добавить медиаконтент"]'
    ).first
    log.info("upload_to_library: click Add Media (top toolbar)")
    add_media.click(timeout=10000)
    page.wait_for_timeout(1500)

    # Pro UI sometimes opens picker with "Upload image" / "Загрузить изображение" button.
    # Click it first, then file chooser will appear (or input[type=file] becomes attachable).
    upload_btn = page.locator(
        'button:has-text("Upload image"), button:has-text("Upload an image"), '
        'button:has-text("Загрузить изображение"), button:has-text("Загрузить")'
    ).first
    if upload_btn.count() and upload_btn.is_visible():
        log.info("upload_to_library: Pro UI — click 'Upload image' button inside picker")
        upload_btn.click(timeout=5000)
        page.wait_for_timeout(1200)

    log.info("upload_to_library: set_input_files %s, await uploadImage response", fname)
    try:
        with page.expect_response(
            lambda r: "uploadImage" in r.url and r.status == 200,
            timeout=60000,
        ):
            page.locator('input[type="file"]').first.set_input_files(str(start_frame))
    except PWTimeout:
        log.warning("uploadImage response not seen, fallback to fixed wait")
        page.locator('input[type="file"]').first.set_input_files(str(start_frame))
        page.wait_for_timeout(5000)

    # ВАЖНО: Google backend нужно ~6-8 сек чтобы process & index uploaded asset.
    # Если submit'им раньше — Veo3 не находит asset attached → silently text-only.
    page.wait_for_timeout(6000)
    # Закрыть upload-dialog (если ещё открыт) — Escape
    page.keyboard.press("Escape")
    page.wait_for_timeout(1500)


def _click_asset_in_picker(page: Page, fname: str, timeout_ms: int = 15000) -> None:
    """Кликает asset row в открытом picker'е через JS evaluation.

    Picker имеет вложенные DIVs с filename text. Click через Playwright `text=`
    может pop'нуть в text-only label (w=190) → propagation до edit-mode handler.

    Находим самый WIDE visible element с filename inside picker и кликаем
    через JS dispatchEvent. Width >= 240 = asset row (icon + text + spacing).
    Filtered y < 200 (picker всегда near top).
    """
    deadline = time.time() + timeout_ms / 1000
    while time.time() < deadline:
        # Find row coords (don't click via JS — Pro UI's React handler doesn't fire on .click()).
        # Scoped to [role="dialog"] picker — иначе матчит filename из тостов / тэглов вне picker'а.
        # Newest asset = picker shows recency-sorted, нужен ПЕРВЫЙ row (top-most).
        coords = page.evaluate(
            """(fname) => {
                // 2026-05-21: picker may be a popover, not [role="dialog"]. Search both.
                let dialogs = [...document.querySelectorAll('[role="dialog"]')].filter(d => d.offsetParent !== null);
                let picker = dialogs.find(d => (d.innerText||'').includes(fname));
                if (!picker) {
                    // Fallback: search any visible container that has the filename
                    const candidates = [...document.querySelectorAll('[class*="picker"], [class*="popover"], [class*="dropdown"], [class*="menu"], [role="listbox"]')]
                        .filter(d => d.offsetParent !== null && (d.innerText||'').includes(fname));
                    if (candidates.length > 0) picker = candidates[0];
                }
                if (!picker) {
                    // Last resort: search entire document
                    picker = document.body;
                    const hasFile = (document.body.innerText||'').includes(fname);
                    if (!hasFile) return {err: 'fname not found anywhere'};
                }
                const all = [...picker.querySelectorAll('*')].filter(e => {
                    if (e.offsetParent === null) return false;
                    const t = (e.innerText || '').trim();
                    return t === fname || (t.length < 80 && t.includes(fname));
                });
                // Take TOP-MOST acceptable row (newest asset = first row at top of picker)
                let best = null, bestY = Infinity, bestArea = 0;
                for (const e of all) {
                    const r = e.getBoundingClientRect();
                    if (r.width < 200 || r.width > 600) continue;
                    if (r.height < 30 || r.height > 120) continue;
                    // smallest area at top
                    const area = r.width * r.height;
                    if (r.y < bestY || (r.y === bestY && area < bestArea)) {
                        best = e; bestY = r.y; bestArea = area;
                    }
                }
                if (!best) return {err: 'no acceptable row', candidates: all.length};
                const r = best.getBoundingClientRect();
                return {x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height)};
            }""",
            fname,
        )
        if coords and "err" not in coords:
            cx = coords["x"] + coords["w"] // 2
            cy = coords["y"] + coords["h"] // 2
            log.info("asset row %s at (%d,%d) w=%d h=%d → mouse click (%d,%d)",
                     fname, coords["x"], coords["y"], coords["w"], coords["h"], cx, cy)
            # Native mouse click — React onClick listens via document delegation,
            # synthetic .click() from JS doesn't fire React's pointer-events handler.
            page.mouse.move(cx, cy, steps=8)
            page.wait_for_timeout(80)
            page.mouse.click(cx, cy)
            page.wait_for_timeout(800)
            return
        elif coords and "err" in coords:
            log.debug("picker scan: %s", coords)
        page.wait_for_timeout(700)
    raise FlowError(f"asset row {fname} not found in picker (JS scan)")


@debug_step("attach_start_frame")
def _attach_start_frame(page: Page, start_frame: Path) -> None:
    """Прицепляет start frame в Start slot prompt bar.

    Native Veo3 flow:
      1. Upload asset через Add Media (top toolbar).
      2. После upload в prompt bar появляются Start + End slots.
      3. Click `Start` → opens asset picker.
      4. Click asset row by filename (filter by bbox чтобы не открыть edit mode).
    """
    # Stable filename по content-hash картинки. Если start_frame совпадает с
    # ранее uploaded — picker уже показывает row, click existing (cheap path).
    # Иначе upload + ждём появления row (но с predictable именем легко найти).
    # Old approach (timestamp в имени) плодил Library и picker не успевал
    # индексировать самый свежий row до закрытия.
    import shutil, hashlib, time
    h = hashlib.sha1(start_frame.read_bytes()).hexdigest()[:10]
    unique_name = f"sf_{start_frame.parent.name[:16]}_{h}.png"
    unique_path = start_frame.with_name(unique_name)
    try:
        if not unique_path.exists():
            shutil.copy(start_frame, unique_path)
        log.info("attach: stable filename (hash): %s", unique_name)
    except Exception as e:
        log.warning("attach: stable copy failed (%s) — fallback to original", e)
        unique_path = start_frame
        unique_name = start_frame.name

    fname = unique_name

    # CRITICAL: switch input mode to "Кадры" (Frames-to-Video) BEFORE attach.
    # Default mode "Изображение" (Image reference) → Veo3 ignores asset as
    # explicit first frame → dHash 24-31. Кадры mode → dHash 0-2.
    _ensure_input_mode_frames(page)

    # Clear stale chip in Start slot (from prior submit). После submit Veo3
    # сохраняет chip — без clear новый upload уйдёт в Library, Start останется
    # старым → следующее видео = старый start_frame.
    _clear_start_chip(page)

    # FIX 30.04.2026 v2: "Upload image" внутри picker — это <div>, не <button>
    # (DOM dump 092914: class sc-f9c67ba4-22 ... > "Upload image" — text-only div).
    # Селектор button:has-text() фейлится за 10s. Решение: hidden input[type="file"]
    # внутри picker'а — set_input_files напрямую, без UI клика. Stable,
    # обходит class-name churn и role mismatch.
    # Также: если sf_*.png УЖЕ в picker (повторный submit) — кликаем existing row.
    log.info("attach_start_frame: click 'Start' / 'Первый кадр' slot")
    start_btn = page.locator(
        ':is(:text-is("Start"), :text-is("Первый кадр"))'
    ).first
    start_btn.wait_for(state="visible", timeout=15000)
    start_btn.click(timeout=10000)
    page.wait_for_timeout(800)

    # NB 30.04: cheap path "click existing row" ОТКЛЮЧЁН — picker в Frames mode
    # показывает row, но click на existing prior-uploaded row даёт Image reference
    # вместо First frame (dHash=31, Veo3 ignored start_frame). Гарантированный
    # путь к First-frame slot — file_chooser через "Upload image" card.

    # 2) Click "Upload image" card → file_chooser → set_files. Это закрывает
    # picker (Flow посылает upload в Library через picker context). После
    # uploadImage response — снова click Start чтобы переоткрыть picker, и
    # уже нажать row нашего uploaded файла.
    #
    # Pro UI 2026-05-07: первый Upload в session показывает rights Notice modal
    # ("This dialog is a notice to the user about the rights of others...")
    # ДО file_chooser. Click "Upload image" → modal appears → user must click
    # "I agree" → THEN file_chooser opens. После accept Google помнит на сессию.
    def _accept_rights_notice(p) -> bool:
        """Если виден rights Notice modal — click 'I agree'. Returns True if accepted."""
        try:
            for sel in [
                '[role="dialog"]:has-text("rights of others") button:has-text("I agree")',
                '[role="dialog"]:has-text("notice to the user") button:has-text("I agree")',
                '[role="dialog"]:has-text("Notice") button:has-text("I agree")',
                '[role="alertdialog"] button:has-text("I agree")',
                'button:has-text("I agree")',
                'button:has-text("Согласен")',
            ]:
                btn = p.locator(sel).first
                if btn.count() and btn.is_visible():
                    btn.click(force=True, timeout=3000)
                    log.info("rights notice: clicked 'I agree' via %s", sel[:50])
                    p.wait_for_timeout(800)
                    return True
        except Exception as e:
            log.warning("rights notice accept attempt: %s", e)
        return False

    def _find_upload_card(p):
        # 2026-05-21: new Flow RU UI shows icon "upload" + "Загрузить" (short text).
        # The clickable element is the parent container, not the text span.
        # Try multiple strategies:
        for sel in [
            'div:has(> div:text-is("Upload image"))',
            'div:has(> div:text-is("Загрузить изображение"))',
            # New UI: icon "upload" + text "Загрузить" as siblings
            '[role="dialog"] :text-is("Загрузить")',
            '[role="dialog"] :text-is("Upload image")',
            # Fallback: any element with upload icon near bottom of dialog
            '[role="dialog"] >> text=upload >> xpath=..',
        ]:
            try:
                el = p.locator(sel).first
                if el.count() and el.is_visible():
                    return el
            except Exception:
                continue
        # Last fallback
        return p.get_by_text("Загрузить", exact=True).first

    upload_card = _find_upload_card(page)
    log.info("attach_start_frame: click 'Upload image' card → file chooser")
    upload_done = False
    try:
        with page.expect_response(
            lambda r: "uploadImage" in r.url and r.status == 200,
            timeout=60000,
        ):
            with page.expect_file_chooser(timeout=20000) as fc_info:
                upload_card.click(timeout=8000, force=True)
                # Pro UI 2026-05-07: rights Notice modal can appear before
                # file_chooser. Wait briefly, dismiss if present, click again.
                page.wait_for_timeout(500)
                if _accept_rights_notice(page):
                    page.wait_for_timeout(800)
                    upload_card2 = _find_upload_card(page)
                    if upload_card2.count() and upload_card2.is_visible():
                        upload_card2.click(force=True, timeout=5000)
            fc = fc_info.value
            fc.set_files(str(unique_path))
            log.info("attach_start_frame: file chooser set %s", fname)
        log.info("attach_start_frame: uploadImage response 200")
        upload_done = True
    except Exception as e:
        log.warning("attach_start_frame: file_chooser path failed (%s)", e)

    if not upload_done:
        # Fallback: maybe Notice modal still up, accept it then retry full sequence
        if _accept_rights_notice(page):
            log.info("attach_start_frame: rights notice accepted post-fail — retry upload")
            try:
                upload_card3 = _find_upload_card(page)
                if upload_card3.count() == 0:
                    # picker closed — reopen Start slot
                    start_btn = page.locator(':is(:text-is("Start"), :text-is("Первый кадр"))').first
                    if start_btn.count():
                        start_btn.click(force=True, timeout=5000)
                        page.wait_for_timeout(1500)
                        upload_card3 = _find_upload_card(page)
                with page.expect_response(
                    lambda r: "uploadImage" in r.url and r.status == 200,
                    timeout=60000,
                ):
                    with page.expect_file_chooser(timeout=15000) as fc_info:
                        upload_card3.click(timeout=8000, force=True)
                    fc = fc_info.value
                    fc.set_files(str(unique_path))
                    log.info("attach_start_frame: file chooser set %s (retry)", fname)
                upload_done = True
            except Exception as e2:
                log.warning("attach_start_frame: retry after notice failed (%s)", e2)

    if not upload_done:
        # Last-resort: hidden-input fallback (works only if input[type=file]
        # уже в DOM — обычно после Notice acceptance).
        log.warning("attach_start_frame: trying hidden-input fallback")
        try:
            with page.expect_response(
                lambda r: "uploadImage" in r.url and r.status == 200,
                timeout=60000,
            ):
                page.locator('input[type="file"][accept*="image"]').first.set_input_files(str(unique_path))
        except Exception as e3:
            log.warning("attach_start_frame: hidden-input fallback also failed (%s)", e3)

    # 3) After upload: click the row in picker to attach to Start slot.
    # 2026-05-21: upload via file_chooser puts file in Library but does NOT
    # auto-attach to Start slot. Must click row manually.
    page.wait_for_timeout(1500)  # wait for picker to index uploaded file
    try:
        row = page.get_by_text(fname, exact=False).first
        if row.count() and row.is_visible():
            row.click(timeout=5000)
            log.info("attach_start_frame: clicked uploaded row %s in picker", fname)
            page.wait_for_timeout(800)
    except Exception as e:
        log.warning("attach_start_frame: row click after upload failed: %s", e)
    _close_pickers(page)
    page.wait_for_timeout(800)
    poll_deadline = time.time() + 15
    while time.time() < poll_deadline:
        if _verify_start_chip(page, fname):
            log.info("attach_start_frame: auto-attached after upload")
            return
        page.wait_for_timeout(800)

    # 4) Picker has been closed but no auto-attach. Reopen → click row manually.
    log.info("attach_start_frame: no auto-attach in 20s — reopen Start picker for row click")
    start_btn2 = page.locator(
        ':is(:text-is("Start"), :text-is("Первый кадр"))'
    ).first
    start_btn2.wait_for(state="visible", timeout=10000)
    start_btn2.click(timeout=8000)
    page.wait_for_timeout(800)

    # 2026-05-21: try Playwright locator first (more reliable than JS eval for new UI)
    try:
        row = page.get_by_text(fname, exact=True).first
        row.wait_for(state="visible", timeout=10000)
        row.click(timeout=5000)
        log.info("attach_start_frame: clicked row via Playwright locator")
        page.wait_for_timeout(400)
        # Click "Добавить в запрос" / "Add to prompt" if visible
        for add_text in ["Добавить в запрос", "Add to prompt"]:
            add_btn = page.locator(f'button:has-text("{add_text}")').first
            if add_btn.count() and add_btn.is_visible():
                add_btn.click(timeout=5000)
                log.info("attach_start_frame: clicked '%s'", add_text)
                break
    except Exception as pw_err:
        log.warning("attach_start_frame: Playwright locator failed (%s), trying JS", pw_err)
        _click_asset_in_picker(page, fname, timeout_ms=30000)

    log.info("attach_start_frame: row clicked manually")
    page.wait_for_timeout(800)
    _close_pickers(page)
    page.wait_for_timeout(800)
    if not _verify_start_chip(page, fname):
        # 2026-07-03: эвристика «placeholder gone = прикреплено» УДАЛЕНА — после
        # редизайна Flow placeholder'а нет вообще, и она молча пропускала пустой
        # слот (text-only генерации). Даём UI ещё 5с дорисовать chip и решаем строго.
        log.warning("attach_start_frame: chip не найден — финальная перепроверка через 5с")
        page.wait_for_timeout(5000)
        if not _verify_start_chip(page, fname):
            raise FlowError(
                "attach_start_frame: row clicked but Start slot empty (no chip img)"
            )
    log.info("attach_start_frame: chip verified in Start slot")


def _clear_start_chip(page: Page) -> None:
    """Если в Start slot есть chip — click cancel рядом до тех пор пока chip есть.

    Probed 30.04: chip = `image\\n<alt-text>\\nplay_circle\\ncancel` в prompt-bar.
    Flow заменяет filename на AI alt-text — поиск по sf_*.png НЕ сработает.
    Подход: пока "Start"/"Первый кадр" placeholder не visible — кликать cancel
    в prompt-bar. После каждого click placeholder возвращается → chip ушёл.
    """
    for attempt in range(3):
        try:
            info = page.evaluate(
                """() => {
                    const placeholders = [...document.querySelectorAll('div, span')]
                        .filter(e => {
                            const t = (e.innerText || '').trim();
                            return (t === 'Start' || t === 'Первый кадр')
                                && e.offsetParent !== null
                                && e.getBoundingClientRect().height < 60;
                        });
                    if (placeholders.length > 0) return {placeholder: true};
                    // Slot occupied — find cancel в prompt-bar (not in dialogs)
                    const inDlg = el => !!el.closest('[role="dialog"]');
                    const cancels = [...document.querySelectorAll('*')]
                        .filter(e => (e.innerText || '').trim() === 'cancel'
                                  && e.offsetParent !== null
                                  && !inDlg(e));
                    if (cancels.length === 0) return {placeholder: false, no_cancel: true};
                    // Pick first cancel — top-most by y
                    cancels.sort((a, b) => a.getBoundingClientRect().y - b.getBoundingClientRect().y);
                    const r = cancels[0].getBoundingClientRect();
                    return {
                        placeholder: false,
                        x: Math.round(r.x + r.width/2),
                        y: Math.round(r.y + r.height/2),
                        cancels_count: cancels.length,
                    };
                }"""
            )
            if not info or info.get("placeholder"):
                log.info("clear_start_chip: placeholder visible — slot empty")
                return
            if info.get("no_cancel"):
                log.warning("clear_start_chip: chip detected but no cancel button")
                return
            log.info("clear_start_chip attempt %d: click cancel @ (%d,%d)",
                     attempt+1, info["x"], info["y"])
            page.mouse.click(info["x"], info["y"])
            page.wait_for_timeout(500)
        except Exception as e:
            log.debug("clear_start_chip exception: %s", e)
            return


def _clear_image_ref_chip(page: Page) -> None:
    """Убирает СТАРЫЙ reference-чип в Image-mode prompt-bar перед attach нового cover.

    КРИТИЧНО (26.06): проект Flow переиспользуется между джобами (десятки генераций
    в одном project). _verify_image_ref детектит ЛЮБОЙ чип (не конкретный товар) →
    если от прошлой джобы остался reference-чип товара A, новая джоба товара B видит
    его как attached=True → cover B НЕ цепляется → B генерится по reference A = «не
    похож на свою карточку». Чистим перед каждым attach: клик cancel у reference-
    thumbnail в нижней prompt-bar зоне (top>vh*0.5, НЕ в диалоге), пока чип есть.
    Если чипа нет (первая джоба) — no-op.
    """
    for _ in range(4):
        try:
            info = page.evaluate(
                """() => {
                    const vh = window.innerHeight;
                    const inDlg = el => !!el.closest('[role="dialog"]');
                    const cancels = [...document.querySelectorAll('*')].filter(e => {
                        const t = (e.innerText || '').trim();
                        return (t === 'cancel' || t === 'close')
                            && e.offsetParent !== null && !inDlg(e)
                            && e.getBoundingClientRect().top > vh * 0.5;
                    });
                    if (cancels.length === 0) return {empty: true};
                    cancels.sort((a,b)=>a.getBoundingClientRect().y-b.getBoundingClientRect().y);
                    const r = cancels[0].getBoundingClientRect();
                    return {x: Math.round(r.x+r.width/2), y: Math.round(r.y+r.height/2),
                            n: cancels.length};
                }"""
            )
            if not info or info.get("empty"):
                return
            log.info("clear_image_ref_chip: убираю старый чип @ (%d,%d), осталось=%d",
                     info["x"], info["y"], info.get("n", 0))
            page.mouse.click(info["x"], info["y"])
            page.wait_for_timeout(400)
        except Exception as e:
            log.debug("clear_image_ref_chip: %s", e)
            return


def _attach_cover_newui(page: Page, cover_path: Path) -> bool:
    """Прикрепляет cover как reference в НОВОМ Agentic UI Flow (Google выкатил 2026-06).
    Порт рабочего механизма из flow-bot/flow_gen._attach_photo (validated 29.05).

    Старый путь (add_2 «Создать» → «Upload image» card → file_chooser) УСТАРЕЛ —
    этих кнопок в новом UI нет (probe 26.06: 0/489). Новый путь:
      1) «Добавить медиаконтент» (верхний тулбар) → picker «Загрузить» → file input
         set_files → uploadImage 200 → Escape (фото в библиотеке).
      2) add_2 (prompt +) → ДИАЛОГ библиотеки → выбрать фото по имени →
         «Добавить в запрос» → reference-чип создан. (НЕ add_2+hidden-upload — авто-gen.)
    Возвращает True если «Добавить в запрос» нажата (reference прицеплён).
    """
    fname = cover_path.name
    # 1. Add Media (верхний тулбар) — чистый upload в библиотеку без генерации.
    # Фикс 02.07: Google сменил кнопку на icon-only («add» + скрытая текст-метка) —
    # get_by_text резолвился в НЕВИДИМЫЙ span и вечно ждал visible (13 фейлов 01.07
    # 17:30+ и волна 02.07 12:41+, cover attach failed на обоих акках). Целимся в
    # саму КНОПКУ (она видима), текст ищем как substring внутри неё.
    add_media = page.locator(
        'button:has-text("Добавить медиаконтент"), '
        'button[aria-label*="Добавить медиаконтент"], '
        'button:has-text("Add Media"), button[aria-label*="Add Media"]'
    ).first
    try:
        add_media.wait_for(state="visible", timeout=10000)
    except PWTimeout:
        # legacy-путь: текстовая кнопка старого UI
        add_media = page.get_by_text("Добавить медиаконтент", exact=False).first
        try:
            add_media.wait_for(state="visible", timeout=5000)
        except PWTimeout:
            log.warning("newui attach: 'Добавить медиаконтент' not found")
            return False
    add_media.click(timeout=10000)
    page.wait_for_timeout(1200)
    # picker иногда показывает «Загрузить» до file input
    upload_btn = page.locator(
        'button:has-text("Upload image"), button:has-text("Загрузить изображение"), '
        '[role="dialog"] :text-is("Загрузить")'
    ).first
    if upload_btn.count() and upload_btn.is_visible():
        upload_btn.click(timeout=5000, force=True)
        page.wait_for_timeout(1000)
        try: _accept_rights_notice(page)
        except Exception: pass
    fi = page.locator('input[type="file"]').first
    if not fi.count():
        log.warning("newui attach: no file input after Add Media")
        page.keyboard.press("Escape")
        return False
    try:
        with page.expect_response(
            lambda r: "uploadImage" in r.url and r.status == 200, timeout=60000
        ):
            fi.set_input_files(str(cover_path))
        log.info("newui attach: %s uploaded (uploadImage 200)", fname)
    except PWTimeout:
        log.warning("newui attach: uploadImage not seen — fixed wait")
        fi.set_input_files(str(cover_path))
        page.wait_for_timeout(5000)
    page.wait_for_timeout(2500)
    try: _accept_rights_notice(page)
    except Exception: pass
    page.keyboard.press("Escape")
    page.wait_for_timeout(800)

    # 2. Прицепить к промпту: add_2 → диалог библиотеки → выбрать фото → «Добавить в запрос»
    add2 = page.locator('button').filter(has_text="add_2").first
    if not add2.count():
        log.warning("newui attach: add_2 (prompt +) not found")
        return False
    add2.click(force=True)
    try:
        page.locator('[role="dialog"]').first.wait_for(state="visible", timeout=8000)
    except PWTimeout:
        pass
    page.wait_for_timeout(1500)
    if "/edit/" in page.url:
        log.warning("newui attach: add_2 ушёл в /edit/ — abort")
        try: _back_to_grid(page)
        except Exception: pass
        return False
    add_req = page.locator(
        'button:has-text("Добавить в запрос"), button:has-text("Add to prompt")'
    ).first
    # newest upload обычно уже выбран → кнопка активна; иначе кликнуть превью фото по имени
    if not (add_req.count() and add_req.is_visible() and add_req.is_enabled()):
        page.evaluate(
            """(fname) => {
                const dlg = document.querySelector('[role="dialog"]');
                if (!dlg) return false;
                const nodes = Array.from(dlg.querySelectorAll('*')).filter(
                    e => e.children.length === 0 && (e.innerText || '').trim() === fname);
                for (const n of nodes) {
                    let row = n;
                    for (let i = 0; i < 5 && row; i++) {
                        const img = row.querySelector && row.querySelector('img');
                        if (img) { img.click(); return true; }
                        row = row.parentElement;
                    }
                }
                return false;
            }""",
            fname,
        )
        page.wait_for_timeout(800)
    if add_req.count() and add_req.is_visible() and add_req.is_enabled():
        add_req.click(force=True)
        page.wait_for_timeout(1500)
        log.info("newui attach: %s → «Добавить в запрос» OK", fname)
        return True
    log.warning("newui attach: «Добавить в запрос» недоступна для %s", fname)
    page.keyboard.press("Escape")
    return False


def _verify_start_chip(page: Page, fname: str) -> bool:
    """True если в prompt-bar Start slot есть chip (image attached).

    NB 30.04: Flow заменяет filename на AI-сгенерированный alt-text в chip
    label (e.g. "GPS tracking display retail store" вместо sf_*.png).
    Раньше: искали fname в body.innerText — fail.
    Сейчас: проверяем что Start placeholder текст БОЛЬШЕ НЕ visible
    (когда slot занят, "Start"/"Первый кадр" исчезает; вместо — chip).
    Также: ищем "cancel" button (chip remove) рядом с Start area.
    """
    try:
        result = page.evaluate(
            """(fname) => {
                // 2026-07-03: редизайн Flow убрал placeholder "Start"/"Первый кадр"
                // (слот подписан "Последний кадр"), из-за чего старая эвристика
                // «placeholder исчез + где-то есть cancel» проходила ВСЕГДА, даже с
                // пустым слотом → text-only генерация. Теперь ПОЗИТИВНАЯ проверка:
                // прикреплённый chip = <img src*="media.getMediaUrlRedirect"> в
                // нижней prompt-bar зоне экрана (см. дамп 20260703_154957).
                const vh = window.innerHeight;
                const chips = [...document.querySelectorAll(
                        'img[src*="media.getMediaUrlRedirect"], img[src^="blob:"]')]
                    .filter(e => e.offsetParent !== null)
                    .filter(e => !e.closest('[role="dialog"]'))
                    .filter(e => {
                        const r = e.getBoundingClientRect();
                        return r.top > vh * 0.55 && r.height > 10 && r.height < 140;
                    });
                if (chips.length > 0)
                    return {ok: true, by: 'chip_img', chips: chips.length};
                // Старый UI (если вернут): placeholder виден → слот точно пуст
                const placeholders = [...document.querySelectorAll('div, span')]
                    .filter(e => {
                        const t = (e.innerText || '').trim();
                        return (t === 'Start' || t === 'Первый кадр')
                            && e.offsetParent !== null
                            && e.getBoundingClientRect().height < 60;
                    });
                return {ok: false,
                        by: placeholders.length ? 'placeholder_visible' : 'no_chip_img'};
            }""",
            fname,
        )
        log.info("verify_start_chip: %s", result)
        return bool(result and result.get("ok"))
    except Exception as e:
        log.debug("verify_start_chip eval failed: %s", e)
    return False


def _verify_image_ref(page: Page) -> bool:
    """True если в Image-mode prompt-bar реально прицеплён reference-чип (товар).
    Надёжнее body-text: чип = маленький media-thumbnail в нижней prompt-bar зоне
    + рядом cancel/close (remove control). uploadImage 200 ≠ прицеплен чипом."""
    try:
        r = page.evaluate(
            """() => {
                const vh = window.innerHeight;
                // remove-control чипа (material icon как текст)
                const cancels = [...document.querySelectorAll('*')].filter(e => {
                    const t = (e.innerText || '').trim();
                    return (t === 'cancel' || t === 'close')
                        && e.offsetParent !== null
                        && e.getBoundingClientRect().top > vh * 0.5;
                });
                // маленький reference-thumbnail внизу (prompt bar)
                const thumbs = [...document.querySelectorAll('img')].filter(i => {
                    const b = i.getBoundingClientRect();
                    return i.offsetParent !== null
                        && b.width >= 20 && b.width <= 150
                        && b.height >= 20 && b.height <= 150
                        && b.top > vh * 0.5;
                });
                return {cancels: cancels.length, thumbs: thumbs.length};
            }"""
        )
        log.info("verify_image_ref: %s", r)
        return bool(r and (r.get("thumbs", 0) > 0 or r.get("cancels", 0) > 0))
    except Exception as e:
        log.debug("verify_image_ref eval failed: %s", e)
        return False


def _force_attach_ref(page: Page, fname: str) -> None:
    """Дожать прикрепление reference к промпту: клик загруженной строки в библиотеке
    + 'Добавить в запрос' (как в attach_start_frame). Если диалог уже закрыт — no-op."""
    try:
        row = page.get_by_text(fname, exact=False).first
        if row.count() and row.is_visible():
            row.click(timeout=4000)
            page.wait_for_timeout(500)
        for t in ("Добавить в запрос", "Add to prompt"):
            b = page.locator(f'button:has-text("{t}")').first
            if b.count() and b.is_visible() and b.is_enabled():
                b.click(force=True, timeout=4000)
                page.wait_for_timeout(800)
                log.info("force_attach_ref: clicked '%s'", t)
                return
    except Exception as e:
        log.warning("force_attach_ref failed: %s", str(e)[:100])


def _ensure_input_mode_frames(page: Page) -> None:
    """Переключает input mode на Video + Frames sub-tab (image-to-video).

    Pro UI 2026-05-07: иерархия changed.
    OLD (до 06.05): top tabs = Изображение | Видео | Кадры | Образцы.
                    "Кадры" — отдельный top tab, slot "Первый кадр".
    NEW (с 07.05): top tabs = Image | Video. После Video — sub-tabs
                   Frames | Ingredients. После Frames — slots Start | End.
                   Locale changed RU→EN.

    Detection: slot "Start" (или legacy "Первый кадр") уже visible → no-op.
    Иначе открыть pill, кликнуть Video tab, потом Frames sub-tab.
    """
    pk = page.locator(':text-is("Первый кадр"), :text-is("Start")').first
    if pk.count() and pk.is_visible():
        log.info("ensure_input_mode_frames: already in Frames mode")
        return
    log.info("ensure_input_mode_frames: switching to Video + Frames mode")
    # Open output settings pill (button with crop_X_X icon — locale-independent)
    pill = page.locator('button:has-text("crop_")').first
    if pill.count() == 0:
        # Last-resort fallback for legacy UI: text-based
        pill = page.locator('button:has-text("Видео"), button:has-text("Video"), button:has-text("Veo")').last
    pill.click(force=True, timeout=5000)
    page.wait_for_timeout(400)
    menu = page.locator('[role="menu"][data-state="open"]').first
    if menu.count() == 0:
        log.warning("ensure_input_mode_frames: pill popover did not open")
        page.keyboard.press("Escape")
        return
    # Click Video top tab (id-stable)
    try:
        v = menu.locator('button[role="tab"][id$="-trigger-VIDEO"]').first
        if v.count() and v.get_attribute("aria-selected") != "true":
            v.click(force=True, timeout=3000)
            page.wait_for_timeout(200)
    except Exception as e:
        log.warning("ensure_input_mode_frames: Video tab click: %s", e)
    # Click Frames sub-tab (id-stable, EN/RU agnostic). Legacy fallback по тексту.
    fr = menu.locator('button[role="tab"][id$="-trigger-VIDEO_FRAMES"]').first
    if fr.count() == 0:
        fr = page.locator(
            '[role="tab"]:has-text("Кадры"), [role="tab"]:has-text("Frames"), '
            'button:has-text("Кадры"), button:has-text("Frames")'
        ).first
    fr.wait_for(state="visible", timeout=5000)
    fr.click(timeout=5000)
    page.wait_for_timeout(400)
    # Close popover
    page.keyboard.press("Escape")
    page.wait_for_timeout(300)
    # Verify slot is visible (Start / Первый кадр / End-pair handle)
    verify = page.locator(':text-is("Start"), :text-is("Первый кадр")').first
    verify.wait_for(state="visible", timeout=8000)
    log.info("ensure_input_mode_frames: confirmed — Start slot visible")


@debug_step("type_prompt")
def _type_prompt(page: Page, text: str) -> None:
    text = text.replace("\n", " ").strip()
    if not text:
        raise FlowError("empty prompt")
    editor = page.locator('[role="textbox"][contenteditable="true"]').first
    editor.click()
    page.wait_for_timeout(150)
    page.keyboard.press("Control+a")
    page.wait_for_timeout(80)
    page.keyboard.press("Delete")
    page.wait_for_timeout(80)
    # Slate.js editor: посимвольный type() слишком медленный (>30 сек на 3K chars
    # → таймаут). Используем page.keyboard.insert_text — пишет всё за один call
    # с правильными input events (Slate.js это глотает).
    editor.click()  # ensure focus
    page.wait_for_timeout(80)
    if len(text) > 500:
        page.keyboard.insert_text(text)
        page.wait_for_timeout(300)
    else:
        editor.type(text, delay=8)
    page.wait_for_timeout(200)


def _image_model_limit_hit(page: Page) -> bool:
    """True если на странице висит тост дневного лимита модели (Nano Banana Pro)
    или нехватки ИИ-бонусов — Flow в этом случае советует «другую модель».
    detect_failure_toast этот тип не классифицирует → ловим по тексту body."""
    try:
        txt = page.inner_text("body", timeout=2000).lower()
    except Exception:
        return False
    pats = ("дневного лимита", "достигли дневного", "daily limit",
            "недостаточно ии-бонус", "попробуйте использовать другую модель",
            "try using another model", "try a different model")
    return any(p in txt for p in pats)


@debug_step("close_pickers")
def _close_pickers(page: Page) -> None:
    """Закрывает все открытые picker'ы / dialogs / Add Media overlays. Делать
    перед submit — иначе picker overlay перекрывает arrow_forward кнопку и click
    идёт в пустоту."""
    for _ in range(3):
        # Asset picker check
        if page.locator('input[placeholder="Search for Assets"]').count() == 0 and \
           page.locator('text="No results found"').count() == 0:
            break
        page.keyboard.press("Escape")
        page.wait_for_timeout(300)
    # NB 30.04: НЕ кликать на mouse coord — на Pro UI в той зоне может оказаться
    # asset thumbnail из Library grid → navigate to /edit/UUID и ломает flow.
    # Escape достаточно для close picker.


def _credits_insufficient(page: Page) -> bool:
    """True если Flow показывает «недостаточно бонусов ИИ» (кредиты акка кончились).

    Детект (validated 21.06.2026): в композере одна info-иконка `i.google-symbols`
    с текстом "info"; при нехватке кредитов её tooltip содержит «недостаточно бонус…».
    Читаем tooltip через hover. Fail-safe: любая ошибка детекта → False (не блокируем
    генерацию, в худшем случае старое поведение — таймаут)."""
    try:
        icon = page.locator('i.google-symbols:text-is("info")').last
        if icon.count() == 0:
            return False
        icon.hover(timeout=2500)
        page.wait_for_timeout(700)
        tips = page.locator('[role="tooltip"]')
        for k in range(tips.count()):
            try:
                txt = (tips.nth(k).inner_text() or "").lower()
            except Exception:
                continue
            if ("недостаточно бонус" in txt or "insufficient" in txt
                    or ("получить дополнительные" in txt and "бонус" in txt)):
                log.warning("credits check: НЕДОСТАТОЧНО ИИ-бонусов (tooltip: %s)", txt[:80])
                return True
    except Exception as e:
        log.info("credits check skipped (%s)", str(e)[:80])
    return False


@debug_step("submit")
def _submit(page: Page) -> None:
    """Submit prompt. Сначала пробуем X11 keyboard Ctrl+Enter (Flow editor accepts
    как submit) — самый надёжный путь. Fallback: arrow_forward button click через xdo.

    09.05.2026: bbox click промахивался из-за Pro UI animation (textarea expand
    после type_prompt сдвигает submit button). Ctrl+Enter в editor focus = submit
    без зависимости от координат.
    """
    _close_pickers(page)
    page.wait_for_timeout(300)

    # Re-focus editor (на случай если close_pickers сбросил focus)
    try:
        editor = page.locator('[role="textbox"][contenteditable="true"]').first
        if editor.count() and editor.is_visible():
            editor.click()
            page.wait_for_timeout(150)
    except Exception:
        pass

    # Strategy 0: CDP keyboard Ctrl+Enter (works through SSH tunnel, no X11 needed)
    try:
        page.keyboard.down("Control")
        page.keyboard.press("Enter")
        page.keyboard.up("Control")
        page.wait_for_timeout(500)
        log.info("submit: CDP Ctrl+Enter sent")
        page.keyboard.press("Enter")
        page.wait_for_timeout(500)
        return
    except Exception as e:
        log.warning("submit CDP keyboard failed (%s) — fallback to xdotool", str(e)[:100])

    # Strategy 1: X11 Ctrl+Enter через xdotool — hardware keyboard event, focus в editor
    if os.getenv("FLOW_SUBMIT_VIA_KEYBOARD", "1") == "1":
        try:
            import subprocess as _sp
            env = {**os.environ, "DISPLAY": os.getenv("FLOW_DISPLAY", ":99")}
            _sp.run(["xdotool", "key", "ctrl+Return"], env=env,
                     capture_output=True, timeout=5)
            page.wait_for_timeout(500)
            log.info("submit: xdotool ctrl+Return sent")
            _sp.run(["xdotool", "key", "Return"], env=env,
                     capture_output=True, timeout=5)
            page.wait_for_timeout(500)
            return
        except Exception as e:
            log.warning("submit keyboard failed (%s) — fallback to button click", str(e)[:100])

    # Strategy 2 (fallback): найти arrow_forward button и xdo_click
    candidates = page.locator('button:has-text("arrow_forward")')
    n = candidates.count()
    if n == 0:
        raise FlowError("submit: no arrow_forward button found")
    target = None
    for i in range(n):
        b = candidates.nth(i)
        try:
            box = b.bounding_box()
            if box and box["y"] > 400:
                target = b
                break
        except Exception:
            continue
    if not target:
        target = candidates.first
    xdo_click(page, target, hover_ms_min=300, hover_ms_max=800, timeout_ms=10000)
    page.wait_for_timeout(500)


@debug_step("wait_generation")
def _wait_generation(page: Page, baseline: int, timeout_sec: int = 600,
                     project_id: str | None = None) -> Locator:
    """Ждёт пока render завершится (новое thumbnail + НЕТ placeholder с %).

    В Pro UI Frames mode submit открывает edit-view одиночного видео сразу
    с placeholder показывающим '25%' / '50%' / '100%'. _wait_generation должен
    ждать ИСЧЕЗНОВЕНИЯ progress %, иначе download стартует на ещё не finished
    видео → download dropdown disabled → timeout.
    """
    import re
    pre_toast, _ = detect_failure_toast(page)

    # 2026-06-20: per-tile generation error detection. Flow Veo иногда выдаёт на
    # плитке "Ошибка. Генерация занимает больше времени, чем обычно. Повторите" +
    # кнопку "Сгенерировать повторно" — это НЕ toast, старый код его не видел и
    # висел весь timeout_sec (5/12 таймаутов 20.06 = это, ~280с впустую + кредиты).
    # Считаем baseline-relative (чтобы не ловить СТАРЫЕ error-плитки в гриде):
    # если появилась НОВАЯ ошибка во время ожидания → ранний fast-fail. Сообщение
    # содержит "generation timeout" → orchestrator трактует как recoverable timeout
    # (do_relogin=False) и сразу ретраит (Veo-ошибки транзиентные → повтор проходит).
    def _err_tiles(p):
        try:
            return p.evaluate("""() => {
                const b = document.body.innerText || '';
                return (b.match(/Сгенерировать повторно/g) || []).length
                     + (b.match(/занимает больше времени/g) || []).length;
            }""") or 0
        except Exception:
            return 0
    pre_err = _err_tiles(page)

    deadline = time.time() + timeout_sec
    progress_re = re.compile(r"\b(\d{1,3})%\b")
    while time.time() < deadline:
        time.sleep(10)
        # Check toast first (rate-limit / unusual activity / generation error)
        toast, kind = detect_failure_toast(page)
        if toast and toast != pre_toast:
            if kind == "rate":
                log.warning("rate-limited: %s", toast[:120])
                raise FlowError(f"rate_limit: {toast}")
            if project_id:
                flow_projects.mark_flagged(project_id, toast)
            raise FlowError(f"Flow generation failed: {toast}")

        # Per-tile generation error (НЕ toast): новая "Ошибка ... Повторите" плитка
        # появилась во время ожидания → текущая генерация заэрроррена. Fast-fail для
        # немедленного retry вместо ожидания полного timeout_sec.
        if _err_tiles(page) > pre_err:
            log.warning("Flow per-tile generation ERROR (Ошибка/Повторите) detected — "
                        "fast-fail для retry (вместо %ss ожидания)", timeout_sec)
            raise FlowError("generation timeout (Flow tile error: Ошибка/Повторите)")

        # Strong "render done" signal: URL switched to /edit/<media-id>.
        # Submit на готовом видео auto-открывает edit-view с готовым video player.
        # В edit-view нет progress %, но есть playable video element с src.
        cur_url = page.url
        in_edit_view = "/edit/" in cur_url

        # Check render progress — Pro UI показывает "XX%" в edit-view placeholder
        # ПОКА видео рендерится. После завершения % исчезает.
        try:
            body = page.evaluate("() => document.body.innerText") or ""
        except Exception:
            body = ""
        progress_matches = progress_re.findall(body)
        # Filter false positives (credits %, sale %, sale tags 50%, etc).
        # В edit-view рендер-progress обычно ровно одно XX% число посреди body.
        progress_vals = [int(p) for p in progress_matches if 1 <= int(p) <= 99]
        if progress_vals and not in_edit_view:
            log.info("render in progress (grid mode): %s%%", progress_vals[0])
            continue
        # В edit-view: progress mid-render → продолжаем ждать
        if progress_vals and in_edit_view:
            # Но только если это РЕАЛЬНО render progress, не sale tag.
            # Если в body есть слово "Скачать"/"Download" — render завершён,
            # progress % это sale tag/credit и т.д.
            if "Скачать" in body or "Download" in body or "Upscale" in body or "Upscaled" in body:
                log.info("edit-view: progress %% detected but Download visible → render done")
            else:
                log.info("render in progress (edit-view): %s%%", progress_vals[0])
                continue

        # Strong signal #1: edit-view URL + body has Download/Скачать/Upscale.
        if in_edit_view and (
            "Скачать" in body or "Download" in body
            or "Upscale" in body or "Upscaled" in body
        ):
            log.info("render done — /edit/ + download UI visible, URL=%s", cur_url[:100])
            return page.locator('video').first

        # Strong signal #2: video element с реальным src (не blank).
        try:
            has_real_video = page.evaluate("""
                () => {
                    const vids = Array.from(document.querySelectorAll('video'));
                    return vids.some(v => {
                        const src = v.currentSrc || v.src || '';
                        return src.startsWith('http') || src.startsWith('blob:');
                    });
                }
            """)
        except Exception:
            has_real_video = False
        if has_real_video and in_edit_view:
            log.info("render done — playable video src detected in edit-view")
            return page.locator('video').first

        # Fallback (grid mode): новый thumbnail появился
        try:
            current = page.locator('video, [data-test-id*="generation"]').count()
        except Exception:
            current = baseline
        if current > baseline:
            log.info("new thumbnail detected (%d → %d), no progress %%", baseline, current)
            return page.locator('video, [data-test-id*="generation"]').first

    raise FlowError(f"generation timeout {timeout_sec}s")


def _api_get_media_name(page: Page) -> str | None:
    """Извлечь base media name из <video src=...media.getMediaUrlRedirect?name=...>"""
    try:
        media_url = page.evaluate("""() => {
            const v = document.querySelector('video');
            if (!v) return null;
            return v.currentSrc || v.src || '';
        }""")
    except Exception:
        return None
    if not media_url or "media.getMediaUrlRedirect" not in media_url:
        return None
    from urllib.parse import urlparse, parse_qs
    qs = parse_qs(urlparse(media_url).query)
    name = qs.get("name", [None])[0]
    if not name:
        return None
    return name.replace("_upsampled", "")


def _api_fetch_media(page: Page, name: str, out_path: Path, label: str = "") -> Path | None:
    """GET media через trpc → save в out_path. Returns Path или None."""
    from urllib.parse import urlencode
    url = f"https://labs.google/fx/api/trpc/media.getMediaUrlRedirect?{urlencode({'name': name})}"
    try:
        resp = page.context.request.get(url, max_redirects=5, timeout=60000)
    except Exception as e:
        log.warning("api_fetch %s failed: %s", label, str(e)[:120])
        return None
    if resp.status != 200:
        log.info("api_fetch %s: status %d (not ready)", label, resp.status)
        return None
    content = resp.body()
    if not content or len(content) < 100_000:
        log.warning("api_fetch %s: tiny body %d bytes — skip", label, len(content) if content else 0)
        return None
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(content)
    log.info("api_fetch %s ✓ → %s (%d bytes)", label, out_path, len(content))
    return out_path


def _api_download_video(page: Page, out_path: Path) -> Path | None:
    """Download через trpc API. Sync attempt only — caller polls для upscale-await.

    Returns Path on success, None if API path не работает.
    """
    try:
        base_name = _api_get_media_name(page)
        if not base_name:
            log.info("api_download: no media name in URL, fallback to UI")
            return None
        target_quality = os.getenv("FLOW_VIDEO_QUALITY", config.FLOW_VIDEO_QUALITY)

        # 1080p_upsampled (если target 1080p)
        if target_quality.startswith("1080"):
            res = _api_fetch_media(page, f"{base_name}_upsampled", out_path, "1080p")
            if res is not None:
                return res
        # 720p native
        res = _api_fetch_media(page, base_name, out_path, "720p")
        if res is not None:
            return res
        return None
    except Exception as e:
        log.warning("api_download exception: %s", str(e)[:200])
        return None


@debug_step("download_video")
def _download_video(page: Page, out_path: Path, ctx: BrowserContext) -> Path:
    """Click first thumb → Download → выбрать качество.

    Pro UI dropdown options (probe 03.05.2026):
        270p  · Animated GIF
        720p  · Original Size       — native (instant DL)
        1080p · Upscaled            — ready (instant DL) ← готов
        1080p · Upscale             — НЕ готов, click → backend trigger upscale
        4K    · Upscaled · 50 credits

    Sub-label "Upscaled" = уже сделан (download мгновенно). Если sub != Upscaled,
    click 1080p триггерит async backend upscale (~3-10 мин). После завершения
    label меняется на "Upscaled". Стратегия: если target ready — качаем; если
    нет — триггерим upscale, polling label каждые 30s до FLOW_UPSCALE_WAIT_SEC
    (default 720s = 12 мин), затем download. На таймаут — fallback 720p.

    FLOW_VIDEO_QUALITY=720p принудительно качает native (быстрее, без upscale).
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # В grid mode (/project/PID без /edit/) надо click thumbnail. На /edit/ player готов.
    if "/edit/" not in page.url:
        # Selector ТОЛЬКО для video thumbnails (a[href*=/edit/] содержит img alt="Значок
        # видео" — Pro UI ставит этот alt только для video media). Без фильтра first
        # может попасть на изображение из той же gallery (тоже a[href*=/edit/]).
        video_thumb = page.locator(
            'a[href*="/edit/"]:has(img[alt="Значок видео"]), '
            'a[href*="/edit/"]:has(img[alt="Video icon"]), '
            'a[href*="/edit/"]:has(video)'
        ).first
        if video_thumb.count() == 0:
            video_thumb = page.locator('a[href*="/edit/"], video, button:has(video)').first
        try:
            video_thumb.click(force=True, timeout=10000)
        except Exception:
            try:
                xdo_click(page, video_thumb, timeout_ms=10000)
            except Exception as e:
                log.warning("video thumb click failed: %s", e)
        try:
            page.wait_for_url("**/edit/**", timeout=10000)
        except Exception:
            log.warning("did not navigate to /edit/ after thumb click; URL=%s", page.url)
        page.wait_for_timeout(2000)

    # На /edit/ — дождаться завершения render: Download button + video element
    # с playable src. Pro UI показывает "XX%" placeholder пока render идёт.
    # _wait_generation мог завершиться по thumbnail-count fallback ещё до фактической
    # готовности — здесь добиваемся реальной готовности перед download.
    edit_ready_deadline = time.time() + int(os.getenv("FLOW_EDIT_READY_SEC", "300"))
    while time.time() < edit_ready_deadline:
        try:
            ready = page.evaluate("""() => {
                const body = document.body.innerText || '';
                if (!/Скачать|Download/i.test(body)) return false;
                const vids = Array.from(document.querySelectorAll('video'));
                return vids.some(v => (v.currentSrc || v.src || '').startsWith('http'));
            }""")
        except Exception:
            ready = False
        if ready:
            log.info("edit-view: video render finalized, Download button visible")
            break
        page.wait_for_timeout(5000)
    else:
        log.warning("edit-view: timeout waiting for render finalization (Download/video src)")

    # Path A — direct trpc API. Полностью обходит UI dropdown (который иногда
    # отдаёт пустой list options для свежих видео). Логика:
    #  - target=1080p → poll _upsampled до FLOW_UPSCALE_WAIT_SEC. Если готов → save.
    #    Если timeout → fallback 720p (native, всегда ready).
    #  - target=720p → сразу 720p (native).
    if not os.getenv("FLOW_DOWNLOAD_API_DISABLED"):
        target_q = os.getenv("FLOW_VIDEO_QUALITY", config.FLOW_VIDEO_QUALITY)
        base_name = _api_get_media_name(page)
        if base_name:
            if target_q.startswith("1080"):
                # Trigger upscale через UI (Flow требует click чтобы запустить upscale job).
                # Если кнопка disabled — просто polling без trigger (на акках где upscale auto).
                try:
                    dl_btn = page.locator(
                        'button:has-text("Download"), button:has-text("Скачать"), '
                        'button[aria-label*="Download" i], button[aria-label*="Скачать"]'
                    ).first
                    if dl_btn.count():
                        try: dl_btn.click(force=True, timeout=4000)
                        except Exception: xdo_click(page, dl_btn, timeout_ms=4000)
                        page.wait_for_timeout(1500)
                        opt_1080 = page.locator(
                            '[role="menuitem"]:has-text("1080p"), button:has-text("1080p")'
                        ).first
                        if opt_1080.count():
                            try: opt_1080.click(force=True, timeout=3000)
                            except Exception: xdo_click(page, opt_1080, timeout_ms=3000)
                            page.wait_for_timeout(1500)
                            page.keyboard.press("Escape")
                            log.info("upscale UI trigger sent for %s", base_name)
                except Exception as e:
                    log.info("upscale UI trigger skipped: %s", str(e)[:100])

                # Poll _upsampled
                upscale_wait_max = int(os.getenv("FLOW_UPSCALE_WAIT_SEC", "720"))
                poll_deadline = time.time() + upscale_wait_max
                first_check = True
                while time.time() < poll_deadline:
                    if not first_check:
                        time.sleep(20)
                    first_check = False
                    res = _api_fetch_media(page, f"{base_name}_upsampled", out_path, "1080p")
                    if res is not None:
                        log.info("download_video: 1080p_upsampled ready — %d bytes", res.stat().st_size)
                        return res
                log.warning("download_video: 1080p upscale timeout %ds — fallback 720p",
                            upscale_wait_max)

            # 720p native (либо target 720p, либо fallback после upscale timeout)
            res = _api_fetch_media(page, base_name, out_path, "720p")
            if res is not None:
                log.info("download_video: 720p native — %d bytes", res.stat().st_size)
                return res

        log.info("download_video: API path failed entirely — falling back to UI dropdown")

    target_quality = os.getenv("FLOW_VIDEO_QUALITY", config.FLOW_VIDEO_QUALITY)
    upscale_wait = int(os.getenv("FLOW_UPSCALE_WAIT_SEC", "720"))
    dl_timeout_ms = int(os.getenv("FLOW_DOWNLOAD_EVT_MS", "60000"))  # 1 мин per ready attempt
    trigger_settle_ms = int(os.getenv("FLOW_UPSCALE_TRIGGER_MS", "10000"))

    def open_dropdown() -> None:
        btn = page.locator(
            'button:has-text("Download"), button:has-text("Скачать"), '
            'button[aria-label*="Download" i], button[aria-label*="Скачать"]'
        ).first
        xdo_click(page, btn, timeout_ms=8000)
        for _ in range(24):
            page.wait_for_timeout(250)
            if page.locator(
                '[role="menuitem"]:has-text("720p"), [role="menuitem"]:has-text("1080p"), '
                'button:has-text("720p"), button:has-text("1080p")'
            ).count() > 0:
                break

    def get_options() -> list[dict]:
        return page.evaluate("""() => {
            const els = Array.from(document.querySelectorAll('[role="menuitem"], [role="option"], button'))
                .filter(e => e.offsetParent !== null);
            return els
                .filter(e => /(\\d{3,4}p|original|2k|4k)/i.test(e.innerText))
                .map(e => {
                    const lines = (e.innerText || '').split('\\n').map(s => s.trim()).filter(Boolean);
                    return {full: e.innerText.trim(), label: lines[0] || '', sub: lines[1] || ''};
                });
        }""")

    def find_option_locator(label_prefix: str):
        # Точный селектор на role=menuitem с label в первой строке. Material UI
        # обычно вешает role=menuitem на DIV внутри popover; fallback — button.
        sel = (
            f'[role="menuitem"]:has-text("{label_prefix}"), '
            f'[role="option"]:has-text("{label_prefix}"), '
            f'button:has-text("{label_prefix}")'
        )
        loc = page.locator(sel)
        if loc.count() == 0:
            return None
        # Берём первую видимую с label, начинающимся с prefix.
        n = min(loc.count(), 30)
        for i in range(n):
            try:
                el = loc.nth(i)
                if not el.is_visible():
                    continue
                t = el.inner_text(timeout=300).strip().split("\n")[0].strip()
                if t.startswith(label_prefix):
                    return el
            except Exception:
                continue
        return None

    def try_download(label_prefix: str, fallbacks: tuple[str, ...], timeout_ms: int) -> str | None:
        """Click option и ждать download event. Returns label если успех, иначе None.
        Если 1080p ещё не upscaled — Flow click отправит request на upscale но не
        вернёт download → expect_download таймаутит → возвращаем None для polling."""
        for q in (label_prefix, *fallbacks):
            opt = find_option_locator(q)
            if not opt:
                continue
            try:
                with page.expect_download(timeout=timeout_ms) as dl_info:
                    xdo_click(page, opt, timeout_ms=6000)
                dl_info.value.save_as(str(out_path))
                return q
            except Exception as e:
                log.info("try_download(%s) timeout/fail: %s", q, str(e)[:120])
                # Закрываем dropdown перед следующей попыткой
                try: page.keyboard.press("Escape")
                except Exception: pass
                page.wait_for_timeout(800)
                # Если есть fallback и dropdown не готов — переоткрываем
                try: open_dropdown()
                except Exception: return None
        return None

    chosen = None
    if target_quality == "720p":
        open_dropdown()
        chosen = try_download("720p", ("480p", "360p", "270p"), dl_timeout_ms)
    else:
        target_label = "1080p" if target_quality.startswith("1080") else target_quality
        # Optimistic try: click target, ждём 60s download. Если ready — скачается;
        # если upscale ещё в очереди — timeout, идём в polling loop.
        open_dropdown()
        log.info("download dropdown opts: %s", get_options())
        chosen = try_download(target_label, (), dl_timeout_ms)

        if not chosen:
            log.info("target %s not ready — triggering upscale and polling up to %ds",
                     target_label, upscale_wait)
            page.wait_for_timeout(trigger_settle_ms)
            deadline = time.time() + upscale_wait
            while time.time() < deadline and not chosen:
                time.sleep(30)
                try:
                    open_dropdown()
                except Exception as e:
                    log.warning("poll open_dropdown: %s", e)
                    continue
                chosen = try_download(target_label, (), dl_timeout_ms)
                if not chosen:
                    log.info("poll: still not ready (waited %ds)", int(time.time() - (deadline - upscale_wait)))
                    try: page.keyboard.press("Escape")
                    except Exception: pass

            if not chosen:
                log.warning("upscale wait %ds exceeded — fallback to 720p", upscale_wait)
                try: page.keyboard.press("Escape")
                except Exception: pass
                page.wait_for_timeout(800)
                open_dropdown()
                fb = try_download("720p", ("480p", "360p"), dl_timeout_ms)
                chosen = f"fallback720:{fb}" if fb else None

    if not chosen:
        raise FlowError("download failed: no quality option produced a download event")

    log.info("downloaded quality=%s → %s (%d bytes)",
             chosen, out_path, out_path.stat().st_size)
    return out_path


@debug_step("download_image")
def _download_image(page: Page, out_path: Path) -> Path:
    """Сохраняет последнее сгенерированное image. Path A — trpc API
    (media.getMediaUrlRedirect — same endpoint as video) полностью обходит UI
    dropdown clicks. Fallback на UI dropdown если API не работает."""
    out_path.parent.mkdir(parents=True, exist_ok=True)

    # На /project/ grid: открываем первое image thumbnail в /edit/ view, чтобы
    # получить media URL через DOM. На /edit/ — уже готов.
    if "/edit/" not in page.url:
        thumb = page.locator(
            'a[href*="/edit/"]:has(img[alt="Generated image"]), '
            'a[href*="/edit/"]:has(img[alt="Сгенерированное изображение"])'
        ).first
        if thumb.count() == 0:
            thumb = page.locator(
                'img[alt="Generated image"], img[alt="Сгенерированное изображение"]'
            ).first
        try:
            thumb.click(force=True, timeout=10000)
        except Exception:
            try:
                xdo_click(page, thumb, timeout_ms=10000)
            except Exception as e:
                log.warning("image thumb click failed: %s", e)
        try:
            page.wait_for_url("**/edit/**", timeout=10000)
        except Exception:
            log.warning("did not navigate to /edit/ after image thumb click")
        page.wait_for_timeout(2000)

    # Path A — API download. Image media-name берём из <img src> (media.getMediaUrlRedirect URL)
    # или из page <link rel> или из embedded JSON.
    if not os.getenv("FLOW_DOWNLOAD_API_DISABLED"):
        try:
            media_name = page.evaluate(r"""() => {
                const imgs = Array.from(document.querySelectorAll('img'));
                for (const img of imgs) {
                    const s = img.currentSrc || img.src || '';
                    const m = s.match(/[?&]name=([^&]+)/);
                    if (m && /Generated image|Сгенерированное/i.test(img.alt || '')) {
                        return decodeURIComponent(m[1]).replace(/_thumbnail$/, '');
                    }
                }
                // Fallback — iterate all imgs and pick first big one with name=
                for (const img of imgs) {
                    const s = img.currentSrc || img.src || '';
                    const m = s.match(/[?&]name=([^&]+)/);
                    if (m && img.naturalWidth > 200) {
                        return decodeURIComponent(m[1]).replace(/_thumbnail$/, '');
                    }
                }
                return null;
            }""")
            if media_name:
                from urllib.parse import urlencode
                url = f"https://labs.google/fx/api/trpc/media.getMediaUrlRedirect?{urlencode({'name': media_name})}"
                resp = page.context.request.get(url, max_redirects=5, timeout=60000)
                if resp.status == 200:
                    content = resp.body()
                    if content and len(content) > 5000:
                        out_path.write_bytes(content)
                        log.info("api_download_image ✓ → %s (%d bytes)", out_path, len(content))
                        return out_path
                    log.warning("api_download_image: tiny body %d", len(content) if content else 0)
                else:
                    log.info("api_download_image: status %d", resp.status)
            else:
                log.info("api_download_image: media_name not found in DOM")
        except Exception as e:
            log.warning("api_download_image exception: %s", str(e)[:200])

    # Fallback — UI dropdown
    log.info("download_image: API path failed, falling back to UI dropdown")
    with page.expect_download(timeout=60000) as dl_info:
        dl_btn = page.locator(
            'button:has-text("Download"), button:has-text("Скачать"), '
            'button[aria-label*="Download" i], button[aria-label*="Скачать"]'
        ).first
        try:
            dl_btn.click(force=True, timeout=8000)
        except Exception:
            xdo_click(page, dl_btn, timeout_ms=8000)
        for _ in range(20):
            page.wait_for_timeout(250)
            if page.locator('button').filter(has_text='1K').count() > 0:
                break
        else:
            raise FlowError("download dropdown never opened with 1K option")
        opt_1k = page.locator('button').filter(has_text='1K').first
        try:
            opt_1k.click(force=True, timeout=6000)
        except Exception:
            xdo_click(page, opt_1k, timeout_ms=6000)
    dl_info.value.save_as(str(out_path))
    log.info("downloaded image → %s (%d bytes)", out_path, out_path.stat().st_size)
    return out_path


# ─── Project navigation ────────────────────────────────────────────────

@debug_step("ensure_active_project")
def _ensure_active_project(page: Page, ctx: BrowserContext) -> str:
    """Возвращает project_id активного проекта. Создаёт через flow_projects.

    Create_fn использует UI click (`+ New project`) вместо direct API — last
    detected Google по TLS JA3 mismatch и flag'ит после 5-10 createProject/час.
    """
    # 2026-05-21: skip landing ready check if we already have an active project —
    # new Flow UI changed "Создать проект" button layout, breaking the locator.
    # We only need landing ready when creating a NEW project via UI click.
    pid = flow_projects.get_active(_create_project_factory(page, ctx))
    if not pid:
        _ensure_landing_ready(page)
        pid = flow_projects.get_active(_create_project_factory(page, ctx))
    target = FLOW_PROJECT_URL_TMPL.format(pid=pid)
    # Forced navigation: даже если URL уже на /project/<pid>/edit/<media>, заставляем
    # вернуться на чистый /project/<pid>. Flow часто авто-редиректит на /edit/ из
    # session state, и ensure_mode/type_prompt/submit срабатывают на media edit
    # view вместо grid → submit идёт в Nano Banana modify, новой генерации нет.
    for attempt in range(3):
        if page.url.rstrip("/") == target.rstrip("/"):
            break
        log.info("ensure_active_project: navigate to %s (attempt %d)", target, attempt + 1)
        page.goto(target, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(800)
        _dismiss_onboarding(page)
        # If Flow auto-redirected back to /edit/ — click Done / Escape and re-check
        if "/edit/" in page.url:
            log.info("auto-redirected to %s, clicking Done", page.url)
            try:
                page.locator('button:has-text("Done"), button:has-text("Готово")').first.click(timeout=4000)
                page.wait_for_timeout(500)
            except Exception:
                page.keyboard.press("Escape")
                page.wait_for_timeout(300)
    if "/edit/" in page.url:
        raise FlowError(f"could not leave /edit/ view, stuck on {page.url}")

    # Само-восстановление: если проект сломан/чужой (Flow «Что-то пошло не так» /
    # prompt bar не появляется) — retire его для ЭТОГО аккаунта и создаём свежий.
    # Корневой кейс мульти-аккаунта: акк лез в чужой проект → error page.
    def _project_broken() -> bool:
        try:
            body = page.evaluate("document.body.innerText") or ""
        except Exception:
            return False
        return ("Что-то пошло не так" in body or "Something went wrong" in body
                or "Назад к списку проектов" in body)
    try:
        if _project_broken():
            raise FlowError("project error page")
        _wait_prompt_bar(page, timeout=60000)
    except Exception as e:
        log.warning("ensure_active_project: project %s broken (%s) → retire + fresh project",
                    pid, str(e)[:80])
        flow_projects.reset_active()  # retire active ЭТОГО акка (per-CDP)
        pid = flow_projects.get_active(_create_project_factory(page, ctx))
        target = FLOW_PROJECT_URL_TMPL.format(pid=pid)
        page.goto(target, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(1000)
        _dismiss_onboarding(page)
        _wait_prompt_bar(page, timeout=60000)
    return pid


# ─── PUBLIC API ────────────────────────────────────────────────────────

def video_gen(start_frame: Path, prompt_text: str, out_path: Path,
              timeout_sec: int = 300) -> Path:
    """Генерит Veo3 видео. Wrapper — spawn'ит child процесс в netns vpn."""
    if not start_frame.exists():
        raise FlowError(f"start frame not found: {start_frame}")
    if not prompt_text.strip():
        raise FlowError("empty Veo3 prompt")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    log.info("video_gen wrapper → netns child")

    prompt_file = out_path.parent / f"_veo3_prompt_{out_path.stem}.txt"
    prompt_file.write_text(prompt_text)

    rc, stdout, stderr = _run_in_netns(
        ["video", str(start_frame), str(prompt_file), str(out_path), str(timeout_sec)],
        timeout_sec=timeout_sec + 180,
    )
    if rc != 0 or not out_path.exists():
        raise FlowError(f"video_gen child failed (rc={rc}): {stderr[-500:]}")
    log.info("video_gen done: %s", out_path)
    return out_path


def image_gen(prompt: str, out_path: Path, timeout_sec: int = 240,
              cover_path: Path | None = None) -> Path:
    """Генерит image. Wrapper через netns child.

    cover_path (опционально) — reference image для image-to-image (Nano Banana
    Pro поддерживает). Если None — text-only.
    """
    if not prompt.strip():
        raise FlowError("empty image prompt")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    prompt_file = out_path.parent / f"_image_prompt_{out_path.stem}.txt"
    prompt_file.write_text(prompt)
    args = ["image", str(prompt_file), str(out_path), str(timeout_sec)]
    if cover_path and cover_path.exists():
        args.append(str(cover_path))
    rc, stdout, stderr = _run_in_netns(
        args,
        timeout_sec=timeout_sec + 180,
    )
    if rc != 0 or not out_path.exists():
        raise FlowError(f"image_gen child failed (rc={rc}): {stderr[-500:]}")
    return out_path


# Compatibility shim для orchestrator (legacy name)
def generate(start_frame: Path, prompt_text: str, out_path: Path) -> Path:
    return video_gen(start_frame, prompt_text, out_path)


# ─── Inner implementations (run in netns vpn) ─────────────────────────

def _video_gen_inner(start_frame: Path, prompt_text: str, out_path: Path,
                     timeout_sec: int = 1500) -> Path:
    pw, browser, ctx, page = _attach()
    try:
        # 29.04.2026: проверяем что сессия клиента жива; если нет — auto-login через
        # OAuth (клиент БЕЗ 2FA). Это решает кейс "Chrome открыл marketing landing
        # после рестарта sessiona / cookies expire" — раньше worker падал на
        # таймауте поиска "+ New project" button которой нет на landing page.
        _ensure_authenticated(page, ctx)

        # Cookie injection вместо UI logina: загружаем trusted session token клиента
        # из profiles/flow_session_cookies.json. UI re-login создаёт новый device
        # → Veo3 anti-fraud режет. Trusted token = старый device с историей → проходит.
        injected = _inject_session_cookies(ctx)
        if not injected:
            log.warning("cookie injection unavailable — degrading to UI relogin (флаги вероятны)")

        # Prewarm: human-like browsing перед submit для anti-fraud bypass
        try:
            _prewarm_session(page)
        except Exception as e:
            log.warning("prewarm skipped: %s", str(e)[:80])
            if _relogin_if_stale(page):
                flow_projects.clear_active()

        try:
            return _video_gen_attempt(page, ctx, start_frame, prompt_text, out_path,
                                       timeout_sec=timeout_sec)
        except FlowError as e:
            err = str(e)
            # Auto-recovery recipe для "unusual activity" (validated 2026-05-05):
            # Tor rotate + confirm signins + OAuth re-login → fresh device-trust →
            # одна retry попытка video_gen. Recipe сам rate-limits себя
            # (10 мин minimum interval), так что не зацикливается.
            if "unusual activity" in err.lower() or "we noticed" in err.lower():
                from . import antifraud_recovery
                log.warning("video_gen flagged 'unusual activity' → applying antifraud recipe + retry...")
                if antifraud_recovery.apply_recipe(retry_origin="video_gen", do_relogin=True):
                    # Recipe сделал relogin — context cookies могут быть updated,
                    # но _attach всё равно использует те же ctx. Retry attempt:
                    log.info("antifraud recipe applied — retry video_gen once")
                    try:
                        return _video_gen_attempt(page, ctx, start_frame, prompt_text, out_path,
                                                   timeout_sec=timeout_sec)
                    except FlowError as e2:
                        log.warning("video_gen retry after recipe failed: %s", str(e2)[:200])
                        raise
                else:
                    log.warning("antifraud recipe rate-limited — falling through to manual_pack")
            raise
    finally:
        _detach(pw, browser)


@debug_step
def _ensure_aspect_9_16(page: Page) -> None:
    """Гарантирует aspect 9:16. Pro UI имеет ОДИН pill для mode+aspect+count:
    "Video | crop_16_9 | x2". Click → settings panel с tabs/buttons.
    """
    cur = page.locator('button:has-text("crop_")').first
    if cur.count() == 0:
        log.warning("aspect: pill not found — skipping (UI default may be ok)")
        return
    txt = cur.inner_text(timeout=2000) or ""
    if "crop_9_16" in txt:
        log.info("aspect already 9:16")
        return
    cur.click()
    page.wait_for_timeout(400)
    tab = page.locator('button[role="tab"]:has-text("crop_9_16"), button:has-text("9:16"), [role="tab"]:has-text("9:16"), [role="option"]:has-text("9:16")').first
    try:
        tab.wait_for(state="visible", timeout=8000)
        tab.click()
        page.wait_for_timeout(400)
    except Exception as e:
        log.warning("aspect 9:16 tab click failed: %s — closing dropdown", e)
    # Закрыть popup через Escape (был page.mouse.click(1400, 300) — попадает
    # в media thumbnail на viewport 1024, открывает edit-view).
    page.keyboard.press("Escape")
    page.wait_for_timeout(300)
    if "/edit/" in page.url:
        log.info("aspect: auto-opened edit-view, returning to grid")
        _back_to_grid(page)
    after = page.locator('button:has-text("crop_")').first
    txt = after.inner_text(timeout=2000) or "" if after.count() else ""
    if "crop_9_16" not in txt:
        log.warning("aspect set 9:16 not confirmed (pill='%s') — proceeding anyway",
                    txt[:80])
        return
    log.info("aspect set to 9:16")


@debug_step("ensure_video_duration")
def _ensure_video_duration(page: Page, duration: str) -> None:
    """клиент ТЗ: видео строго 8s (4s/6s/8s доступны в Pro UI). Pill открывается
    кликом, в panel внизу — кнопки 4s/6s/8s.
    """
    pill = page.locator('button:has-text("crop_")').first
    if not pill.count():
        log.warning("settings pill not found")
        return
    pill.click()
    page.wait_for_timeout(400)
    opt = page.locator(
        f'button:has-text("{duration}"), [role="menuitem"]:has-text("{duration}"), '
        f'[role="option"]:has-text("{duration}"), [role="tab"]:has-text("{duration}")'
    ).first
    if opt.count() and opt.is_visible():
        try:
            sel = opt.get_attribute("aria-selected") or opt.get_attribute("data-state") or ""
            if "true" in sel.lower() or "selected" in sel.lower() or "active" in sel.lower():
                log.info("video duration already %s", duration)
            else:
                opt.click(timeout=3000)
                log.info("set video duration %s", duration)
                page.wait_for_timeout(300)
        except Exception as e:
            log.warning("duration click failed: %s", e)
    else:
        log.warning("duration option %s not visible", duration)
    # Закрыть panel через Escape (был page.mouse.click(1400, 300), на viewport
    # 1024 промахивается в media → edit-view).
    page.keyboard.press("Escape")
    page.wait_for_timeout(200)


@debug_step("ensure_pill_settings")
def _ensure_pill_settings(page: Page, *, want_count: int = None) -> None:
    """Pro UI Pill = combined "Mode | crop_X | xN". Открывает pill ОДИН раз и
    выставляет всё что задано. Пока поддерживает только count (x1/x2/x4) —
    aspect делается отдельной _ensure_aspect_9_16 (она тоже открывает pill).

    Идемпотентна: если pill уже показывает нужный count — no-op.
    """
    if want_count is None:
        return
    _dismiss_onboarding(page)
    pill = page.locator('button:has-text("crop_")').first
    if not pill.count():
        log.warning("settings pill not found")
        return
    txt = pill.inner_text(timeout=2000) or ""
    if f"x{want_count}" in txt:
        log.info("count already x%d", want_count)
        return
    pill.click(force=True, timeout=8000)
    page.wait_for_timeout(500)
    # Выбрать xN (button или role option)
    opt = page.locator(
        f'button:has-text("x{want_count}"), [role="menuitem"]:has-text("x{want_count}"), '
        f'[role="option"]:has-text("x{want_count}"), [role="tab"]:has-text("x{want_count}")'
    ).first
    if opt.count() and opt.is_visible():
        try:
            opt.click(timeout=3000)
            page.wait_for_timeout(300)
            log.info("set count x%d", want_count)
        except Exception as e:
            log.warning("count click failed: %s", e)
    else:
        log.warning("count option x%d not visible", want_count)
    # Закрыть panel через Escape (был page.mouse.click(1400, 300), на viewport
    # 1024 промахивается в media → edit-view).
    page.keyboard.press("Escape")
    page.wait_for_timeout(200)


def _verify_submit_started(page, baseline: int, wait_s: int = 40) -> bool:
    """Проверяет, что submit РЕАЛЬНО запустил генерацию (а не молча проглотился).
    2026-06-20: иногда Ctrl+Enter не дёргает gen → остаёмся на гриде без progress/
    edit-view/новой плитки → _wait_generation ждёт весь timeout впустую → prompt_pack
    (кейс 1518). Признаки старта (любой): /edit/ в url, progress %% в body, новая
    плитка (count>baseline), либо error-плитка (Ошибка/Повторите — gen стартовал, но
    заэррорился; это ловит _wait_generation). Возвращает True если старт обнаружен."""
    import re as _re
    deadline = time.time() + wait_s
    prog_re = _re.compile(r"\b([1-9]\d?)%\b")
    while time.time() < deadline:
        try:
            if "/edit/" in page.url:
                return True
            body = page.evaluate("() => document.body.innerText") or ""
            if prog_re.search(body):
                return True
            if "Сгенерировать повторно" in body or "занимает больше времени" in body:
                return True  # стартовал и заэррорился → wait_generation/fix разрулит
            cur = page.locator('video, [data-test-id*="generation"]').count()
            if cur > baseline:
                return True
        except Exception:
            pass
        time.sleep(4)
    return False


def _video_gen_attempt(page, ctx, start_frame, prompt_text, out_path, timeout_sec):
    """Один проход video_gen: project + attach + prompt + submit + wait + download."""
    # 2026-06-20: дисмисс Welcome/overlay модалок в начале КАЖДОЙ попытки.
    # Flow периодически всплывает онбординг-сплэш в середине сессии и перехватывает
    # клики (инцидент 16.06: ~90 задач упали "intercepts pointer"). _ensure_active_project
    # ниже кликает — без дисмисса bounces в overlay → rc=1. Аддитивно, без риска.
    try:
        _dismiss_overlays(page)
    except Exception as e:
        log.warning("video_gen: dismiss_overlays failed (%s) — continuing", e)
    pid = _ensure_active_project(page, ctx)
    # Если попали в edit-view (предыдущая операция оставила image в editor) —
    # вернуться на main project workspace, иначе video toggle/pill недоступны.
    if "/edit/" in page.url:
        log.info("video_gen: stuck in edit-view, navigating back to project root")
        try:
            _back_to_grid(page)
        except Exception as e:
            log.warning("_back_to_grid failed (%s) — force goto project URL", e)
        if "/edit/" in page.url:
            try:
                base = page.url.split("/edit/")[0]
                page.goto(base, wait_until="domcontentloaded", timeout=15000)
                page.wait_for_timeout(800)
            except Exception as e:
                log.warning("force goto project URL failed: %s", e)
    _human_pause(page, 1, 2)  # "scroll project, look around" — клиент так делает

    # Pro UI 2026-05: одна consolidated функция вместо chain ensure_mode +
    # ensure_video_model + ensure_aspect_9_16 + ensure_output_count +
    # ensure_video_duration. Старые открывали pill отдельно, оставляли submenu
    # подвешенным, submit ловил wrong gen mode (image вместо video).
    if not os.getenv("FLOW_PILL_V2_DISABLED"):
        try:
            _setup_video_pill_v2(page,
                model=config.FLOW_VIDEO_MODEL,
                aspect="9:16",
                count="1x",
            )
        except Exception as e:
            log.warning("setup_video_pill_v2 failed (%s) — continuing with default", e)
    _human_pause(page, 1, 2)

    # Pro UI: переключить input mode на 'Кадры' (Frames-to-Video) — иначе
    # attach_start_frame не находит "Первый кадр" slot и падает
    if not os.getenv("FLOW_INPUT_MODE_FRAMES_DISABLED"):
        try:
            _ensure_input_mode_frames(page)
        except Exception as e:
            log.warning("ensure_input_mode_frames failed (%s) — attach может упасть", e)
    _human_pause(page, 1, 2)
    baseline = page.locator('video, [data-test-id*="generation"]').count()
    log.info("video_gen baseline=%d in project=%s", baseline, pid)

    _attach_start_frame(page, start_frame)
    _human_pause(page, 1, 2)

    # Pre-submit screenshot for debug visibility — куда атачил, что в slot'е
    try:
        from .flow_debug import dump_state
        dump_state(page, "pre_submit", suffix="check")
    except Exception:
        pass

    # Fail-fast: проверяем что start frame реально прицеплен.
    # NB 30.04: Flow заменяет filename на AI alt-text после backend processing.
    # "sf_*.png" search обманывает — всегда false после ~5s.
    # Reliable detection: "Start"/"Первый кадр" placeholder ИСЧЕЗАЕТ когда
    # slot занят chip. Используем тот же scan что в _verify_start_chip.
    if not _verify_start_chip(page, ""):
        raise FlowError(
            "Start slot empty (placeholder still visible) — start_frame не "
            "прицепился, submit отменён (экономия 10cr на text-only)"
        )

    _type_prompt(page, prompt_text)
    _human_pause(page, 2, 4)  # "review prompt before submit" — most important
    # 2026-06-21: детект «нет кредитов» ДО submit. Иначе Flow молча не стартует рендер
    # → 300с таймаут впустую × N + спам клиенту «не получился». Fast-fail сразу.
    if _credits_insufficient(page):
        raise FlowOutOfCredits(
            "OUT_OF_CREDITS: Flow недостаточно ИИ-бонусов (кредиты аккаунта кончились)")
    log.info("phase=submit project=%s", pid)
    _t0 = time.time()
    _submit(page)
    log.info("phase=submit_done dt=%.1fs", time.time() - _t0)
    # 2026-06-20: verify submit реально запустил gen. Если за 40с нет признаков старта
    # (progress/edit-view/новая плитка) → submit проглотился → один повторный submit
    # (вместо ожидания всего timeout впустую → prompt_pack, кейс 1518).
    if not _verify_submit_started(page, baseline):
        log.warning("submit не зарегистрировал старт генерации за 40с — повторный submit")
        try:
            _submit(page)
        except Exception as _se:
            log.warning("повторный submit упал: %s", _se)
        if not _verify_submit_started(page, baseline):
            log.warning("старт не подтверждён и после повтора — продолжаем в wait_generation (fallback)")
        else:
            log.info("повторный submit запустил генерацию ✓")
    log.info("phase=render_wait timeout=%ss", timeout_sec)
    _t0 = time.time()
    _wait_generation(page, baseline=baseline, timeout_sec=timeout_sec, project_id=pid)
    log.info("phase=render_done dt=%.1fs", time.time() - _t0)
    log.info("phase=download")
    _t0 = time.time()
    _download_video(page, out_path, ctx)
    log.info("phase=download_done dt=%.1fs", time.time() - _t0)

    # Validate image-to-video — first frame должен совпадать со start_frame.
    # Если text-only (asset attach silently failed), Veo3 рисует свою сцену без
    # учёта картинки. Не raise — видео валидно как output, но логируем warning'
    # для visibility.
    try:
        diff = _validate_first_frame_match(out_path, start_frame)
        if diff is not None:
            # Save dHash next to video so worker/notify can include it in the
            # caption sent to клиент. Sidecar file: <video_path>.dhash
            try:
                Path(str(out_path) + ".dhash").write_text(str(diff))
            except Exception as e:
                log.debug("could not write .dhash sidecar: %s", e)
    except Exception as e:
        log.debug("first-frame validation skipped: %s", e)

    flow_projects.mark_used(pid)

    # Cleanup: возврат page на /tools/flow main, чтобы следующий job начинал
    # с чистой workspace view, а не из /edit/<media_id> предыдущего видео.
    # Без этого _ensure_authenticated в следующем child видит /edit/ subroute,
    # markers main view не находит → false-positive "not authenticated" → OAuth
    # → timeout (форма signin не появляется т.к. мы реально залогинены).
    try:
        page.goto("https://labs.google/fx/ru/tools/flow", wait_until="domcontentloaded", timeout=15000)
    except Exception as e:
        log.debug("post-job cleanup goto /tools/flow failed: %s", str(e)[:80])

    return out_path


def _validate_first_frame_match(video_path: Path, start_frame: Path,
                                 max_distance: int = 14) -> int | None:
    """dHash check: first frame видео должен совпадать со start_frame.
    distance ≤14 → image-to-video; >14 → Veo3 нарисовал свой scene (text-only).
    Returns dHash distance (0-64) or None if не удалось сравнить.
    """
    import subprocess
    import tempfile
    if not video_path.exists() or not start_frame.exists():
        return None
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as t:
        tmp = Path(t.name)
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-ss", "0", "-i", str(video_path),
             "-frames:v", "1", str(tmp)],
            capture_output=True, timeout=10,
        )
        if not tmp.exists() or tmp.stat().st_size < 1000:
            return None
        from PIL import Image
        def dhash(p, size=8):
            img = Image.open(p).convert("L").resize((size+1, size))
            return [
                1 if img.getpixel((x, y)) > img.getpixel((x+1, y)) else 0
                for y in range(size) for x in range(size)
            ]
        h1 = dhash(start_frame)
        h2 = dhash(tmp)
        diff = sum(a != b for a, b in zip(h1, h2))
        if diff <= max_distance:
            log.info("first-frame match OK (dHash distance=%d/64)", diff)
        else:
            log.warning(
                "first-frame mismatch dHash=%d/64 — Veo3 ignored start_frame "
                "(text-only video). Asset attach failed silently. "
                "Video file %s is valid output but doesn't reflect input image.",
                diff, video_path,
            )
        return diff
    finally:
        try:
            tmp.unlink()
        except Exception:
            pass


def _image_gen_inner(prompt: str, out_path: Path, timeout_sec: int = 240,
                     cover_path: Path | None = None) -> Path:
    pw, browser, ctx, page = _attach()
    try:
        # 29.04.2026: проверка login + auto-login если разлогинен (то же что в
        # video_gen_inner). Решает "Chrome на marketing landing после restart".
        _ensure_authenticated(page, ctx)

        # Cookie inject — то же что для video_gen. Без trusted token клиента
        # Flow image_gen ловит "unusual activity" на новом device-record.
        _inject_session_cookies(ctx)

        # Prewarm: human-like browsing перед submit для anti-fraud bypass.
        # Особенно важно сразу после fresh login (the primary account Pro Tor exit
        # без device-trust истории).
        try:
            _prewarm_session(page)
        except Exception as e:
            log.warning("prewarm skipped: %s", str(e)[:80])

        pid = _ensure_active_project(page, ctx)
        _human_pause(page, 1, 2)
        _ensure_mode(page, "image")
        _human_pause(page, 1, 2)
        # клиент ТЗ 29.04.2026: Nano Banana Pro + 9:16 + x1 для image gen
        if not os.getenv("FLOW_IMAGE_MODEL_DISABLED"):
            try:
                _ensure_image_model(page, config.FLOW_IMAGE_MODEL)
            except Exception as e:
                log.warning("image model selection failed (%s)", e)
        try:
            _ensure_aspect_9_16(page)
        except Exception as e:
            log.warning("image aspect 9:16 failed (%s)", e)
        try:
            _ensure_output_count(page, config.FLOW_IMAGE_COUNT)
        except Exception as e:
            log.warning("image output count failed (%s)", e)
        # Reference cover (Kalodata карточка товара) — image-to-image для NBP.
        # Probe 03.05.2026: Image tab Pro UI имеет ДВА пути attach:
        #   1) UI: button "Add Media" → popover ["Upload image", "Create Collection"]
        #      → click "Upload image" → file_chooser → set_files. Это validated path
        #      по аналогии с Frames flow ("Upload image" card → backend auto-attach).
        #   2) Hidden input[type=file accept=image/*] set_input_files (без UI click).
        # Оба триггерят uploadImage GraphQL 200 OK. Сначала пробуем UI path
        # (более похож на human flow → меньше anti-fraud), fallback на hidden input.
        # Bounded by FLOW_COVER_TIMEOUT_SEC (default 45s).
        if cover_path and cover_path.exists() and not os.getenv("FLOW_COVER_DISABLED"):
            cover_deadline = time.time() + int(os.getenv("FLOW_COVER_TIMEOUT_SEC", "60"))
            attached = False
            try:
                log.info("attaching cover as IMAGE-TO-IMAGE reference: %s", cover_path)
                _dismiss_onboarding(page)
                # КРИТИЧНО (26.06): убрать reference-чип ПРЕДЫДУЩЕЙ джобы перед attach
                # нового cover. Проект Flow переиспользуется → старый чип наследуется →
                # _verify_image_ref даёт ложный attached=True → новый товар не цепляется
                # и генерится по старому reference (не похож на свою карточку).
                _clear_image_ref_chip(page)
                # Pro UI 2026-05 Image mode: рядом с submit (arrow_forward) есть
                # button "add_2 Создать" — это slot для reference image. Click →
                # открывается Asset Library dialog с тайлом "Upload image" (или
                # "Загрузить изображение"). File chooser → set_files cover.png →
                # backend uploadImage 200 → asset attach as reference для NBP.
                # НОВЫЙ Agentic UI Flow (2026-06): рабочий attach — порт bot4 _attach_photo
                # («Добавить медиаконтент»→Загрузить→add_2→«Добавить в запрос»). Старый
                # STEP1/2/3 ниже (add_2«Создать»→Upload image) УСТАРЕЛ (0/489 srabat.) —
                # отключён never-match add_btn, оставлен как история. chip_check ниже подтвердит.
                attached = _attach_cover_newui(page, cover_path)
                add_btn = page.locator('button:has-text("__legacy_disabled_never_match__")').first

                if add_btn.count() and add_btn.is_visible():
                    # STEP 1: Click add_2 → opens Library asset picker dialog (НЕ file_chooser)
                    add_btn.click(force=True, timeout=4000)
                    page.wait_for_timeout(800)

                    # STEP 2 (PRIMARY 2026-05-07): UI card "Upload image" → file_chooser →
                    # set_files. Этот path triggers uploadImage AND auto-attaches asset as
                    # reference to current generation (validated 06.05.2026 14:14).
                    # Pro UI 2026-05-07: первый раз показывает rights Notice modal до
                    # file_chooser — _accept_rights_notice click "I agree" inline.
                    upload_selectors = [
                        '[role="dialog"] :text-is("Upload image")',
                        '[role="dialog"] :text-is("Загрузить изображение")',
                        ':text-is("Upload image")',
                        ':text-is("Загрузить изображение")',
                    ]
                    def _accept_notice():
                        try:
                            for s in [
                                '[role="dialog"]:has-text("rights of others") button:has-text("I agree")',
                                '[role="dialog"]:has-text("notice to the user") button:has-text("I agree")',
                                # 2026-06 Flow update: RU-модалка "Примечание" про
                                # "необходимые права" — кнопка "Принимаю" (всплывает на КАЖДЫЙ upload)
                                '[role="dialog"]:has-text("необходимые права") button:has-text("Принимаю")',
                                'button:has-text("Принимаю")',
                                'button:has-text("Принять")',
                                'button:has-text("I agree")',
                                'button:has-text("Согласен")',
                            ]:
                                b = page.locator(s).first
                                if b.count() and b.is_visible():
                                    b.click(force=True, timeout=3000)
                                    log.info("cover: rights notice 'I agree' clicked")
                                    page.wait_for_timeout(800)
                                    return True
                        except Exception:
                            pass
                        return False

                    def _find_upload_card():
                        # Pro UI 2026-05-07: text element ":text-is('Upload image')"
                        # itself is clickable (delegated handler). Wrapping в ancestor
                        # div ломает event delegation — кликать text element напрямую
                        # (validated через probe — file_chooser opens correctly).
                        for sel in upload_selectors:
                            loc = page.locator(sel).first
                            if loc.count() and loc.is_visible():
                                return loc, sel
                        return None, None

                    upload_card, sel_used = _find_upload_card()
                    if upload_card is not None:
                        log.info("cover: found upload card via %s", sel_used)
                        # Pre-dismiss any rights Notice modal BEFORE expect_file_chooser
                        # — иначе nested handling ломает event sequence.
                        _accept_notice()
                        try:
                            with page.expect_file_chooser(timeout=15000) as fci:
                                upload_card.click(force=True, timeout=4000)
                            fc = fci.value
                            fc.set_files(str(cover_path))
                            log.info("cover: add_2 → Upload image → file_chooser set_files OK")
                            # Wait for uploadImage 200 confirmation (chip appears after this)
                            try:
                                with page.expect_response(
                                    lambda r: "uploadImage" in r.url and r.status == 200,
                                    timeout=30000,
                                ):
                                    page.wait_for_timeout(500)
                                log.info("cover: uploadImage 200 confirmed")
                            except Exception as e:
                                log.warning("cover: uploadImage response not seen (%s)", str(e)[:80])
                            page.wait_for_timeout(800)
                            attached = True
                        except Exception as e:
                            log.warning("cover: UI card path failed (%s)", str(e)[:140])
                            # Notice may have appeared during click — try once more
                            if _accept_notice():
                                log.info("cover: retry after Notice accept")
                                try:
                                    uc2, _ = _find_upload_card()
                                    if uc2 is not None:
                                        with page.expect_file_chooser(timeout=15000) as fci:
                                            uc2.click(force=True, timeout=4000)
                                        fc = fci.value
                                        fc.set_files(str(cover_path))
                                        page.wait_for_timeout(1000)
                                        log.info("cover: retry-after-notice OK")
                                        attached = True
                                except Exception as e2:
                                    log.warning("cover: retry also failed (%s)", str(e2)[:140])

                    # STEP 3 (FALLBACK): hidden <input type=file> set_input_files —
                    # uploadImage 200 OK но НЕ auto-attach as reference в Pro UI 2026-05-07.
                    # Library picker = list view (40x40 thumbnails per row, newest на верху).
                    # После upload: wait for new row to appear, click её → asset selected
                    # → Library closes → reference attached.
                    if not attached:
                        try:
                            file_input = page.locator('input[type="file"][accept*="image"]').first
                            if file_input.count():
                                with page.expect_response(
                                    lambda r: "uploadImage" in r.url and r.status == 200,
                                    timeout=20000,
                                ):
                                    file_input.set_input_files(str(cover_path))
                                log.info("cover: hidden input set_files + uploadImage 200")
                                page.wait_for_timeout(1500)
                                # Check if Library dialog auto-closed after upload —
                                # это означает что Pro UI 2026-05-07 auto-attach reference
                                # сразу после set_input_files. Если closed — attached.
                                dlg_open = page.locator('[role="dialog"][data-state="open"]').count()
                                if dlg_open == 0:
                                    log.info("cover: Library dialog auto-closed → asset attached as reference")
                                    attached = True
                                else:
                                    # Dialog ещё открыт — кликнуть TOP row in Library list.
                                    clicked = page.evaluate("""() => {
                                        const imgs = Array.from(document.querySelectorAll('[role="dialog"] img'))
                                            .filter(i => i.src && i.src.includes('media') &&
                                                         i.getBoundingClientRect().width >= 30);
                                        if (imgs.length === 0) return {ok: false, reason: 'no imgs'};
                                        imgs.sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top);
                                        const target = imgs[0];
                                        const alt = target.alt || '<no-alt>';
                                        let el = target;
                                        for (let i = 0; i < 10 && el; i++) {
                                            const role = el.getAttribute && el.getAttribute('role');
                                            const radix = el.getAttribute && el.getAttribute('data-radix-collection-item');
                                            if (el.tabIndex >= 0 || role === 'button' || role === 'option' ||
                                                el.tagName === 'BUTTON' || el.tagName === 'A' ||
                                                radix !== null || (el.onclick && el.onclick !== null)) {
                                                el.click();
                                                return {ok: true, alt: alt, via: el.tagName + (role?'['+role+']':'')};
                                            }
                                            el = el.parentElement;
                                        }
                                        target.click();
                                        return {ok: true, alt: alt, via: 'IMG-direct'};
                                    }""")
                                    if clicked.get("ok"):
                                        log.info("cover: clicked top asset row alt=%r via=%s",
                                                 clicked.get("alt"), clicked.get("via"))
                                        page.wait_for_timeout(800)
                                        attached = True
                                    else:
                                        log.warning("cover: top row click failed: %s", clicked.get("reason"))
                                        page.keyboard.press("Escape")
                        except Exception as e:
                            log.warning("cover: hidden input fallback also failed (%s)", str(e)[:140])

                    if not attached:
                        # Close any leftover dialog before raise/retry
                        page.keyboard.press("Escape")
                        page.wait_for_timeout(500)
                else:
                    log.warning("cover: add_2 reference button not found in Image mode")

                if time.time() > cover_deadline:
                    raise TimeoutError("cover attach exceeded budget")
                if attached:
                    # Verify reference chip REALLY attached перед submit. uploadImage 200
                    # = файл в библиотеке, НЕ значит прицеплен чипом (баг: chip_check=False
                    # 823/14). Если чипа нет — дожимаем явный attach-to-prompt, потом перепроверка.
                    page.wait_for_timeout(800)
                    if not _verify_image_ref(page):
                        log.warning("cover: uploaded но reference-чип не виден — дожимаю attach-to-prompt")
                        _force_attach_ref(page, cover_path.name)
                        page.wait_for_timeout(800)
                    chip_visible = _verify_image_ref(page)
                    log.info("cover attached as reference (chip_check=%s)", chip_visible)
                    # ENFORCE: нет чипа = reference по факту НЕ прицеплен → товар будет
                    # generic. Считаем непривязанным → гейт ниже кинет raise → retry (3x).
                    attached = bool(chip_visible)
            except Exception as e:
                log.warning("cover attach failed (%s)", e)
                attached = False
            # Strict mode (default ON): cover REQUIRED — без ref товар у NBP
            # часто generic, не похож на карточку Kalodata. клиент требует image-to-image
            # железно. Можно отключить через FLOW_COVER_REQUIRED=0.
            if not attached and os.getenv("FLOW_COVER_REQUIRED", "1") == "1":
                raise FlowError(
                    "cover attach failed and FLOW_COVER_REQUIRED=1 — "
                    "image-to-image обязателен, не fallback на text-only"
                )
        _human_pause(page, 1, 2)
        baseline = page.locator('img[alt="Generated image"], img[alt="Сгенерированное изображение"]').count()
        pre_toast, _ = detect_failure_toast(page)
        log.info("image_gen baseline=%d in project=%s (pre_toast=%r)",
                 baseline, pid, (pre_toast or "")[:60])

        _type_prompt(page, prompt)
        _human_pause(page, 2, 4)
        _submit(page)

        deadline = time.time() + timeout_sec
        tried_fallback = False
        while time.time() < deadline:
            time.sleep(8)
            if page.locator('img[alt="Generated image"], img[alt="Сгенерированное изображение"]').count() > baseline:
                break
            # Дневной лимит Nano Banana Pro → ОДИН авто-фолбэк на резервную модель
            # (Flow сам советует «другую модель»). Pro остаётся дефолтом по ТЗ клиента.
            fb = getattr(config, "FLOW_IMAGE_MODEL_FALLBACK", "")
            if (not tried_fallback and fb and fb != config.FLOW_IMAGE_MODEL
                    and _image_model_limit_hit(page)):
                tried_fallback = True
                log.warning("image model daily-limit — fallback %s → %s",
                            config.FLOW_IMAGE_MODEL, fb)
                try:
                    _ensure_image_model(page, fb)
                    _human_pause(page, 1, 2)
                    baseline = page.locator('img[alt="Generated image"], img[alt="Сгенерированное изображение"]').count()
                    _type_prompt(page, prompt)
                    _human_pause(page, 2, 4)
                    _submit(page)
                    pre_toast, _ = detect_failure_toast(page)
                    deadline = time.time() + timeout_sec
                    continue
                except Exception as e:
                    log.warning("image model fallback switch failed: %s", str(e)[:120])
            toast, kind = detect_failure_toast(page)
            # Ругаем ТОЛЬКО если toast новый ИЛИ изменился относительно pre_toast
            if toast and toast != pre_toast:
                if kind == "rate":
                    log.warning("rate-limited: %s", toast[:120])
                    raise FlowError(f"rate_limit: {toast[:200]}")
                flow_projects.mark_flagged(pid, toast)
                raise FlowError(f"image gen failed: {toast[:200]}")
        else:
            raise FlowError(f"image generation timeout {timeout_sec}s")

        _download_image(page, out_path)
        flow_projects.mark_used(pid)
        return out_path
    finally:
        _detach(pw, browser)


# ─── netns child runner ────────────────────────────────────────────────

def _run_in_netns(args: list[str], timeout_sec: int) -> tuple[int, str, str]:
    """Spawn child процесс. Раньше нужен был netns vpn (Chrome в WG netns).
    Теперь Chrome в host network через SOCKS5 — netns не нужен.
    Оставлен legacy name для совместимости с image_gen_v2 / video_gen wrapper.

    2026-05-07 20:55: stream stdout+stderr LIVE через Popen вместо capture_output.
    Если child висит — видно последнюю фазу. Раньше при subprocess.run(capture)
    логи буферились до завершения child, и при kill/timeout мы видели тишину.
    """
    import os
    import subprocess
    import threading
    import time as _time
    cmd = ["/usr/bin/python3", "-u", "-m", "src.flow", *args]
    op = args[0] if args else "?"
    log.info("spawning child: %s (timeout=%ss)", " ".join(cmd), timeout_sec)
    cwd = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, bufsize=1, cwd=cwd,
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
    )
    captured: list[str] = []

    def _pump():
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.rstrip()
            captured.append(line)
            log.info("child[%s]: %s", op, line[:300])

    t = threading.Thread(target=_pump, daemon=True)
    t.start()

    deadline = _time.monotonic() + timeout_sec
    while proc.poll() is None:
        if _time.monotonic() > deadline:
            log.warning("child[%s]: TIMEOUT after %ss — sending SIGTERM", op, timeout_sec)
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                log.warning("child[%s]: SIGTERM ignored — SIGKILL", op)
                proc.kill()
            t.join(timeout=2)
            tail = "\n".join(captured[-50:])
            raise subprocess.TimeoutExpired(cmd, timeout_sec, output=tail)
        _time.sleep(1)

    t.join(timeout=2)
    rc = proc.returncode
    full = "\n".join(captured)
    log.info("child[%s]: exited rc=%d, %d log lines", op, rc, len(captured))
    return rc, full, full


# ─── Maintenance ───────────────────────────────────────────────────────

def cleanup_old_projects() -> int:
    """Удаляет flagged projects старше KEEP_FLAGGED_HOURS. Запускать раз в N часов."""
    pw, browser, ctx, page = _attach()
    try:
        _ensure_landing_ready(page)
        # delete_fn(page, project_id) — page заглушка, реально передаём ctx через closure
        def delete_fn(_page, project_id):
            _api_delete_project(ctx, project_id)
        return flow_projects.cleanup_flagged(delete_fn)
    finally:
        _detach(pw, browser)


# ─── Gemini browser shortcut (legacy) ──────────────────────────────────

VEO3_GEMINI_INSTRUCTION = (
    "Look at the product on the photo. Build me a complete Veo 3 prompt for an "
    "8-second vertical 9:16 TikTok Shop UGC video, exactly in this style: "
    "Ultra realistic handheld iPhone footage inside a UK pharmacy/Boots store, "
    "two units of the product on a premium retail shelf at eye level, slow camera "
    "push-in with handheld micro-shakes. Around 3-4s a hand briefly enters the "
    "frame from below right and gently touches/picks up one of the front products "
    "— natural, unhurried, casual in-store gesture. Background: real UK store, "
    "blurred shelves, warm lighting, customers walking past out of focus. No "
    "price tags or discount stickers. Cinematic realism, shallow depth of field, "
    "4K. Voiceover MUST be: female British English voice, native UK London "
    "neutral accent, not American, not Indian, confident smooth premium BOF tone. "
    "Provide exactly 3-4 short BOF voiceover lines + a luxury alternative version. "
    "End with a 'Фикс акцента' block re-asserting British UK London neutral "
    "accent. Brand on the packaging must be pixel-perfect. Output the full "
    "prompt as plain text ready to paste into Flow."
)


def gemini_image_to_prompt(image_path: Path, instruction: str, timeout: int = 90) -> str:
    """Через Gemini browser генерим Veo3 prompt по фотке (через тот же CDP)."""
    from . import gemini_browser
    return gemini_browser.generate(str(image_path), instruction, timeout=timeout)


# ─── CLI entry (для netns child) ───────────────────────────────────────

if __name__ == "__main__":
    import sys
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if len(sys.argv) < 2:
        print("usage: flow.py {video|image|cleanup} args...", file=sys.stderr)
        sys.exit(2)
    op = sys.argv[1]
    # Account-lock: сериализуем Flow-акк между Bot1/Bot2 (общие 9555/9556).
    # Защищённый импорт — если лок недоступен, работаем как раньше (no-op).
    try:
        from .flowlock import account_lock as _acct_lock
    except Exception:
        from contextlib import nullcontext
        def _acct_lock(*a, **k):
            return nullcontext()
    if op == "video":
        sf = Path(sys.argv[2])
        pt = Path(sys.argv[3]).read_text()
        out = Path(sys.argv[4])
        timeout_sec = int(sys.argv[5]) if len(sys.argv) > 5 else 900
        with _acct_lock(CDP_URL):
            result = _video_gen_inner(sf, pt, out, timeout_sec=timeout_sec)
        print("OK", result)
    elif op == "image":
        prompt_file = Path(sys.argv[2])
        out = Path(sys.argv[3])
        timeout_sec = int(sys.argv[4]) if len(sys.argv) > 4 else 240
        cover = Path(sys.argv[5]) if len(sys.argv) > 5 else None
        with _acct_lock(CDP_URL):
            result = _image_gen_inner(prompt_file.read_text(), out,
                                       timeout_sec=timeout_sec, cover_path=cover)
        print("OK", result)
    elif op == "cleanup":
        n = cleanup_old_projects()
        print(f"deleted {n} flagged projects")
    elif op == "login":
        # Manual relogin: cookies inject (если файл свежий) → OAuth fallback → dump.
        # Использует existing Stock Chrome (CDP). После запуска live cookies в
        # flow_session_cookies.json готовы для child процессов.
        pw, browser, ctx, page = _attach()
        try:
            _ensure_authenticated(page, ctx)
            n = _dump_trusted_cookies(ctx)
            print(f"OK login, {n} cookies → {FLOW_COOKIES_PATH}")
        finally:
            _detach(pw, browser)
    else:
        print(f"unknown op: {op}", file=sys.stderr)
        sys.exit(2)
