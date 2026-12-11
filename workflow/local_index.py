"""Maintain the Alfred SQLite index and read local matches with their preview context."""

import sqlite3
from contextlib import ExitStack, closing, contextmanager

import codex_history
from matching import normalize


SCHEMA = """
CREATE TABLE IF NOT EXISTS chats (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    search_title TEXT NOT NULL,
    updated_ms INTEGER NOT NULL,
    last_message_ms INTEGER NOT NULL DEFAULT 0,
    archived INTEGER NOT NULL,
    project TEXT NOT NULL DEFAULT '',
    originator TEXT NOT NULL DEFAULT '',
    revision TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    chat_id TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    body TEXT NOT NULL,
    search_body TEXT NOT NULL,
    sent_at_ms INTEGER NOT NULL DEFAULT 0,
    role TEXT
);
CREATE INDEX IF NOT EXISTS messages_chat ON messages(chat_id);
"""


def table_columns(cache, table):
    return {row[1] for row in cache.execute(f"PRAGMA table_info({table})")}


def migrate_cache(cache):
    with cache:
        cache.execute("BEGIN IMMEDIATE")
        columns = table_columns(cache, "chats")
        if "project" not in columns:
            cache.execute("ALTER TABLE chats ADD COLUMN project TEXT NOT NULL DEFAULT ''")
        if "originator" not in columns:
            cache.execute("ALTER TABLE chats ADD COLUMN originator TEXT NOT NULL DEFAULT ''")
        if "last_message_ms" not in columns:
            cache.execute("ALTER TABLE chats ADD COLUMN last_message_ms INTEGER NOT NULL DEFAULT 0")
            cache.execute("UPDATE chats SET revision = 'reindex-with-message-dates'")
        columns = table_columns(cache, "messages")
        if "role" not in columns:
            cache.execute("ALTER TABLE messages ADD COLUMN role TEXT")
        if "sent_at_ms" not in columns:
            cache.execute("ALTER TABLE messages ADD COLUMN sent_at_ms INTEGER NOT NULL DEFAULT 0")
        if not {"role", "sent_at_ms"} <= columns:
            cache.execute("UPDATE chats SET revision = 'reindex-preview-messages'")


def refresh(cache):
    with cache, ExitStack() as stack:
        cache.execute("BEGIN IMMEDIATE")
        history = None
        projected = {}
        history_inode = 0
        history_path = codex_history.CODEX_HOME / "thread_history_1.sqlite"
        if history_path.is_file():
            history_inode = history_path.stat().st_ino
            history = stack.enter_context(codex_history.read_codex_database(history_path))
            history.execute("BEGIN")
            projected = {
                chat_id: ordinal
                for chat_id, ordinal in history.execute(
                    "SELECT thread_id, next_rollout_ordinal FROM thread_history_projection_state"
                )
            }

        catalog = codex_history.load_catalog()
        previous = {
            row[0]: row[1:]
            for row in cache.execute("SELECT id, title, updated_ms, archived, project, originator, revision FROM chats")
        }
        cache.executemany("DELETE FROM chats WHERE id = ?", [(key,) for key in previous.keys() - catalog.keys()])
        for chat_id, chat in catalog.items():
            ordinal = projected.get(chat_id)
            revision = chat.log_revision
            if ordinal is not None:
                revision = f"{history_inode}:{ordinal}:{chat.updated_ms}:{revision}"
            old = previous.get(chat_id)
            values = (chat.title or "Чат Codex", chat.updated_ms, int(chat.archived), chat.project,
                      chat.originator, revision)
            if old != values:
                cache.execute(
                    """INSERT INTO chats(id, title, search_title, updated_ms, archived, project, originator, revision)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(id) DO UPDATE SET title = excluded.title, search_title = excluded.search_title,
                           updated_ms = excluded.updated_ms, archived = excluded.archived,
                           project = excluded.project, originator = excluded.originator, revision = excluded.revision""",
                    (chat_id, values[0], normalize(chat.title), *values[1:]),
                )
            if old is not None and old[-1] == revision:
                continue
            messages, last_message_ms = codex_history.messages_for_chat(
                history if ordinal is not None else None, chat_id, chat.log
            )
            cache.execute("UPDATE chats SET last_message_ms = ? WHERE id = ?", (last_message_ms, chat_id))
            cache.execute("DELETE FROM messages WHERE chat_id = ?", (chat_id,))
            cache.executemany(
                "INSERT INTO messages(chat_id, body, search_body, role, sent_at_ms) VALUES (?, ?, ?, ?, ?)",
                ((chat_id, body, normalize(body), role, date) for role, body, date in messages),
            )


