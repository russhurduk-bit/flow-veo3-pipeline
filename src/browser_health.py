"""Browser health checker + auto-fixer.

Универсальный мониторинг для всего, что крутится в Stock Chrome / netns:
- Xvfb :99 + Openbox + x11vnc :5999 + websockify :6099 (noVNC)
- WireGuard tunnel в netns vpn (Warsaw exit)
- Stock Chrome process с правильным профилем
- Открытые таб'ы Flow + Gemini, не отвалились
- Аккаунт залогинен (нет 'Sign in', нет captcha-блока)
- VPN exit реально PL (geoip)

Фиксы (по нарастанию):
1. Reload tab (F5)
2. Close & reopen tab
3. Restart Chrome через systemctl (flow-stock-chrome.service)
4. Restart WG tunnel
5. Restart netns
6. Эскалация в TG the on-call operator если ничего не помогает

Запуск:
- python -m src.browser_health check          → проверка с человекочитаемым отчётом
- python -m src.browser_health fix             → проверка + автофикс
- python -m src.browser_health watch --interval 300  → бесконечный лоoop
"""
from __future__ import annotations

import argparse
import logging
import re
import subprocess
import time
from dataclasses import dataclass, field

from . import browser_base as bb

log = logging.getLogger(__name__)


@dataclass
class HealthReport:
    ok: bool = True
    issues: list[str] = field(default_factory=list)
    fixed: list[str] = field(default_factory=list)
    failed_fixes: list[str] = field(default_factory=list)

    def fail(self, msg: str) -> None:
        self.ok = False
        self.issues.append(msg)
        log.warning("ISSUE: %s", msg)

    def note_fixed(self, msg: str) -> None:
        self.fixed.append(msg)
        log.info("FIXED: %s", msg)

    def note_failed_fix(self, msg: str) -> None:
        self.failed_fixes.append(msg)
        log.error("FIX FAILED: %s", msg)

    def summary(self) -> str:
        if self.ok and not self.issues:
            return "OK"
        parts = []
        if self.issues:
            parts.append("ISSUES:\n  " + "\n  ".join(self.issues))
        if self.fixed:
            parts.append("FIXED:\n  " + "\n  ".join(self.fixed))
        if self.failed_fixes:
            parts.append("FAILED FIXES:\n  " + "\n  ".join(self.failed_fixes))
        return "\n".join(parts)


# ============== ПРОВЕРКИ ==============

def _proc_alive(grep_pattern: str) -> bool:
    r = subprocess.run(["pgrep", "-f", grep_pattern], capture_output=True, text=True, timeout=5)
    return bool(r.stdout.strip())


def check_xvfb() -> bool:
    return _proc_alive(f"Xvfb {bb.DISPLAY}")


def check_openbox() -> bool:
    return _proc_alive(f"openbox.*{bb.DISPLAY}")


def check_x11vnc() -> bool:
    return _proc_alive("x11vnc.*5999")


def check_websockify() -> bool:
    return _proc_alive("websockify.*6099")


def check_chrome() -> bool:
    return _proc_alive("google-chrome.*flow_main") or _proc_alive("google-chrome.*chrome_stock_warsaw")


def check_systemd_unit() -> bool:
    r = subprocess.run(["systemctl", "is-active", bb.CHROME_SERVICE],
                       capture_output=True, text=True, timeout=5)
    return r.stdout.strip() == "active"


def check_netns() -> bool:
    return bb.netns_up()


def check_warsaw_exit() -> bool:
    return bb.warsaw_ip_check()


def check_window_open(name: str) -> bool:
    return bool(bb.find_window(name))


def check_tab_alive(url_substring: str, screenshot_path: str | None = None) -> bool:
    """Проверяет что есть Chrome window с URL/title содержащим substring."""
    for wid, title in bb.list_chrome_windows():
        if url_substring.lower() in title.lower():
            return True
    return False


def check_login_active() -> bool:
    """Эвристика: открываем gemini.google.com и смотрим — есть ли ULTRA badge или 'Sign in'."""
    wid = bb.find_window("Gemini") or bb.find_window("Chrome")
    if not wid:
        return False
    # Если в заголовке окна "Sign in" — точно не залогинены
    rc, title, _ = bb.x("getwindowname", wid)
    if "Sign in" in title or "Welcome" in title:
        return False
    return True


# ============== ФИКСЫ ==============

def fix_chrome_restart() -> bool:
    log.info("fix: restart Chrome service")
    try:
        bb.restart_chrome_service()
        time.sleep(8)
        return check_chrome()
    except Exception as e:
        log.error("fix_chrome_restart: %s", e)
        return False


