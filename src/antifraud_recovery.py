"""Auto-recovery от Google Flow anti-fraud "We noticed unusual activity".

UPDATED 2026-05-08: основной канал = direct VPS (Aeza Frankfurt 217.144.185.16),
Tor восход exit'ы = ban-prone datacenter ASNs (validated 07.05). Recipe больше НЕ
рестартит Tor по умолчанию — вместо этого просто refresh OAuth cookies + decay pause.
Старое поведение можно вернуть через ANTIFRAUD_USE_TOR=1 в env.

Recipe который вытаскивает обратно:

1. (опционально, через env) Restart Tor circuit → новый exit IP. По default OFF.
2. Confirm myaccount/notifications Sign-in events → device-trust signal.
3. OAuth re-login → новые `__Secure-1PSIDTS` / `SIDCC` (signed continuation
   cookies с current timestamp + binding к device fingerprint).
4. Wait для Google ML decay перед next submit → ML score проседает за 30-60с.

Применяется автоматически в image_gen.py / orchestrator video_gen / flow._video_gen_inner
перед raise FlowError — даём pipeline шанс восстановиться.

Usage:
    from .antifraud_recovery import apply_recipe
    if apply_recipe(retry_origin="image_gen"):
        # retry caller
"""
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

log = logging.getLogger("antifraud")

# Adaptive backoff state (per worker process)
_LAST_RECIPE_TS = 0.0
_RECIPE_MIN_INTERVAL_SEC = int(os.getenv("ANTIFRAUD_RECIPE_MIN_INTERVAL_SEC", "120"))
# Сколько раз recipe был применён в текущей сессии — для adaptive backoff
_RECIPE_COUNT = 0
# Базовый wait после recipe (в секундах). Каждое последующее применение
# multiply'ится — дать жжёному acc реальный idle перед retry.
_BASE_WAIT_AFTER_SEC = int(os.getenv("ANTIFRAUD_WAIT_AFTER_SEC", "10"))


