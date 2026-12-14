# Этап 0 — техническая карта ARCH перед Agent Core v0.1

Дата: 11.12.2026. Проверено по файлам на `D:\ARCH_AI_PLATFORM` и `D:\ARCH_AI_DEV_TEAM` (только чтение).

## Сервисы

| Сервис | Адрес | Стек | Данные | Аутентификация |
|---|---|---|---|---|
| ARCH Backend | `0.0.0.0:8788` | FastAPI 0.115.12, Starlette 0.46.2, Pydantic 2.14, requests | `data/arch_ai.sqlite3`: users, projects, project_members, chats, messages, project_files, knowledge_uploads | cookie-сессия (SessionMiddleware), PBKDF2-хеши |
| Learning Agent | внутри 8788 (Package 01) | свой пакет `learning_agent` | `data/learning/`, Qdrant `127.0.0.1:6335` | сессия ARCH, управление — admin |
| DEV TEAM | `127.0.0.1:8780` | FastAPI, LangGraph, httpx | `data/arch_ai_dev_team.sqlite3`: projects, runs, run_events | заголовок `X-ARCH-Internal-Token` (≥64 символов, fail-closed) |
| Ollama | `127.0.0.1:11434` | qwen2.5:14b, bge-m3 | — | — |
| Arena v0.2 | отдельно | свои `llm_scheduler.py`, `planner.py`, `plan_validator.py` | своя SQLite | не изменялась (п. 14 ТЗ) |

Права ARCH: `users.role` = admin / employee; `project_members.role` = owner / member. Доступ к проекту —
владелец или участник (`require_project`), иначе 404. Администратор не видит чужие проекты автоматически.

## API DEV TEAM v0.1 (используется адаптером Agent Core)

| Метод | Путь | Примечание |
|---|---|---|
| GET | `/health/ready` | `ready` = Ollama доступна и модель есть |
| GET/POST | `/api/projects` | регистрация репозитория (путь в `DEV_TEAM_ALLOWED_ROOTS`) |
| GET/POST | `/api/runs` | POST → 202; 409, если в проекте уже есть активный запуск |
| GET | `/api/runs/{id}` | статусы QUEUED, RUNNING, WAITING_APPROVAL, BLOCKED, FAILED, APPLIED, REJECTED + события |
| GET | `/api/runs/{id}/report`, `/patch` | отчёт Markdown, diff |
| POST | `/api/runs/{id}/approve`, `/reject` | approve применяет patch к рабочей копии без commit, проверяя чистоту и HEAD |

## Находки

| # | Где | Что | Риск | Что сделано / рекомендация |
|---|---|---|---|---|
| 1 | DEV TEAM `app/llm/ollama.py` | Запросы без `options.num_ctx`, а контекст репозитория — до 42 000 символов | Ollama молча обрезает промпт по своему небольшому окну по умолчанию → Developer/Reviewer могут не видеть часть кода | В Agent Core `num_ctx` задаётся явно и отмечается подозрение на обрезку. **Рекомендую** добавить `num_ctx` в DEV TEAM |
| 2 | DEV TEAM `create_run` | Запуск идёт в `BackgroundTasks`; после перезапуска DEV TEAM статус остаётся RUNNING навсегда и блокирует проект (409) | Зависший проект | Agent Core ограничивает ожидание тайм-аутом. **Рекомендую** восстановление незавершённых запусков в DEV TEAM |
| 3 | DEV TEAM | Нет эндпоинта отмены запуска | Отмена задачи в ARCH не останавливает DEV TEAM | Patch всё равно не применяется без решения человека |
| 4 | ARCH `main.py` | Сообщения ошибок статуса DEV TEAM сохранены в неверной кодировке («??????») | Непонятные ошибки в интерфейсе | **Исправлено** |
| 5 | ARCH `main.py` | `with db() as c:` фиксирует транзакцию, но не закрывает соединение SQLite | Утечка дескрипторов под нагрузкой (ResourceWarning) | Не менялось; рекомендую закрывать соединения |
| 6 | ARCH `main.py` | Если `ARCH_SECRET_KEY` не задан, сессии подписываются ключом `dev-only-change-me` | Подделка сессии в LAN | Проверить, что ключ задан в `.env` |
| 7 | ARCH `.env.example` | `ARCH_OLLAMA_URL=http://host.docker.internal:11434` | На Windows без Docker адрес может не разрешаться | Для агентов можно задать `ARCH_AGENT_OLLAMA_URL=http://127.0.0.1:11434` |
| 8 | ARCH startup | Сбой Learning Agent при старте останавливает весь ARCH | Падение сайта из-за модуля | Agent Core подключён с защитой: при сбое ARCH продолжает работать |
| 9 | Все сервисы | Чат ARCH, DEV TEAM, Learning Agent и Arena обращаются к Ollama независимо | Параллельные тяжёлые генерации на одной RTX 3090 | Scheduler Agent Core покрывает только агентов; единая очередь — пакет P4 |
| 10 | ARCH `.venv` | Нет pytest и httpx | `TestClient` FastAPI не работает | Тесты Agent Core написаны на `unittest`, HTTP-тест — через uvicorn |
| 11 | Git ARCH | Есть незакоммиченные изменения относительно `baseline-before-package-B` (main.py, app.js, index.html, style.css, .env.example; dev_team_client.py и tests/ не в git) | Сложно откатить отдельный пакет | Рекомендую коммит до и после Package 02 |
