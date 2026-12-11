"""Read the local Codex catalog and conversation history."""

import json
import os
import re
import sqlite3
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from matching import clean


CODEX_HOME = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")).expanduser()
CHAT_ID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", re.I)


@dataclass
class Chat:
    title: str = ""
    updated_ms: int = 0
    archived: bool = False
    project: str = ""
    originator: str = ""
    log: Path = None
    log_revision: str = ""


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
                stat = path.stat()
            except FileNotFoundError:
                continue
            if chat_id not in chats:
                chats[chat_id] = Chat(updated_ms=stat.st_mtime_ns // 1_000_000, archived=archived)
            chat = chats[chat_id]
            chat.log = path
            chat.log_revision = f"{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}"
            if not chat.project or not chat.originator:
                metadata = log_session_meta(path)
                chat.project = chat.project or project_name(metadata.get("cwd"))
                originator = metadata.get("originator")
                if not chat.originator and isinstance(originator, str):
                    chat.originator = originator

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


def messages_for_chat(history, chat_id, log):
    messages = []
    last_message_ms = 0
    if history is not None:
        for role, text, date in projected_messages(history, chat_id):
            last_message_ms = max(last_message_ms, date)
            if text:
                messages.append((role, text, date))
    if not messages or not last_message_ms:
        rollout_messages, rollout_date = log_messages(log)
        return messages or rollout_messages, max(last_message_ms, rollout_date)
    return messages, last_message_ms