def _restart_tor() -> bool:
    """Перезапускает tor-flow.service — даёт новый Tor exit IP."""
    try:
        log.info("antifraud: restarting tor-flow.service for fresh exit IP")
        r = subprocess.run(["systemctl", "restart", "tor-flow.service"],
                           capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            log.warning("tor restart failed: %s", (r.stderr or "")[:200])
            return False
        # Ждём bootstrap circuit
        time.sleep(8)
        # Verify Tor отвечает
        check = subprocess.run(
            ["curl", "-s", "-m", "8", "https://check.torproject.org/api/ip",
             "--socks5-hostname", "127.0.0.1:9051"],
            capture_output=True, text=True, timeout=15)
        if check.returncode == 0 and "IsTor" in check.stdout:
            log.info("antifraud: tor up — %s", check.stdout.strip()[:120])
            return True
        log.warning("tor check failed (rc=%d, out=%r)", check.returncode, check.stdout[:120])
        return False
    except Exception as e:
        log.warning("tor restart exception: %s", e)
        return False


def _confirm_signins() -> bool:
    """Запускает scripts/confirm_all_signins.py — подтверждает device-trust."""
    try:
        log.info("antifraud: confirming Google sign-in notifications")
        cwd = "."
        r = subprocess.run(
            [sys.executable, "scripts/confirm_all_signins.py"],
            cwd=cwd, capture_output=True, text=True, timeout=180)
        log.info("antifraud: signins confirm tail: %s",
                 (r.stdout.splitlines() or ["<empty>"])[-1][:200])
        return r.returncode == 0
    except Exception as e:
        log.warning("confirm_signins exception: %s", e)
        return False


def _relogin() -> bool:
    """Force OAuth re-login через python -m src.flow login.
    Обновляет SIDCC/SIDTS device-trust signed cookies.
    На свежем device-trust Google обычно НЕ challenge'ит 2FA повторно (1-2 часа).
    """
    try:
        log.info("antifraud: forcing OAuth re-login for fresh device-trust cookies")
        cwd = "."
        # Timeout >= FLOW_2FA_WAIT_SEC (default 300) + buffer для OAuth steps.
        relogin_timeout = int(os.getenv("FLOW_2FA_WAIT_SEC", "300")) + 90
        r = subprocess.run(
            [sys.executable, "-m", "src.flow", "login"],
            cwd=cwd, capture_output=True, text=True, timeout=relogin_timeout)
        ok = "OK login" in r.stdout
        log.info("antifraud: relogin %s — last: %s",
                 "OK" if ok else "FAIL",
                 (r.stdout.splitlines() or ["<empty>"])[-1][:200])
        return ok
    except Exception as e:
        log.warning("relogin exception: %s", e)
        return False


def apply_recipe(retry_origin: str = "unknown",
                 do_relogin: bool = True,
                 wait_after_sec: int | None = None) -> bool:
    """Полный recipe для снятия "unusual activity" с adaptive backoff.

    Каждое последующее применение recipe в текущей сессии multiply'ит wait
    после recipe (give acc глубже idle когда обычный pause не лечит).

    Backoff schedule (default):
      1-й flag:  60s  wait
      2-й flag:  300s wait (5 мин)
      3-й flag:  900s wait (15 мин)
      4+:        skip (acc reально жжён, wait 30+ мин)

    Args:
        retry_origin: "image_gen" / "video_gen" — для логов.
        do_relogin: True если нужно перезалогиниться (default ON).
        wait_after_sec: явный override; иначе adaptive backoff.

    Returns:
        True если recipe применён. False если rate-limited.
    """
    global _LAST_RECIPE_TS, _RECIPE_COUNT
    now = time.time()
    if now - _LAST_RECIPE_TS < _RECIPE_MIN_INTERVAL_SEC:
        log.warning("antifraud recipe rate-limited (last %ds ago, min interval %ds) — skipping",
                    int(now - _LAST_RECIPE_TS), _RECIPE_MIN_INTERVAL_SEC)
        return False
    _LAST_RECIPE_TS = now
    _RECIPE_COUNT += 1

    # Adaptive backoff
    if wait_after_sec is None:
        # 2026-05-21: adaptive backoff disabled for primary-account (Ultra, good history)
        # Was: 60→300→900→1800s exponential. Now: flat 10s always.
        wait_after_sec = _BASE_WAIT_AFTER_SEC
    log.warning("antifraud recipe #%d applying — wait_after=%ds (adaptive backoff)",
                _RECIPE_COUNT, wait_after_sec)

    log.warning("=== antifraud recipe START (origin=%s) ===", retry_origin)
    t0 = now

    # Step 1: Tor circuit rotation — DEPRECATED, по default OFF (ASN switch на
    # Tor exit делает хуже на direct-VPS setup, validated 07.05). Включается
    # только через env ANTIFRAUD_USE_TOR=1 для legacy testing.
    use_tor = os.getenv("ANTIFRAUD_USE_TOR", "0") == "1"
    if use_tor:
        tor_ok = _restart_tor()
    else:
        log.info("antifraud: Tor rotation SKIPPED (direct VPS mode, ANTIFRAUD_USE_TOR=0)")
        tor_ok = None  # not applied

    # Step 2: confirm signins (device-trust signal)
    signins_ok = _confirm_signins()

    # Step 3: OAuth re-login (fresh SIDCC/SIDTS) — главный шаг recipe в direct-VPS режиме
    relogin_ok = _relogin() if do_relogin else False

    # Step 4: wait для Google ML decay
    if wait_after_sec > 0:
        log.info("antifraud: waiting %ds for Google ML decay", wait_after_sec)
        time.sleep(wait_after_sec)

    elapsed = time.time() - t0
    log.warning("=== antifraud recipe DONE in %.1fs (tor=%s signins=%s relogin=%s) ===",
                elapsed, tor_ok, signins_ok, relogin_ok)
    # В direct-VPS режиме критерий успеха = relogin прошёл (Tor отсутствует)
    # В Tor mode — оставляем старую логику (хоть одно)
    if use_tor:
        return bool(tor_ok) or bool(relogin_ok)
    return bool(relogin_ok) or bool(signins_ok)


def is_unusual_activity(error_text: str) -> bool:
    """Детектит anti-fraud toast в строке ошибки."""
    if not error_text:
        return False
    low = error_text.lower()
    return any(k in low for k in (
        "unusual activity",
        "необычную активность",
        "we noticed some",
    ))
