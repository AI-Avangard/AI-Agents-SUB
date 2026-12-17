"""Фоновый процесс агента «Разработчик». Запускается из окружения с claude-agent-sdk:

    <developer venv>/python -I developer_worker.py <run_dir>

Читает <run_dir>/spec.json, пишет events.jsonl (ход работы), heartbeat (жив ли процесс) и result.json.
Модуль самодостаточен: импортирует только стандартную библиотеку и claude_agent_sdk (не agent_core).

Ограничения агента:
  - встроенные инструменты только Read, Write, Edit, Glob, Grep; Bash, веб, субагенты отключены;
  - хук PreToolUse запрещает любой путь вне рабочей копии, папку .git и файлы секретов;
  - тесты — только через инструмент mcp__arch__run_tests (команда администратора, окружение без секретов);
  - личные настройки Claude не загружаются (setting_sources=[], отдельный CLAUDE_CONFIG_DIR);
  - лимиты: число ходов, бюджет в $, общий тайм-аут; файл cancel в каталоге запуска прерывает работу.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ALLOWED_BUILTIN = ["Read", "Write", "Edit", "Glob", "Grep"]
TEST_TOOL = "mcp__arch__run_tests"
DISALLOWED = ["Bash", "BashOutput", "KillShell", "WebFetch", "WebSearch", "Task", "Agent", "NotebookEdit",
              "TodoWrite", "Skill", "SlashCommand", "ExitPlanMode"]
PATH_KEYS = ("file_path", "path", "notebook_path")
SECRET_NAME_RE = re.compile(
    r"(^\.env(\..*)?$|secret|password|passwd|credential|token|\.pem$|\.key$|\.pfx$|\.p12$|id_rsa|id_ed25519)",
    re.IGNORECASE)
SECRET_ALLOW_RE = re.compile(r"\.(example|sample|template)$", re.IGNORECASE)
SECRET_ENV_RE = re.compile(r"(TOKEN|SECRET|PASSWORD|PASSWD|API_?KEY|PRIVATE|CREDENTIAL|COOKIE|SESSION|ANTHROPIC)",
                           re.IGNORECASE)
MAX_TEST_OUTPUT = 12_000

PLAIN_SYSTEM = """Ты — агент-программист. Ты решаешь задачу в рабочей копии репозитория, вызывая инструменты.
Инструменты: Glob (найти файлы по шаблону), Grep (поиск текста), Read (прочитать файл), Edit (заменить точный
фрагмент файла), Write (записать файл целиком), mcp__arch__run_tests (запустить тесты проекта).
Порядок работы:
1. Найди и прочитай файлы, относящиеся к задаче. Не меняй код, который не прочитал.
2. Внеси минимальные изменения. Для Edit копируй old_string из файла точно, с отступами.
3. Запусти mcp__arch__run_tests. Если тесты падают — прочитай ошибку, исправь и запусти снова.
4. Закончи, когда тесты проходят. В конце кратко напиши, что изменено и каков результат тестов.
Пути указывай относительно текущей папки или абсолютные внутри неё."""


def system_prompt(spec: dict[str, Any]) -> Any:
    """claude_code — полный промпт Claude Code (облачные модели); plain — короткий (локальные модели)."""
    if spec.get("system_mode") == "plain":
        return PLAIN_SYSTEM + "\n\n" + spec["system_append"]
    return {"type": "preset", "preset": "claude_code", "append": spec["system_append"]}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Journal:
    def __init__(self, run_dir: Path) -> None:
        self.path = run_dir / "events.jsonl"

    def write(self, kind: str, **data: Any) -> None:
        item = {"at": now(), "type": kind, **data}
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(item, ensure_ascii=False, default=str) + "\n")


# ---------------------------------------------------------------------- проверка путей
def is_secret(name: str) -> bool:
    return bool(SECRET_NAME_RE.search(name)) and not SECRET_ALLOW_RE.search(name)


def path_problem(root: Path, cwd: Path, raw: str) -> str | None:
    """None — путь допустим; иначе причина отказа."""
    if not raw:
        return None
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = cwd / candidate
    try:
        resolved = candidate.resolve()
    except OSError as exc:
        return f"путь не распознан: {exc}"
    if resolved != root and root not in resolved.parents:
        return f"путь вне рабочей копии: {raw}"
    rel_parts = resolved.relative_to(root).parts
    if ".git" in rel_parts:
        return "папка .git недоступна"
    if any(is_secret(part) for part in rel_parts):
        return f"файл секретов недоступен: {raw}"
    return None


def tool_decision(tool_name: str, tool_input: dict[str, Any], root: Path, cwd: Path) -> str | None:
    """None — разрешить; иначе причина запрета."""
    if tool_name == TEST_TOOL:
        return None
    if tool_name not in ALLOWED_BUILTIN:
        return f"инструмент {tool_name} агенту «Разработчик» не разрешён"
    for key in PATH_KEYS:
        value = tool_input.get(key)
        if isinstance(value, str):
            problem = path_problem(root, cwd, value)
            if problem:
                return problem
    if tool_name == "Grep" and isinstance(tool_input.get("glob"), str) and ".." in tool_input["glob"]:
        return "шаблон glob не может выходить за рабочую копию"
    if tool_name == "Glob" and isinstance(tool_input.get("pattern"), str):
        pattern = tool_input["pattern"]
        if ".." in pattern or Path(pattern).is_absolute() or re.match(r"^[A-Za-z]:", pattern):
            return "шаблон Glob должен быть относительным путём внутри рабочей копии"
    return None


def describe_target(tool_input: dict[str, Any]) -> str:
    for key in (*PATH_KEYS, "pattern"):
        if isinstance(tool_input.get(key), str):
            return tool_input[key][:300]
    return ""


# ---------------------------------------------------------------------- тесты
def test_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not SECRET_ENV_RE.search(k)}
    env.pop("CLAUDE_CONFIG_DIR", None)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


async def run_tests_command(argv: list[str], cwd: Path, timeout: float) -> dict[str, Any]:
    started = time.monotonic()
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
    proc = await asyncio.create_subprocess_exec(*argv, cwd=str(cwd), env=test_env(),
                                                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.STDOUT, **kwargs)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        timed_out = False
    except asyncio.TimeoutError:
        proc.kill()
        out, _ = await proc.communicate()
        timed_out = True
    text = (out or b"").decode("utf-8", errors="replace")
    return {"exit_code": None if timed_out else proc.returncode, "timed_out": timed_out,
            "duration_seconds": round(time.monotonic() - started, 1), "output": text}


# ---------------------------------------------------------------------- основной цикл
async def run_agent(spec: dict[str, Any], run_dir: Path, journal: Journal, state: dict[str, Any]) -> None:
    from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient, HookMatcher,
                                  ResultMessage, TextBlock, ToolUseBlock, create_sdk_mcp_server, tool)

    root = Path(spec["worktree"]).resolve()
    cwd = Path(spec["cwd"]).resolve()
    argv = list(spec["test_argv"])
    test_timeout = float(spec["test_timeout"])

    @tool("run_tests", "Запустить автотесты проекта командой, заданной администратором ARCH. Возвращает код "
                       "выхода и конец вывода. Аргументов нет.", {"type": "object", "properties": {}})
    async def run_tests(_args: dict[str, Any]) -> dict[str, Any]:
        result = await run_tests_command(argv, cwd, test_timeout)
        state["test_runs"] += 1
        journal.write("tests", exit_code=result["exit_code"], timed_out=result["timed_out"],
                      duration_seconds=result["duration_seconds"], tail=result["output"][-2000:])
        output = result["output"]
        if len(output) > MAX_TEST_OUTPUT:
            output = "…(начало вывода обрезано)…\n" + output[-MAX_TEST_OUTPUT:]
        verdict = ("тайм-аут" if result["timed_out"] else f"код выхода {result['exit_code']}")
        return {"content": [{"type": "text", "text": f"Тесты: {verdict}, {result['duration_seconds']} с\n\n{output}"}]}

    async def guard(hook_input: dict[str, Any], _tool_use_id: str | None, _context: Any) -> dict[str, Any]:
        name = str(hook_input.get("tool_name", ""))
        tool_input = hook_input.get("tool_input") or {}
        problem = tool_decision(name, tool_input if isinstance(tool_input, dict) else {}, root, cwd)
        if problem:
            state["denied"] += 1
            journal.write("denied", name=name, target=describe_target(tool_input), reason=problem)
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                           "permissionDecisionReason": problem}}
        return {}

    server = create_sdk_mcp_server("arch", tools=[run_tests])
    options = ClaudeAgentOptions(
        tools=list(ALLOWED_BUILTIN),
        allowed_tools=[*ALLOWED_BUILTIN, TEST_TOOL],
        disallowed_tools=list(DISALLOWED),
        permission_mode="dontAsk",
        system_prompt=system_prompt(spec),
        mcp_servers={"arch": server},
        hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[guard])]},
        setting_sources=[],
        cwd=str(cwd),
        model=spec["model"],
        effort=spec.get("effort") or None,
        max_turns=int(spec["max_turns"]),
        max_budget_usd=float(spec["max_budget_usd"]),
        stderr=lambda line: journal.write("stderr", line=line[-1000:]),
    )
    journal.write("started", model=spec["model"], cwd=str(cwd))
    async with ClaudeSDKClient(options=options) as client:
        await client.query(spec["prompt"])
        async for message in client.receive_response():
            if isinstance(message, AssistantMessage):
                for block in message.content:
                    if isinstance(block, TextBlock) and block.text.strip():
                        state["last_text"] = block.text
                        journal.write("text", text=block.text[-4000:])
                    elif isinstance(block, ToolUseBlock):
                        target = describe_target(block.input if isinstance(block.input, dict) else {})
                        state["tool_calls"] += 1
                        if block.name in ("Write", "Edit") and target:
                            state["files_touched"].add(target)
                        journal.write("tool_use", name=block.name, target=target)
                if getattr(message, "error", None):
                    journal.write("api_error", error=str(message.error))
                    state["errors"].append(f"Ошибка API: {message.error}")
            elif isinstance(message, ResultMessage):
                state["result"] = {
                    "subtype": message.subtype, "is_error": message.is_error, "num_turns": message.num_turns,
                    "total_cost_usd": message.total_cost_usd, "duration_ms": message.duration_ms,
                    "result_text": message.result, "usage": message.usage,
                    "errors": list(message.errors or []),
                    "permission_denials": len(message.permission_denials or []),
                    "terminal_reason": getattr(message, "terminal_reason", None)}
                journal.write("result", **{k: v for k, v in state["result"].items() if k != "result_text"})


async def heartbeat(run_dir: Path, main: asyncio.Task) -> None:
    beat = run_dir / "heartbeat"
    while not main.done():
        beat.write_text(now(), encoding="utf-8")
        if (run_dir / "cancel").exists():
            main.cancel()
            return
        await asyncio.sleep(10)


async def amain(run_dir: Path) -> int:
    spec = json.loads((run_dir / "spec.json").read_text(encoding="utf-8"))
    journal = Journal(run_dir)
    state: dict[str, Any] = {"tool_calls": 0, "test_runs": 0, "denied": 0, "files_touched": set(), "errors": [],
                             "last_text": "", "result": None}
    status = "finished"
    main = asyncio.create_task(run_agent(spec, run_dir, journal, state))
    beat = asyncio.create_task(heartbeat(run_dir, main))
    try:
        await asyncio.wait_for(asyncio.shield(main), timeout=float(spec["timeout"]))
    except asyncio.TimeoutError:
        main.cancel()
        status = "timeout"
        state["errors"].append(f"Агент не уложился в {int(float(spec['timeout']))} с")
    except asyncio.CancelledError:
        status = "cancelled"
        state["errors"].append("Запуск отменён")
    except Exception as exc:  # noqa: BLE001 — любая ошибка SDK должна попасть в result.json
        status = "error"
        state["errors"].append(f"{type(exc).__name__}: {exc}")
        journal.write("exception", error=traceback.format_exc()[-4000:])
    finally:
        beat.cancel()
        if not main.done():
            main.cancel()
        try:  # дать SDK закрыть процесс Claude Code
            await asyncio.wait_for(asyncio.gather(main, return_exceptions=True), timeout=60)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            pass
    if main.cancelled() and status == "finished":
        status = "cancelled"
        state["errors"].append("Запуск отменён")
    result = state["result"] or {}
    if status == "finished" and (not result or result.get("is_error")):
        status = "error"
    payload = {"status": status, "finished_at": now(), "tool_calls": state["tool_calls"],
               "test_runs": state["test_runs"], "denied": state["denied"],
               "files_touched": sorted(state["files_touched"]), "errors": state["errors"] + result.get("errors", []),
               "summary": result.get("result_text") or state["last_text"], **{k: v for k, v in result.items()
                                                                              if k not in ("result_text", "errors")}}
    tmp = run_dir / "result.tmp"
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    os.replace(tmp, run_dir / "result.json")
    return 0 if status == "finished" else 1


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: developer_worker.py <run_dir>", file=sys.stderr)
        return 2
    run_dir = Path(sys.argv[1]).resolve()
    try:
        return asyncio.run(amain(run_dir))
    except Exception:  # noqa: BLE001
        (run_dir / "result.json").write_text(json.dumps(
            {"status": "error", "finished_at": now(), "errors": [traceback.format_exc()[-4000:]]},
            ensure_ascii=False), encoding="utf-8")
        return 1


if __name__ == "__main__":
    sys.exit(main())
