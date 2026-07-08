"""Кросс-ботовая координация Flow-аккаунтов через flock.

ПРОБЛЕМА: Bot 1 (flow-pipeline) и Bot 2 (flow-ugc) генерят на ОДНИХ
двух Google-акках (CDP 9555/9556). Одновременные Veo3-сабмиты на ОДИН акк →
общая ассет-Library путается (attach-fail) + anti-fraud видит параллельную
активность. Нужно: на один акк — только один сабмит за раз, между ВСЕМИ ботами.

РЕШЕНИЕ: advisory flock по CDP-порту. Лок-файлы общие для всех процессов всех
ботов: /run/lock/flow_cdp_<port>.lock. account_lock держится на время работы
netns-child (image/video gen) и освобождается при выходе процесса.

INSTANCE-LOCK: гарантия «один воркер на роль» — стрей-орфан, переживший рестарт,
не сможет параллельно дёргать очередь.
"""
import os
import re
import time
import fcntl
import logging

log = logging.getLogger("flowlock")
LOCK_DIR = "/run/lock"


def _port(cdp_url: str) -> str:
    m = re.search(r":(\d+)", cdp_url or "")
    return m.group(1) if m else "default"


class account_lock:
    """Context manager: эксклюзивный лок на Flow-акк (по CDP-порту).

    Блокируется до освобождения другим ботом (poll). По истечении timeout —
    логирует и ПРОДОЛЖАЕТ без лока (лучше деградировать, чем висеть вечно).
    Авто-освобождается при выходе из with (и при смерти процесса — flock fd).
    """
    def __init__(self, cdp_url: str, timeout: int = 1500, poll: float = 3.0):
        self.port = _port(cdp_url)
        self.timeout = timeout
        self.poll = poll
        self.path = os.path.join(LOCK_DIR, f"flow_cdp_{self.port}.lock")
        self.fd = None
        self.locked = False

    def __enter__(self):
        try:
            os.makedirs(LOCK_DIR, exist_ok=True)
            self.fd = open(self.path, "w")
        except Exception as e:
            log.warning("account_lock open failed (%s) — proceeding без лока", e)
            return self
        start = time.monotonic()
        waited = False
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.locked = True
                try:
                    self.fd.seek(0); self.fd.truncate()
                    self.fd.write(f"{os.getpid()} cdp:{self.port}\n"); self.fd.flush()
                except Exception:
                    pass
                if waited:
                    log.info("acquired account lock cdp:%s after wait", self.port)
                return self
            except BlockingIOError:
                waited = True
                if time.monotonic() - start > self.timeout:
                    log.warning("account lock cdp:%s busy >%ds — ПРОДОЛЖАЮ без лока", self.port, self.timeout)
                    return self
                time.sleep(self.poll)

    def __exit__(self, *exc):
        try:
            if self.fd:
                if self.locked:
                    fcntl.flock(self.fd, fcntl.LOCK_UN)
                self.fd.close()
        except Exception:
            pass
        return False


def instance_lock(name: str):
    """Single-instance guard. Возвращает fd (держать ссылку живой!) если лок взят,
    иначе None — значит другой инстанс уже работает, надо выходить."""
    try:
        os.makedirs(LOCK_DIR, exist_ok=True)
        fd = open(os.path.join(LOCK_DIR, f"{name}.lock"), "w")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fd.write(f"{os.getpid()}\n"); fd.flush()
        return fd
    except BlockingIOError:
        return None
    except Exception as e:
        log.warning("instance_lock(%s) error (%s) — пропускаю guard", name, e)
        return "skip"  # не блокируем работу если лок недоступен
