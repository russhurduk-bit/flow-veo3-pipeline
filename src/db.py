"""SQLite helpers + dedup checks."""
import hashlib
import os
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import config


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def title_hash(title: str) -> str:
    """Нормализованный хеш для fallback-dedup по названию.
    Шаги: lower → strip пунктуации → collapse spaces → sha1."""
    s = re.sub(r"[^\w\s]", " ", title.lower())
    s = re.sub(r"\s+", " ", s).strip()
    return hashlib.sha1(s.encode("utf-8")).hexdigest()


def slugify(title: str, brand: str | None = None) -> str:
    # Если brand уже в title — не дублируем
    b = re.sub(r"[^\w\s]", "", (brand or "").lower()).strip()
    t = re.sub(r"[^\w\s]", "", title.lower())
    if b and b.replace(" ", "") in t.replace(" ", ""):
        src = t
    else:
        src = f"{b} {t}" if b else t
    s = re.sub(r"\s+", "-", src).strip("-")
    s = re.sub(r"-+", "-", s)
    return s[:50].rstrip("-") or "item"


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(config.DB_PATH, timeout=15)  # bot+worker пишут в один queue.db из 2 процессов
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


def init_db() -> None:
    config.DB_PATH.parent.mkdir(exist_ok=True)
    schema = config.SCHEMA_PATH.read_text()
    with connect() as c:
        c.executescript(schema)


# ─── DEDUP ────────────────────────────────────────────────────────────

def is_processed(product_id: str, title: str | None = None) -> bool:
    """True если товар уже обработан/забанен. 2 уровня: product_id + title_hash."""
    with connect() as c:
        row = c.execute(
            "SELECT 1 FROM processed WHERE product_id = ?", (product_id,)
        ).fetchone()
        if row:
            return True
        if title:
            h = title_hash(title)
            row = c.execute(
                "SELECT 1 FROM processed WHERE title_hash = ?", (h,)
            ).fetchone()
            if row:
                return True
    return False


def filter_new(candidates: list[dict]) -> list[dict]:
    """Из списка kalodata-товаров вернуть только те, что ещё не processed и не в активной queue."""
    if not candidates:
        return []
    # ЦИКЛИЧНЫЙ режим (оператор 29.06): качественные карточки гоняем ПО КРУГУ — НЕ
    # блокируем уже отснятые (processed/title_hash), только то что ПРЯМО СЕЙЧАС в работе
    # (active). Каждая генерация уникальна → повтор товара не ловит антифрод.
    cyclic = os.getenv("VEO3_CYCLIC_REUSE", "1") == "1"
    with connect() as c:
        # 2026-05-22: только реально активные jobs блокируют. Cancelled/failed — нет.
        active = {r[0] for r in c.execute(
            "SELECT product_id FROM queue WHERE step IN ('pending','classifying','image_gen','prompt_build','video_gen','uploading')"
        ).fetchall()}
        if cyclic:
            done, hashes = set(), set()
        else:
            done = {r[0] for r in c.execute("SELECT product_id FROM processed").fetchall()}
            hashes = {r[0] for r in c.execute("SELECT title_hash FROM processed WHERE title_hash IS NOT NULL").fetchall()}
    out = []
    for p in candidates:
        pid = p["product_id"]
        if pid in done or pid in active:
            continue
        if hashes and p.get("title") and title_hash(p["title"]) in hashes:
            continue
        out.append(p)
    return out


# ─── BATCHES / QUEUE ───────────────────────────────────────────────────

def create_batch(user_id: int, chat_id: int, requested_n: int) -> str:
    batch_id = uuid.uuid4().hex[:12]
    with connect() as c:
        c.execute(
            "INSERT INTO batches (batch_id, user_id, chat_id, requested_n, created_at) VALUES (?,?,?,?,?)",
            (batch_id, user_id, chat_id, requested_n, _now()),
        )
    return batch_id


