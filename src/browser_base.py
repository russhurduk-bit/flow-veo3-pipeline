"""Общая база для UI-автоматизации Stock Chrome через xdotool.

Используется gemini_browser, chatgpt_browser, browser_health.
"""
from __future__ import annotations

import logging
import os
import subprocess
import time
from pathlib import Path

log = logging.getLogger(__name__)

DISPLAY = ":99"
CHROME_SERVICE = "flow-stock-chrome.service"  # systemd unit, поднимающий Stock Chrome
NETNS_NAME = "vpn"


def x(*args: str, timeout: float = 10) -> tuple[int, str, str]:
    """Запускает xdotool с DISPLAY. Возвращает (rc, stdout, stderr)."""
    env = {**os.environ, "DISPLAY": DISPLAY}
    r = subprocess.run(["xdotool", *args], capture_output=True, text=True, env=env, timeout=timeout)
    if r.returncode != 0:
        log.debug("xdotool %s -> rc=%d stderr=%s", " ".join(args), r.returncode, r.stderr.strip())
    return r.returncode, r.stdout.strip(), r.stderr.strip()


def xclip_get() -> str:
    env = {**os.environ, "DISPLAY": DISPLAY}
    r = subprocess.run(["xclip", "-selection", "clipboard", "-out"], capture_output=True, text=True, env=env, timeout=5)
    return r.stdout if r.returncode == 0 else ""


def xclip_set(text: str) -> None:
    """Загоняет текст в X clipboard через xclip (-loops 1, чтобы пережил один paste)."""
    env = {**os.environ, "DISPLAY": DISPLAY}
    p = subprocess.Popen(["xclip", "-selection", "clipboard", "-loops", "1", "-in"],
                          stdin=subprocess.PIPE, env=env)
    p.stdin.write(text.encode())
    p.stdin.close()
    time.sleep(0.2)


def find_window(name_substring: str) -> str | None:
    """Возвращает первое подходящее окно с size > 800×600.

    xdotool search возвращает все окна (включая ghost utility 10×10) — фильтруем
    их по геометрии иначе windowactivate зависает на ghost.
    """
    rc, out, _ = x("search", "--name", name_substring)
    for wid in out.splitlines():
        try:
            _, geom, _ = x("getwindowgeometry", wid)
            # Geometry: WxH or "Geometry: WxH"
            for token in geom.replace("Geometry:", " ").split():
                if "x" in token and token.count("x") == 1:
                    w, h = (int(s.split("+")[0].split("-")[0]) for s in token.split("x"))
                    if w >= 800 and h >= 600:
                        return wid
                    break
        except Exception:
            continue
    return None


def list_chrome_windows() -> list[tuple[str, str]]:
    """Возвращает [(wid, title)] всех окон Chrome size > 100x100."""
    rc, out, _ = x("search", "--name", "Chrome")
    res = []
    for wid in out.splitlines():
        rc2, name, _ = x("getwindowname", wid)
        rc3, geom, _ = x("getwindowgeometry", wid)
        if "Chrome" in name and "x" in geom:
            try:
                size = geom.split("Geometry:")[-1].strip()
                w, h = (int(s) for s in size.split("x"))
                if w >= 800 and h >= 600:
                    res.append((wid, name))
            except Exception:
                pass
    return res


def activate_window(wid: str) -> None:
    x("windowactivate", "--sync", wid)
    time.sleep(0.3)


def click(x_coord: int, y_coord: int, sleep_after: float = 0.4) -> None:
    x("mousemove", str(x_coord), str(y_coord))
    time.sleep(0.1)
    x("click", "1")
    time.sleep(sleep_after)


def double_click(x_coord: int, y_coord: int) -> None:
    x("mousemove", str(x_coord), str(y_coord))
    time.sleep(0.1)
    x("click", "--repeat", "2", "--delay", "100", "1")
    time.sleep(0.4)


def press(key: str) -> None:
    x("key", key)


def type_text(text: str, delay_ms: int = 3) -> None:
    x("type", "--delay", str(delay_ms), text)


def type_file(path: str, delay_ms: int = 3) -> None:
    x("type", "--file", path, "--delay", str(delay_ms))


def screenshot(path: str = "/tmp/_browser_state.png") -> str:
    subprocess.run(["import", "-display", DISPLAY, "-window", "root", path], check=True, timeout=10)
    return path


def navigate(wid: str, url: str, wait_seconds: float = 6) -> None:
    """Активирует окно, кликает в URL bar, вводит url, Enter, ждёт загрузки."""
    activate_window(wid)
    click(600, 60)
    press("ctrl+a")
    time.sleep(0.1)
    type_text(url)
    time.sleep(0.2)
    press("Return")
    time.sleep(wait_seconds)


def get_active_url(wid: str) -> str:
    """Извлекает URL из window title — Chrome обычно ставит host в title."""
    activate_window(wid)
    rc, name, _ = x("getwindowname", wid)
    return name


def chrome_running() -> bool:
    r = subprocess.run(["pgrep", "-f", "google-chrome.*flow_main\\|google-chrome.*chrome_stock_warsaw"],
                        capture_output=True, text=True, timeout=5)
    return bool(r.stdout.strip())


def restart_chrome_service() -> None:
    """Поднимает или рестартит systemd-юнит со Stock Chrome."""
    log.info("restarting %s", CHROME_SERVICE)
    subprocess.run(["systemctl", "restart", CHROME_SERVICE], check=False, timeout=30)
    time.sleep(8)


def netns_up() -> bool:
    r = subprocess.run(["ip", "netns", "list"], capture_output=True, text=True, timeout=5)
    return NETNS_NAME in r.stdout


def warsaw_ip_check() -> bool:
    """Проверяет что текущий VPN exit это PL/Warsaw."""
    r = subprocess.run(
        ["ip", "netns", "exec", NETNS_NAME, "curl", "-s", "--max-time", "10", "https://api.ipify.org"],
        capture_output=True, text=True, timeout=15,
    )
    if r.returncode != 0 or not r.stdout.strip():
        return False
    ip = r.stdout.strip()
    # geoip check via ip-api.com
    g = subprocess.run(
        ["ip", "netns", "exec", NETNS_NAME, "curl", "-s", "--max-time", "8",
         f"http://ip-api.com/json/{ip}?fields=country,countryCode,city"],
        capture_output=True, text=True, timeout=12,
    )
    if g.returncode != 0:
        return False
    return '"countryCode":"PL"' in g.stdout
