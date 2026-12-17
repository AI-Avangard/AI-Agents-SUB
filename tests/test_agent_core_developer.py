"""Агент «Разработчик»: ограничения инструментов, жизненный цикл ветки/worktree и полный цикл через Agent Core.

Настоящий Claude Agent SDK и API Anthropic не вызываются: вместо developer_worker.py запускается
имитация, которая правит файлы в рабочей копии и пишет result.json так же, как настоящий процесс.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_core import developer, developer_worker as worker
from agent_core.config import CodeWorkspace, load_settings
from agent_core.developer_worker import path_problem, tool_decision
from agent_core.tools import ToolContext, ToolPermissionDenied
from agent_core_support import MEMBER, OWNER, PROJECT, Env

FAKE_KEY = {"ANTHROPIC_API_KEY": "test-placeholder-not-a-key"}
GIT_ID = ["-c", "user.name=Test", "-c", "user.email=test@example.invalid"]

FAKE_WORKER = r'''
import json, sys
from pathlib import Path
run_dir = Path(sys.argv[1])
spec = json.loads((run_dir / "spec.json").read_text(encoding="utf-8"))
cwd = Path(spec["cwd"])
prompt = spec["prompt"]
(run_dir / "heartbeat").write_text("x", encoding="utf-8")
events = []
if "NOCHANGE" not in prompt:
    calc = cwd / "calc.py"
    calc.write_text(calc.read_text(encoding="utf-8") + "\n\ndef div(a, b):\n    return a / b\n", encoding="utf-8")
    (cwd / "tests" / "test_div.py").write_text(
        "import unittest\nfrom calc import div\n\n\nclass DivTests(unittest.TestCase):\n"
        "    def test_div(self):\n        self.assertEqual(div(6, 3), 2)\n", encoding="utf-8")
    if "CONFLICT" in prompt:
        (cwd / "README.md").write_text("# изменено агентом\n", encoding="utf-8")
    events.append({"type": "tool_use", "name": "Edit", "target": "calc.py"})
with (run_dir / "events.jsonl").open("w", encoding="utf-8") as fh:
    for e in events:
        fh.write(json.dumps(e) + "\n")
result = {"status": "finished", "subtype": "success", "is_error": False, "num_turns": 4, "total_cost_usd": 0.12,
          "tool_calls": len(events), "test_runs": 1, "denied": 0, "files_touched": ["calc.py"], "errors": [],
          "summary": "Добавлена функция div и тест на неё."}
(run_dir / "result.json").write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
'''


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *GIT_ID, *args], cwd=str(repo), check=True, capture_output=True,
                          text=True, encoding="utf-8").stdout


def make_git_repo(root: Path) -> Path:
    repo = root / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "README.md").write_text("# Калькулятор\n", encoding="utf-8")
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "tests" / "test_calc.py").write_text(
        "import unittest\nfrom calc import add\n\n\nclass CalcTests(unittest.TestCase):\n"
        "    def test_add(self):\n        self.assertEqual(add(2, 2), 4)\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".env\n", encoding="utf-8")
    (repo / ".env").write_text("API_TOKEN=secret-value\n", encoding="utf-8")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init")
    return repo


class WorkerGuardTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="dev_guard_")).resolve()
        (self.root / "src").mkdir()

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def decide(self, name, **tool_input):
        return tool_decision(name, tool_input, self.root, self.root)

    def test_allowed_inside_worktree(self):
        self.assertIsNone(self.decide("Read", file_path="src/app.py"))
        self.assertIsNone(self.decide("Edit", file_path=str(self.root / "src" / "app.py")))
        self.assertIsNone(self.decide("Glob", pattern="**/*.py"))
        self.assertIsNone(self.decide("Grep", pattern="def ", path="src"))
        self.assertIsNone(self.decide("Read", file_path=".env.example"))
        self.assertIsNone(self.decide("mcp__arch__run_tests"))

    def test_denied_outside_secrets_git_and_tools(self):
        self.assertIn("вне рабочей копии", self.decide("Read", file_path="../outside.txt"))
        self.assertIn("вне рабочей копии", self.decide("Write", file_path=str(self.root.parent / "x.py")))
        self.assertIn("вне рабочей копии", self.decide("Grep", pattern="x", path=str(Path.home())))
        self.assertIn(".git", self.decide("Edit", file_path=".git/config"))
        self.assertIn("секрет", self.decide("Read", file_path=".env"))
        self.assertIn("секрет", self.decide("Read", file_path="config/db_password.txt"))
        self.assertIn("не разрешён", self.decide("Bash", command="dir"))
        self.assertIn("не разрешён", self.decide("WebFetch", url="https://example.com"))
        self.assertIsNotNone(self.decide("Glob", pattern="../**/*"))
        self.assertIsNotNone(self.decide("Glob", pattern="C:/Windows/*"))
        self.assertIsNotNone(self.decide("Grep", pattern="x", glob="../*"))

    def test_path_problem_relative_to_cwd(self):
        sub = self.root / "src"
        self.assertIsNone(path_problem(self.root, sub, "app.py"))
        self.assertIsNone(path_problem(self.root, sub, "../README.md"))
        self.assertIsNotNone(path_problem(self.root, sub, "../../outside.md"))


class DeveloperSettingsTests(unittest.TestCase):
    def test_settings_defaults_and_limits(self):
        root = Path(tempfile.mkdtemp(prefix="dev_cfg_"))
        try:
            settings = load_settings(root, {})
            self.assertEqual(settings.developer_model, "claude-opus-5-5")
            self.assertEqual(settings.developer_effort, "high")
            self.assertTrue(str(settings.developer_python).startswith(str(root.resolve() / "developer" / "venv")))
            settings = load_settings(root, {"ARCH_AGENT_DEVELOPER_EFFORT": "turbo",
                                            "ARCH_AGENT_DEVELOPER_MAX_BUDGET_USD": "100000",
                                            "ARCH_AGENT_DEVELOPER_MODEL": "claude-sonnet-5-5"})
            self.assertEqual(settings.developer_effort, "high")
            self.assertEqual(settings.developer_max_budget_usd, 500)
            self.assertEqual(settings.developer_model, "claude-sonnet-5-5")
            self.assertIn("claude-agent-sdk", developer.configuration_problem(settings))
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_key_required(self):
        settings = mock.Mock(developer_python=Path(sys.executable))
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": ""}):
            self.assertIn("ANTHROPIC_API_KEY", developer.configuration_problem(settings))
        with mock.patch.dict(os.environ, FAKE_KEY):
            self.assertIsNone(developer.configuration_problem(settings))

    def test_local_mode_needs_no_key_and_hides_cloud_key(self):
        root = Path(tempfile.mkdtemp(prefix="dev_local_"))
        try:
            settings = load_settings(root, {"ARCH_AGENT_DEVELOPER_PROVIDER": "ollama",
                                            "ARCH_AGENT_DEVELOPER_PYTHON": sys.executable})
            self.assertEqual(settings.developer_provider, "ollama")
            self.assertEqual(settings.developer_model, "qwen3-coder:30b")
            self.assertTrue(developer.is_local(settings))
            with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "real-cloud-key-must-not-leak"}):
                self.assertIsNone(developer.configuration_problem(settings))
                env = developer.worker_env(settings)
            self.assertEqual(env["ANTHROPIC_API_KEY"], "")
            self.assertEqual(env["ANTHROPIC_BASE_URL"], settings.ollama_url)
            self.assertEqual(env["ANTHROPIC_DEFAULT_HAIKU_MODEL"], "qwen3-coder:30b")
            self.assertEqual(env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"], "1")
            with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": ""}):
                self.assertIsNone(developer.configuration_problem(settings))
            unknown = load_settings(root, {"ARCH_AGENT_DEVELOPER_PROVIDER": "openai"})
            self.assertEqual(unknown.developer_provider, "anthropic")
            self.assertEqual(unknown.developer_model, "claude-opus-5-5")
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_system_prompt_modes(self):
        plain = worker.system_prompt({"system_mode": "plain", "system_append": "ПРАВИЛА"})
        self.assertIsInstance(plain, str)
        self.assertIn("mcp__arch__run_tests", plain)
        self.assertTrue(plain.endswith("ПРАВИЛА"))
        preset = worker.system_prompt({"system_append": "ПРАВИЛА"})
        self.assertEqual(preset["preset"], "claude_code")

    def test_worker_env_has_no_arch_secrets(self):
        root = Path(tempfile.mkdtemp(prefix="dev_env_"))
        try:
            settings = load_settings(root, {})
            with mock.patch.dict(os.environ, {**FAKE_KEY, "ARCH_DEV_TEAM_INTERNAL_TOKEN": "s3cr3t",
                                              "DB_PASSWORD": "s3cr3t"}):
                env = developer.worker_env(settings)
            self.assertEqual(env["ANTHROPIC_API_KEY"], FAKE_KEY["ANTHROPIC_API_KEY"])
            self.assertNotIn("ARCH_DEV_TEAM_INTERNAL_TOKEN", env)
            self.assertNotIn("DB_PASSWORD", env)
            self.assertTrue(env["CLAUDE_CONFIG_DIR"].startswith(str(settings.developer_dir.resolve())))
        finally:
            shutil.rmtree(root, ignore_errors=True)


class _FakeWorkerMixin:
    def start_fake(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="dev_repo_"))
        self.repo = make_git_repo(self.tmp)
        worker = self.tmp / "fake_worker.py"
        worker.write_text(FAKE_WORKER, encoding="utf-8")
        self.patches = [mock.patch.object(developer, "WORKER", worker), mock.patch.dict(os.environ, FAKE_KEY)]
        for patch in self.patches:
            patch.start()

    def stop_fake(self):
        for patch in reversed(self.patches):
            patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def wait_finished(self, settings, run_id, timeout=60):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status = developer.run_status(settings, run_id)
            if status["state"] != "running":
                return status
            time.sleep(0.2)
        self.fail("имитация агента не завершилась")


class DeveloperLifecycleTests(_FakeWorkerMixin, unittest.TestCase):
    def setUp(self):
        self.start_fake()
        self.settings = load_settings(self.tmp / "data", {"ARCH_AGENT_DEVELOPER_PYTHON": sys.executable})
        self.workspace = CodeWorkspace(PROJECT, self.repo, "python -m unittest discover -s tests")

    def tearDown(self):
        self.stop_fake()

    def start(self, run_id="dev-sub0001", prompt="Добавь функцию деления"):
        return developer.start_run(self.settings, self.workspace, run_id=run_id, task_id="task-1",
                                   subtask_id="sub0001", project_id=PROJECT, prompt=prompt)

    def test_branch_changes_tests_and_merge(self):
        base = git(self.repo, "rev-parse", "HEAD").strip()
        run = self.start()
        self.assertEqual((run["branch"], run["base_branch"], run["base_commit"]), ("arch-dev/dev-sub0001", "main", base))
        self.assertFalse((Path(run["worktree"]) / ".env").exists(), "игнорируемые секреты в worktree не попадают")
        self.assertTrue(self.start()["adopted"], "повторный запуск находит существующий")
        status = self.wait_finished(self.settings, run["run_id"])
        self.assertEqual(status["state"], "finished")

        fin = developer.finish_run(self.settings, run["run_id"], self.workspace)
        self.assertTrue(fin["changed"])
        self.assertEqual({f["path"] for f in fin["files"]}, {"calc.py", "tests/test_div.py"})
        self.assertIn("def div", fin["diff"])
        self.assertTrue(fin["tests"]["passed_run"], fin["tests"]["output"])
        self.assertEqual(fin["tests"]["total"], 2)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD").strip(), base, "основной репозиторий не тронут")
        self.assertNotIn("def div", (self.repo / "calc.py").read_text(encoding="utf-8"))

        merged = developer.merge_run(self.settings, run["run_id"])
        self.assertTrue(merged["merged"])
        self.assertIn("def div", (self.repo / "calc.py").read_text(encoding="utf-8"))
        self.assertIn("Merge arch-dev/dev-sub0001", git(self.repo, "log", "-1", "--format=%s"))
        self.assertFalse(Path(run["worktree"]).exists(), "рабочая копия удалена после слияния")
        self.assertNotIn("arch-dev/dev-sub0001", git(self.repo, "branch", "--list"))
        self.assertTrue(developer.merge_run(self.settings, run["run_id"])["already"])

    def test_discard_keeps_branch_and_repo(self):
        base = git(self.repo, "rev-parse", "HEAD").strip()
        run = self.start()
        self.wait_finished(self.settings, run["run_id"])
        developer.finish_run(self.settings, run["run_id"], self.workspace)
        result = developer.discard_run(self.settings, run["run_id"])
        self.assertEqual(result["branch_kept"], "arch-dev/dev-sub0001")
        self.assertFalse(Path(run["worktree"]).exists())
        self.assertIn("arch-dev/dev-sub0001", git(self.repo, "branch", "--list"))
        self.assertEqual(git(self.repo, "rev-parse", "HEAD").strip(), base)

    def test_no_changes(self):
        run = self.start(prompt="NOCHANGE только посмотри код")
        self.wait_finished(self.settings, run["run_id"])
        fin = developer.finish_run(self.settings, run["run_id"], self.workspace)
        self.assertFalse(fin["changed"])
        self.assertEqual(fin["files"], [])
        with self.assertRaises(developer.DeveloperError):
            developer.merge_run(self.settings, run["run_id"])

    def test_merge_refused_on_other_branch_and_conflict_aborted(self):
        run = self.start(prompt="CONFLICT поменяй README")
        self.wait_finished(self.settings, run["run_id"])
        developer.finish_run(self.settings, run["run_id"], self.workspace)
        git(self.repo, "checkout", "-q", "-b", "feature")
        with self.assertRaises(developer.DeveloperError) as ctx:
            developer.merge_run(self.settings, run["run_id"])
        self.assertIn("feature", str(ctx.exception))
        git(self.repo, "checkout", "-q", "main")
        (self.repo / "README.md").write_text("# изменено человеком\n", encoding="utf-8")
        git(self.repo, "commit", "-q", "-am", "human edit")
        head = git(self.repo, "rev-parse", "HEAD").strip()
        with self.assertRaises(developer.DeveloperError) as ctx:
            developer.merge_run(self.settings, run["run_id"])
        self.assertIn("Слияние не выполнено", str(ctx.exception))
        self.assertEqual(git(self.repo, "rev-parse", "HEAD").strip(), head)
        self.assertEqual(git(self.repo, "status", "--porcelain", "--untracked-files=no").strip(), "",
                         "после неудачного слияния репозиторий чистый")

    def test_stale_process_reported_failed(self):
        run_id = "dev-stale01"
        rdir = developer.run_dir(self.settings, run_id)
        rdir.mkdir(parents=True)
        developer.save_run(self.settings, {"run_id": run_id, "task_id": "t", "project_id": PROJECT})
        old = time.time() - developer.HEARTBEAT_STALE_SECONDS - 10
        os.utime(rdir / "run.json", (old, old))
        self.assertEqual(developer.run_status(self.settings, run_id)["state"], "failed")
        with self.assertRaises(developer.DeveloperError):
            developer.run_dir(self.settings, "../escape")


PLAN = {"rationale": "Изменить код и проверить", "subtasks": [
    {"key": "implement", "title": "Добавить деление", "description": "Функция div и тест на неё",
     "role": "code_change", "depends_on": [], "expected_output": "Ветка с изменениями"}]}


class DeveloperFlowTests(_FakeWorkerMixin, unittest.TestCase):
    def setUp(self):
        self.start_fake()
        self.env = Env(code_workspaces={PROJECT: CodeWorkspace(PROJECT, self.repo)},
                       developer_python=Path(sys.executable), developer_poll_interval=0)
        self.env.llm.plan_override = PLAN
        self.svc = self.env.service

    def tearDown(self):
        self.env.close()
        self.stop_fake()

    def wait_for(self, task_id, predicate, timeout=90):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.env.run()
            task = self.svc.get_task(self.env.user(OWNER), task_id)
            if predicate(task):
                return task
            time.sleep(0.2)
        self.fail(f"задача не дошла до нужного состояния: {task['status']}")

    def approve(self, task, kind, decision="approve"):
        approval = [a for a in task["approvals"] if a["kind"] == kind and a["status"] == "PENDING"][0]
        self.svc.decide_approval(self.env.user(OWNER), approval["id"], decision)

    def run_until_merge_approval(self):
        task_id = self.svc.create_task(self.env.user(OWNER), PROJECT, "Добавь в calc.py функцию деления с тестом")["id"]
        task = self.wait_for(task_id, lambda t: any(a["status"] == "PENDING" for a in t["approvals"]))
        if any(a["kind"] == "plan" and a["status"] == "PENDING" for a in task["approvals"]):
            self.approve(task, "plan")
        return self.wait_for(task_id, lambda t: any(a["kind"] == "merge" and a["status"] == "PENDING"
                                                    for a in t["approvals"]) or t["status"] in ("FAILED", "BLOCKED"))

    def test_owner_approves_merge(self):
        task = self.run_until_merge_approval()
        sub = [s for s in task["subtasks"] if s["role"] == "code_change"][0]
        self.assertEqual(sub["status"], "WAITING_APPROVAL", sub.get("error"))
        approval = [a for a in task["approvals"] if a["kind"] == "merge"][0]
        self.assertTrue(approval["details"]["tests_passed"])
        self.assertEqual({f["path"] for f in approval["details"]["files"]}, {"calc.py", "tests/test_div.py"})
        self.assertNotIn("def div", (self.repo / "calc.py").read_text(encoding="utf-8"), "до решения репозиторий не меняется")

        self.approve(task, "merge")
        task = self.wait_for(task["id"], lambda t: t["status"] in ("COMPLETED", "FAILED", "BLOCKED"))
        self.assertEqual(task["status"], "COMPLETED", task["error"])
        self.assertIn("def div", (self.repo / "calc.py").read_text(encoding="utf-8"))
        result = [s for s in task["subtasks"] if s["role"] == "code_change"][0]["result"]
        kinds = {e["kind"] for e in result["evidence"]}
        self.assertTrue({"tool_result", "model_claim", "action"} <= kinds)
        self.assertEqual(result["data"]["decision"], "approved")
        verification = [p for p in task["phases"] if p["phase"] == "verification"][0]
        self.assertTrue(all(c["passed"] for c in verification["data"]["checks"]), verification["data"]["checks"])

    def test_owner_rejects(self):
        task = self.run_until_merge_approval()
        head = git(self.repo, "rev-parse", "HEAD").strip()
        self.approve(task, "merge", "reject")
        task = self.wait_for(task["id"], lambda t: [s for s in t["subtasks"] if s["role"] == "code_change"][0]
                             ["status"] in ("BLOCKED", "COMPLETED", "FAILED"))
        sub = [s for s in task["subtasks"] if s["role"] == "code_change"][0]
        self.assertEqual(sub["status"], "BLOCKED")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD").strip(), head)

    def test_member_cannot_use_developer(self):
        task_id = self.svc.create_task(self.env.user(MEMBER), PROJECT, "Добавь функцию")["id"]
        roles = self.env.runtime.services.planning_roles(self.env.task(task_id))
        self.assertNotIn("code_change", roles, "Разработчик доступен только владельцу проекта")
        agent = self.env.runtime.registry.get("developer")
        ctx = ToolContext(user_id=MEMBER, project_id=PROJECT, task_id=task_id, subtask_id="sub-x", agent=agent)
        with self.assertRaises(ToolPermissionDenied):
            self.env.runtime.tools.invoke(ctx, "developer_start", {"prompt": "Добавь функцию деления"})

    def test_merge_requires_human_approval(self):
        from agent_core.tools import ApprovalRequired
        task_id = self.svc.create_task(self.env.user(OWNER), PROJECT, "Добавь функцию")["id"]
        agent = self.env.runtime.registry.get("developer")
        ctx = ToolContext(user_id=OWNER, project_id=PROJECT, task_id=task_id, subtask_id="sub-x", agent=agent)
        with self.assertRaises(ApprovalRequired):
            self.env.runtime.tools.invoke(ctx, "developer_merge", {"run_id": "dev-sub-x"})

    def test_not_planned_without_key(self):
        task_id = self.svc.create_task(self.env.user(OWNER), PROJECT, "Добавь функцию")["id"]
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": ""}):
            roles = self.env.runtime.services.planning_roles(self.env.task(task_id))
        self.assertNotIn("code_change", roles)


if __name__ == "__main__":
    unittest.main()
