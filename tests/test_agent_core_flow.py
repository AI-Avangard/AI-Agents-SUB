"""Agent Core: сквозные сценарии и обязательные тесты раздела 11 ТЗ (без реальной Ollama)."""
import unittest

from agent_core.service import BadRequest, Conflict, Forbidden, NotFound
from agent_core.state import transition_subtask
from agent_core.tools import ApprovalRequired, ToolContext, ToolPermissionDenied
from agent_core_support import (ADMIN, FOREIGN_PROJECT, INJECTION_TEXT, MEMBER, OUTSIDER, OWNER, PROJECT, Env)

DEMO = "Проанализируй проект и подготовь план работ"


class AgentCoreFlowTests(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        self.svc = self.env.service

    def tearDown(self):
        self.env.close()

    def create(self, user=MEMBER, project=PROJECT, text=DEMO):
        return self.svc.create_task(self.env.user(user), project, text)["id"]

    def prepare(self, task_id):
        """Только анализ и план: задача QUEUED, этапы PENDING, ничего не исполнено."""
        self.env.runtime.orchestrator._phase_analyze(task_id)
        self.assertEqual(self.env.task(task_id)["status"], "QUEUED")

    def start_first_subtask(self, task_id, agent_id="project_context"):
        store = self.env.runtime.store
        sub = store.subtasks(task_id)[0]
        with store.tx() as con:
            transition_subtask(con, sub["id"], "QUEUED")
            transition_subtask(con, sub["id"], "RUNNING", fields={"agent_id": agent_id, "attempt": 1})
        return sub

    # ------------------------------------------------------------------ первая демонстрационная задача
    def test_demo_task_end_to_end(self):
        task_id = self.create()
        self.env.run()
        task = self.svc.get_task(self.env.user(MEMBER), task_id)
        self.assertEqual(task["status"], "COMPLETED", task["error"])
        self.assertEqual(task["task_type"], "planning")
        self.assertEqual([s["role"] for s in task["subtasks"]], ["project_context", "analysis", "report"])
        self.assertTrue(all(s["status"] == "COMPLETED" for s in task["subtasks"]))
        history = [(t["from_status"], t["to_status"]) for t in task["transitions"] if not t["subtask_id"]]
        self.assertEqual([h[1] for h in history],
                         ["CREATED", "ANALYZING", "PLANNING", "QUEUED", "RUNNING", "VERIFYING", "COMPLETED"])
        kinds = {a["kind"] for a in task["artifacts"]}
        self.assertEqual(kinds, {"report", "final_report"})
        verification = [p for p in task["phases"] if p["phase"] == "verification"][0]
        self.assertTrue(all(c["passed"] for c in verification["data"]["checks"]))
        context = task["subtasks"][0]["result"]
        self.assertEqual({e["kind"] for e in context["evidence"]}, {"tool_result"})
        analysis = task["subtasks"][1]["result"]
        self.assertEqual({e["kind"] for e in analysis["evidence"]}, {"model_claim"})
        self.assertNotIn("text", context["data"]["documents"][0], "текст документов не отдаётся в интерфейс")

    def test_documents_are_fenced_as_untrusted_data(self):
        self.create()
        self.env.run()
        prompt = [c for c in self.env.llm.calls if c["title"] == "arch_agent_analysis"][0]
        self.assertIn("ПРАВИЛА БЕЗОПАСНОСТИ", prompt["system"])
        start = prompt["prompt"].index("<<<ДАННЫЕ: документ notes.txt>>>")
        end = prompt["prompt"].index("<<<КОНЕЦ ДАННЫХ>>>", start)
        self.assertIn(INJECTION_TEXT, prompt["prompt"][start:end])

    # ------------------------------------------------------------------ два пользователя с разными правами
    def test_two_users_with_different_rights(self):
        task_id = self.create(user=MEMBER)
        self.env.run()
        self.assertEqual(self.svc.get_task(self.env.user(OWNER), task_id)["status"], "COMPLETED")
        with self.assertRaises(NotFound):
            self.svc.get_task(self.env.user(OUTSIDER), task_id)
        self.assertEqual(self.svc.list_tasks(self.env.user(OUTSIDER)), [])
        with self.assertRaises(NotFound):
            self.svc.task_events(self.env.user(OUTSIDER), task_id)
        artifact = self.env.runtime.store.artifacts(task_id)[0]
        with self.assertRaises(NotFound):
            self.svc.artifact_file(self.env.user(OUTSIDER), task_id, artifact["id"])
        path, _ = self.svc.artifact_file(self.env.user(MEMBER), task_id, artifact["id"])
        self.assertTrue(path.is_file())
        with self.assertRaises(Forbidden):
            self.svc.set_agent_enabled(self.env.user(MEMBER), "analyst", False)
        with self.assertRaises(Forbidden):
            self.svc.cancel_task(self.env.user(MEMBER), self.create(user=OWNER))

    # ------------------------------------------------------------------ доступ к чужому проекту
    def test_foreign_project_access(self):
        with self.assertRaises(NotFound):
            self.create(user=MEMBER, project=FOREIGN_PROJECT)
        with self.assertRaises(NotFound):
            self.svc.list_tasks(self.env.user(MEMBER), project_id=FOREIGN_PROJECT)
        with self.assertRaises(NotFound):
            self.svc.devteam_info(self.env.user(MEMBER), FOREIGN_PROJECT)
        with self.assertRaises(BadRequest):
            self.create(text="коротко")

    def test_access_revoked_during_execution(self):
        task_id = self.create(user=MEMBER)
        import sqlite3
        con = sqlite3.connect(self.env.arch_db)
        con.execute("DELETE FROM project_members WHERE user_id=?", (MEMBER,))
        con.commit()
        con.close()
        self.env.run()
        task = self.env.task(task_id)
        self.assertEqual(task["status"], "BLOCKED")
        self.assertIn("доступа к проекту", task["error"])
        self.assertEqual(self.env.llm.calls, [], "модель не вызывается без прав автора")

    def test_access_revoked_between_subtasks(self):
        task_id = self.create(user=MEMBER)
        self.prepare(task_id)
        import sqlite3
        con = sqlite3.connect(self.env.arch_db)
        con.execute("DELETE FROM project_members WHERE user_id=?", (MEMBER,))
        con.commit()
        con.close()
        self.env.run()
        self.assertEqual(self.env.task(task_id)["status"], "BLOCKED")
        blocked = [s for s in self.env.runtime.store.subtasks(task_id) if s["status"] == "BLOCKED"]
        self.assertIn("доступа", blocked[0]["error"])
        self.assertEqual(self.env.runtime.store.query("SELECT * FROM tool_calls WHERE status='ok'"), [])

    # ------------------------------------------------------------------ недоступный агент
    def test_unavailable_agent_blocks_subtask(self):
        task_id = self.create()
        self.prepare(task_id)
        self.svc.set_agent_enabled(self.env.user(ADMIN), "analyst", False)
        self.env.run()
        task = self.env.task(task_id)
        self.assertEqual(task["status"], "BLOCKED")
        analyze = [s for s in self.env.runtime.store.subtasks(task_id) if s["role"] == "analysis"][0]
        self.assertEqual(analyze["status"], "BLOCKED")
        self.assertIn("отключены", analyze["error"])
        with self.assertRaises(Conflict):
            self.svc.set_agent_enabled(self.env.user(ADMIN), "orchestrator", False)
        # После включения агента задачу можно повторить
        self.svc.set_agent_enabled(self.env.user(ADMIN), "analyst", True)
        self.svc.retry_task(self.env.user(MEMBER), task_id)
        self.env.run()
        self.assertEqual(self.env.task(task_id)["status"], "COMPLETED")

    def test_disabled_agent_not_offered_to_planner(self):
        self.svc.set_agent_enabled(self.env.user(ADMIN), "project_context", False)
        self.create()
        self.env.run()
        plan_call = [c for c in self.env.llm.calls if c["title"] == "arch_task_plan"][0]
        self.assertNotIn("роль project_context", plan_call["prompt"])

    # ------------------------------------------------------------------ ошибка Ollama и повторное выполнение
    def test_ollama_error_retries_then_succeeds(self):
        self.env.llm.fail["arch_agent_analysis"] = 2  # 2 сбоя, 3-я попытка успешна (max_retries=2)
        task_id = self.create()
        self.env.run()
        self.assertEqual(self.env.task(task_id)["status"], "COMPLETED")
        analyze = [s for s in self.env.runtime.store.subtasks(task_id) if s["role"] == "analysis"][0]
        self.assertEqual(analyze["attempt"], 3)
        errors = self.env.runtime.store.query("SELECT * FROM llm_requests WHERE status='error'")
        self.assertEqual(len(errors), 2)

    def test_ollama_down_fails_task_and_retry_recovers(self):
        self.env.llm.fail_always = True
        task_id = self.create()
        self.env.run()
        task = self.env.task(task_id)
        self.assertEqual(task["status"], "FAILED")
        self.assertIn("LLMUnavailable", task["error"])
        self.assertEqual(self.env.llm.count("arch_task_analysis"), self.env.settings.max_phase_attempts)
        self.env.llm.fail_always = False
        self.svc.retry_task(self.env.user(MEMBER), task_id)
        self.env.run()
        self.assertEqual(self.env.task(task_id)["status"], "COMPLETED")

    def test_retry_only_failed_subtasks(self):
        self.env.llm.fail["arch_agent_report"] = 3  # исчерпать попытки Report Agent
        task_id = self.create()
        self.env.run()
        self.assertEqual(self.env.task(task_id)["status"], "FAILED")
        before = self.env.llm.count("arch_agent_analysis")
        self.svc.retry_task(self.env.user(MEMBER), task_id)
        self.env.run()
        self.assertEqual(self.env.task(task_id)["status"], "COMPLETED")
        self.assertEqual(self.env.llm.count("arch_agent_analysis"), before, "выполненные этапы не повторяются")
        with self.assertRaises(Conflict):
            self.svc.retry_task(self.env.user(MEMBER), task_id)

    def test_invalid_plan_is_rejected_and_replanned(self):
        self.env.llm.bad_plans = 1
        task_id = self.create()
        self.env.run()
        self.assertEqual(self.env.task(task_id)["status"], "COMPLETED")
        events = [e["event"] for e in self.env.runtime.store.events(task_id)]
        self.assertIn("plan_rejected", events)
        self.assertEqual(self.env.llm.count("arch_task_plan"), 2)

    def test_unsupported_task_is_blocked_honestly(self):
        self.env.llm.feasible = False
        self.env.llm._analysis_orig = self.env.llm._analysis

        def analysis(schema):
            data = self.env.llm._analysis_orig(schema)
            data["required_capabilities"] = []
            return data
        self.env.llm._analysis = analysis
        task_id = self.create(text="Проверь BIM-модель здания на коллизии по IFC")
        self.env.run()
        task = self.env.task(task_id)
        self.assertEqual(task["status"], "BLOCKED")
        self.assertIn("BIM", task["error"])

    # ------------------------------------------------------------------ остановка и отмена
    def test_cancel_task(self):
        task_id = self.create()
        self.prepare(task_id)
        result = self.svc.cancel_task(self.env.user(MEMBER), task_id, "больше не нужно")
        self.assertEqual(result["status"], "CANCELLED")
        self.env.run()
        task = self.env.task(task_id)
        self.assertEqual(task["status"], "CANCELLED")
        self.assertTrue(all(s["status"] in ("CANCELLED", "COMPLETED") for s in self.env.runtime.store.subtasks(task_id)))
        with self.assertRaises(Conflict):
            self.svc.cancel_task(self.env.user(MEMBER), task_id)

    def test_result_arriving_after_cancel_is_discarded(self):
        task_id = self.create()
        self.prepare(task_id)
        store = self.env.runtime.store
        sub = self.start_first_subtask(task_id)
        self.svc.cancel_task(self.env.user(MEMBER), task_id)
        self.env.runtime.orchestrator._execute(task_id, sub["id"])  # поток завершился уже после отмены
        self.assertEqual(store.get_subtask(sub["id"])["status"], "CANCELLED")
        self.assertEqual(store.query("SELECT * FROM results WHERE subtask_id=?", (sub["id"],)), [])

    # ------------------------------------------------------------------ восстановление после перезапуска
    def test_recovery_after_restart(self):
        task_id = self.create()
        self.prepare(task_id)
        store = self.env.runtime.store
        self.start_first_subtask(task_id)  # имитация: процесс упал, пока подзадача выполнялась
        with store.tx() as con:
            con.execute("UPDATE llm_requests SET status='running' WHERE id=(SELECT MAX(id) FROM llm_requests)")
        self.env.runtime.stop()
        self.env.runtime = self.env.make_runtime()  # новый процесс, та же база
        self.env.run()
        self.assertEqual(self.env.task(task_id)["status"], "COMPLETED")
        events = [e["event"] for e in store.events(task_id)]
        self.assertIn("subtask_recovered", events)
        self.assertEqual(store.query("SELECT COUNT(*) AS n FROM llm_requests WHERE status='interrupted'")[0]["n"], 1)

    def test_recovery_of_interrupted_analysis(self):
        task_id = self.create()
        store = self.env.runtime.store
        from agent_core.state import transition_task
        with store.tx() as con:
            transition_task(con, task_id, "ANALYZING")
        self.env.runtime.stop()
        self.env.runtime = self.env.make_runtime()
        self.env.run()
        self.assertEqual(self.env.task(task_id)["status"], "COMPLETED")

    # ------------------------------------------------------------------ запрещённый инструмент и подтверждения
    def test_forbidden_tool_is_denied_and_logged(self):
        task_id = self.create()
        self.env.run()
        rt = self.env.runtime
        analyst = rt.registry.get("analyst")
        ctx = ToolContext(user_id=MEMBER, project_id=PROJECT, task_id=task_id, subtask_id=None, agent=analyst)
        with self.assertRaises(ToolPermissionDenied):
            rt.tools.invoke(ctx, "read_project_documents")
        with self.assertRaises(ToolPermissionDenied):
            rt.tools.invoke(ctx, "devteam_approve_patch", {"run_id": "run0001abcdef"})
        report = rt.registry.get("report_agent")
        with self.assertRaises(ToolPermissionDenied):
            rt.tools.invoke(ToolContext(OUTSIDER, PROJECT, task_id, None, report), "create_report",
                            {"name": "x", "content": "x"})
        denied = rt.store.query("SELECT tool, status FROM tool_calls WHERE status='denied'")
        self.assertEqual(len(denied), 3)
        events = [e for e in rt.store.events(task_id) if e["event"] == "tool_denied"]
        self.assertTrue(all(e["level"] == "security" for e in events))

    def test_risky_operation_without_approval_is_denied(self):
        task_id = self.create(user=OWNER)
        self.env.run()
        rt = self.env.runtime
        dev = rt.registry.get("devteam_pipeline")
        ctx = ToolContext(OWNER, PROJECT, task_id, "sub-x", dev)
        with self.assertRaises(ApprovalRequired):
            rt.tools.invoke(ctx, "devteam_approve_patch", {"run_id": "run0001abcdef"})
        ctx.approval_id = "apr-does-not-exist"
        with self.assertRaises(ApprovalRequired):
            rt.tools.invoke(ctx, "devteam_approve_patch", {"run_id": "run0001abcdef"})

    def test_high_risk_plan_needs_approval(self):
        self.env.llm.risk = "high"
        task_id = self.create(user=MEMBER)
        self.env.run()
        task = self.svc.get_task(self.env.user(MEMBER), task_id)
        self.assertEqual(task["status"], "WAITING_APPROVAL")
        self.assertTrue(all(s["status"] == "PENDING" for s in task["subtasks"]), "без решения ничего не запускается")
        approval = task["approvals"][0]
        self.assertEqual(approval["kind"], "plan")
        with self.assertRaises(NotFound):
            self.svc.decide_approval(self.env.user(OUTSIDER), approval["id"], "approve")
        self.svc.decide_approval(self.env.user(MEMBER), approval["id"], "approve")
        with self.assertRaises(Conflict):
            self.svc.decide_approval(self.env.user(MEMBER), approval["id"], "approve")
        self.env.run()
        self.assertEqual(self.env.task(task_id)["status"], "COMPLETED")

    def test_rejected_plan_cancels_task(self):
        self.env.llm.risk = "high"
        task_id = self.create()
        self.env.run()
        approval = self.svc.get_task(self.env.user(MEMBER), task_id)["approvals"][0]
        self.svc.decide_approval(self.env.user(OWNER), approval["id"], "reject", "не тот объём")
        self.env.run()
        self.assertEqual(self.env.task(task_id)["status"], "CANCELLED")
        self.assertEqual(self.env.llm.count("arch_agent_analysis"), 0)

    def test_result_approval_mode_always(self):
        self.env.runtime.stop()
        self.env.settings.result_approval = "always"
        self.env.runtime = self.env.make_runtime()
        svc = self.env.service
        task_id = svc.create_task(self.env.user(MEMBER), PROJECT, DEMO)["id"]
        self.env.run()
        task = svc.get_task(self.env.user(MEMBER), task_id)
        self.assertEqual(task["status"], "WAITING_APPROVAL")
        result_approval = [a for a in task["approvals"] if a["kind"] == "result"][0]
        svc.decide_approval(self.env.user(MEMBER), result_approval["id"], "approve")
        self.assertEqual(self.env.task(task_id)["status"], "COMPLETED")

    def test_verification_detects_tampered_artifact(self):
        self.env.runtime.stop()
        self.env.settings.result_approval = "always"
        self.env.runtime = self.env.make_runtime()
        task_id = self.env.service.create_task(self.env.user(MEMBER), PROJECT, DEMO)["id"]
        self.env.run()
        store = self.env.runtime.store
        report = [a for a in store.artifacts(task_id) if a["kind"] == "report"][0]
        (self.env.settings.artifacts_dir / report["rel_path"]).write_text("подменено", encoding="utf-8")
        executor = self.env.runtime.services.executors["verification"]
        subs = store.subtasks(task_id)
        results = {s["id"]: store.latest_result(s["id"], status="completed") for s in subs}
        verdict = executor.verify(store.get_task(task_id), subs, results)
        self.assertEqual(verdict["verdict"], "FAIL")

    def test_agent_states_for_control_center(self):
        self.create()
        self.env.run()
        agents = {a["agent_id"]: a for a in self.svc.list_agents(self.env.user(MEMBER))}
        self.assertEqual(agents["analyst"]["state"], "IDLE")
        self.assertEqual(agents["analyst"]["assignments_24h"], 1)
        self.assertTrue(agents["analyst"]["recent_results"])
        outsider_view = {a["agent_id"]: a for a in self.svc.list_agents(self.env.user(OUTSIDER))}
        self.assertEqual(outsider_view["analyst"]["recent_results"], [], "чужие результаты не видны")
        status = self.svc.status(self.env.user(MEMBER))
        self.assertEqual(status["task_counts"], {"COMPLETED": 1})
        self.assertNotIn("settings", status)


if __name__ == "__main__":
    unittest.main()
