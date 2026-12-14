"""Консольная демонстрация Agent Core на реальной Qwen без перезапуска ARCH.

    cd D:\\ARCH_AI_PLATFORM\\ARCH_AI_v0.1
    .\\.venv\\Scripts\\python.exe -m agent_core.demo --check
    .\\.venv\\Scripts\\python.exe -m agent_core.demo --list
    .\\.venv\\Scripts\\python.exe -m agent_core.demo --project 2 --user 2 "Проанализируй проект и подготовь план работ"

База ARCH открывается только для чтения. Данные демонстрации пишутся в data\\agent_core_demo
(отдельно от рабочей базы агентов, чтобы не мешать запущенному серверу).
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent


def _load_env() -> None:
    try:
        from dotenv import load_dotenv
        load_dotenv(BASE / ".env")
    except ImportError:
        pass


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="ARCH Agent Core v0.1 — демонстрация на локальной модели")
    parser.add_argument("request", nargs="?", default="Проанализируй проект и подготовь план работ")
    parser.add_argument("--project", type=int, help="ID проекта ARCH")
    parser.add_argument("--user", type=int, help="ID пользователя ARCH (автор задачи)")
    parser.add_argument("--check", action="store_true", help="проверить Ollama, модель и базу ARCH")
    parser.add_argument("--list", action="store_true", help="показать пользователей и проекты ARCH")
    parser.add_argument("--approve-plan", action="store_true", help="утвердить план от имени автора, если потребуется")
    parser.add_argument("--data-dir", default=None, help="каталог данных демонстрации")
    args = parser.parse_args(argv)

    _load_env()
    from agent_core.arch_source import ArchDataSource
    from agent_core.config import load_settings
    from agent_core.llm import OllamaClient
    from agent_core.runtime import AgentCoreRuntime
    from agent_core.state import TASK_FINAL

    arch_data = Path(os.getenv("ARCH_DATA_DIR", str(BASE / "data")))
    if not arch_data.is_absolute():
        arch_data = (BASE / arch_data).resolve()
    arch = ArchDataSource(arch_data / "arch_ai.sqlite3", arch_data / "uploads")
    settings = load_settings(arch_data)
    settings.data_dir = Path(args.data_dir).resolve() if args.data_dir else arch_data / "agent_core_demo"

    if args.check or args.list:
        client = OllamaClient(settings.ollama_url, settings.ollama_model)
        health = client.health()
        print(f"Ollama {settings.ollama_url}: {'OK' if health.get('ok') else 'НЕДОСТУПНА'}; "
              f"модель {settings.ollama_model}: {'есть' if health.get('model_available') else 'НЕ НАЙДЕНА'}"
              + (f" ({health.get('error')})" if health.get("error") else ""))
        print(f"База ARCH: {arch.db_path} ({'есть' if arch.db_path.is_file() else 'НЕ НАЙДЕНА'})")
        if args.list and arch.db_path.is_file():
            con = arch._connect()
            try:
                print("\nПользователи:")
                for row in con.execute("SELECT id, username, display_name, role FROM users ORDER BY id"):
                    print(f"  #{row['id']} {row['username']} — {row['display_name']} ({row['role']})")
                print("\nПроекты (владелец, участники, файлы):")
                for row in con.execute("SELECT p.id, p.name, p.owner_id, (SELECT COUNT(*) FROM project_members m "
                                       "WHERE m.project_id=p.id) AS members, (SELECT COUNT(*) FROM project_files f "
                                       "WHERE f.project_id=p.id) AS files FROM projects p ORDER BY p.id"):
                    print(f"  #{row['id']} {row['name']} — владелец #{row['owner_id']}, участников {row['members']}, "
                          f"файлов {row['files']}")
            finally:
                con.close()
            from agent_core.registry import load_profiles
            print("\nАгенты (группа, роль, исполнитель):")
            for agent in load_profiles():
                roles = "" if agent.allowed_project_roles == ["owner", "member"] else \
                    f" — только {', '.join(agent.allowed_project_roles)}"
                print(f"  {agent.group or '-'} {agent.agent_id:<20} {agent.role:<16} {agent.executor}{roles}")
            print("\nПапки кода для агентов разработки (ARCH_AGENT_CODE_WORKSPACES):")
            if not settings.code_workspaces:
                print("  не заданы — Code Context, Code Review, Test Designer и Test Runner недоступны")
            for project_id, workspace in sorted(settings.code_workspaces.items()):
                command = workspace.test_command or settings.test_command
                print(f"  проект #{project_id}: {workspace.path} (тесты: {command})")
        return 0 if health.get("ok") and health.get("model_available") else 1

    if not args.project or not args.user:
        parser.error("укажите --project и --user (список: --list)")
    user = arch.user(args.user)
    if not user:
        print(f"Пользователь #{args.user} не найден")
        return 2
    runtime = AgentCoreRuntime(settings, arch)  # тот же фоновый режим, что и в ARCH
    service = runtime.service
    try:
        task = service.create_task(user, args.project, args.request)
    except Exception as exc:  # noqa: BLE001
        print(f"Не удалось поставить задачу: {exc}")
        runtime.stop()
        return 2
    print(f"Задача {task['id']} поставлена в проект «{task['project_name']}» от имени {user['display_name']}.")
    print(f"Модель: {settings.ollama_model} ({settings.ollama_url}). Данные демонстрации: {settings.data_dir}")
    print("Ход выполнения (Ctrl+C — остановить; повторный запуск с тем же --data-dir продолжит работу):\n")
    runtime.start()
    last_event = 0
    started = time.monotonic()
    try:
        while True:
            for event in runtime.store.events(task["id"], last_event, 500):
                last_event = event["id"]
                print(f"[{time.strftime('%H:%M:%S')}] {event['agent_id'] or 'system':<18} "
                      f"{event['message'] or event['event']}", flush=True)
            current = runtime.store.get_task(task["id"])
            if current["status"] in TASK_FINAL or current["status"] == "BLOCKED":
                break
            pending = runtime.store.approvals_for_tasks([task["id"]], status="PENDING")
            if current["status"] == "WAITING_APPROVAL" and pending:
                if args.approve_plan and pending[0]["kind"] == "plan":
                    service.decide_approval(user, pending[0]["id"], "approve", "Демонстрация: --approve-plan")
                    continue
                print(f"\nЗадача ждёт решения: {pending[0]['title']} (запустите с --approve-plan "
                      "или примите решение в разделе «Агенты»)")
                break
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nОстановлено пользователем. Повторный запуск с тем же --data-dir продолжит задачу.")
    finally:
        runtime.stop()

    final = runtime.store.get_task(task["id"])
    print(f"\nСтатус: {final['status']} за {time.monotonic() - started:.0f} с"
          + (f"\nОшибка: {final['error']}" if final.get("error") else ""))
    for artifact in runtime.store.artifacts(task["id"]):
        print(f"Артефакт: {artifact['name']} → {settings.artifacts_dir / artifact['rel_path']}")
    requests = runtime.store.query("SELECT status, COUNT(*) AS n, SUM(prompt_tokens) AS p, SUM(eval_tokens) AS e "
                                   "FROM llm_requests WHERE task_id=? GROUP BY status", (task["id"],))
    for row in requests:
        print(f"Запросы к модели ({row['status']}): {row['n']}, токенов промпта {row['p']}, ответа {row['e']}")
    return 0 if final["status"] == "COMPLETED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
