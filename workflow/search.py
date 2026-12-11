import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import datetime
from operator import itemgetter
from pathlib import Path

import cloud
import local_index
import previews
from codex_history import read_only
from matching import clean, cloud_rank, excerpt, normalize


BUNDLE = "local.vsamokhin.codex-chat-search"
DEFAULT_CACHE = Path.home() / "Library/Caches/com.runningwithcrayons.Alfred/Workflow Data" / BUNDLE
CACHE = Path(os.environ.get("alfred_workflow_cache", DEFAULT_CACHE))
CACHE_FILENAME = "chat-search-v1.sqlite"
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


def split_project_filter(query):
    match = PROJECT_FILTER.search(query)
    if not match:
        return query, None
    project = match[1] if match[1] is not None else match[2]
    return clean(query[:match.start()] + " " + query[match.end():]), normalize(project)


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


def ranked_item(chat_id, title, date_ms, archived, body, rank, query, *, source, content, project, origin):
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
    title = title or f"Чат {source}"
    result = {
        "uid": url,
        "title": title,
        "_preview": previews.document(title, content, query if rank < 3 else ""),
        "subtitle": " · ".join(part for part in (label, project, date, "Архив" if archived else "", summary) if part),
        "arg": url,
        "mods": {"cmd": cmd},
        "icon": {"path": "local.png" if local else "icon.png"},
    }
    return (rank, -date_ms), result


def indexed_matches(cache, query, project):
    matches = []
    for row, (entries, earlier, later) in local_index.matches(cache, query, project, CHAT_LIMIT):
        chat_id, title, date_ms, archived, folder, originator, body, rank = row
        content = previews.dialogue(entries, query, earlier, later)
        matches.append(ranked_item(chat_id, title, date_ms, archived, body, rank, query,
                                   source="Codex", content=content, project=folder, origin=originator))
    return matches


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
        content = previews.cloud_fragment(snippet, normalized, rank)
        matches.append(ranked_item(chat_id, title, updated_ms, archived, snippet, rank, normalized,
                                   source="ChatGPT", content=content, project=folder, origin=origin))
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
            with local_index.updated_index(CACHE / CACHE_FILENAME) as cache:
                matches = indexed_matches(cache, normalized, project)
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
    pending = search_cloud and staged and os.environ.get("cx_pending_query") != pending_query
    if pending:
        status_notices.insert(0, {"title": "Ищу в облачных чатах…", "valid": False, "icon": {"path": "icon.png"}})
    elif search_cloud:
        try:
            remote_matches, remote_problems = cloud_matches(query, normalized, project)
            matches.extend(remote_matches)
            problems.extend(remote_problems)
        except cloud.CloudUnavailable as error:
            status_notices.insert(0, {**notice(error.title, str(error)), "icon": {"path": "icon.png"}})
        except (OSError, ValueError, KeyError, TypeError):
            status_notices.insert(0, notice("Облачный поиск недоступен", "Не удалось прочитать ответ сервера или Codex CLI."))
    matches.sort(key=itemgetter(0))
    unique = {}
    for _, item in matches:
        unique.setdefault(item["uid"], item)
    items = list(unique.values())
    previews.publish(items, started)
    items = status_notices + items + problems
    response = {"items": items or [notice("Чаты не найдены", "Попробуйте другое слово или фразу")],
                "skipknowledge": True, "variables": {"cx_pending_query": pending_query if pending else ""}}
    if pending:
        response["rerun"] = 0.35
    return response


def main():
    os.umask(0o077)
    if sys.argv[1:] == ["--index"]:
        data = local_index.index_stats(CACHE / CACHE_FILENAME)
    else:
        query = clean(sys.argv[2][:400]) if len(sys.argv) > 2 else ""
        data = results(query, sys.argv[1:2] == ["--alfred"])
    print(json.dumps(data, ensure_ascii=False))


if __name__ == "__main__":
    main()
