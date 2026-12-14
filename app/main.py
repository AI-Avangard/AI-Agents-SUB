import os, sqlite3, hashlib, secrets, hmac, uuid, mimetypes
from pathlib import Path
from datetime import datetime, timezone
from typing import Optional
import requests
from fastapi import FastAPI, Request, Depends, HTTPException, UploadFile, File
from fastapi.responses import HTMLResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware
from pydantic import BaseModel, Field
from app.learning_integration import create_learning_router, start_learning_runtime, stop_learning_runtime
from app.dev_team_client import (
    DevTeamClient,
    DevTeamError,
    DevTeamConfigurationError,
    DevTeamAuthenticationError,
    DevTeamUnavailableError,
)
try:
    from app.agent_core_integration import (create_agent_core_router, start_agent_core_runtime,
                                            stop_agent_core_runtime)
except Exception as _agent_core_import_error:  # ARCH работает и без ядра агентов
    import logging as _logging
    _logging.getLogger("arch.agent_core").exception("ARCH Agent Core не загружен: %s", _agent_core_import_error)
    create_agent_core_router = start_agent_core_runtime = stop_agent_core_runtime = None

BASE = Path(__file__).resolve().parent.parent
from dotenv import load_dotenv
load_dotenv(BASE / ".env")
DATA = Path(os.getenv("ARCH_DATA_DIR", BASE / "data")).resolve()
UPLOADS = DATA / "uploads"
DB = DATA / "arch_ai.sqlite3"
UPLOADS.mkdir(parents=True, exist_ok=True)
DATA.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="ARCH AI", version="0.1.0")
app.add_middleware(SessionMiddleware, secret_key=os.getenv("ARCH_SECRET_KEY", "dev-only-change-me"), same_site="lax", https_only=False)
app.mount("/static", StaticFiles(directory=str(BASE / "app" / "static")), name="static")

def now():
    return datetime.now(timezone.utc).isoformat()

def db():
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    return con

