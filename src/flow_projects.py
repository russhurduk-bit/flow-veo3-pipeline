"""Flow projects state manager.

Идея: ОДИН долгоживущий Flow project на много генераций. Не плодить project на
job — это триггерит network-level soft-flag (Cloudflare блочит IP при высокой
частоте createProject). Создаём новый только если:
  1. Текущий получил project-level soft-flag ("Failed"/unusual activity toast)
  2. Перевалил CAP (по умолчанию 30 генераций — эмпирический порог до flag)
  3. Сломан / удалён вручную

Старые flagged projects удаляем через deleteProject API чтобы не засорять акк.

State хранится в `db/flow_state.json` — отдельно от queue.db, проще для ручного
осмотра / отладки.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import config

log = logging.getLogger(__name__)

STATE_PATH = config.ROOT / "db" / "flow_state.json"
GEN_CAP = 25                # 2026-05-22: снижен с 200 до 25 — Google throttle'ит
                            # после ~30-50 генераций в одном проекте (render timeout).
                            # Ротация на новый проект снимает throttle.
FLAG_CAP = 3                # терпим 3 flag'а перед retire (rate-limit бывает transient)
KEEP_FLAGGED_HOURS = 24     # держим flagged projects 24ч прежде чем delete (для отладки)

_lock = threading.Lock()


def _acct_key() -> str:
    """Ключ аккаунта = его браузер/CDP (FLOW_CDP_URL). Каждый Flow-аккаунт живёт
    в своём Chrome → свой active_project. Без этого 2 аккаунта делят один
    active_project и второй лезет в ЧУЖОЙ проект → «Что-то пошло не так»."""
    return os.getenv("FLOW_CDP_URL", "default")


def _get_ap(state: dict) -> str | None:
    """active_project текущего аккаунта (per-CDP). Мигрирует legacy глобальный."""
    by = state.get("active_by_acct")
    if by is None:
        by = state["active_by_acct"] = {}
        # one-time migration: старый глобальный active_project → дефолтному акку
        if state.get("active_project"):
            by[os.getenv("FLOW_CDP_URL", "http://127.0.0.1:9555")] = state["active_project"]
    return by.get(_acct_key())


def _set_ap(state: dict, pid: str | None) -> None:
    state.setdefault("active_by_acct", {})[_acct_key()] = pid


# ─── State I/O ─────────────────────────────────────────────────────────

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load() -> dict:
    if not STATE_PATH.exists():
        return {"active_project": None, "projects": {}}
    try:
        return json.loads(STATE_PATH.read_text())
    except Exception as e:
        log.warning("flow_state.json corrupt (%s) — resetting", e)
        return {"active_project": None, "projects": {}}


def _save(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2))
    tmp.replace(STATE_PATH)


# ─── Public API ────────────────────────────────────────────────────────

def get_active(create_fn, page=None) -> str:
    """Возвращает active project_id. Создаёт новый через create_fn(page) если нужно.

    create_fn — callable, принимает page (или None) и возвращает {"id": str, "title": str}.
    page — Playwright page для вызова create_fn (опционально).
    """
    with _lock:
        state = _load()
        pid = _get_ap(state)
        proj = state["projects"].get(pid) if pid else None

        # Активен и в лимитах — возвращаем
        if proj and proj.get("status") == "active" and proj.get("gen_count", 0) < GEN_CAP:
            return pid

        # Иначе ротация
        if proj and proj.get("status") == "active":
            log.info("project %s reached cap %d → retiring", pid, proj["gen_count"])
            proj["status"] = "retired"
            proj["retired_at"] = _now()
            _save(state)

        # Создаём новый (для ЭТОГО аккаунта)
        log.info("creating new active project for acct %s", _acct_key())
        new = create_fn(page)  # {"id": "...", "title": "..."}
        state["projects"][new["id"]] = {
            "id": new["id"],
            "title": new["title"],
            "gen_count": 0,
            "flag_count": 0,
            "status": "active",
            "acct": _acct_key(),
            "created_at": _now(),
            "last_used_at": _now(),
        }
        _set_ap(state, new["id"])
        _save(state)
        log.info("new active project: %s (%s) acct=%s", new["id"], new["title"], _acct_key())
        return new["id"]


def mark_used(project_id: str) -> None:
    """Фиксирует успешную генерацию — инкремент gen_count."""
    with _lock:
        state = _load()
        proj = state["projects"].get(project_id)
        if not proj:
            return
        proj["gen_count"] = proj.get("gen_count", 0) + 1
        proj["last_used_at"] = _now()
        _save(state)


def mark_flagged(project_id: str, reason: str = "") -> None:
    """Помечает project как flagged. При FLAG_CAP — retire."""
    with _lock:
        state = _load()
        proj = state["projects"].get(project_id)
        if not proj:
            log.warning("mark_flagged: unknown project %s", project_id)
            return
        proj["flag_count"] = proj.get("flag_count", 0) + 1
        proj.setdefault("flag_reasons", []).append({"at": _now(), "reason": reason[:200]})
        log.warning("project %s flagged (%dx): %s", project_id, proj["flag_count"], reason[:100])
        if proj["flag_count"] >= FLAG_CAP:
            proj["status"] = "flagged"
            proj["flagged_at"] = _now()
            if _get_ap(state) == project_id:
                _set_ap(state, None)
            log.warning("project %s retired due to flag", project_id)
        _save(state)


def list_projects(status: str | None = None) -> list[dict]:
    state = _load()
    items = list(state["projects"].values())
    if status:
        items = [p for p in items if p.get("status") == status]
    return items


def cleanup_flagged(delete_fn, page=None) -> int:
    """Удаляет flagged projects старше KEEP_FLAGGED_HOURS через delete_fn(page, project_id).
    Возвращает число удалённых."""
    cutoff = time.time() - KEEP_FLAGGED_HOURS * 3600
    removed = 0
    with _lock:
        state = _load()
    for pid, proj in list(state["projects"].items()):
        if proj.get("status") != "flagged":
            continue
        flagged_at = proj.get("flagged_at")
        if flagged_at:
            try:
                ts = datetime.fromisoformat(flagged_at.replace("Z", "+00:00")).timestamp()
                if ts > cutoff:
                    continue  # too fresh
            except Exception:
                pass
        try:
            delete_fn(page, pid)
            log.info("deleted flagged project %s", pid)
            with _lock:
                state = _load()
                proj = state["projects"].get(pid)
                if proj:
                    proj["status"] = "deleted"
                    proj["deleted_at"] = _now()
                _save(state)
            removed += 1
        except Exception as e:
            log.warning("delete project %s failed: %s", pid, e)
    return removed


def reset_active() -> None:
    """Force ротация — следующий get_active создаст новый. Для отладки."""
    with _lock:
        state = _load()
        pid = _get_ap(state)
        if pid:
            proj = state["projects"].get(pid)
            if proj and proj.get("status") == "active":
                proj["status"] = "retired"
                proj["retired_at"] = _now()
        _set_ap(state, None)
        _save(state)


def clear_active() -> None:
    """Зануляет active_project ЭТОГО аккаунта (без retire) — после re-login старый pid невалиден."""
    with _lock:
        state = _load()
        _set_ap(state, None)
        _save(state)


def get_last_login() -> float | None:
    """Возвращает unix-ts последнего успешного re-login или None."""
    state = _load()
    val = state.get("last_login_at")
    if not val:
        return None
    try:
        return datetime.fromisoformat(val.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def set_last_login() -> None:
    """Фиксирует время успешного re-login (вызывается после _relogin OK)."""
    with _lock:
        state = _load()
        state["last_login_at"] = _now()
        _save(state)


def stats() -> dict:
    state = _load()
    by_status: dict[str, int] = {}
    for p in state["projects"].values():
        by_status[p.get("status", "unknown")] = by_status.get(p.get("status", "unknown"), 0) + 1
    return {
        "active": state.get("active_project"),
        "by_status": by_status,
        "total": len(state["projects"]),
    }


if __name__ == "__main__":
    import sys
    cmd = sys.argv[1] if len(sys.argv) > 1 else "stats"
    if cmd == "stats":
        print(json.dumps(stats(), indent=2))
    elif cmd == "list":
        for p in list_projects():
            print(f"{p['id'][:8]} | {p.get('status'):<10} | gen={p.get('gen_count',0)} flag={p.get('flag_count',0)} | {p.get('title','')}")
    elif cmd == "reset":
        reset_active()
        print("active reset")
    else:
        print(f"unknown cmd: {cmd}")
