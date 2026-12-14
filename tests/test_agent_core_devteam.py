"""Agent Core ↔ DEV TEAM: адаптер API, подтверждение patch, защита от дублей и чужих запусков."""
import unittest
from unittest.mock import Mock

import requests

from agent_core.devteam import (DevTeamAdapter, DevTeamAuthError, DevTeamConflict, DevTeamNotConfigured,
                                DevTeamUnavailable, run_tag)
from agent_core.service import Forbidden
from agent_core.tools import ToolContext, ToolPermissionDenied
from agent_core_support import ADMIN, MEMBER, OWNER, PROJECT, Env

TASK = "Исправь ошибку в функции сложения калькулятора и прогони тесты"


class DevTeamFlowTests(unittest.TestCase):
    def setUp(self):
        self.env = Env(devteam=True)
        self.svc = self.env.service
        self.owner = self.env.user(OWNER)

    def tearDown(self):
        self.env.close()

    def link(self, devteam_project="dt-project-1"):
        self.svc.link_devteam(self.owner, PROJECT, devteam_project)

    def run_to_patch_approval(self):
        self.link()
        task_id = self.svc.create_task(self.owner, PROJECT, TASK)["id"]
        self.env.run()
        plan = [a for a in self.svc.get_task(self.owner, task_id)["approvals"] if a["kind"] == "plan"][0]
        self.svc.decide_approval(self.owner, plan["id"], "approve")
        self.env.run()
        task = self.svc.get_task(self.owner, task_id)
        patch = [a for a in task["approvals"] if a["kind"] == "patch"][0]
        return task_id, patch

    def test_development_not_planned_without_link(self):
        task_id = self.svc.create_task(self.owner, PROJECT, TASK)["id"]
        self.env.run()
        plan_prompt = [c for c in self.env.llm.calls if c["title"] == "arch_task_plan"][0]["prompt"]
        self.assertNotIn("роль development", plan_prompt)
        self.assertEqual(self.env.devteam.created, 0)
        self.assertEqual(self.env.task(task_id)["status"], "COMPLETED")

    def test_link_rules(self):
        with self.assertRaises(Forbidden):
            self.svc.link_devteam(self.env.user(MEMBER), PROJECT, "dt-project-1")
        self.link()
        self.assertEqual(self.svc.devteam_info(self.env.user(MEMBER), PROJECT)["link"]["devteam_project_id"],
                         "dt-project-1")
        self.assertFalse(self.svc.devteam_info(self.env.user(MEMBER), PROJECT)["can_link"])

    def test_full_cycle_with_owner_approval(self):
        task_id, patch = self.run_to_patch_approval()
        self.assertEqual(self.env.task(task_id)["status"], "WAITING_APPROVAL")
        self.assertEqual(patch["details"]["qa_status"], "PASS")
        member_patch = [a for a in self.svc.get_task(self.env.user(MEMBER), task_id)["approvals"]
                        if a["kind"] == "patch"][0]
        self.assertFalse(member_patch["can_decide"])
        with self.assertRaises(Forbidden):
            self.svc.decide_approval(self.env.user(MEMBER), patch["id"], "approve")
        self.assertEqual(self.env.devteam.approved, [], "без решения владельца patch не применяется")
        self.svc.decide_approval(self.owner, patch["id"], "approve", "проверил отчёт")
        self.env.run()
        task = self.svc.get_task(self.owner, task_id)
        self.assertEqual(task["status"], "COMPLETED", task["error"])
        self.assertEqual(len(self.env.devteam.approved), 1)
        self.assertEqual(self.env.devteam.created, 1)
        dev = [s for s in task["subtasks"] if s["role"] == "development"][0]
        kinds = [e["kind"] for e in dev["result"]["evidence"]]
        self.assertIn("action", kinds)
        self.assertIn("tool_result", kinds)
        self.assertIn("devteam_report", {a["kind"] for a in task["artifacts"]})
        tag = run_tag(dev["id"])
        self.assertIn(tag, self.env.devteam.runs[dev["external_ref"]]["description"])

    def test_patch_rejected_by_owner_blocks_task(self):
        task_id, patch = self.run_to_patch_approval()
        self.svc.decide_approval(self.owner, patch["id"], "reject", "не то исправление")
        self.env.run()
        task = self.env.task(task_id)
        self.assertEqual(task["status"], "BLOCKED")
        self.assertEqual(len(self.env.devteam.rejected), 1)
        self.assertEqual(self.env.devteam.approved, [])

    def test_devteam_failure_is_reported(self):
        self.env.devteam.final_status = "BLOCKED"
        self.link()
        task_id = self.svc.create_task(self.owner, PROJECT, TASK)["id"]
        self.env.run()
        plan = self.svc.get_task(self.owner, task_id)["approvals"][0]
        self.svc.decide_approval(self.owner, plan["id"], "approve")
        self.env.run()
        task = self.svc.get_task(self.owner, task_id)
        self.assertEqual(task["status"], "FAILED")
        dev = [s for s in task["subtasks"] if s["role"] == "development"][0]
        self.assertEqual(dev["status"], "FAILED")
        self.assertIn("BLOCKED", dev["error"])
        self.assertTrue([a for a in task["artifacts"] if a["kind"] == "devteam_report"])

    def test_no_duplicate_run_after_restart(self):
        self.link()
        task_id = self.svc.create_task(self.owner, PROJECT, TASK)["id"]
        self.env.run()
        plan = self.svc.get_task(self.owner, task_id)["approvals"][0]
        self.svc.decide_approval(self.owner, plan["id"], "approve")
        store = self.env.runtime.store
        # Процесс «упал» сразу после создания запуска в DEV TEAM, не успев сохранить его id
        orchestrator = self.env.runtime.orchestrator
        original = orchestrator._apply_step

        def crash_after_submit(task, sub, agent, step):
            if step.external_ref:
                raise SystemExit("crash")
            return original(task, sub, agent, step)
        orchestrator._apply_step = crash_after_submit
        try:
            self.env.run()
        except SystemExit:
            pass
        self.assertEqual(self.env.devteam.created, 1)
        with store.tx() as con:  # аренда упавшего процесса истекает через 30 с
            con.execute("UPDATE runtime_lease SET expires_at='2000-01-01T00:00:00+00:00'")
        self.env.runtime = self.env.make_runtime()
        self.svc = self.env.service
        self.env.run()
        self.assertEqual(self.env.devteam.created, 1, "после перезапуска найден существующий запуск, дубля нет")
        dev = [s for s in store.subtasks(task_id) if s["role"] == "development"][0]
        self.assertEqual(dev["status"], "WAITING_APPROVAL")
        events = [e["message"] for e in store.events(task_id) if e["event"] == "agent_note"]
        self.assertTrue(any("ранее созданный" in m for m in events))

    def test_devteam_unavailable_waits_then_blocks(self):
        self.link()
        task_id = self.svc.create_task(self.owner, PROJECT, TASK)["id"]
        self.env.run()
        plan = self.svc.get_task(self.owner, task_id)["approvals"][0]
        self.svc.decide_approval(self.owner, plan["id"], "approve")
        self.env.devteam.ready = False
        self.env.run()
        dev = [s for s in self.env.runtime.store.subtasks(task_id) if s["role"] == "development"][0]
        self.assertEqual(dev["status"], "WAITING_AGENT")
        self.assertEqual(self.env.task(task_id)["status"], "WAITING_AGENT")
        self.env.settings.waiting_agent_timeout = 0
        self.env.run()
        self.assertEqual(self.env.task(task_id)["status"], "BLOCKED")
        self.env.settings.waiting_agent_timeout = 900
        self.env.devteam.ready = True
        executor = self.env.runtime.services.executors["devteam"]
        executor._health_cache = None
        self.svc.retry_task(self.owner, task_id)
        self.env.run()
        self.assertEqual(self.env.task(task_id)["status"], "WAITING_APPROVAL")

    def test_foreign_devteam_run_is_denied(self):
        self.link()
        other = self.env.devteam.create_run("dt-project-2", "чужой запуск")
        task_id = self.svc.create_task(self.owner, PROJECT, "Проанализируй проект и подготовь план работ")["id"]
        dev = self.env.runtime.registry.get("devteam_pipeline")
        ctx = ToolContext(OWNER, PROJECT, task_id, None, dev)
        with self.assertRaises(ToolPermissionDenied):
            self.env.runtime.tools.invoke(ctx, "devteam_get_run", {"run_id": other["id"]})

    def test_member_cannot_run_development_agent(self):
        self.link()
        member = self.env.user(MEMBER)
        task_id = self.svc.create_task(member, PROJECT, TASK)["id"]
        self.env.run()
        plan_prompt = [c for c in self.env.llm.calls if c["title"] == "arch_task_plan"][0]["prompt"]
        self.assertNotIn("роль development", plan_prompt, "участнику (не владельцу) DEV TEAM не предлагается")
        self.assertEqual(self.env.devteam.created, 0)
        self.assertIn(self.env.task(task_id)["status"], ("COMPLETED", "WAITING_APPROVAL"))