def init_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users(
          id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL,
          display_name TEXT NOT NULL, password_hash TEXT NOT NULL,
          role TEXT NOT NULL DEFAULT 'employee', created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS projects(
          id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, description TEXT DEFAULT '',
          owner_id INTEGER NOT NULL REFERENCES users(id), created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS project_members(
          project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
          user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          role TEXT NOT NULL DEFAULT 'member', added_at TEXT NOT NULL,
          PRIMARY KEY(project_id,user_id)
        );
        CREATE TABLE IF NOT EXISTS chats(
          id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
          project_id INTEGER REFERENCES projects(id) ON DELETE CASCADE,
          title TEXT NOT NULL DEFAULT 'Новый чат', kind TEXT NOT NULL,
          created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS messages(
          id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
          role TEXT NOT NULL, author_id INTEGER REFERENCES users(id), content TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS project_files(
          id INTEGER PRIMARY KEY AUTOINCREMENT, project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
          uploader_id INTEGER NOT NULL REFERENCES users(id), original_name TEXT NOT NULL,
          stored_name TEXT NOT NULL, size INTEGER NOT NULL, uploaded_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS knowledge_uploads(
          id INTEGER PRIMARY KEY AUTOINCREMENT, learning_job_id INTEGER NOT NULL,
          uploader_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
          original_name TEXT NOT NULL, stored_name TEXT NOT NULL, size INTEGER NOT NULL, uploaded_at TEXT NOT NULL
        );
        """)
        username = os.getenv("ARCH_ADMIN_USERNAME", "").strip()
        password = os.getenv("ARCH_ADMIN_PASSWORD", "")
        if username and password and not c.execute("SELECT 1 FROM users LIMIT 1").fetchone():
            c.execute("INSERT INTO users(username,display_name,password_hash,role,created_at) VALUES(?,?,?,?,?)",
                      (username, "ARCH Administrator", hash_password(password), "admin", now()))

def hash_password(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 310000)
    return salt.hex() + "$" + digest.hex()

def verify_password(password, encoded):
    try:
        salt_hex, digest_hex = encoded.split("$", 1)
        test = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), 310000)
        return hmac.compare_digest(test.hex(), digest_hex)
    except Exception:
        return False

def current_user(request: Request):
    uid = request.session.get("uid")
    if not uid:
        raise HTTPException(401, "Требуется вход в систему")
    with db() as c:
        row = c.execute("SELECT id,username,display_name,role FROM users WHERE id=?", (uid,)).fetchone()
    if not row:
        request.session.clear()
        raise HTTPException(401, "Сессия недействительна")
    return dict(row)

def require_project(c, project_id, user_id):
    row = c.execute("""SELECT p.* FROM projects p
      LEFT JOIN project_members m ON m.project_id=p.id
      WHERE p.id=? AND (p.owner_id=? OR m.user_id=?)""",
      (project_id,user_id,user_id)).fetchone()
    if not row:
        raise HTTPException(404, "Проект не найден")
    return row

app.include_router(create_learning_router(current_user))
if create_agent_core_router is not None:
    app.include_router(create_agent_core_router(current_user))

class LoginBody(BaseModel):
    username: str
    password: str
class UserCreate(BaseModel):
    username: str = Field(min_length=3, max_length=40)
    display_name: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=8, max_length=128)
class ProjectCreate(BaseModel):
    name: str = Field(min_length=2, max_length=100)
    description: str = Field(default="", max_length=1000)
class MemberAdd(BaseModel):
    username: str
class ChatCreate(BaseModel):
    title: str = "Новый чат"
class MessageBody(BaseModel):
    content: str = Field(min_length=1, max_length=12000)

@app.on_event("startup")
def startup():
    init_db()
    app.state.learning_runtime = start_learning_runtime()
    app.state.agent_core_runtime = (start_agent_core_runtime(DB, UPLOADS, DATA)
                                    if start_agent_core_runtime is not None else None)

@app.on_event("shutdown")
def shutdown():
    if stop_agent_core_runtime is not None:
        stop_agent_core_runtime(getattr(app.state, "agent_core_runtime", None))
    stop_learning_runtime(getattr(app.state, "learning_runtime", None))

@app.get("/", response_class=HTMLResponse)
def home():
    return (BASE / "app" / "static" / "index.html").read_text(encoding="utf-8")

@app.get("/api/health")
def health():
    return {"status":"ok","version":"0.1.0"}

@app.post("/api/auth/login")
def login(body: LoginBody, request: Request):
    with db() as c:
        user = c.execute("SELECT * FROM users WHERE username=?", (body.username.strip(),)).fetchone()
    if not user or not verify_password(body.password, user["password_hash"]):
        raise HTTPException(401, "Неверный логин или пароль")
    request.session.clear()
    request.session["uid"] = user["id"]
    return {"id":user["id"],"username":user["username"],"display_name":user["display_name"],"role":user["role"]}

@app.post("/api/auth/logout")
def logout(request: Request):
    request.session.clear()
    return {"ok":True}

@app.get("/api/me")
def me(user=Depends(current_user)):
    return user

@app.get("/api/users")
def users(user=Depends(current_user)):
    with db() as c:
        rows = c.execute("SELECT id,username,display_name,role FROM users ORDER BY display_name").fetchall()
    return [dict(r) for r in rows]

@app.post("/api/users")
def create_user(body: UserCreate, user=Depends(current_user)):
    if user["role"] != "admin":
        raise HTTPException(403, "Создавать аккаунты может только администратор")
    try:
        with db() as c:
            cur = c.execute("INSERT INTO users(username,display_name,password_hash,role,created_at) VALUES(?,?,?,?,?)",
                (body.username.strip(), body.display_name.strip(), hash_password(body.password), "employee", now()))
            return {"id":cur.lastrowid,"username":body.username,"display_name":body.display_name,"role":"employee"}
    except sqlite3.IntegrityError:
        raise HTTPException(409, "Такой логин уже существует")

@app.get("/api/projects")
def list_projects(user=Depends(current_user)):
    with db() as c:
        rows = c.execute("""SELECT DISTINCT p.id,p.name,p.description,p.owner_id,p.created_at,
          u.display_name owner_name,
          CASE WHEN p.owner_id=? THEN 'owner' ELSE m.role END my_role
          FROM projects p JOIN users u ON u.id=p.owner_id
          LEFT JOIN project_members m ON m.project_id=p.id AND m.user_id=?
          WHERE p.owner_id=? OR m.user_id=? ORDER BY p.created_at DESC""",
          (user["id"],user["id"],user["id"],user["id"])).fetchall()
    return [dict(r) for r in rows]

@app.post("/api/projects")
def create_project(body: ProjectCreate, user=Depends(current_user)):
    with db() as c:
        cur = c.execute("INSERT INTO projects(name,description,owner_id,created_at) VALUES(?,?,?,?)",
                        (body.name.strip(),body.description.strip(),user["id"],now()))
        pid = cur.lastrowid
        c.execute("INSERT INTO project_members(project_id,user_id,role,added_at) VALUES(?,?,?,?)",
                  (pid,user["id"],"owner",now()))
    return {"id":pid,"name":body.name,"description":body.description,"owner_id":user["id"],"my_role":"owner"}

@app.get("/api/projects/{project_id}")
def project_detail(project_id:int,user=Depends(current_user)):
    with db() as c:
        p=require_project(c,project_id,user["id"])
        members=c.execute("""SELECT u.id,u.username,u.display_name,m.role FROM project_members m
          JOIN users u ON u.id=m.user_id WHERE m.project_id=? ORDER BY m.role,u.display_name""",(project_id,)).fetchall()
        files=c.execute("""SELECT f.id,f.original_name,f.size,f.uploaded_at,u.display_name uploader
          FROM project_files f JOIN users u ON u.id=f.uploader_id WHERE f.project_id=? ORDER BY f.uploaded_at DESC""",(project_id,)).fetchall()
    return {"project":dict(p),"members":[dict(x) for x in members],"files":[dict(x) for x in files]}


@app.get("/api/projects/{project_id}/dev-team/status")
def dev_team_status(project_id: int, user=Depends(current_user)):
    # Project membership is checked before contacting the internal service.
    with db() as c:
        require_project(c, project_id, user["id"])

    try:
        health = DevTeamClient().health()
    except DevTeamConfigurationError:
        raise HTTPException(503, "Интеграция DEV TEAM не настроена")
    except DevTeamAuthenticationError:
        raise HTTPException(503, "Внутренняя авторизация DEV TEAM не прошла")
    except DevTeamUnavailableError:
        raise HTTPException(503, "Сервис DEV TEAM временно недоступен")
    except DevTeamError:
        raise HTTPException(502, "Некорректный ответ DEV TEAM")

    ready = health.get("ready") is True
    return {
        "service": "DEV TEAM",
        "status": "ready" if ready else "not_ready",
        "ready": ready,
        "model": health.get("model"),
    }

@app.post("/api/projects/{project_id}/members")
def add_member(project_id:int, body:MemberAdd,user=Depends(current_user)):
    with db() as c:
        p=require_project(c,project_id,user["id"])
        if p["owner_id"] != user["id"] and user["role"] != "admin":
            raise HTTPException(403,"Добавлять участников может владелец проекта")
        target=c.execute("SELECT id FROM users WHERE username=?",(body.username.strip(),)).fetchone()
        if not target: raise HTTPException(404,"Пользователь с таким логином не найден")
        try:
            c.execute("INSERT INTO project_members(project_id,user_id,role,added_at) VALUES(?,?,?,?)",
                      (project_id,target["id"],"member",now()))
        except sqlite3.IntegrityError:
            raise HTTPException(409,"Пользователь уже состоит в проекте")
    return {"ok":True}

@app.delete("/api/projects/{project_id}/members/{member_id}")
def remove_member(project_id:int,member_id:int,user=Depends(current_user)):
    with db() as c:
        p=require_project(c,project_id,user["id"])
        if p["owner_id"] != user["id"] and user["role"] != "admin":
            raise HTTPException(403,"Недостаточно прав")
        if member_id == p["owner_id"]: raise HTTPException(400,"Нельзя удалить владельца проекта")
        c.execute("DELETE FROM project_members WHERE project_id=? AND user_id=?",(project_id,member_id))
    return {"ok":True}

@app.post("/api/projects/{project_id}/files")
async def upload_file(project_id:int, file:UploadFile=File(...),user=Depends(current_user)):
    max_bytes=int(os.getenv("ARCH_MAX_UPLOAD_MB","50"))*1024*1024
    content=await file.read(max_bytes+1)
    if len(content)>max_bytes: raise HTTPException(413,"Файл превышает допустимый размер")
    safe_name=Path(file.filename or "file").name
    stored=f"{uuid.uuid4().hex}_{safe_name}"
    with db() as c:
        require_project(c,project_id,user["id"])
        (UPLOADS/stored).write_bytes(content)
        c.execute("INSERT INTO project_files(project_id,uploader_id,original_name,stored_name,size,uploaded_at) VALUES(?,?,?,?,?,?)",
                  (project_id,user["id"],safe_name,stored,len(content),now()))
        fid=c.execute("SELECT last_insert_rowid()").fetchone()[0]
    return {"id":fid,"name":safe_name,"size":len(content)}

@app.get("/api/projects/{project_id}/files/{file_id}")
def download_file(project_id:int,file_id:int,user=Depends(current_user)):
    with db() as c:
        require_project(c,project_id,user["id"])
        f=c.execute("SELECT * FROM project_files WHERE id=? AND project_id=?",(file_id,project_id)).fetchone()
    if not f: raise HTTPException(404,"Файл не найден")
    path=UPLOADS/f["stored_name"]
    if not path.is_file(): raise HTTPException(404,"Файл отсутствует в хранилище")
    return FileResponse(path,filename=f["original_name"])

def get_or_create_chat(user_id, kind, project_id=None, title="Новый чат"):
    with db() as c:
        if kind=="personal":
            row=c.execute("SELECT id FROM chats WHERE user_id=? AND kind='personal' ORDER BY id LIMIT 1",(user_id,)).fetchone()
            if row: return row["id"]
        else:
            row=c.execute("SELECT id FROM chats WHERE project_id=? AND kind='project'",(project_id,)).fetchone()
            if row: return row["id"]
        cur=c.execute("INSERT INTO chats(user_id,project_id,title,kind,created_at) VALUES(?,?,?,?,?)",
                      (user_id,project_id,title,kind,now()))
        return cur.lastrowid

def chat_access(chat_id,user):
    with db() as c:
        chat=c.execute("SELECT * FROM chats WHERE id=?",(chat_id,)).fetchone()
        if not chat: raise HTTPException(404,"Чат не найден")
        if chat["kind"]=="personal":
            if chat["user_id"]!=user["id"]: raise HTTPException(404,"Чат не найден")
        else:
            require_project(c,chat["project_id"],user["id"])
        return dict(chat)

@app.get("/api/chats/personal")
def personal_chat(user=Depends(current_user)):
    cid=get_or_create_chat(user["id"],"personal")
    with db() as c:
        rows=c.execute("SELECT id,role,content,created_at FROM messages WHERE chat_id=? ORDER BY id",(cid,)).fetchall()
    return {"id":cid,"messages":[dict(x) for x in rows]}

@app.get("/api/projects/{project_id}/chat")
def project_chat(project_id:int,user=Depends(current_user)):
    with db() as c: require_project(c,project_id,user["id"])
    cid=get_or_create_chat(user["id"],"project",project_id,title="Чат проекта")
    with db() as c:
        rows=c.execute("""SELECT m.id,m.role,m.content,m.created_at,u.display_name
          FROM messages m LEFT JOIN users u ON u.id=m.author_id WHERE m.chat_id=? ORDER BY m.id""",(cid,)).fetchall()
    return {"id":cid,"messages":[dict(x) for x in rows]}

def ask_ollama(history, prompt):
    url=os.getenv("ARCH_OLLAMA_URL","http://127.0.0.1:11434").rstrip("/")+"/api/chat"
    model=os.getenv("ARCH_OLLAMA_MODEL","qwen2.5:14b")
    messages=[{"role":x["role"],"content":x["content"]} for x in history[-12:] if x["role"] in ("user","assistant")]
    messages.append({"role":"user","content":prompt})
    try:
        r=requests.post(url,json={"model":model,"messages":messages,"stream":False},timeout=180)
        r.raise_for_status()
        return r.json().get("message",{}).get("content","")
    except requests.RequestException as e:
        raise HTTPException(502,f"Не удалось связаться с локальной моделью Ollama: {e}")

def send_chat_message(chat_id,user,content):
    chat=chat_access(chat_id,user)
    with db() as c:
        c.execute("INSERT INTO messages(chat_id,role,author_id,content,created_at) VALUES(?,?,?,?,?)",(chat_id,"user",user["id"],content,now()))
        hist=c.execute("SELECT role,content FROM messages WHERE chat_id=? ORDER BY id DESC LIMIT 12",(chat_id,)).fetchall()
        history=list(reversed([dict(x) for x in hist]))
    answer=ask_ollama(history[:-1],content)
    with db() as c:
        c.execute("INSERT INTO messages(chat_id,role,author_id,content,created_at) VALUES(?,?,?,?,?)",(chat_id,"assistant",None,answer,now()))
    return {"answer":answer}

@app.post("/api/chats/{chat_id}/messages")
def personal_send(chat_id:int,body:MessageBody,user=Depends(current_user)):
    chat=chat_access(chat_id,user)
    if chat["kind"]!="personal": raise HTTPException(400,"Это не личный чат")
    return send_chat_message(chat_id,user,body.content)

@app.post("/api/projects/{project_id}/chat/messages")
def project_send(project_id:int,body:MessageBody,user=Depends(current_user)):
    with db() as c: require_project(c,project_id,user["id"])
    cid=get_or_create_chat(user["id"],"project",project_id,title="Чат проекта")
    return send_chat_message(cid,user,body.content)