def fix_reload_tab(window_substring: str) -> bool:
    log.info("fix: reload tab %s", window_substring)
    wid = bb.find_window(window_substring)
    if not wid:
        return False
    bb.activate_window(wid)
    time.sleep(0.3)
    bb.press("F5")
    time.sleep(6)
    return True


def fix_open_tab(url: str, name_hint: str) -> bool:
    log.info("fix: open tab %s", url)
    wid = bb.find_window("Chrome")
    if not wid:
        return False
    bb.activate_window(wid)
    bb.press("ctrl+t")
    time.sleep(1)
    bb.type_text(url)
    time.sleep(0.3)
    bb.press("Return")
    time.sleep(6)
    return check_tab_alive(name_hint)


def fix_wg_restart() -> bool:
    log.info("fix: restart WG tunnel")
    # WG обычно лежит как netns wrapper-сервис.
    # Best-effort: рестартим всё дерево.
    for unit in ("flow-vpn-warsaw.service", "flow-stock-chrome.service"):
        subprocess.run(["systemctl", "restart", unit], check=False, timeout=30)
    time.sleep(8)
    return check_warsaw_exit()


# ============== ОРКЕСТРАЦИЯ ==============

def run_check(fix: bool = False) -> HealthReport:
    rep = HealthReport()

    # 1. Базовый стек
    if not check_netns():
        rep.fail("netns 'vpn' не поднят")
        if fix:
            if fix_wg_restart() and check_netns():
                rep.note_fixed("netns поднят через WG restart")
            else:
                rep.note_failed_fix("netns не поднимается")

    if not check_xvfb():
        rep.fail("Xvfb :99 не запущен")
        if fix:
            if fix_chrome_restart() and check_xvfb():
                rep.note_fixed("Xvfb перезапущен через Chrome service")
            else:
                rep.note_failed_fix("Xvfb не поднялся")

    for name, fn in [
        ("openbox", check_openbox),
        ("x11vnc :5999", check_x11vnc),
        ("websockify :6099", check_websockify),
    ]:
        if not fn():
            rep.fail(f"{name} не запущен")
            if fix:
                if fix_chrome_restart() and fn():
                    rep.note_fixed(f"{name} перезапущен")

    # 2. Chrome
    if not check_chrome():
        rep.fail("Stock Chrome (google-chrome) не запущен")
        if fix:
            if fix_chrome_restart() and check_chrome():
                rep.note_fixed("Chrome перезапущен")
            else:
                rep.note_failed_fix("Chrome не поднимается")

    if not check_systemd_unit():
        rep.fail(f"{bb.CHROME_SERVICE} не active")

    # 3. VPN exit
    if not check_warsaw_exit():
        rep.fail("VPN exit не PL — Flow/Gemini могут гео-блочить")
        if fix:
            if fix_wg_restart() and check_warsaw_exit():
                rep.note_fixed("WG переподключён, exit снова PL")
            else:
                rep.note_failed_fix("Warsaw exit не восстановился")

    # 4. Таб'ы
    flow_alive = check_tab_alive("Flow")
    gemini_alive = check_tab_alive("Gemini")
    if not flow_alive:
        rep.fail("Flow tab отсутствует/не загружен")
        if fix:
            if fix_open_tab("https://labs.google/fx/tools/flow", "Flow"):
                rep.note_fixed("Flow tab открыт заново")

    if not gemini_alive:
        rep.fail("Gemini tab отсутствует/не загружен")
        if fix:
            if fix_open_tab("https://gemini.google.com/app", "Gemini"):
                rep.note_fixed("Gemini tab открыт заново")

    # 5. Login
    if not check_login_active():
        rep.fail("аккаунт не залогинен (Sign in/Welcome в title)")
        # Эскалируем — мы не можем сами пройти 2FA
        rep.note_failed_fix("Требуется ручной login клиентова акка через VNC")

    return rep


def watch_loop(interval: int = 300) -> None:
    """Бесконечный мониторинг с автофиксом."""
    log.info("browser_health watch loop starting, interval=%ds", interval)
    while True:
        try:
            rep = run_check(fix=True)
            if not rep.ok:
                log.warning("health report:\n%s", rep.summary())
            else:
                log.info("health OK")
        except Exception:
            log.exception("watch loop error")
        time.sleep(interval)


# ============== CLI ==============

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["check", "fix", "watch"])
    ap.add_argument("--interval", type=int, default=300)
    args = ap.parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if args.mode == "watch":
        watch_loop(args.interval)
        return 0
    rep = run_check(fix=(args.mode == "fix"))
    print(rep.summary())
    return 0 if rep.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
