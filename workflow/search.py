import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from operator import itemgetter
from pathlib import Path

import cloud
import previews


BUNDLE = "local.vsamokhin.codex-chat-search"
CODEX_HOME = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")).expanduser()
DEFAULT_CACHE = Path.home() / "Library/Caches/com.runningwithcrayons.Alfred/Workflow Data" / BUNDLE
CACHE = Path(os.environ.get("alfred_workflow_cache", DEFAULT_CACHE))
CACHE_FILENAME = "chat-search-v1.sqlite"
CHAT_ID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", re.I)
CHAT_LIMIT = 20
RELATIVE_DATES = ("Сегодня", "Вчера", "Позавчера")
PROJECT_FILTER = re.compile(r'(?<!\S)(?:p|project):(?:"([^"]*)(?:"|$)|([^"\s]*))(?=\s|$)', re.I)
SOURCE_FILTER = re.compile(r'(?<!\S)([lcс]):', re.I)
LOCAL_LABELS = {
    "codex_work_desktop": "Work на Mac",
    "codex-tui": "Codex CLI",
    "codex_exec": "Codex Exec",
    "codex_vscode": "Codex в VS Code",
}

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
    sent_at_ms INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS messages_chat ON messages(chat_id);
"""


@dataclass
class Chat:
    title: str = ""
    updated_ms: int = 0
    archived: bool = False
    project: str = ""
    originator: str = ""
    log: Path = None


def clean(text):
    return " ".join(text.split())


def normalize(text):
    return clean(text).casefold().replace("ё", "е")


def split_project_filter(query):
    match = PROJECT_FILTER.search(query)
    if not match:
        return query, None
    project = match[1] if match[1] is not None else match[2]
    return clean(query[:match.start()] + " " + query[match.end():]), normalize(project)


def project_name(cwd):
    return clean(Path(cwd).name) if isinstance(cwd, str) and cwd else ""


def read_only(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=4)


def database_stamp(path):
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


@contextmanager
def read_codex_database(path):
    path = path.resolve()
    journals = [Path(f"{path}{suffix}") for suffix in ("-wal", "-journal")]
    stamp = None
    with ExitStack() as stack:
        try:
            db = stack.enter_context(closing(read_only(path)))
            db.execute("PRAGMA schema_version").fetchone()
        except sqlite3.OperationalError:
            stack.close()
            stamp = database_stamp(path)
            if any(journal.exists() for journal in journals):
                raise
            # SQLite can reject ordinary read-only access after Codex checkpoints and closes its WAL.
            db = stack.enter_context(closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)))
        yield db
        if stamp is not None and (any(journal.exists() for journal in journals) or database_stamp(path) != stamp):
            raise sqlite3.OperationalError("Codex modified its database during an immutable read")


def state_db_path():
    databases = []
    for path in CODEX_HOME.glob("state_*.sqlite"):
        match = re.fullmatch(r"state_(\d+)\.sqlite", path.name)
        if match:
            databases.append((int(match[1]), path))
    return max(databases)[1] if databases else None


def json_lines(path):
    with path.open("rb") as stream:
        for line in stream:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict):
                yield record


def log_session_meta(path):
    try:
        with closing(json_lines(path)) as rows:
            first = next(rows, {})
    except OSError:
        return {}
    payload = first.get("payload")
    if first.get("type") == "session_meta" and isinstance(payload, dict):
        return payload
    return {}


def load_catalog():
    if not CODEX_HOME.is_dir():
        raise FileNotFoundError(CODEX_HOME)
    chats = {}
    hidden = set()
    state_path = state_db_path()
    if state_path is not None:
        with read_codex_database(state_path) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(threads)")}
            if "id" in columns:
                fields = ["id", "name", "title", "updated_at_ms", "updated_at", "archived",
                          "thread_source", "cwd", "originator"]
                select = ", ".join(field if field in columns else "NULL" for field in fields)
                for chat_id, name, title, ms, seconds, archived, source, cwd, originator in db.execute(
                    "SELECT " + select + " FROM threads"
                ):
                    if not CHAT_ID.fullmatch(chat_id):
                        continue
                    if source in ("guardian_review", "subagent"):
                        hidden.add(chat_id)
                        continue
                    chats[chat_id] = Chat(
                        title=name or title or "",
                        updated_ms=ms or (seconds or 0) * 1000,
                        archived=bool(archived),
                        project=project_name(cwd),
                        originator=originator if isinstance(originator, str) else "",
                    )

    index = CODEX_HOME / "session_index.jsonl"
    names = {}
    if index.is_file():
        names = {row.get("id"): row.get("thread_name") for row in json_lines(index)}

    for folder, archived in (("sessions", False), ("archived_sessions", True)):
        for path in (CODEX_HOME / folder).rglob("rollout-*.jsonl"):
            chat_id = path.stem[-36:]
            if chat_id in hidden or not CHAT_ID.fullmatch(chat_id):
                continue
            try:
                modified_ms = path.stat().st_mtime_ns // 1_000_000
            except FileNotFoundError:
                continue
            chat = chats.setdefault(chat_id, Chat(updated_ms=modified_ms, archived=archived))
            chat.log = path
            if not chat.project or not chat.originator:
                metadata = log_session_meta(path)
                chat.project = chat.project or project_name(metadata.get("cwd"))
                originator = metadata.get("originator")
                if not chat.originator and isinstance(originator, str):
                    chat.originator = originator
            if not chat.title:
                chat.title = names.get(chat_id) or ""

    for chat_id, chat in chats.items():
        chat.title = clean(chat.title or names.get(chat_id) or "")
    return chats


def text_parts(parts):
    return "\n".join(
        part["text"]
        for part in parts
        if isinstance(part, dict) and part.get("type") in ("text", "input_text", "output_text")
        and isinstance(part.get("text"), str)
    )


def is_message(text):
    return isinstance(text, str) and bool(text.strip()) and not text.lstrip().startswith("<environment_context>")


def user_message_text(parts):
    text = text_parts(parts)
    if is_message(text):
        return text
    if not text.strip() and any(
        isinstance(part, dict) and part.get("type") in ("image", "localImage", "input_image")
        for part in parts
    ):
        return ""
    return None


def projected_messages(db, chat_id):
    rows = db.execute(
        """SELECT item_json, created_at_ms FROM thread_items
           WHERE thread_id = ? AND item_type IN ('userMessage', 'agentMessage')
           ORDER BY rollout_ordinal""",
        (chat_id,),
    )
    for raw, created_ms in rows:
        item = json.loads(raw)
        if item["type"] == "userMessage":
            text = user_message_text(item.get("content", []))
            if text is not None:
                yield "user", text, created_ms or 0
        elif is_message(item.get("text")):
            yield "assistant", item["text"], created_ms or 0


def log_timestamp_ms(entry):
    value = entry.get("timestamp")
    if not isinstance(value, str):
        return 0
    # Python 3.9 requires three or six fractional digits in ISO timestamps.
    value = re.sub(r"\.(\d+)(?=Z$|[+-])", lambda match: "." + match[1][:6].ljust(6, "0"), value)
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return 0
    return int(timestamp.timestamp() * 1000) if timestamp.tzinfo is not None else 0


def log_messages(path):
    if path is None:
        return [], 0
    messages = []
    event_messages = []
    last_message_ms = 0
    try:
        for entry in json_lines(path):
            item = entry.get("payload") or {}
            if entry.get("type") == "response_item" and item.get("type") == "message":
                role = item.get("role")
                if role not in ("user", "assistant") or item.get("channel") in ("analysis", "summary"):
                    continue
                parts = item.get("content", [])
                text = user_message_text(parts) if role == "user" else text_parts(parts)
                if text is not None and (role == "user" or is_message(text)):
                    sent_at_ms = log_timestamp_ms(entry)
                    last_message_ms = max(last_message_ms, sent_at_ms)
                    if text:
                        messages.append((role, text, sent_at_ms))
            elif entry.get("type") == "event_msg" and item.get("type") in ("user_message", "agent_message"):
                text = item.get("message", "")
                if is_message(text):
                    role = "user" if item["type"] == "user_message" else "assistant"
                    sent_at_ms = log_timestamp_ms(entry)
                    event_messages.append((role, text, sent_at_ms))
                    last_message_ms = max(last_message_ms, sent_at_ms)
    except FileNotFoundError:
        return [], 0
    return messages or event_messages, last_message_ms


def file_revision(path):
    if path is None:
        return ""
    try:
        stat = path.stat()
    except FileNotFoundError:
        return ""
    return f"{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}"


def migrate_cache(cache):
    with cache:
        cache.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in cache.execute("PRAGMA table_info(chats)")}
        if "project" not in columns:
            cache.execute("ALTER TABLE chats ADD COLUMN project TEXT NOT NULL DEFAULT ''")
        if "originator" not in columns:
            cache.execute("ALTER TABLE chats ADD COLUMN originator TEXT NOT NULL DEFAULT ''")
        if "last_message_ms" not in columns:
            cache.execute("ALTER TABLE chats ADD COLUMN last_message_ms INTEGER NOT NULL DEFAULT 0")
            cache.execute("UPDATE chats SET revision = 'reindex-with-message-dates'")
        columns = {row[1] for row in cache.execute("PRAGMA table_info(messages)")}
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
        history_path = CODEX_HOME / "thread_history_1.sqlite"
        if history_path.is_file():
            history_inode = history_path.stat().st_ino
            history = stack.enter_context(read_codex_database(history_path))
            history.execute("BEGIN")
            projected = {
                chat_id: ordinal
                for chat_id, ordinal in history.execute(
                    "SELECT thread_id, next_rollout_ordinal FROM thread_history_projection_state"
                )
            }

        catalog = load_catalog()
        previous = {
            row[0]: row[1:]
            for row in cache.execute("SELECT id, title, updated_ms, archived, project, originator, revision FROM chats")
        }
        cache.executemany("DELETE FROM chats WHERE id = ?", [(key,) for key in previous.keys() - catalog.keys()])
        for chat_id, chat in catalog.items():
            ordinal = projected.get(chat_id)
            revision = file_revision(chat.log)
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
            projected_entries = list(projected_messages(history, chat_id)) if ordinal is not None else []
            messages = [entry for entry in projected_entries if entry[1]]
            last_message_ms = max((date for _, _, date in projected_entries), default=0)
            if not messages or not last_message_ms:
                rollout_messages, rollout_date = log_messages(chat.log)
                messages = messages or rollout_messages
                last_message_ms = max(last_message_ms, rollout_date)
            cache.execute("UPDATE chats SET last_message_ms = ? WHERE id = ?", (last_message_ms, chat_id))
            cache.execute("DELETE FROM messages WHERE chat_id = ?", (chat_id,))
            cache.executemany(
                "INSERT INTO messages(chat_id, body, search_body, role, sent_at_ms) VALUES (?, ?, ?, ?, ?)",
                ((chat_id, body, normalize(body), role, date) for role, body, date in messages),
            )


def find_chats(cache, query, project):
    cache.create_function("normalize_project", 1, normalize, deterministic=True)
    project = project or ""
    # A saved read-only cache may still have the schema from an earlier version.
    columns = {row[1] for row in cache.execute("PRAGMA table_info(chats)")}
    originator = "c.originator" if "originator" in columns else "''"
    # A cache from before message dates cannot supply a date until its first refresh.
    date = "c.last_message_ms" if "last_message_ms" in columns else "CAST(0 AS INTEGER)"
    if not query:
        return cache.execute(
            f"""SELECT id, title, {date} AS message_date, archived, project, {originator}, NULL, 0, NULL
               FROM chats c WHERE ? = '' OR instr(normalize_project(project), ?) > 0
               ORDER BY message_date DESC LIMIT ?""",
            (project, project, CHAT_LIMIT),
        ).fetchall()

    terms = list(dict.fromkeys(query.split()))
    for_title = " AND ".join("instr(search_title, ?)" for _ in terms)
    for_body = " AND ".join("instr(search_body, ?)" for _ in terms)
    return cache.execute(
        f"""WITH matches AS (
                SELECT id AS chat_id, NULL AS message_id,
                       CASE WHEN search_title = ? THEN 0 WHEN instr(search_title, ?) THEN 1 ELSE 2 END AS rank
                FROM chats WHERE {for_title}
                UNION ALL
                SELECT chat_id, id AS message_id, CASE WHEN instr(search_body, ?) THEN 3 ELSE 4 END
                FROM messages WHERE {for_body}
            ), ranked AS (
                SELECT chat_id, message_id, rank,
                       first_value(message_id) OVER (
                           PARTITION BY chat_id ORDER BY message_id IS NULL, rank, message_id DESC
                       ) AS preview_id,
                       row_number() OVER(PARTITION BY chat_id ORDER BY rank, message_id DESC) AS choice
                FROM matches
            )
            SELECT c.id, c.title, {date} AS message_date, c.archived, c.project, {originator}, m.body, r.rank, r.preview_id
            FROM ranked r
            JOIN chats c ON c.id = r.chat_id
            LEFT JOIN messages m ON m.id = r.message_id
            WHERE r.choice = 1 AND (? = '' OR instr(normalize_project(c.project), ?) > 0)
            ORDER BY r.rank, message_date DESC
            LIMIT ?""",
        (query, query, *terms, query, *terms, project, project, CHAT_LIMIT),
    ).fetchall()


def cloud_rank(title, body, query):
    title = normalize(title)
    if title == query:
        return 0
    if query in title:
        return 1
    terms = query.split()
    if all(term in title for term in terms):
        return 2
    body = normalize(body)
    if query in body:
        return 3
    if all(term in body for term in terms):
        return 4
    return 5


def excerpt(body, query):
    body = clean(body)
    folded = normalize(body)
    offset = folded.find(query)
    if offset < 0:
        offset = min((folded.index(term) for term in query.split() if term in folded), default=0)
    start = max(0, offset - 22)
    end = min(len(body), start + 135)
    return ("…" if start else "") + body[start:end] + ("…" if end < len(body) else "")


def subtitle_date(date_ms):
    if not date_ms:
        return ""
    day = datetime.fromtimestamp(date_ms / 1000).date()
    today = datetime.now().date()
    label = previews.calendar_day(day)
    if day.year != today.year:
        return f"{label} {day.year}"
    age = (today - day).days
    if 0 <= age < len(RELATIVE_DATES):
        return RELATIVE_DATES[age]
    return label


def ranked_item(chat_id, title, date_ms, archived, body, rank, query, source, project="", origin=""):
    date = subtitle_date(date_ms)
    local = source == "Codex"
    if date and not local:
        date = f"Обновлён {date.lower()}"
    if not query:
        summary = ""
    elif rank < 3:
        summary = "По названию"
    else:
        summary = excerpt(body, query) if body else "Совпадение по данным ChatGPT"
    url = f"codex://threads/{chat_id}" if local else f"{cloud.ORIGIN}/c/{chat_id}"
    if local:
        label = LOCAL_LABELS.get(origin, "Codex на Mac")
        cmd = {"valid": False, "subtitle": "Чат хранится на Mac. Нажмите Enter, чтобы открыть его в ChatGPT."}
    else:
        label = "Work в облаке" if origin in ("tpp", "flora") else "ChatGPT в облаке"
        cmd = {"subtitle": "Открыть в браузере", "variables": {"cx_open_in_browser": "1"}}
    result = {
        "uid": url,
        "title": title or f"Чат {source}",
        "subtitle": " · ".join(part for part in (label, project, date, "Архив" if archived else "", summary) if part),
        "arg": url,
        "mods": {"cmd": cmd},
        "icon": {"path": "local.png" if local else "cloud.png"},
    }
    return (rank, -date_ms), result


def indexed_matches(cache, query, project):
    matches = []
    for chat_id, title, date_ms, archived, folder, originator, body, rank, anchor in find_chats(cache, query, project):
        key, item = ranked_item(chat_id, title, date_ms, archived, body, rank, query,
                                "Codex", project=folder, origin=originator)
        entries, earlier, later = previews.local_context(cache, chat_id, anchor, radius=1)
        dialogue = previews.dialogue(entries, query, earlier, later)
        item["_preview"] = previews.document(item["title"], dialogue, query if rank < 3 else "")
        matches.append((key, item))
    return matches


def local_search(query, index_only, project=None):
    CACHE.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(CACHE / CACHE_FILENAME, timeout=5)) as cache:
        cache.execute("PRAGMA foreign_keys = ON")
        cache.executescript(SCHEMA)
        migrate_cache(cache)
        refresh(cache)
        if index_only:
            chats = cache.execute("SELECT COUNT(*) FROM chats").fetchone()[0]
            with_text, messages = cache.execute("SELECT COUNT(DISTINCT chat_id), COUNT(*) FROM messages").fetchone()
            return {"chats": chats, "with_text": with_text, "messages": messages}
        return indexed_matches(cache, query, project)


def saved_local_matches(query, project):
    try:
        with closing(read_only(CACHE / CACHE_FILENAME)) as cache:
            cache.execute("BEGIN")
            if not cache.execute("SELECT EXISTS(SELECT 1 FROM chats)").fetchone()[0]:
                return None
            return indexed_matches(cache, query, project)
    except (sqlite3.Error, OSError, ValueError):
        return None


def notice(title, subtitle):
    return {"title": title, "subtitle": subtitle, "valid": False}


def cloud_matches(query, normalized, project):
    folder = ""
    if project is None:
        rows = cloud.search(query)
    else:
        session = cloud.chatgpt_session()
        catalog = cloud.project_catalog(CACHE, session)
        choices = [(project_id, name) for project_id, name in catalog.items() if project in normalize(name)]
        exact = [(project_id, name) for project_id, name in choices if project == normalize(name)]
        choices = exact or choices
        if not choices:
            return [], []
        if len(choices) > 1:
            names = ", ".join(sorted(name for _, name in choices)[:3])
            return [], [notice("Уточните имя проекта ChatGPT", names)]
        project_id, folder = choices[0]
        if query:
            rows = cloud.search(query, project_id, session)
        else:
            rows = cloud.recent_in_project(project_id, CHAT_LIMIT, session)

    matches = []
    for chat_id, title, updated_ms, archived, snippet, origin in rows:
        rank = cloud_rank(title, snippet, normalized) if normalized else 0
        key, item = ranked_item(chat_id, title, updated_ms, archived, snippet, rank, normalized,
                                "ChatGPT", project=folder, origin=origin)
        if snippet:
            heading = "Фрагмент из облачного поиска" if normalized else "Фрагмент чата"
            fragment = previews.message_markdown(snippet)
            focus = previews.highlighted_excerpt(snippet, normalized)
            if focus:
                fragment = f"> {focus}\n\n{fragment}"
            content = f"**{heading}**\n\n{fragment}"
        elif normalized and rank < 3:
            content = "Совпадение в названии чата"
        elif normalized:
            content = "Совпадение по данным ChatGPT"
        else:
            content = "Фрагмент чата недоступен."
        item["_preview"] = previews.document(item["title"], content, normalized if rank < 3 else "")
        matches.append((key, item))
    return matches, []


def local_history_notice():
    title = "Локальные чаты Codex недоступны"
    retry = "Повторите поиск чуть позже."
    try:
        status = subprocess.run(
            ["/usr/bin/osascript", "-l", "JavaScript", "-e",
             'ObjC.import("AppKit"); '
             '$.NSRunningApplication.runningApplicationsWithBundleIdentifier("com.openai.codex").count'],
            capture_output=True, text=True, timeout=1,
        )
    except (OSError, subprocess.TimeoutExpired):
        return notice(title, retry)
    if status.returncode == 0 and status.stdout.strip() == "0":
        return notice(title, "Откройте ChatGPT на Mac и повторите поиск.")
    return notice(title, retry)


def results(query, staged):
    started = time.time_ns()
    pending_query = query
    query, project = split_project_filter(query)
    source_markers = {marker.casefold() for marker in SOURCE_FILTER.findall(query)}
    local_only = "l" in source_markers
    cloud_only = bool(source_markers & {"c", "с"})
    query = clean(SOURCE_FILTER.sub("", query))
    hint = None
    if project == "":
        hint = notice("Укажите проект после p:", "Например, p:website")
    elif local_only and cloud_only:
        hint = notice("Выберите один источник", "l: — локальные чаты, c: — облачные")
    elif cloud_only and not (query or project):
        hint = notice("Введите запрос для облачного поиска", "Например, c:навигация")
    if hint is not None:
        return {"items": [hint], "skipknowledge": True, "variables": {"cx_pending_query": ""}}
    normalized = normalize(query)
    matches = []
    problems = []
    status_notices = []
    if not cloud_only:
        try:
            matches = local_search(normalized, False, project)
        except (sqlite3.Error, OSError, ValueError):
            matches = saved_local_matches(normalized, project)
            if matches is None:
                matches = []
                problems.append(local_history_notice())
            else:
                detail = ("Показаны локальные чаты из сохранённого индекса."
                          if matches else "В сохранённой истории совпадений нет.")
                status_notices.append(notice("История пока не обновилась", detail))

    search_cloud = not local_only and bool(query or project)
    if search_cloud and staged and os.environ.get("cx_pending_query") != pending_query:
        pending = {
            "title": "Ищу в облачных чатах…",
            "valid": False,
            "icon": {"path": "cloud.png"},
        }
        previews.publish([item for _, item in matches], started)
        return {"items": [pending] + status_notices + [item for _, item in matches] + problems, "rerun": 0.35, "skipknowledge": True,
                "variables": {"cx_pending_query": pending_query}}

    if search_cloud:
        try:
            remote_matches, remote_problems = cloud_matches(query, normalized, project)
            matches.extend(remote_matches)
            problems.extend(remote_problems)
        except cloud.CloudUnavailable as error:
            status_notices.insert(0, {**notice(error.title, str(error)), "icon": {"path": "cloud.png"}})
        except (OSError, ValueError, KeyError, TypeError):
            status_notices.insert(0, notice("Облачный поиск недоступен", "Не удалось прочитать ответ сервера или Codex CLI."))
    matches.sort(key=itemgetter(0))
    unique = {}
    for _, item in matches:
        unique.setdefault(item["uid"], item)
    items = list(unique.values())
    previews.publish(items, started)
    items = status_notices + items + problems
    return {"items": items or [notice("Чаты не найдены", "Попробуйте другое слово или фразу")],
            "skipknowledge": True, "variables": {"cx_pending_query": ""}}


def main():
    os.umask(0o077)
    if sys.argv[1:] == ["--index"]:
        data = local_search("", True)
    else:
        query = clean(sys.argv[2][:400]) if len(sys.argv) > 2 else ""
        data = results(query, sys.argv[1:2] == ["--alfred"])
    print(json.dumps(data, ensure_ascii=False))


if __name__ == "__main__":
    main()
