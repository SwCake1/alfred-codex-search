import json
import math
import os
import re
import select
import shutil
import subprocess
from contextlib import closing
from html import unescape
from pathlib import Path
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID


ORIGIN = "https://chatgpt.com"
BUNDLED_CLI = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"


class CloudUnavailable(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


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
        if (account.get("account") or {}).get("type") != "chatgpt":
            raise CloudUnavailable("Войдите в ChatGPT с помощью codex login.")
        route = account.get("workspaceRouting") or {}
        if (route.get("backendOrigin") or "").rstrip("/") != ORIGIN or not route.get("chatgptAccountId"):
            raise CloudUnavailable("Для этого рабочего пространства адрес поиска не подтверждён.")
        auth = request(3, "getAuthStatus", {"includeToken": True, "refreshToken": False})
        if auth.get("authMethod") != "chatgpt" or not auth.get("authToken"):
            raise CloudUnavailable("Проверьте вход в ChatGPT с помощью codex login status.")
        return auth["authToken"], route["chatgptAccountId"]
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


def request_json(path):
    token, account_id = chatgpt_session()
    url = ORIGIN + "/backend-api/" + path
    req = Request(url, headers={"Accept": "application/json", "Authorization": "Bearer " + token,
                                "ChatGPT-Account-ID": account_id, "User-Agent": "Alfred-Chat-Search/1.1"})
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


def search(query):
    data = request_json("conversations/search?" + urlencode({"query": query}))
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise CloudUnavailable("Формат ответа API поиска изменился.")

    items = []
    for row in data["items"]:
        if not isinstance(row, dict):
            continue
        try:
            chat_id = str(UUID(str(row.get("conversation_id", ""))))
        except ValueError:
            continue
        payload = row.get("payload") or {}
        snippet = payload.get("snippet") if isinstance(payload, dict) else ""
        snippet = re.sub(r"</?(?:em|mark|b|strong)>", "", str(snippet or ""), flags=re.I)
        updated = row.get("update_time")
        # The search API reports Unix seconds. A missing date sorts last within its tier.
        updated_ms = 0
        if isinstance(updated, (int, float)) and math.isfinite(updated) and 0 < updated < 253402300799:
            updated_ms = int(updated * 1000)
        anchor = (payload.get("message_id") or "") if isinstance(payload, dict) else ""
        items.append((chat_id, row.get("title") or "", updated_ms, bool(row.get("is_archived")), unescape(snippet), anchor))
    return items