class DevTeamAdapterTests(unittest.TestCase):
    TOKEN = "t" * 64

    def make(self, response=None, exc=None):
        session = Mock()
        if exc:
            session.request.side_effect = exc
        else:
            session.request.return_value = response
        return DevTeamAdapter("http://127.0.0.1:8780", self.TOKEN, session=session), session

    @staticmethod
    def response(status, body):
        r = Mock()
        r.status_code = status
        r.ok = status < 400
        r.json.return_value = body
        r.text = str(body)
        return r

    def test_requires_loopback_and_token(self):
        with self.assertRaises(DevTeamNotConfigured):
            DevTeamAdapter("http://192.168.10.124:8780", self.TOKEN)
        with self.assertRaises(DevTeamNotConfigured):
            DevTeamAdapter("http://127.0.0.1:8780", "short")
        with self.assertRaises(DevTeamNotConfigured):
            DevTeamAdapter("", "")

    def test_sends_internal_token_and_creates_run(self):
        adapter, session = self.make(self.response(202, {"id": "abc123def", "status": "QUEUED"}))
        run = adapter.create_run("p1", "описание задачи")
        self.assertEqual(run["id"], "abc123def")
        kwargs = session.request.call_args.kwargs
        self.assertEqual(kwargs["headers"]["X-ARCH-Internal-Token"], self.TOKEN)
        self.assertEqual(kwargs["json"], {"project_id": "p1", "description": "описание задачи"})

    def test_error_mapping(self):
        adapter, _ = self.make(self.response(409, {"detail": "active run"}))
        with self.assertRaises(DevTeamConflict):
            adapter.create_run("p1", "описание задачи")
        adapter, _ = self.make(self.response(401, {"detail": "Unauthorized"}))
        with self.assertRaises(DevTeamAuthError):
            adapter.health()
        adapter, _ = self.make(exc=requests.ConnectionError("private detail"))
        with self.assertRaises(DevTeamUnavailable) as ctx:
            adapter.health()
        self.assertNotIn("private detail", str(ctx.exception))
        adapter, _ = self.make(self.response(503, {}))
        with self.assertRaises(DevTeamUnavailable):
            adapter.get_run("abc123def")


if __name__ == "__main__":
    unittest.main()
