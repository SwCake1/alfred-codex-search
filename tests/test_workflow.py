import fcntl
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

WORKFLOW = Path(__file__).resolve().parents[1] / "workflow"
sys.path.insert(0, str(WORKFLOW))
import cloud
import codex_history
import previews
import search


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.codex = self.root / "codex"
        self.cache = self.root / "cache"
        self.sessions = self.codex / "sessions"
        self.sessions.mkdir(parents=True)
        self.preview_dir = self.root / f"alfred-codex-chat-previews-{os.getuid()}"
        self.preview_dir.mkdir()
        owner = (self.preview_dir / ".cleanup").open("a")
        self.addCleanup(owner.close)
        fcntl.flock(owner, fcntl.LOCK_EX)
        self.env = dict(os.environ, CODEX_HOME=str(self.codex), alfred_workflow_cache=str(self.cache),
                        TMPDIR=str(self.root), cx_pending_query="")

    def run_workflow(self, *args):
        raw = subprocess.check_output([sys.executable, "-B", str(WORKFLOW / "search.py"), *args],
                                      env=self.env)
        return json.loads(raw)

    def chat(self, number, title, project, messages, originator="codex-tui"):
        chat_id = f"00000000-0000-0000-0000-{number:012d}"
        with (self.codex / "session_index.jsonl").open("a") as index:
            print(json.dumps({"id": chat_id, "thread_name": title}), file=index)
        records = [{"type": "session_meta", "payload": {"cwd": f"/work/{project}", "originator": originator}}]
        for minute, (role, text) in enumerate(messages):
            records.append({"type": "response_item", "timestamp": f"2024-03-12T10:{minute:02d}:00Z",
                            "payload": {"type": "message", "role": role,
                                        "content": [{"type": "text", "text": text}]}})
        path = self.sessions / f"rollout-{chat_id}.jsonl"
        path.write_text("".join(json.dumps(record) + "\n" for record in records))
        return chat_id

    def test_index_refresh_and_ranked_project_results(self):
        self.chat(1, "Ёлка", "My App", [("user", "до"), ("assistant", "вот ёлка"), ("user", "после")])
        self.chat(2, "Второй чат", "My App", [("user", "ёлка в лесу")])
        other = self.chat(3, "Другая ёлка", "Elsewhere", [("user", "ёлка")])
        self.assertEqual(self.run_workflow("--index"), {"chats": 3, "with_text": 3, "messages": 5})
        items = self.run_workflow("--alfred", 'project:"my app" l:Ёлка')["items"]
        self.assertEqual([i["title"] for i in items], ["Ёлка", "Второй чат"])
        self.assertIn("По названию", items[0]["subtitle"])
        self.assertFalse(items[0]["mods"]["cmd"]["valid"])
        preview = Path(items[0]["quicklookurl"]).read_text()
        self.assertIn("# **Ёлка**", preview)
        self.assertIn("вот **ёлка**", preview)
        self.assertIn("до", preview)
        self.assertIn("после", preview)
        (self.sessions / f"rollout-{other}.jsonl").unlink()
        self.assertEqual(self.run_workflow("--index"), {"chats": 2, "with_text": 2, "messages": 4})

    def test_projected_text_and_image_only_timestamp(self):
        chat_id = self.chat(1, "Проекция", "App", [("user", "текст из журнала")])
        with closing(sqlite3.connect(self.codex / "thread_history_1.sqlite")) as db, db:
            db.execute("CREATE TABLE thread_history_projection_state (thread_id, next_rollout_ordinal)")
            db.execute("INSERT INTO thread_history_projection_state VALUES (?, 2)", (chat_id,))
            db.execute("CREATE TABLE thread_items (thread_id, rollout_ordinal, item_type, item_json, created_at_ms)")
            for number, item in enumerate([{"type": "agentMessage", "text": "текст из проекции"},
                                           {"type": "userMessage", "content": [{"type": "image"}]}]):
                db.execute("INSERT INTO thread_items VALUES (?, ?, ?, ?, ?)",
                           (chat_id, number, item["type"], json.dumps(item), 1700000000000 + number * 86400000))
        self.assertEqual(self.run_workflow("--index"), {"chats": 1, "with_text": 1, "messages": 1})
        with closing(sqlite3.connect(self.cache / "chat-search-v1.sqlite")) as db:
            self.assertEqual(db.execute("SELECT body FROM messages").fetchone(), ("текст из проекции",))
            self.assertEqual(db.execute("SELECT last_message_ms FROM chats").fetchone(), (1700086400000,))

    def test_offline_index_with_legacy_message_columns(self):
        self.chat(1, "Архив", "Old", [("user", "сохранено")])
        self.cache.mkdir()
        with closing(sqlite3.connect(self.cache / "chat-search-v1.sqlite")) as db:
            db.executescript("""
                CREATE TABLE chats (id TEXT PRIMARY KEY, title, search_title, updated_ms, archived, project, revision);
                CREATE TABLE messages (id INTEGER PRIMARY KEY, chat_id, body, search_body);
                INSERT INTO chats VALUES ('00000000-0000-0000-0000-000000000001','Архив','архив',0,1,'Old','v1');
                INSERT INTO messages VALUES (1,'00000000-0000-0000-0000-000000000001','сохранено','сохранено');
            """)
        # A read-only fallback can be used even before a schema migration has committed.
        with patch.object(search, "CACHE", self.cache):
            matches = search.saved_local_matches("сохранено", "old")
        self.assertEqual(len(matches), 1)
        self.assertIn("**Реплика · ⬅️**", matches[0][1]["_preview"])
        self.assertEqual(self.run_workflow("--index"), {"chats": 1, "with_text": 1, "messages": 1})
        self.codex.rename(self.root / "offline")
        items = self.run_workflow("--alfred", "l:сохранено")["items"]
        self.assertEqual([item["title"] for item in items], ["История пока не обновилась", "Архив"])
        self.assertIn("**Вы", Path(items[1]["quicklookurl"]).read_text())

    def test_rerun_and_source_hints(self):
        self.chat(1, "Запрос", "App", [])
        pending = self.run_workflow("--alfred", "запрос")
        self.assertEqual(pending["variables"], {"cx_pending_query": "запрос"})
        self.assertEqual(pending["rerun"], 0.35)
        self.assertEqual([i["title"] for i in pending["items"]], ["Ищу в истории ChatGPT…", "Запрос"])
        for query, title in [("p:", "Укажите проект после p:"), ("l: с:а", "Выберите один источник"),
                             ("с:", "Введите запрос для поиска в ChatGPT")]:
            self.assertEqual(self.run_workflow("--alfred", query)["items"][0]["title"], title)

    def test_local_history_keeps_client_labels_and_native_links(self):
        clients = {"codex_work_desktop": "Work на Mac", "Codex Desktop": "Codex на Mac",
                   "codex-tui": "Codex CLI", "codex_exec": "Codex Exec", "codex_vscode": "Codex в VS Code"}
        ids = {name: self.chat(n, name, "App", [], originator=name) for n, name in enumerate(clients, 1)}
        items = self.run_workflow("--alfred", "l:")["items"]
        self.assertEqual({i["title"] for i in items}, set(clients))
        for item in items:
            name = item["title"]
            self.assertEqual(item["subtitle"], clients[name] + " · App")
            self.assertEqual(item["arg"], "codex://threads/" + ids[name])
            self.assertEqual(item["icon"]["path"], "local.png")
            self.assertFalse(item["mods"]["cmd"]["valid"])

    def test_chatgpt_label_is_independent_of_conversation_origin(self):
        rows = [{"conversation_id": f"00000000-0000-0000-0000-{n:012d}", "title": "План", **fields}
                for n, fields in enumerate([{"conversation_origin": "tpp"}, {"conversation_origin": "flora"},
                                            {"conversation_origin": "unknown"}, {}], 1)]
        with patch.object(cloud, "request_json", return_value={"items": rows}):
            matches, problems = search.cloud_matches("План", "план", None)
        self.assertFalse(problems)
        self.assertEqual(len(matches), len(rows))
        for _, item in matches:
            self.assertEqual(item["subtitle"], "ChatGPT · По названию")
            self.assertEqual(item["icon"]["path"], "icon.png")
            self.assertTrue(item["arg"].startswith("https://chatgpt.com/c/"))

    def test_cloud_project_ranking_and_browser_action(self):
        session = cloud.Session("test", "account", "scope")
        chat_id = "00000000-0000-0000-0000-000000000001"
        data = {"items": [{"conversation_id": chat_id, "title": "План", "snippet": "<em>ёлка</em>",
                           "update_time": 1700000000, "conversation_origin": "tpp"}]}
        with patch.object(cloud, "chatgpt_session", return_value=session), \
                patch.object(cloud, "project_catalog", return_value={"g-p-1": "App", "g-p-2": "Apple"}), \
                patch.object(cloud, "request_json", return_value=data) as request, \
                patch.object(previews, "preview_dir", return_value=self.preview_dir):
            result = search.results("с:ёлка p:App", staged=False)["items"][0]
            self.assertEqual(request.call_count, 1)
            self.assertIn("gizmo_id=g-p-1", request.call_args.args[0])
            self.assertEqual(result["arg"], f"https://chatgpt.com/c/{chat_id}")
            self.assertEqual(result["mods"]["cmd"]["variables"], {"cx_open_in_browser": "1"})
            self.assertTrue(result["subtitle"].startswith("ChatGPT · App · "))
            self.assertIn("> **ёлка**", Path(result["quicklookurl"]).read_text())
            ambiguous = search.results("c: p:ap", staged=False)["items"]
            self.assertEqual(ambiguous[0]["title"], "Уточните имя проекта ChatGPT")
            self.assertEqual(request.call_count, 1)

    def test_completed_rerun_merges_ranks_and_keeps_local_results_on_cloud_error(self):
        self.chat(1, "Заметка", "App", [("user", "вот ёлка")])
        remote = ("00000000-0000-0000-0000-000000000002", "Ёлка", 0, False, "")
        with patch.object(codex_history, "CODEX_HOME", self.codex), patch.object(search, "CACHE", self.cache), \
                patch.object(previews, "preview_dir", return_value=self.preview_dir), \
                patch.dict(os.environ, {"cx_pending_query": "ёлка"}), \
                patch.object(cloud, "search", return_value=[remote, remote]) as request:
            result = search.results("ёлка", staged=True)
            self.assertNotIn("rerun", result)
            self.assertEqual(result["variables"], {"cx_pending_query": ""})
            self.assertEqual([i["title"] for i in result["items"]], ["Ёлка", "Заметка"])
            request.side_effect = cloud.http_error(429, "4")
            items = search.results("ёлка", staged=True)["items"]
            self.assertIn("429", items[0]["title"])
            self.assertIn("4 с.", items[0]["subtitle"])
            self.assertEqual(items[1]["title"], "Заметка")

    def test_saved_index_from_before_project_support(self):
        self.cache.mkdir()
        with closing(sqlite3.connect(self.cache / "chat-search-v1.sqlite")) as db:
            db.executescript("""
                CREATE TABLE chats (id TEXT PRIMARY KEY, title, search_title, updated_ms, archived, revision);
                CREATE TABLE messages (id INTEGER PRIMARY KEY, chat_id, body, search_body);
                INSERT INTO chats VALUES ('abc', 'Поездка', 'поездка', 0, 0, '');
            """)
        with patch.object(search, "CACHE", self.cache):
            for query in ("", "поездка"):
                self.assertEqual(search.saved_local_matches(query, None)[0][1]["title"], "Поездка")
                self.assertEqual(search.saved_local_matches(query, "app"), [])

    def test_quicklook_keeps_newer_generation_and_expires_only_preview_files(self):
        def item(title):
            return {"title": title, "uid": title, "_preview": title}

        with patch.object(previews, "preview_dir", return_value=self.preview_dir):
            first, second = item("первый"), item("второй")
            previews.publish([first], 2)
            previews.publish([second], 1)
            self.assertNotIn("quicklookurl", second)
            self.assertNotIn("_preview", second)
            path = Path(first["quicklookurl"])
            self.assertEqual(path.read_text(), "первый")
            (self.preview_dir / "keep").touch()
            previews.expire(self.preview_dir, idle_seconds=0)
            self.assertFalse(path.exists())
            self.assertTrue((self.preview_dir / "keep").is_file())