def enqueue(batch_id: str, user_id: int, chat_id: int, product: dict) -> int | None:
    """Кладёт товар в очередь. None если дубль race-ом."""
    slug = slugify(product["title"], product.get("brand"))
    now = _now()
    try:
        with connect() as c:
            cur = c.execute(
                """INSERT INTO queue (batch_id, product_id, slug, user_id, chat_id,
                                      step, card_json, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (batch_id, product["product_id"], slug, user_id, chat_id,
                 "pending", _json(product), now, now),
            )
            return cur.lastrowid
    except sqlite3.IntegrityError:
        return None  # уже лежит в этом батче


def next_pending(step: str | None = None, shard: int | None = None,
                 nshards: int | None = None) -> dict | None:
    """Берёт следующую задачу нужного step (default 'pending').

    shard/nshards: для параллельных воркеров — каждый берёт ТОЛЬКО свои job_id
    (job_id % nshards == shard). job_id = INTEGER, множества непересекающиеся →
    два воркера не хватают одну задачу без блокировок/claim.
    """
    with connect() as c:
        if shard is not None and nshards:
            q = ("SELECT * FROM queue WHERE step = ? AND job_id % ? = ? "
                 "ORDER BY job_id LIMIT 1")
            row = c.execute(q, (step or "pending", nshards, shard)).fetchone()
        else:
            q = "SELECT * FROM queue WHERE step = ? ORDER BY job_id LIMIT 1"
            row = c.execute(q, (step or "pending",)).fetchone()
    return dict(row) if row else None


def update_job(job_id: int, **fields) -> None:
    fields["updated_at"] = _now()
    keys = ", ".join(f"{k} = ?" for k in fields)
    vals = list(fields.values()) + [job_id]
    with connect() as c:
        c.execute(f"UPDATE queue SET {keys} WHERE job_id = ?", vals)


def mark_processed(job_row: dict, status: str, drive_video_url: str | None = None,
                   drive_folder_url: str | None = None) -> None:
    """Финалка: переносим из queue в processed."""
    import json
    card = json.loads(job_row["card_json"]) if job_row.get("card_json") else {}
    with connect() as c:
        c.execute(
            """INSERT OR REPLACE INTO processed
               (product_id, slug, title, title_hash, brand, category, kalodata_url,
                status, drive_video_url, drive_folder_url, first_seen_at, done_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                job_row["product_id"],
                job_row["slug"],
                card.get("title"),
                title_hash(card.get("title", "")) if card.get("title") else None,
                card.get("brand"),
                card.get("category"),
                card.get("source_url"),
                status,
                drive_video_url,
                drive_folder_url,
                job_row["created_at"],
                _now(),
            ),
        )


def batch_stats(batch_id: str) -> dict:
    with connect() as c:
        row = c.execute(
            """SELECT
                 SUM(CASE WHEN step = 'done' THEN 1 ELSE 0 END) AS done,
                 SUM(CASE WHEN step LIKE 'failed_%' THEN 1 ELSE 0 END) AS failed,
                 SUM(CASE WHEN step = 'cancelled' THEN 1 ELSE 0 END) AS cancelled,
                 COUNT(*) AS total
               FROM queue WHERE batch_id = ?""",
            (batch_id,),
        ).fetchone()
    return dict(row)


def active_jobs(user_id: int | None = None) -> list[dict]:
    q = "SELECT * FROM queue WHERE step NOT IN ('done') AND step NOT LIKE 'failed_%'"
    params: tuple = ()
    if user_id is not None:
        q += " AND user_id = ?"
        params = (user_id,)
    q += " ORDER BY job_id"
    with connect() as c:
        return [dict(r) for r in c.execute(q, params).fetchall()]


# ─── AUTH ──────────────────────────────────────────────────────────────

def is_allowed(user_id: int) -> bool:
    with connect() as c:
        row = c.execute(
            "SELECT 1 FROM allowed_users WHERE user_id = ?", (user_id,)
        ).fetchone()
    return bool(row)


def add_allowed(user_id: int, username: str | None, role: str = "client") -> None:
    with connect() as c:
        c.execute(
            "INSERT OR IGNORE INTO allowed_users (user_id, username, role, added_at) VALUES (?,?,?,?)",
            (user_id, username, role, _now()),
        )


# ─── utils ────────────────────────────────────────────────────────────

def _json(obj) -> str:
    import json
    return json.dumps(obj, ensure_ascii=False)


if __name__ == "__main__":
    init_db()
    print("DB initialized at", config.DB_PATH)
