"""SQLite storage for projects, papers and chat history."""
import json
import os
import sqlite3
import tempfile
import threading
from datetime import datetime, timedelta, timezone

from .config import data_dir

_lock = threading.RLock()
_conn: sqlite3.Connection | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    slug TEXT NOT NULL UNIQUE,
    description TEXT DEFAULT '',
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS papers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    filename TEXT NOT NULL,
    sha256 TEXT,
    title TEXT DEFAULT '',
    authors TEXT DEFAULT '[]',
    journal TEXT DEFAULT '',
    year INTEGER,
    volume TEXT DEFAULT '',
    issue TEXT DEFAULT '',
    pages TEXT DEFAULT '',
    doi TEXT DEFAULT '',
    url TEXT DEFAULT '',
    abstract TEXT DEFAULT '',
    citekey TEXT DEFAULT '',
    status TEXT DEFAULT 'to read',
    tags TEXT DEFAULT '[]',
    notes TEXT DEFAULT '',
    meta_status TEXT DEFAULT 'pending',
    meta_source TEXT DEFAULT '',
    wiki_status TEXT DEFAULT 'none',
    wiki_error TEXT DEFAULT '',
    added_at TEXT,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL,
    paper_id INTEGER REFERENCES papers(id) ON DELETE CASCADE,
    page INTEGER,
    idx INTEGER,
    text TEXT,
    embedding BLOB
);
CREATE INDEX IF NOT EXISTS chunks_paper ON chunks(paper_id);
CREATE TABLE IF NOT EXISTS passage_vectors (
    chunk_id INTEGER PRIMARY KEY REFERENCES chunks(id) ON DELETE CASCADE,
    profile TEXT NOT NULL,
    title TEXT NOT NULL,
    vector BLOB NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(text, content='chunks', content_rowid='id', tokenize='porter unicode61');
CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
    INSERT INTO chunks_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
    INSERT INTO chunks_fts(chunks_fts, rowid, text) VALUES ('delete', old.id, old.text);
END;
CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    title TEXT DEFAULT '',
    body TEXT DEFAULT '',
    kind TEXT DEFAULT 'note',
    citations TEXT DEFAULT '[]',
    use_as_source INTEGER DEFAULT 0,
    created_at TEXT,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS chats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    question TEXT,
    answer TEXT,
    sources TEXT DEFAULT '[]',
    saved_path TEXT DEFAULT '',
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS wiki_steps (
    paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    step TEXT NOT NULL,
    digest TEXT NOT NULL,
    request_id TEXT NOT NULL,
    result TEXT,
    PRIMARY KEY (paper_id, step)
);
CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT '',
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS subscription_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL UNIQUE,
    upstream_request_id TEXT DEFAULT '',
    task_type TEXT NOT NULL DEFAULT 'chat',
    model TEXT NOT NULL DEFAULT '',
    input_tokens INTEGER,
    output_tokens INTEGER,
    total_tokens INTEGER,
    cached_tokens INTEGER,
    reasoning_tokens INTEGER,
    duration_ms REAL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS subscription_usage_created ON subscription_usage(created_at DESC);
"""

MIGRATIONS = [
    "ALTER TABLE papers ADD COLUMN vector_status TEXT DEFAULT 'none'",
    "ALTER TABLE papers ADD COLUMN vector_error TEXT DEFAULT ''",
    "ALTER TABLE papers ADD COLUMN wiki_related INTEGER DEFAULT 1",
    "ALTER TABLE papers ADD COLUMN wiki_overview INTEGER DEFAULT 1",
    "ALTER TABLE papers ADD COLUMN wiki_pause TEXT DEFAULT ''",
    "ALTER TABLE papers ADD COLUMN index_status TEXT DEFAULT 'none'",
    "ALTER TABLE chats ADD COLUMN mode TEXT DEFAULT 'wiki'",
    "ALTER TABLE chats ADD COLUMN citations TEXT DEFAULT '[]'",
    "ALTER TABLE chats ADD COLUMN scope TEXT DEFAULT '[]'",
    "ALTER TABLE chats ADD COLUMN usage TEXT DEFAULT ''",
]

JSON_FIELDS = {"authors", "tags", "sources", "citations", "scope"}
JSON_OBJECT_FIELDS = {"usage"}


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def conn() -> sqlite3.Connection:
    global _conn
    if _conn is not None:
        return _conn
    with _lock:  # worker threads and requests may race to open the first connection
        if _conn is None:
            c = sqlite3.connect(data_dir() / "library.db", check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA foreign_keys = ON")
            c.execute("PRAGMA journal_mode = WAL")
            c.execute("PRAGMA busy_timeout = 5000")
            c.executescript(SCHEMA)
            for m in MIGRATIONS:
                try:
                    c.execute(m)
                except sqlite3.OperationalError as exc:
                    if "duplicate column name" not in str(exc):  # anything else is a real migration failure
                        c.close()
                        raise
            c.commit()
            _conn = c
    return _conn


def reset_conn() -> None:
    """Close and clear the cached SQLite connection (used when switching data_dir/tests)."""
    global _conn
    with _lock:
        if _conn is not None:
            try:
                _conn.close()
            finally:
                _conn = None


def check_storage() -> dict:
    """Verify data directory writability and SQLite database health without external calls."""
    root = data_dir()
    fd, tmp_name = tempfile.mkstemp(prefix=".healthz-", dir=root)
    os.close(fd)
    os.unlink(tmp_name)
    row = one("SELECT 1 AS ok")
    if not row or row.get("ok") != 1:
        raise RuntimeError("sqlite_check_failed")
    return {"ok": True}


def _row(r):
    if r is None:
        return None
    d = dict(r)
    for k in JSON_FIELDS & d.keys():
        try:
            d[k] = json.loads(d[k] or "[]")
        except Exception:  # noqa: BLE001
            d[k] = []
    for k in JSON_OBJECT_FIELDS & d.keys():
        raw_obj = d[k]
        if isinstance(raw_obj, str) and raw_obj.strip():
            try:
                parsed = json.loads(raw_obj)
                d[k] = parsed if isinstance(parsed, dict) else None
            except Exception:  # noqa: BLE001
                d[k] = None
        else:
            d[k] = raw_obj if isinstance(raw_obj, dict) else None
    return d


def query(sql, args=()):
    with _lock:
        return [_row(r) for r in conn().execute(sql, args).fetchall()]


def one(sql, args=()):
    with _lock:
        return _row(conn().execute(sql, args).fetchone())


def execute(sql, args=()):
    with _lock:
        c = conn()
        cur = c.execute(sql, args)
        c.commit()
        return cur.lastrowid


def update(table, row_id, fields: dict):
    if not fields:
        return
    vals = []
    for k, v in fields.items():
        if k in JSON_FIELDS:
            vals.append(json.dumps(v, ensure_ascii=False))
        elif k in JSON_OBJECT_FIELDS:
            vals.append(json.dumps(v, ensure_ascii=False) if isinstance(v, dict) else "")
        else:
            vals.append(v)
    sets = ", ".join(f"{k} = ?" for k in fields)
    if table in ("papers", "notes"):
        sets += ", updated_at = ?"
        vals.append(now())
    execute(f"UPDATE {table} SET {sets} WHERE id = ?", (*vals, row_id))


def get_project(pid):
    return one("SELECT * FROM projects WHERE id = ?", (pid,))


def get_paper(pid):
    return one("SELECT * FROM papers WHERE id = ?", (pid,))


def get_setting(key: str, default: str = "") -> str:
    row = one("SELECT value FROM app_settings WHERE key = ?", (key,))
    return row["value"] if row is not None else default


def set_setting(key: str, value: str) -> None:
    execute(
        "INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
        (key, value, now()),
    )


def delete_setting(key: str) -> None:
    execute("DELETE FROM app_settings WHERE key = ?", (key,))


def record_subscription_usage(
    *,
    request_id: str,
    upstream_request_id: str | None,
    task_type: str,
    model: str,
    usage: dict[str, int] | None,
    duration_ms: float | None,
) -> None:
    """Persist sanitized per-request token usage counters without storing content."""
    u = usage or {}
    created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    execute(
        """INSERT OR IGNORE INTO subscription_usage (
            request_id, upstream_request_id, task_type, model,
            input_tokens, output_tokens, total_tokens, cached_tokens, reasoning_tokens,
            duration_ms, created_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (
            request_id,
            upstream_request_id or "",
            task_type or "chat",
            model or "",
            u.get("input_tokens"),
            u.get("output_tokens"),
            u.get("total_tokens"),
            u.get("cached_tokens"),
            u.get("reasoning_tokens"),
            duration_ms,
            created_at,
        ),
    )


def _aggregate_usage(where_sql: str = "", args: tuple = ()) -> dict[str, int]:
    sql = (
        "SELECT COUNT(*) AS requests, "
        "SUM(CASE WHEN COALESCE(input_tokens, output_tokens, total_tokens, cached_tokens, reasoning_tokens) IS NOT NULL THEN 1 ELSE 0 END) AS requests_with_usage, "
        "COALESCE(SUM(input_tokens), 0) AS input_tokens, "
        "COALESCE(SUM(output_tokens), 0) AS output_tokens, "
        "COALESCE(SUM(total_tokens), 0) AS total_tokens, "
        "COALESCE(SUM(cached_tokens), 0) AS cached_tokens, "
        "COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens "
        f"FROM subscription_usage {where_sql}"
    )
    row = one(sql, args) or {}
    return {
        "requests": int(row.get("requests") or 0),
        "requests_with_usage": int(row.get("requests_with_usage") or 0),
        "input_tokens": int(row.get("input_tokens") or 0),
        "output_tokens": int(row.get("output_tokens") or 0),
        "total_tokens": int(row.get("total_tokens") or 0),
        "cached_tokens": int(row.get("cached_tokens") or 0),
        "reasoning_tokens": int(row.get("reasoning_tokens") or 0),
    }


def subscription_usage_summary(limit: int = 20) -> dict:
    clamped = max(1, min(int(limit), 100))
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat(timespec="seconds")
    rows = query(
        """SELECT request_id, upstream_request_id, task_type, model,
                  input_tokens, output_tokens, total_tokens, cached_tokens, reasoning_tokens,
                  duration_ms, created_at
           FROM subscription_usage ORDER BY id DESC LIMIT ?""",
        (clamped,),
    )
    recent = []
    for row in rows:
        usage_obj: dict[str, int] = {}
        for key in ("input_tokens", "output_tokens", "total_tokens", "cached_tokens", "reasoning_tokens"):
            if row.get(key) is not None:
                usage_obj[key] = int(row[key])
        recent.append(
            {
                "request_id": row["request_id"],
                "upstream_request_id": row["upstream_request_id"] or None,
                "task_type": row["task_type"],
                "model": row["model"],
                "usage": usage_obj or None,
                "duration_ms": row["duration_ms"],
                "created_at": row["created_at"],
            }
        )
    return {
        "totals": _aggregate_usage(),
        "last_24h": _aggregate_usage("WHERE created_at >= ?", (cutoff,)),
        "recent": recent,
    }
