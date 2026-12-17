"""Сквозная проверка через HTTP: настоящий app/main.py ARCH + uvicorn + имитация Ollama по HTTP.

Проверяет то, что видит пользователь: вход по сессии ARCH, постановку задачи через API,
фоновое выполнение (рабочие потоки, не синхронный режим), права, скачивание отчёта, интерфейс.
Реальная база ARCH, Ollama и DEV TEAM не используются: всё во временном каталоге.
"""
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    import requests
    import uvicorn
    from fastapi import APIRouter
except ImportError:  # pragma: no cover
    uvicorn = None

from agent_core_support import FakeLLM


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeOllama:
    """HTTP-сервер с API Ollama (/api/tags, /api/chat), ответы — от FakeLLM."""

    def __init__(self):
        self.llm = FakeLLM()
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code, body):
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path == "/api/tags":
                    self._send(200, {"models": [{"name": "qwen2.5:14b"}]})
                else:
                    self._send(404, {})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append(body)
                system = body["messages"][0]["content"]
                prompt = body["messages"][1]["content"]
                data, _ = outer.llm.chat_json(system, prompt, body["format"], 0.1, None)
                self._send(200, {"model": body["model"], "message": {"role": "assistant",
                                                                      "content": json.dumps(data, ensure_ascii=False)},
                                 "prompt_eval_count": 900, "eval_count": 150, "total_duration": 2_000_000_000,
                                 "done_reason": "stop"})

        self.server = ThreadingHTTPServer(("127.0.0.1", free_port()), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()


@unittest.skipIf(uvicorn is None, "нужны fastapi, uvicorn и requests из окружения ARCH")
class AgentCoreHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.ollama = FakeOllama()
        cls.saved_env = dict(os.environ)
        os.environ.update({
            "ARCH_DATA_DIR": cls.tmp.name, "ARCH_SECRET_KEY": "test-secret-key-0123456789",
            "ARCH_ADMIN_USERNAME": "admin", "ARCH_ADMIN_PASSWORD": "AdminPass123!",
            "ARCH_AGENT_OLLAMA_URL": cls.ollama.url, "ARCH_AGENT_OLLAMA_MODEL": "qwen2.5:14b",
            "ARCH_AGENT_POLL_INTERVAL_SECONDS": "0.1", "ARCH_AGENT_MONITOR_INTERVAL_SECONDS": "0.2",
            "ARCH_AGENT_RETRY_BACKOFF_SECONDS": "0", "ARCH_AGENT_RESULT_APPROVAL": "never",
            "ARCH_DEV_TEAM_BASE_URL": "", "ARCH_DEV_TEAM_INTERNAL_TOKEN": "",
        })
        # База знаний (Learning Agent) в этом тесте не нужна — подменяем её пустым модулем.
        stub = types.ModuleType("app.learning_integration")
        stub.create_learning_router = lambda dep: APIRouter()
        stub.start_learning_runtime = lambda: None
        stub.stop_learning_runtime = lambda runtime: None
        cls.saved_module = sys.modules.get("app.learning_integration")
        sys.modules["app.learning_integration"] = stub
        sys.modules.pop("app.main", None)
        from app import main as arch_main
        cls.arch_main = arch_main
        cls.port = free_port()
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.server = uvicorn.Server(uvicorn.Config(arch_main.app, host="127.0.0.1", port=cls.port,
                                                   log_level="warning", lifespan="on"))
        cls.thread = threading.Thread(target=cls.server.run, daemon=True)
        cls.thread.start()
        deadline = time.time() + 20
        while not cls.server.started and time.time() < deadline:
            time.sleep(0.05)
        assert cls.server.started, "uvicorn не запустился"

    @classmethod
    def tearDownClass(cls):
        cls.server.should_exit = True
        cls.thread.join(timeout=15)
        cls.ollama.close()
        if cls.saved_module is not None:
            sys.modules["app.learning_integration"] = cls.saved_module
        else:
            sys.modules.pop("app.learning_integration", None)
        sys.modules.pop("app.main", None)
        os.environ.clear()
        os.environ.update(cls.saved_env)
        # Windows не даёт удалить SQLite-файл, пока незакрытое соединение ARCH не собрано сборщиком мусора.
        import gc
        for _ in range(20):
            gc.collect()
            try:
                cls.tmp.cleanup()
                break
            except PermissionError:
                time.sleep(0.25)
        else:
            shutil.rmtree(cls.tmp.name, ignore_errors=True)

    def login(self, username, password):
        session = requests.Session()
        r = session.post(f"{self.base}/api/auth/login", json={"username": username, "password": password})
        self.assertEqual(r.status_code, 200, r.text)
        return session

    def test_full_http_flow(self):
        admin = self.login("admin", "AdminPass123!")
        for login, name in (("gip", "ГИП"), ("architect", "Архитектор"), ("stranger", "Посторонний")):
            r = admin.post(f"{self.base}/api/users", json={"username": login, "display_name": name,
                                                           "password": "Password123!"})
            self.assertEqual(r.status_code, 200, r.text)
        gip = self.login("gip", "Password123!")
        architect = self.login("architect", "Password123!")
        stranger = self.login("stranger", "Password123!")
        project = gip.post(f"{self.base}/api/projects", json={"name": "ЖК Алатау", "description": "Стадия П"}).json()
        pid = project["id"]
        self.assertEqual(gip.post(f"{self.base}/api/projects/{pid}/members", json={"username": "architect"}).status_code, 200)
        upload = gip.post(f"{self.base}/api/projects/{pid}/files",
                          files={"file": ("brief.md", "# ТЗ\nЖилой комплекс на 240 квартир.".encode("utf-8"))})
        self.assertEqual(upload.status_code, 200, upload.text)

        self.assertEqual(requests.get(f"{self.base}/api/agent-core/status").status_code, 401)
        status = architect.get(f"{self.base}/api/agent-core/status").json()
        self.assertTrue(status["running"])
        self.assertTrue(status["llm"]["health"]["ok"])

        r = architect.post(f"{self.base}/api/agent-core/tasks",
                           json={"project_id": pid, "request": "Проанализируй проект и подготовь план работ"})
        self.assertEqual(r.status_code, 201, r.text)
        task_id = r.json()["id"]
        self.assertEqual(stranger.post(f"{self.base}/api/agent-core/tasks",
                                       json={"project_id": pid, "request": "Проанализируй чужой проект"}).status_code, 404)

        deadline = time.time() + 60
        task = None
        while time.time() < deadline:
            task = architect.get(f"{self.base}/api/agent-core/tasks/{task_id}").json()
            if task["status"] in ("COMPLETED", "FAILED", "BLOCKED", "CANCELLED"):
                break
            time.sleep(0.2)
        self.assertEqual(task["status"], "COMPLETED", json.dumps(task.get("error"), ensure_ascii=False))
        self.assertEqual([s["status"] for s in task["subtasks"]], ["COMPLETED"] * 3)

        self.assertEqual(stranger.get(f"{self.base}/api/agent-core/tasks/{task_id}").status_code, 404)
        self.assertEqual(stranger.get(f"{self.base}/api/agent-core/tasks").json(), [])
        final = [a for a in task["artifacts"] if a["kind"] == "final_report"][0]
        doc = gip.get(f"{self.base}/api/agent-core/tasks/{task_id}/artifacts/{final['id']}")
        self.assertEqual(doc.status_code, 200)
        self.assertIn("Независимая проверка", doc.content.decode("utf-8"))
        self.assertEqual(stranger.get(f"{self.base}/api/agent-core/tasks/{task_id}/artifacts/{final['id']}").status_code, 404)

        self.assertEqual(architect.patch(f"{self.base}/api/agent-core/agents/analyst", json={"enabled": False}).status_code, 403)
        self.assertEqual(admin.patch(f"{self.base}/api/agent-core/agents/analyst", json={"enabled": False}).status_code, 200)
        self.assertEqual(admin.patch(f"{self.base}/api/agent-core/agents/analyst", json={"enabled": True}).status_code, 200)
        agents = architect.get(f"{self.base}/api/agent-core/agents").json()
        self.assertEqual(len(agents), 15)  # 10 базовых + 5 агентов разработки и тестирования

        # Ollama получила num_ctx и JSON-схему; документ пришёл в блоке недоверенных данных
        self.assertTrue(all(req["options"]["num_ctx"] >= 2048 and req["format"] for req in self.ollama.requests))
        self.assertTrue(all(req["options"]["num_predict"] == 4096 for req in self.ollama.requests),
                        "длина ответа модели ограничена")
        analysis_prompt = [r for r in self.ollama.requests if r["format"].get("title") == "arch_agent_analysis"][0]
        self.assertIn("<<<ДАННЫЕ: документ brief.md>>>", analysis_prompt["messages"][1]["content"])

        page = gip.get(f"{self.base}/").text
        self.assertIn('id="agentsView"', page)
        self.assertIn("/static/agents.js", page)
        self.assertEqual(gip.get(f"{self.base}/static/agents.js").status_code, 200)
        self.assertEqual(gip.get(f"{self.base}/api/health").json()["status"], "ok")

    def test_devteam_status_messages_are_readable(self):
        gip = self.login("admin", "AdminPass123!")
        pid = gip.post(f"{self.base}/api/projects", json={"name": "Проверка", "description": ""}).json()["id"]
        r = gip.get(f"{self.base}/api/projects/{pid}/dev-team/status")
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.json()["detail"], "Интеграция DEV TEAM не настроена")


if __name__ == "__main__":
    unittest.main()