def find_chats(cache, query, project, limit):
    cache.create_function("normalize_project", 1, normalize, deterministic=True)
    project = project or ""
    # A saved read-only cache may still have the schema from an earlier version.
    columns = table_columns(cache, "chats")
    folder = "c.project" if "project" in columns else "''"
    originator = "c.originator" if "originator" in columns else "''"
    # A cache from before message dates cannot supply a date until its first refresh.
    date = "c.last_message_ms" if "last_message_ms" in columns else "CAST(0 AS INTEGER)"
    project_filter = f"? = '' OR instr(normalize_project({folder}), ?) > 0"
    if not query:
        return cache.execute(
            f"""SELECT id, title, {date} AS message_date, archived, {folder}, {originator}, NULL, 0, NULL
               FROM chats c WHERE {project_filter}
               ORDER BY message_date DESC LIMIT ?""",
            (project, project, limit),
        ).fetchall()

    terms = list(dict.fromkeys(query.split()))
    for_title = " AND ".join("instr(search_title, ?)" for _ in terms)
    for_body = " AND ".join("instr(search_body, ?)" for _ in terms)
    # With a project, SQLite can look up its messages using the messages_chat index.
    message_scope = "AND chat_id IN (SELECT id FROM candidates)" if project else ""
    return cache.execute(
        f"""WITH candidates AS (
                SELECT c.id, c.search_title FROM chats c WHERE {project_filter}
            ), matches AS (
                SELECT id AS chat_id, NULL AS message_id,
                       CASE WHEN search_title = ? THEN 0 WHEN instr(search_title, ?) THEN 1 ELSE 2 END AS rank
                FROM candidates WHERE {for_title}
                UNION ALL
                SELECT chat_id, id AS message_id, CASE WHEN instr(search_body, ?) THEN 3 ELSE 4 END
                FROM messages WHERE {for_body} {message_scope}
            ), ranked AS (
                SELECT chat_id, message_id, rank,
                       first_value(message_id) OVER (
                           PARTITION BY chat_id ORDER BY message_id IS NULL, rank, message_id DESC
                       ) AS preview_id,
                       row_number() OVER(PARTITION BY chat_id ORDER BY rank, message_id DESC) AS choice
                FROM matches
            )
            SELECT c.id, c.title, {date} AS message_date, c.archived, {folder}, {originator}, m.body, r.rank, r.preview_id
            FROM ranked r
            JOIN chats c ON c.id = r.chat_id
            LEFT JOIN messages m ON m.id = r.message_id
            WHERE r.choice = 1
            ORDER BY r.rank, message_date DESC
            LIMIT ?""",
        (project, project, query, query, *terms, query, *terms, limit),
    ).fetchall()


def matches(cache, query, project, limit):
    rows = find_chats(cache, query, project, limit)
    if not rows:
        return
    columns = table_columns(cache, "messages")
    date = "sent_at_ms" if "sent_at_ms" in columns else "0"
    role = "role" if "role" in columns else "NULL"
    fields = f"SELECT id, {role}, body, {date} FROM messages WHERE chat_id = ?"
    for row in rows:
        chat_id, anchor = row[0], row[-1]
        yield row[:-1], local_context(cache, fields, chat_id, anchor)


def local_context(db, fields, chat_id, anchor, radius=1):
    if anchor is None:
        limit = 2 * radius + 1
        rows = db.execute(fields + " ORDER BY id DESC LIMIT ?", (chat_id, limit + 1)).fetchall()
        entries = [(role, body, sent_at, False) for _, role, body, sent_at in reversed(rows[:limit])]
        return entries, len(rows) > limit, False
    previous = db.execute(fields + " AND id <= ? ORDER BY id DESC LIMIT ?", (chat_id, anchor, radius + 2)).fetchall()
    following = db.execute(fields + " AND id > ? ORDER BY id LIMIT ?", (chat_id, anchor, radius + 1)).fetchall()
    rows = list(reversed(previous[:radius + 1])) + following[:radius]
    entries = [(role, body, sent_at, mid == anchor) for mid, role, body, sent_at in rows]
    return entries, len(previous) > radius + 1, len(following) > radius


@contextmanager
def updated_index(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=5)) as cache:
        cache.execute("PRAGMA foreign_keys = ON")
        cache.executescript(SCHEMA)
        migrate_cache(cache)
        refresh(cache)
        # Keep the result rows and their neighboring messages in the same read snapshot.
        cache.execute("BEGIN")
        yield cache


def index_stats(path):
    with updated_index(path) as cache:
        chats = cache.execute("SELECT COUNT(*) FROM chats").fetchone()[0]
        with_text, messages = cache.execute("SELECT COUNT(DISTINCT chat_id), COUNT(*) FROM messages").fetchone()
        return {"chats": chats, "with_text": with_text, "messages": messages}
