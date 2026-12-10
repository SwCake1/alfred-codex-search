import hashlib
import json
import math
import os
import re
import select
import shutil
import subprocess
import tempfile
from contextlib import closing
from dataclasses import dataclass, field
from html import unescape
from pathlib import Path
from time import monotonic, time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID


ORIGIN = "https://chatgpt.com"
BUNDLED_CLI = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
PROJECT_CACHE_TTL = 300


class CloudUnavailable(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class Session:
    token: str = field(repr=False)
    account_id: str
    cache_scope: str


def chatgpt_session():
    candidates = [Path.home() / ".local/bin/codex", BUNDLED_CLI, shutil.which("codex")]
    cli = next((str(path) for path in candidates if path and os.access(path, os.X_OK)), None)
    if not cli:
        raise CloudUnavailable("Установите Codex CLI и войдите в ChatGPT.")

    process = subprocess.Popen([cli, "app-server", "--stdio"], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
    deadline = monotonic() + 6

    def send(message):
        process.stdin.write(json.dumps(dict(message, jsonrpc="2.0")).encode() + b"\n")

    def request(number, method, params):
        send({"id": number, "method": method, "params": params})
        while select.select([process.stdout], [], [], max(0, deadline - monotonic()))[0]:
            line = process.stdout.readline()
            if not line:
                break
            reply = json.loads(line)
            if reply.get("id") == number:
                if "error" in reply:
                    raise CloudUnavailable("Codex CLI отклонил запрос к текущей сессии.")
                return reply["result"]
        raise CloudUnavailable("Codex CLI не ответил вовремя.")

    try:
        request(1, "initialize", {"clientInfo": {"name": "alfred_chat_search", "version": "1.1"},
                                  "capabilities": None})
        send({"method": "initialized"})
        account = request(2, "account/read", {})
        profile = account.get("account") or {}
        if profile.get("type") != "chatgpt":
            raise CloudUnavailable("Войдите в ChatGPT с помощью codex login.")
        route = account.get("workspaceRouting") or {}
        if (route.get("backendOrigin") or "").rstrip("/") != ORIGIN or not route.get("chatgptAccountId"):
            raise CloudUnavailable("Для этого рабочего пространства адрес поиска не подтверждён.")
        auth = request(3, "getAuthStatus", {"includeToken": True, "refreshToken": False})
        if auth.get("authMethod") != "chatgpt" or not auth.get("authToken"):
            raise CloudUnavailable("Проверьте вход в ChatGPT с помощью codex login status.")
        token = auth["authToken"]
        account_id = route["chatgptAccountId"]
        user = profile.get("email") or token
        scope = hashlib.sha256((account_id + "\0" + user).encode()).hexdigest()
        return Session(token, account_id, scope)
    finally:
        process.stdin.close()
        process.stdout.close()
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def request_json(path, session=None):
    if session is None:
        session = chatgpt_session()
    url = ORIGIN + "/backend-api/" + path
    req = Request(url, headers={"Accept": "application/json", "Authorization": "Bearer " + session.token,
                                "ChatGPT-Account-ID": session.account_id, "User-Agent": "Alfred-Chat-Search/1.1"})
    try:
        with build_opener(NoRedirect()).open(req, timeout=6) as response:
            return json.load(response)
    except HTTPError as error:
        with closing(error):
            hints = {401: "Codex запросил повторный вход в ChatGPT.", 403: "Сервер отказал в доступе.",
                     429: "Слишком много запросов. Повторите поиск чуть позже."}
            raise CloudUnavailable(hints.get(error.code, f"Сервер вернул HTTP {error.code}.")) from None
    except (URLError, TimeoutError, OSError):
        raise CloudUnavailable("Проверьте подключение и повторите запрос.") from None


def project_catalog(cache_dir, session):
    path = cache_dir / "cloud-projects-v1.json"
    try:
        with path.open(encoding="utf-8") as stream:
            age = time() - os.fstat(stream.fileno()).st_mtime
            if 0 <= age < PROJECT_CACHE_TTL:
                cached = json.load(stream)
                entries = cached["projects"]
                if (cached["scope"] == session.cache_scope and isinstance(entries, dict)
                        and all(isinstance(name, str) for name in entries.values())):
                    return entries
    except (OSError, ValueError, KeyError, TypeError):
        pass

    projects = {}
    params = {"conversations_per_gizmo": 0}
    seen_cursors = set()
    while True:
        data = request_json("gizmos/snorlax/sidebar?" + urlencode(params), session)
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise CloudUnavailable("Не удалось прочитать каталог проектов ChatGPT.")
        for item in data["items"]:
            try:
                gizmo = item["gizmo"]["gizmo"]
                project_id, name = gizmo["id"], gizmo["display"]["name"]
            except (KeyError, TypeError):
                continue
            if isinstance(project_id, str) and project_id.startswith("g-p-") and isinstance(name, str) and name.strip():
                projects[project_id] = name
        cursor = data.get("cursor")
        if not cursor:
            break
        if not isinstance(cursor, str) or cursor in seen_cursors:
            raise CloudUnavailable("Не удалось получить следующую страницу проектов ChatGPT.")
        seen_cursors.add(cursor)
        params["cursor"] = cursor

    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=cache_dir, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                json.dump({"scope": session.cache_scope, "projects": projects}, stream, ensure_ascii=False)
                stream.flush()
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
    except OSError:
        # The fetched catalog remains usable if the cache cannot be written.
        pass
    return projects


def search(query, project_id=None, session=None):
    params = {"query": query}
    if project_id is not None:
        params["gizmo_id"] = project_id
    return conversation_rows(request_json("conversations/search?" + urlencode(params), session), "conversation_id")


def recent_in_project(project_id, limit, session):
    path = f"gizmos/{quote(project_id, safe='')}/conversations?" + urlencode({"limit": limit})
    return conversation_rows(request_json(path, session), "id")


def conversation_rows(data, id_field):
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise CloudUnavailable("Формат ответа API поиска изменился.")

    items = []
    for row in data["items"]:
        if not isinstance(row, dict):
            continue
        try:
            chat_id = str(UUID(str(row.get(id_field, ""))))
        except ValueError:
            continue
        payload = row.get("payload") or {}
        snippet = payload.get("snippet") if isinstance(payload, dict) else ""
        snippet = re.sub(r"</?(?:em|mark|b|strong)>", "", str(snippet or row.get("snippet") or ""), flags=re.I)
        updated = row.get("update_time")
        # The search API reports Unix seconds. A missing date sorts last within its tier.
        updated_ms = 0
        if isinstance(updated, (int, float)) and math.isfinite(updated) and 0 < updated < 253402300799:
            updated_ms = int(updated * 1000)
        anchor = (payload.get("message_id") or "") if isinstance(payload, dict) else ""
        items.append((chat_id, row.get("title") or "", updated_ms, bool(row.get("is_archived")),
                      unescape(snippet), anchor, row.get("conversation_origin")))
    return items
