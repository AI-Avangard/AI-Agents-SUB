"""ARCH Agent DB: отдельная SQLite-база ядра агентов (раздел 6.4 ТЗ).

База ARCH (пользователи, проекты, права) и база DEV TEAM не изменяются.
Схема развивается только миграциями из списка MIGRATIONS.
"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from agent_core.util import dumps, loads, now_iso, redactor

MIGRATIONS: list[tuple[int, str, str]] = [
    (1, "agent_core_init", """
    CREATE TABLE agents(
        agent_id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        role TEXT NOT NULL,
        group_code TEXT NOT NULL DEFAULT '',
        description TEXT NOT NULL,
        executor TEXT NOT NULL,
        model TEXT,
        system_prompt TEXT NOT NULL DEFAULT '',
        tools_json TEXT NOT NULL DEFAULT '[]',
        permissions_json TEXT NOT NULL DEFAULT '[]',
        input_schema_json TEXT,
        output_schema_json TEXT,
        timeout_seconds INTEGER NOT NULL,
        max_retries INTEGER NOT NULL,
        version TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1,
        definition_json TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );

    CREATE TABLE tasks(
        id TEXT PRIMARY KEY,
        project_id INTEGER NOT NULL,
        created_by INTEGER NOT NULL,
        title TEXT NOT NULL,
        request TEXT NOT NULL,
        priority INTEGER NOT NULL DEFAULT 5,
        status TEXT NOT NULL,
        task_type TEXT,
        analysis_json TEXT,
        plan_json TEXT,
        summary TEXT,
        error TEXT,
        cancel_requested INTEGER NOT NULL DEFAULT 0,
        phase_attempts INTEGER NOT NULL DEFAULT 0,
        next_attempt_at TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        started_at TEXT,
        finished_at TEXT
    );
    CREATE INDEX idx_tasks_project ON tasks(project_id, created_at);
    CREATE INDEX idx_tasks_status ON tasks(status);

    CREATE TABLE subtasks(
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        key TEXT NOT NULL,
        seq INTEGER NOT NULL,
        title TEXT NOT NULL,
        description TEXT NOT NULL,
        role TEXT NOT NULL,
        depends_on_json TEXT NOT NULL DEFAULT '[]',
        expected_output TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL,
        agent_id TEXT,
        attempt INTEGER NOT NULL DEFAULT 0,
        external_ref TEXT,
        approval_id TEXT,
        error TEXT,
        next_attempt_at TEXT,
        waiting_since TEXT,
        started_at TEXT,
        heartbeat_at TEXT,
        finished_at TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE(task_id, key)
    );
    CREATE INDEX idx_subtasks_task ON subtasks(task_id, seq);
    CREATE INDEX idx_subtasks_status ON subtasks(status);

    CREATE TABLE transitions(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id TEXT NOT NULL,
        subtask_id TEXT,
        from_status TEXT,
        to_status TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        actor TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE INDEX idx_transitions_task ON transitions(task_id, id);

    CREATE TABLE assignments(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id TEXT NOT NULL,
        subtask_id TEXT NOT NULL,
        agent_id TEXT NOT NULL,
        attempt INTEGER NOT NULL,
        outcome TEXT,
        error TEXT,
        assigned_at TEXT NOT NULL,
        finished_at TEXT
    );
    CREATE INDEX idx_assignments_agent ON assignments(agent_id, id);

    CREATE TABLE results(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id TEXT NOT NULL,
        subtask_id TEXT,
        agent_id TEXT NOT NULL,
        phase TEXT NOT NULL,
        status TEXT NOT NULL,
        summary TEXT NOT NULL DEFAULT '',
        result_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE INDEX idx_results_task ON results(task_id, id);

    CREATE TABLE events(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id TEXT,
        subtask_id TEXT,
        agent_id TEXT,
        level TEXT NOT NULL DEFAULT 'info',
        event TEXT NOT NULL,
        message TEXT NOT NULL DEFAULT '',
        details_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL
    );
    CREATE INDEX idx_events_task ON events(task_id, id);

    CREATE TABLE approvals(
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL,
        subtask_id TEXT,
        kind TEXT NOT NULL,
        title TEXT NOT NULL,
        details_json TEXT NOT NULL DEFAULT '{}',
        status TEXT NOT NULL,
        requested_by TEXT NOT NULL,
        decided_by INTEGER,
        decision_reason TEXT,
        created_at TEXT NOT NULL,
        decided_at TEXT
    );
    CREATE INDEX idx_approvals_task ON approvals(task_id, status);

    CREATE TABLE artifacts(
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL,
        subtask_id TEXT,
        agent_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        name TEXT NOT NULL,
        rel_path TEXT NOT NULL,
        size INTEGER NOT NULL,
        sha256 TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE INDEX idx_artifacts_task ON artifacts(task_id);

    CREATE TABLE tool_calls(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id TEXT,
        subtask_id TEXT,
        agent_id TEXT NOT NULL,
        user_id INTEGER,
        project_id INTEGER,
        tool TEXT NOT NULL,
        params_json TEXT NOT NULL DEFAULT '{}',
        status TEXT NOT NULL,
        error TEXT,
        duration_ms INTEGER,
        created_at TEXT NOT NULL
    );
    CREATE INDEX idx_tool_calls_task ON tool_calls(task_id, id);

    CREATE TABLE llm_requests(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id TEXT,
        subtask_id TEXT,
        agent_id TEXT NOT NULL,
        priority INTEGER NOT NULL,
        model TEXT NOT NULL,
        status TEXT NOT NULL,
        prompt_chars INTEGER NOT NULL,
        response_chars INTEGER,
        prompt_tokens INTEGER,
        eval_tokens INTEGER,
        error TEXT,
        queued_at TEXT NOT NULL,
        started_at TEXT,
        finished_at TEXT
    );
    CREATE INDEX idx_llm_requests_status ON llm_requests(status);

    CREATE TABLE devteam_links(
        arch_project_id INTEGER PRIMARY KEY,
        devteam_project_id TEXT NOT NULL UNIQUE,
        devteam_project_name TEXT,
        linked_by INTEGER NOT NULL,
        linked_at TEXT NOT NULL
    );

    CREATE TABLE runtime_lease(
        id INTEGER PRIMARY KEY CHECK (id = 1),
        owner TEXT NOT NULL,
        expires_at TEXT NOT NULL
    );
    """),
    (2, "subtask_scope", """
    ALTER TABLE subtasks ADD COLUMN scope TEXT NOT NULL DEFAULT '';
    """),
]

JSON_COLUMNS = {
    "analysis_json": "analysis", "plan_json": "plan", "depends_on_json": "depends_on",
    "result_json": "result", "details_json": "details", "params_json": "params",
    "tools_json": "tools", "permissions_json": "permissions", "definition_json": "definition",
    "input_schema_json": "input_schema", "output_schema_json": "output_schema",
}

TASK_FIELDS = {
    "status", "task_type", "analysis_json", "plan_json", "summary", "error", "cancel_requested",
    "phase_attempts", "next_attempt_at", "started_at", "finished_at", "title", "priority",
}
SUBTASK_FIELDS = {
    "status", "agent_id", "attempt", "external_ref", "approval_id", "error", "next_attempt_at",
    "waiting_since", "started_at", "heartbeat_at", "finished_at",
}


def decode_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    item = dict(row)
    for column, name in JSON_COLUMNS.items():
        if column in item:
            item[name] = loads(item.pop(column), None)
    return item


class Store:
    """Доступ к ARCH Agent DB. Каждое обращение открывает своё соединение (потокобезопасно)."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._migrate_lock = threading.Lock()

    # ------------------------------------------------------------------ соединения
    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys=ON")
        con.execute("PRAGMA busy_timeout=30000")
        return con

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """Транзакция с немедленной блокировкой на запись."""
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            yield con
            con.execute("COMMIT")
        except BaseException:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            con.close()

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        con = self._connect()
        try:
            yield con
        finally:
            con.close()

    def migrate(self) -> list[int]:
        applied_now: list[int] = []
        with self._migrate_lock:
            con = self._connect()
            try:
                con.execute("PRAGMA journal_mode=WAL")
                con.execute("""CREATE TABLE IF NOT EXISTS schema_migrations(
                    version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)""")
                applied = {r[0] for r in con.execute("SELECT version FROM schema_migrations")}
                for version, name, sql in MIGRATIONS:
                    if version in applied:
                        continue
                    con.executescript(
                        "BEGIN;\n" + sql +
                        f"\nINSERT INTO schema_migrations(version,name,applied_at) VALUES({version},'{name}','{now_iso()}');\nCOMMIT;"
                    )
                    applied_now.append(version)
            finally:
                con.close()
        return applied_now

    def schema_version(self) -> int:
        with self.read() as con:
            row = con.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
        return int(row[0] or 0)

    # ------------------------------------------------------------------ общее
    def query(self, sql: str, params: tuple | list = ()) -> list[dict[str, Any]]:
        with self.read() as con:
            return [decode_row(r) for r in con.execute(sql, params).fetchall()]  # type: ignore[misc]

    def one(self, sql: str, params: tuple | list = ()) -> dict[str, Any] | None:
        with self.read() as con:
            return decode_row(con.execute(sql, params).fetchone())

    @staticmethod
    def _update(con: sqlite3.Connection, table: str, key: str, key_value: Any, allowed: set[str],
                fields: dict[str, Any]) -> None:
        clean = {k: v for k, v in fields.items() if k in allowed}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"Недопустимые поля {table}: {sorted(unknown)}")
        if not clean:
            return
        clean["updated_at"] = now_iso()
        assignments = ",".join(f"{column}=?" for column in clean)
        con.execute(f"UPDATE {table} SET {assignments} WHERE {key}=?", [*clean.values(), key_value])

    # ------------------------------------------------------------------ события
    def add_event(self, con: sqlite3.Connection | None, task_id: str | None, event: str, message: str = "",
                  details: dict[str, Any] | None = None, *, subtask_id: str | None = None,
                  agent_id: str | None = None, level: str = "info") -> None:
        values = (task_id, subtask_id, agent_id, level, event, redactor.text(message)[:4000],
                  dumps(redactor.obj(details or {}))[:20000], now_iso())
        sql = ("INSERT INTO events(task_id,subtask_id,agent_id,level,event,message,details_json,created_at) "
               "VALUES(?,?,?,?,?,?,?,?)")
        if con is not None:
            con.execute(sql, values)
        else:
            with self.tx() as own:
                own.execute(sql, values)

    def events(self, task_id: str, after_id: int = 0, limit: int = 200) -> list[dict[str, Any]]:
        return self.query("SELECT * FROM events WHERE task_id=? AND id>? ORDER BY id DESC LIMIT ?",
                          (task_id, after_id, limit))[::-1]

    def system_events(self, limit: int = 50) -> list[dict[str, Any]]:
        return self.query("SELECT * FROM events WHERE task_id IS NULL ORDER BY id DESC LIMIT ?", (limit,))

    # ------------------------------------------------------------------ задачи
    def insert_task(self, con: sqlite3.Connection, task: dict[str, Any]) -> None:
        now = now_iso()
        con.execute(
            "INSERT INTO tasks(id,project_id,created_by,title,request,priority,status,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (task["id"], task["project_id"], task["created_by"], task["title"], task["request"],
             task["priority"], task["status"], now, now),
        )

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM tasks WHERE id=?", (task_id,))

    def update_task(self, con: sqlite3.Connection, task_id: str, **fields: Any) -> None:
        self._update(con, "tasks", "id", task_id, TASK_FIELDS, fields)

    def tasks_with_status(self, statuses: list[str]) -> list[dict[str, Any]]:
        marks = ",".join("?" for _ in statuses)
        return self.query(f"SELECT * FROM tasks WHERE status IN ({marks}) ORDER BY priority, created_at", statuses)

    def tasks_cancel_requested(self) -> list[dict[str, Any]]:
        return self.query("SELECT * FROM tasks WHERE cancel_requested=1 AND status NOT IN "
                          "('COMPLETED','FAILED','CANCELLED')")

    def list_tasks(self, project_ids: list[int], limit: int = 50) -> list[dict[str, Any]]:
        if not project_ids:
            return []
        marks = ",".join("?" for _ in project_ids)
        return self.query(
            f"SELECT id,project_id,created_by,title,priority,status,task_type,summary,error,created_at,updated_at,"
            f"started_at,finished_at FROM tasks WHERE project_id IN ({marks}) ORDER BY created_at DESC LIMIT ?",
            [*project_ids, limit],
        )

    def transitions(self, task_id: str) -> list[dict[str, Any]]:
        return self.query("SELECT * FROM transitions WHERE task_id=? ORDER BY id", (task_id,))

    # ------------------------------------------------------------------ подзадачи
    def insert_subtasks(self, con: sqlite3.Connection, task_id: str, items: list[dict[str, Any]]) -> None:
        now = now_iso()
        for seq, item in enumerate(items, start=1):
            con.execute(
                "INSERT INTO subtasks(id,task_id,key,seq,title,description,role,depends_on_json,expected_output,"
                "scope,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (item["id"], task_id, item["key"], seq, item["title"], item["description"], item["role"],
                 dumps(item.get("depends_on", [])), item.get("expected_output", ""), item.get("scope") or "",
                 "PENDING", now, now),
            )

    def subtasks(self, task_id: str) -> list[dict[str, Any]]:
        return self.query("SELECT * FROM subtasks WHERE task_id=? ORDER BY seq", (task_id,))

    def get_subtask(self, subtask_id: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM subtasks WHERE id=?", (subtask_id,))

    def update_subtask(self, con: sqlite3.Connection, subtask_id: str, **fields: Any) -> None:
        self._update(con, "subtasks", "id", subtask_id, SUBTASK_FIELDS, fields)

    def subtasks_with_status(self, statuses: list[str]) -> list[dict[str, Any]]:
        marks = ",".join("?" for _ in statuses)
        return self.query(f"SELECT * FROM subtasks WHERE status IN ({marks}) ORDER BY created_at", statuses)

    def running_by_agent(self) -> dict[str, int]:
        rows = self.query("SELECT agent_id, COUNT(*) AS n FROM subtasks WHERE status='RUNNING' "
                          "AND agent_id IS NOT NULL GROUP BY agent_id")
        return {r["agent_id"]: r["n"] for r in rows}

    def heartbeat(self, subtask_id: str) -> None:
        with self.tx() as con:
            con.execute("UPDATE subtasks SET heartbeat_at=? WHERE id=?", (now_iso(), subtask_id))

    # ------------------------------------------------------------------ назначения и результаты
    def add_assignment(self, con: sqlite3.Connection, task_id: str, subtask_id: str, agent_id: str,
                       attempt: int) -> int:
        cur = con.execute("INSERT INTO assignments(task_id,subtask_id,agent_id,attempt,assigned_at) "
                          "VALUES(?,?,?,?,?)", (task_id, subtask_id, agent_id, attempt, now_iso()))
        return int(cur.lastrowid)

    def finish_assignment(self, con: sqlite3.Connection, subtask_id: str, outcome: str,
                          error: str | None = None) -> None:
        con.execute("UPDATE assignments SET outcome=?, error=?, finished_at=? WHERE id=(SELECT MAX(id) "
                    "FROM assignments WHERE subtask_id=?) AND finished_at IS NULL",
                    (outcome, redactor.text(error or "")[:2000] or None, now_iso(), subtask_id))

    def agent_assignment_stats(self, agent_id: str, since_iso: str) -> dict[str, int]:
        rows = self.query("SELECT outcome, COUNT(*) AS n FROM assignments WHERE agent_id=? AND assigned_at>=? "
                          "GROUP BY outcome", (agent_id, since_iso))
        return {(r["outcome"] or "running"): r["n"] for r in rows}

    def add_result(self, con: sqlite3.Connection, task_id: str, subtask_id: str | None, agent_id: str,
                   phase: str, result: dict[str, Any]) -> int:
        clean = redactor.obj(result)
        cur = con.execute(
            "INSERT INTO results(task_id,subtask_id,agent_id,phase,status,summary,result_json,created_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (task_id, subtask_id, agent_id, phase, clean.get("status", ""), str(clean.get("summary", ""))[:4000],
             dumps(clean), now_iso()),
        )
        return int(cur.lastrowid)

    def results(self, task_id: str) -> list[dict[str, Any]]:
        return self.query("SELECT * FROM results WHERE task_id=? ORDER BY id", (task_id,))

    def latest_result(self, subtask_id: str, status: str | None = None) -> dict[str, Any] | None:
        if status:
            return self.one("SELECT * FROM results WHERE subtask_id=? AND status=? ORDER BY id DESC LIMIT 1",
                            (subtask_id, status))
        return self.one("SELECT * FROM results WHERE subtask_id=? ORDER BY id DESC LIMIT 1", (subtask_id,))

    def agent_recent_results(self, agent_id: str, limit: int = 5) -> list[dict[str, Any]]:
        return self.query("SELECT id,task_id,subtask_id,phase,status,summary,created_at FROM results "
                          "WHERE agent_id=? ORDER BY id DESC LIMIT ?", (agent_id, limit))

    # ------------------------------------------------------------------ подтверждения
    def create_approval(self, con: sqlite3.Connection, approval: dict[str, Any]) -> None:
        con.execute(
            "INSERT INTO approvals(id,task_id,subtask_id,kind,title,details_json,status,requested_by,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (approval["id"], approval["task_id"], approval.get("subtask_id"), approval["kind"], approval["title"],
             dumps(redactor.obj(approval.get("details", {}))), "PENDING", approval["requested_by"], now_iso()),
        )

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM approvals WHERE id=?", (approval_id,))

    def approvals_for_tasks(self, task_ids: list[str], status: str | None = None) -> list[dict[str, Any]]:
        if not task_ids:
            return []
        marks = ",".join("?" for _ in task_ids)
        sql = f"SELECT * FROM approvals WHERE task_id IN ({marks})"
        params: list[Any] = list(task_ids)
        if status:
            sql += " AND status=?"
            params.append(status)
        return self.query(sql + " ORDER BY created_at DESC", params)

    def pending_approvals(self) -> list[dict[str, Any]]:
        return self.query("SELECT * FROM approvals WHERE status='PENDING' ORDER BY created_at")

    def decide_approval(self, con: sqlite3.Connection, approval_id: str, status: str, user_id: int,
                        reason: str | None) -> bool:
        cur = con.execute("UPDATE approvals SET status=?, decided_by=?, decision_reason=?, decided_at=? "
                          "WHERE id=? AND status='PENDING'",
                          (status, user_id, (reason or "")[:2000], now_iso(), approval_id))
        return cur.rowcount == 1

    def expire_pending_approvals(self, con: sqlite3.Connection, task_id: str, reason: str) -> None:
        con.execute("UPDATE approvals SET status='EXPIRED', decision_reason=?, decided_at=? "
                    "WHERE task_id=? AND status='PENDING'", (reason, now_iso(), task_id))

    # ------------------------------------------------------------------ артефакты
    def add_artifact(self, con: sqlite3.Connection, artifact: dict[str, Any]) -> None:
        con.execute(
            "INSERT INTO artifacts(id,task_id,subtask_id,agent_id,kind,name,rel_path,size,sha256,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (artifact["id"], artifact["task_id"], artifact.get("subtask_id"), artifact["agent_id"],
             artifact["kind"], artifact["name"], artifact["rel_path"], artifact["size"], artifact["sha256"],
             now_iso()),
        )

    def artifacts(self, task_id: str) -> list[dict[str, Any]]:
        return self.query("SELECT * FROM artifacts WHERE task_id=? ORDER BY created_at", (task_id,))

    def get_artifact(self, artifact_id: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM artifacts WHERE id=?", (artifact_id,))

    # ------------------------------------------------------------------ журнал инструментов
    def start_tool_call(self, values: dict[str, Any]) -> int:
        with self.tx() as con:
            cur = con.execute(
                "INSERT INTO tool_calls(task_id,subtask_id,agent_id,user_id,project_id,tool,params_json,status,"
                "created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (values.get("task_id"), values.get("subtask_id"), values["agent_id"], values.get("user_id"),
                 values.get("project_id"), values["tool"], dumps(redactor.obj(values.get("params", {})))[:20000],
                 values["status"], now_iso()),
            )
            return int(cur.lastrowid)

    def finish_tool_call(self, call_id: int, status: str, duration_ms: int, error: str | None = None) -> None:
        with self.tx() as con:
            con.execute("UPDATE tool_calls SET status=?, duration_ms=?, error=? WHERE id=?",
                        (status, duration_ms, redactor.text(error or "")[:4000] or None, call_id))

    def get_tool_call(self, call_id: int) -> dict[str, Any] | None:
        return self.one("SELECT * FROM tool_calls WHERE id=?", (call_id,))

    def tool_calls(self, task_id: str) -> list[dict[str, Any]]:
        return self.query("SELECT * FROM tool_calls WHERE task_id=? ORDER BY id", (task_id,))

    # ------------------------------------------------------------------ запросы к модели
    def create_llm_request(self, values: dict[str, Any]) -> int:
        with self.tx() as con:
            cur = con.execute(
                "INSERT INTO llm_requests(task_id,subtask_id,agent_id,priority,model,status,prompt_chars,error,"
                "queued_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (values.get("task_id"), values.get("subtask_id"), values["agent_id"], values["priority"],
                 values["model"], values["status"], values["prompt_chars"], values.get("error"), now_iso()),
            )
            return int(cur.lastrowid)

    def update_llm_request(self, request_id: int, **fields: Any) -> None:
        allowed = {"status", "response_chars", "prompt_tokens", "eval_tokens", "error", "started_at", "finished_at"}
        clean = {k: v for k, v in fields.items() if k in allowed}
        if not clean:
            return
        if "error" in clean and clean["error"]:
            clean["error"] = redactor.text(str(clean["error"]))[:2000]
        with self.tx() as con:
            con.execute(f"UPDATE llm_requests SET {','.join(f'{k}=?' for k in clean)} WHERE id=?",
                        [*clean.values(), request_id])

    def get_llm_request(self, request_id: int) -> dict[str, Any] | None:
        return self.one("SELECT * FROM llm_requests WHERE id=?", (request_id,))

    # ------------------------------------------------------------------ связи с DEV TEAM
    def devteam_link(self, arch_project_id: int) -> dict[str, Any] | None:
        return self.one("SELECT * FROM devteam_links WHERE arch_project_id=?", (arch_project_id,))

    def devteam_link_by_devteam(self, devteam_project_id: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM devteam_links WHERE devteam_project_id=?", (devteam_project_id,))

    def set_devteam_link(self, arch_project_id: int, devteam_project_id: str, name: str | None,
                         user_id: int) -> None:
        with self.tx() as con:
            con.execute("DELETE FROM devteam_links WHERE arch_project_id=?", (arch_project_id,))
            con.execute("INSERT INTO devteam_links(arch_project_id,devteam_project_id,devteam_project_name,"
                        "linked_by,linked_at) VALUES(?,?,?,?,?)",
                        (arch_project_id, devteam_project_id, name, user_id, now_iso()))

    def delete_devteam_link(self, arch_project_id: int) -> bool:
        with self.tx() as con:
            return con.execute("DELETE FROM devteam_links WHERE arch_project_id=?",
                               (arch_project_id,)).rowcount == 1

    # ------------------------------------------------------------------ аренда исполнителя
    def acquire_lease(self, owner: str, ttl_seconds: float) -> bool:
        from agent_core.util import after_seconds
        now = now_iso()
        expires = after_seconds(ttl_seconds)
        with self.tx() as con:
            row = con.execute("SELECT owner, expires_at FROM runtime_lease WHERE id=1").fetchone()
            if row is None:
                con.execute("INSERT INTO runtime_lease(id,owner,expires_at) VALUES(1,?,?)", (owner, expires))
                return True
            if row["owner"] == owner or row["expires_at"] < now:
                con.execute("UPDATE runtime_lease SET owner=?, expires_at=? WHERE id=1", (owner, expires))
                return True
            return False

    def release_lease(self, owner: str) -> None:
        with self.tx() as con:
            con.execute("DELETE FROM runtime_lease WHERE id=1 AND owner=?", (owner,))
