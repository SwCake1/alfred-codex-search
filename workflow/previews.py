import fcntl
import hashlib
import os
import re
import string
import subprocess
import sys
import time
import tempfile
from datetime import datetime
from itertools import chain
from pathlib import Path


MONTHS_RU = ("янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек")


def local_context(db, chat_id, anchor, radius):
    columns = {column[1] for column in db.execute("PRAGMA table_info(messages)")}
    date = "sent_at_ms" if "sent_at_ms" in columns else "0"
    role = "role" if "role" in columns else "NULL"
    fields = f"SELECT id, {role}, body, {date} FROM messages WHERE chat_id = ?"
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


def escape_markdown(text):
    return "".join("\\" + char if char in string.punctuation else char for char in text)


def highlighted_excerpt(body, query, limit=280):
    if not query:
        return ""
    text = " ".join(body.split())
    folded = text.casefold().replace("ё", "е")
    terms = [query] if query in folded else sorted(set(query.split()), key=lambda term: (-len(term), term))
    hits = re.finditer("|".join(map(re.escape, terms)), folded)
    first_hit = next(hits, None)
    if first_hit is None:
        return ""
    # Case folding can expand a letter, such as ß, so map back to the original text.
    offsets = range(len(text)) if len(folded) == len(text) else [
        index for index, char in enumerate(text) for _ in char.casefold()
    ]
    first = offsets[first_hit.start()]
    start = max(0, first - 65) if limit and len(text) > limit else 0
    end = min(len(text), max(start + limit, offsets[first_hit.end() - 1] + 1)) if limit else len(text)
    parts = ["…" if start else ""]
    cursor = start
    for hit in chain((first_hit,), hits):
        left, right = offsets[hit.start()], offsets[hit.end() - 1] + 1
        if left >= end:
            break
        if right > end or left < cursor:
            continue
        parts.extend((escape_markdown(text[cursor:left]), f"**{escape_markdown(text[left:right])}**"))
        cursor = right
    parts.append(escape_markdown(text[cursor:end]))
    if end < len(text):
        parts.append("…")
    return "".join(parts)


def document(title, content, query=""):
    title = highlighted_excerpt(title, query, limit=None) or escape_markdown(" ".join(title.split()))
    return f"# {title}\n\n{content}\n"


def calendar_day(day):
    return f"{day.day} {MONTHS_RU[day.month - 1]}"


def message_time(sent_at_ms):
    timestamp = datetime.fromtimestamp(sent_at_ms / 1000)
    day = calendar_day(timestamp)
    if timestamp.year != datetime.now().year:
        day += f" {timestamp.year}"
    return f"{day}, {timestamp:%H:%M}"


def message_markdown(body):
    # A clipped or unfinished fenced block must end before the next speaker.
    body = body.strip("\r\n")
    fence = ""
    for line in body.splitlines():
        match = re.fullmatch(r" {0,3}(`{3,}|~{3,})(.*)", line)
        if not match:
            continue
        marker, tail = match.groups()
        if fence:
            if marker.startswith(fence) and not tail.strip():
                fence = ""
        elif marker[0] == "~" or "`" not in tail:
            fence = marker
    return body + "\n" + fence if fence else body


def dialogue(entries, query, earlier, later):
    query = query.strip()
    parts = ["…"] if earlier else []
    context_limit = 450 if query and any(focus for _, _, _, focus in entries) else 3500
    for role, body, sent_at_ms, focus in entries:
        label = {"user": "Вы", "assistant": "Ассистент"}.get(role, "Реплика")
        if sent_at_ms:
            label += f" · {message_time(sent_at_ms)}"
        excerpt = highlighted_excerpt(body, query) if focus else ""
        if excerpt:
            parts.append(f"**{label} · ⬅️**\n\n{excerpt}")
            continue
        if len(body) > context_limit:
            body = body[:context_limit] + "…"
        parts.append(f"**{label}**\n\n{message_markdown(body)}")
    if later:
        parts.append("…")
    return "\n\n".join(parts) or "Текст сообщений недоступен."


def preview_dir():
    return Path(tempfile.gettempdir()) / ("alfred-codex-chat-previews-" + str(os.getuid()))


def start_cleanup(root):
    # One short-lived sleeper per user, shared by successive queries.
    with (root / ".cleanup").open("a") as owner:
        try:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        subprocess.Popen([sys.executable, "-B", __file__, "--cleanup", str(owner.fileno())],
                         pass_fds=(owner.fileno(),), start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def expire(root, idle_seconds=1800, owner_fd=None):
    while True:
        with (root / ".generation").open("r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            deadline = os.fstat(lock.fileno()).st_mtime + idle_seconds
            remaining = deadline - time.time()
            if remaining <= 0:
                for path in root.iterdir():
                    if path.suffix in (".md", ".txt") or path.name.startswith(".write-"):
                        path.unlink()
                if owner_fd is not None:
                    os.close(owner_fd)
                return
        time.sleep(remaining)


def publish(items, started):
    try:
        write_quicklook(items, started)
    except OSError:
        # The chat link remains usable if temporary storage is unavailable.
        pass
    finally:
        for item in items:
            item.pop("_preview", None)


def preview_filename(title, digest):
    # Keep the filename readable, unique and safe as a single path component.
    title = re.sub(r"[/:\x00-\x1f\x7f]", " ", title)
    title = " ".join(title.split()).encode()[:180].decode(errors="ignore").strip(" .")
    return f"{title or 'Чат'} · {digest[:12]}.md"


def write_quicklook(items, started):
    root = preview_dir()
    root.mkdir(mode=0o700, exist_ok=True)
    if root.is_symlink() or root.stat().st_uid != os.getuid():
        raise OSError("Недоступна личная временная папка предпросмотра")
    with (root / ".generation").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        lock.seek(0)
        last = lock.read().strip()
        current = set()
        for item in items:
            if last and int(last) > started:
                continue
            text = item["_preview"]
            digest = hashlib.sha256((item["uid"] + "\0" + text).encode()).hexdigest()
            path = root / preview_filename(item["title"], digest)
            if not path.exists():
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=root, prefix=".write-", delete=False) as f:
                    f.write(text)
                os.replace(f.name, path)
            current.add(path)
            item["quicklookurl"] = str(path)
        if last and int(last) > started:
            return
        lock.seek(0)
        lock.truncate()
        lock.write(str(started))
        lock.flush()
        if current:
            start_cleanup(root)
        for path in root.iterdir():
            if (path.suffix in (".md", ".txt") or path.name.startswith(".write-")) and path not in current:
                path.unlink()


if __name__ == "__main__" and sys.argv[1:2] == ["--cleanup"]:
    expire(preview_dir(), owner_fd=int(sys.argv[2]))
