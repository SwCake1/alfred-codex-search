import hashlib
import json
import math
import os
import re
import select
import shutil
import socket
import ssl
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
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
    def __init__(self, detail, *, title="Облачный поиск недоступен"):
        super().__init__(detail)
        self.title = title


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class Session:
    token: str = field(repr=False)
    account_id: str
    cache_scope: str


def routing_probe(family):
    # Without credentials this endpoint normally answers 401. Only collect the HTTP status.
    try:
        result = subprocess.run(
            ["/usr/bin/curl", "-q", family, "--silent", "--max-time", "1.5", "--output", os.devnull,
             "--write-out", "%{http_code}", ORIGIN + "/backend-api/wham/accounts/check"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=2,
        )
        if result.returncode == 0:
            return result.stdout
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def routing_error():
    with ThreadPoolExecutor(max_workers=2) as pool:
        ipv4, ipv6 = pool.map(routing_probe, ("-4", "-6"))
    for family, status, other in (("IPv6", ipv6, ipv4), ("IPv4", ipv4, ipv6)):
        if status == b"403" and other == b"401":
            return CloudUnavailable(
                f"Проверьте маршрут {family} в настройках сети или VPN, затем повторите поиск.",
                title=f"ChatGPT отклонил подключение по {family} (HTTP 403)",
            )
    detail = ("chatgpt.com вернул HTTP 403 по IPv4 и IPv6. Проверьте подключение и VPN."
              if ipv4 == ipv6 == b"403" else "Сбой account/read (RPC -32603). Проверьте доступ к chatgpt.com.")
    return CloudUnavailable(detail, title="Codex CLI не определил сервер рабочего пространства")


def http_error(code, retry_after=""):
    if code == 401:
        return CloudUnavailable("Выполните codex login и повторите поиск.",
                                title="ChatGPT отклонил авторизацию (HTTP 401)")
    if code == 403:
        return CloudUnavailable("Проверьте доступ к ChatGPT в текущей сети и рабочем пространстве.",
                                title="ChatGPT отказал в доступе (HTTP 403)")
    if code == 429:
        retry = "Повторите поиск чуть позже."
        if re.fullmatch(r"[0-9]{1,6}", retry_after):
            retry = f"Повторите поиск через {retry_after} с."
        return CloudUnavailable(retry, title="Слишком много запросов к ChatGPT (HTTP 429)")
    if 500 <= code < 600:
        return CloudUnavailable("Повторите поиск чуть позже.",
                                title=f"Сервис ChatGPT временно недоступен (HTTP {code})")
    return CloudUnavailable(f"Сервер ChatGPT вернул HTTP {code}.")


def cli_error(method, error):
    code = error.get("code")
    message = error.get("message")
    if method == "account/read":
        if code == -32603 and message == "workspace routing discovery failed":
            return routing_error()
        if message == "workspace routing discovery unauthorized (401)":
            return http_error(401)
        if message == "selected workspace missing from routing discovery":
            return CloudUnavailable("Проверьте выбранное рабочее пространство в Codex.",
                                    title="ChatGPT не нашёл выбранное рабочее пространство")
        if message == "workspace routing discovery timed out":
            return CloudUnavailable("Проверьте подключение и повторите поиск.",
                                    title="Истекло время ожидания рабочего пространства ChatGPT")
    if code == -32601:
        return CloudUnavailable(f"Обновите Codex CLI. Команда {method} недоступна (RPC -32601).",
                                title="Версия Codex CLI не поддерживает команду поиска")
    # RPC messages and data can contain credentials. Only expose our method name and a numeric code.
    rpc = f" (RPC {code})" if type(code) is int else ""
    return CloudUnavailable(f"Codex CLI вернул ошибку при вызове {method}{rpc}.")


def chatgpt_session():
    candidates = [Path.home() / ".local/bin/codex", BUNDLED_CLI, shutil.which("codex")]
    cli = next((str(path) for path in candidates if path and os.access(path, os.X_OK)), None)
    if not cli:
        raise CloudUnavailable("Установите Codex CLI и войдите в ChatGPT.")

    try:
        process = subprocess.Popen([cli, "app-server", "--stdio"], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
    except OSError:
        raise CloudUnavailable("Не удалось запустить Codex CLI. Проверьте установку командой codex --version.") from None
    deadline = monotonic() + 6

    def send(message):
        try:
            process.stdin.write(json.dumps(dict(message, jsonrpc="2.0")).encode() + b"\n")
        except BrokenPipeError:
            raise CloudUnavailable(f"Codex CLI закрыл соединение при вызове {message['method']}.") from None

    def request(number, method, params):
        send({"id": number, "method": method, "params": params})
        while select.select([process.stdout], [], [], max(0, deadline - monotonic()))[0]:
            line = process.stdout.readline()
            if not line:
                raise CloudUnavailable(f"Codex CLI завершился до ответа на {method}.")
            try:
                reply = json.loads(line)
            except ValueError:
                raise CloudUnavailable(f"Codex CLI вернул некорректный JSON при вызове {method}.") from None
            if not isinstance(reply, dict):
                raise CloudUnavailable(f"Неверный формат ответа Codex CLI на {method}.")
            if reply.get("id") == number:
                if isinstance(reply.get("error"), dict):
                    raise cli_error(method, reply["error"])
                if not isinstance(reply.get("result"), dict):
                    raise CloudUnavailable(f"Неверный формат ответа Codex CLI на {method}.")
                return reply["result"]
        raise CloudUnavailable(f"Истекло время ожидания ответа Codex CLI на {method}.")

    try:
        request(1, "initialize", {"clientInfo": {"name": "alfred_chat_search", "version": "1.1"},
                                  "capabilities": None})
        send({"method": "initialized"})
        account = request(2, "account/read", {})
        profile = account.get("account") or {}
        if profile.get("type") == "apiKey":
            raise CloudUnavailable("Выполните codex login и выберите вход через ChatGPT.",
                                   title="Codex CLI использует API-ключ")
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
            try:
                return json.load(response)
            except ValueError:
                raise CloudUnavailable("ChatGPT вернул некорректный JSON в ответ на запрос.") from None
    except HTTPError as error:
        with closing(error):
            raise http_error(error.code, error.headers.get("Retry-After", "")) from None
    except OSError as error:
        reason = error.reason if isinstance(error, URLError) else error
        if isinstance(reason, socket.gaierror):
            raise CloudUnavailable("DNS не смог определить адрес сервера. Проверьте подключение.",
                                   title="Не удалось найти chatgpt.com") from None
        if isinstance(reason, ssl.SSLCertVerificationError):
            raise CloudUnavailable("Не удалось проверить сертификат chatgpt.com. Проверьте настройки сети и прокси.") from None
        if isinstance(reason, (TimeoutError, socket.timeout)):
            raise CloudUnavailable("ChatGPT не ответил вовремя. Повторите поиск.") from None
        raise CloudUnavailable("Не удалось подключиться к chatgpt.com. Проверьте подключение и VPN.") from None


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
        items.append((chat_id, row.get("title") or "", updated_ms, bool(row.get("is_archived")),
                      unescape(snippet), row.get("conversation_origin")))
    return items
