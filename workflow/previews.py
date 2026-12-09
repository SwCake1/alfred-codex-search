import fcntl
import hashlib
import os
import re
import string
import subprocess
import sys
import time
import tempfile
from pathlib import Path


def local_context(db, chat_id, anchor, radius):
    fields = "SELECT id, role, body FROM messages WHERE chat_id = ?"
    if anchor is None:
        rows = db.execute(fields + " ORDER BY id DESC LIMIT ?", (chat_id, 2 * radius + 1)).fetchall()
        return [(role, body, False) for _, role, body in reversed(rows)]
    previous = db.execute(fields + " AND id <= ? ORDER BY id DESC LIMIT ?",
                          (chat_id, anchor, radius + 1)).fetchall()
    following = db.execute(fields + " AND id > ? ORDER BY id LIMIT ?", (chat_id, anchor, radius)).fetchall()
    return [(role, body, mid == anchor) for mid, role, body in list(reversed(previous)) + following]


def document(title, content):
    # A chat title is a literal label, even if it contains Markdown punctuation.
    title = " ".join(title.split())
    title = "".join("\\" + char if char in string.punctuation else char for char in title)
    return f"# {title}\n\n{content}\n"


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


def dialogue(entries, compact=False):
    parts = []
    for role, body, focus in entries:
        label = "Вы" if role == "user" else "Ассистент"
        if focus:
            label += " · Совпадение"
        if compact and not focus and len(body) > 3500:
            body = body[:3500] + "…"
        parts.append(f"**{label}**\n\n{message_markdown(body)}")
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


def publish(items, query, started):
    for item in items:
        item["variables"].update(preview_url=item["arg"], preview_title=item["title"], preview_query=query)
        item["mods"] = {"cmd": {"valid": True, "subtitle": "Читать диалог в Alfred"}}
    try:
        write_quicklook(items, started)
    except OSError:
        # Opening a chat or its Text View still works when temporary storage is unavailable.
        pass
    finally:
        for item in items:
            item.pop("_preview", None)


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
            text = document(item["title"], item["_preview"])
            digest = hashlib.sha256((item["uid"] + "\0" + text).encode()).hexdigest()
            path = root / (digest + ".md")
            if not path.exists():
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=root, prefix=".write-", delete=False) as f:
                    f.write(text)
                os.replace(f.name, path)
            current.add(path)
            item["quicklookurl"] = str(path)
            item["variables"]["preview_file"] = str(path)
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
