#!/usr/bin/python3 -B
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import UUID

import cloud
import previews
import search


def cloud_context(chat_id, anchor, query):
    data = cloud.request_json("conversation/" + str(UUID(chat_id)))
    nodes = data.get("mapping") or {}
    if not nodes:
        return []
    def lineage(node):
        ids = []
        seen = set()
        while node in nodes and node not in seen:
            ids.append(node)
            seen.add(node)
            node = nodes[node].get("parent")
        return ids[::-1]

    ids = lineage(data.get("current_node"))
    if anchor in nodes and anchor not in ids:
        ids = lineage(anchor)
        seen = set(ids)
        while True:
            children = [n for n in (nodes[ids[-1]].get("children") or []) if n in nodes and n not in seen]
            if not children:
                break
            ids.append(children[-1])
            seen.add(ids[-1])
    visible = []
    for nid in ids:
        msg = nodes[nid].get("message") or {}
        role = (msg.get("author") or {}).get("role")
        meta = msg.get("metadata") or {}
        if (role not in ("user", "assistant") or msg.get("channel") in ("analysis", "summary")
                or meta.get("is_visually_hidden_from_conversation") or msg.get("recipient") not in (None, "all")):
            continue
        content = msg.get("content") or {}
        if content.get("content_type") not in ("text", "multimodal_text"):
            continue
        text = "\n".join(p for p in content.get("parts", []) if isinstance(p, str))
        if text.strip():
            visible.append((nid, role, text))
    hit = next((i for i, (n, _, _) in enumerate(visible) if n == anchor), None)
    if hit is None and query:
        possible = [(search.cloud_rank("", body, query), -i) for i, (_, _, body) in enumerate(visible)]
        if possible and min(possible)[0] < 5:
            hit = -min(possible)[1]
    start = max(0, len(visible) - 9) if hit is None else max(0, hit - 4)
    stop = len(visible) if hit is None else hit + 5
    return [(role, text, i == hit) for i, (_, role, text) in enumerate(visible) if start <= i < stop]


def main():
    title = os.getenv("preview_title", "Предпросмотр чата")
    url = os.getenv("preview_url", "")
    anchor = os.getenv("preview_anchor", "")
    try:
        prefix, chat_id = url.rsplit("/", 1)
        chat_id = str(UUID(chat_id))
        if prefix == "codex://threads":
            with closing(search.read_only(search.CACHE / "chat-search-v1.sqlite")) as db:
                rows = previews.local_context(db, chat_id, int(anchor) if anchor else None, radius=4)
        elif prefix == cloud.ORIGIN + "/c":
            query = os.getenv("preview_query", "") if os.getenv("preview_body_match") else ""
            rows = cloud_context(chat_id, anchor, search.normalize(query))
        else:
            raise ValueError("unknown source")
        if not rows:
            raise ValueError("empty context")
        response = previews.document(title, previews.dialogue(rows))
    except (OSError, ValueError, KeyError, TypeError, cloud.CloudUnavailable, sqlite3.Error):
        path = Path(os.getenv("preview_file", ""))
        notice = "Не удалось загрузить диалог."
        response = previews.document(title, notice)
        if path.parent == previews.preview_dir() and path.suffix in (".md", ".txt"):
            try:
                response = notice + "\n\n" + path.read_text()
            except OSError:
                pass
    print(json.dumps({"response": response, "footer": "Esc — вернуться к результатам"}, ensure_ascii=False))


if __name__ == "__main__":
    main()
