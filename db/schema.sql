-- Flow Veo3 Pipeline — SQLite schema
-- Единый источник истины: processed = всё что когда-либо трогали
-- queue = текущая работа (джоб живёт от /generate до done/failed)

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- Каталог всех обработанных (или забаненых) товаров
-- UNIQUE product_id — первая линия анти-дубля
CREATE TABLE IF NOT EXISTS processed (
    product_id      TEXT PRIMARY KEY,       -- kalodata product_id
    slug            TEXT UNIQUE,            -- human-readable, used for folders
    title           TEXT,
    title_hash      TEXT,                   -- 2nd-line dedup fallback (sha1 of normalized title)
    brand           TEXT,
    category        TEXT,
    kalodata_url    TEXT,
    status          TEXT NOT NULL,          -- done / failed_hard / skipped_banned
    drive_video_url TEXT,
    drive_folder_url TEXT,
    first_seen_at   TEXT NOT NULL,
    done_at         TEXT
);

CREATE INDEX IF NOT EXISTS idx_processed_hash   ON processed(title_hash);
CREATE INDEX IF NOT EXISTS idx_processed_status ON processed(status);

-- Очередь (active work). После done — джоб остаётся в processed, в queue удаляется.
CREATE TABLE IF NOT EXISTS queue (
    job_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id        TEXT NOT NULL,          -- группировка /generate N
    product_id      TEXT NOT NULL,          -- kalodata ID
    slug            TEXT NOT NULL,
    user_id         INTEGER NOT NULL,       -- Telegram user id (кто заказал)
    chat_id         INTEGER NOT NULL,       -- Telegram chat для ответа
    step            TEXT NOT NULL,          -- pending|classifying|image_gen|prompt_build|video_gen|uploading|done|failed_*
    error           TEXT,
    retries         INTEGER DEFAULT 0,
    card_json       TEXT,                   -- сырая карточка Kalodata
    classifier_json TEXT,
    start_frame_path TEXT,
    veo3_prompt     TEXT,
    video_path      TEXT,
    drive_url       TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    UNIQUE(product_id, batch_id)            -- один product нельзя дважды положить в один батч
);

CREATE INDEX IF NOT EXISTS idx_queue_step     ON queue(step);
CREATE INDEX IF NOT EXISTS idx_queue_batch    ON queue(batch_id);
CREATE INDEX IF NOT EXISTS idx_queue_user     ON queue(user_id);

-- Батчи — для /status и "5/5 готов"
CREATE TABLE IF NOT EXISTS batches (
    batch_id        TEXT PRIMARY KEY,
    user_id         INTEGER NOT NULL,
    chat_id         INTEGER NOT NULL,
    requested_n     INTEGER NOT NULL,
    created_at      TEXT NOT NULL,
    completed_at    TEXT
);

-- TG whitelist
CREATE TABLE IF NOT EXISTS allowed_users (
    user_id     INTEGER PRIMARY KEY,
    username    TEXT,
    role        TEXT NOT NULL,              -- owner / client
    added_at    TEXT NOT NULL
);
