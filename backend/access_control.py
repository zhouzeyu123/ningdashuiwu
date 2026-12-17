"""Accounts, revocable sessions and role-based HTTP/WebSocket access."""

import asyncio
from collections import OrderedDict, deque
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse
from control_guard import ReplayCache, ControlError


COOKIE = "__Host-inspection_session"
ROLES = {"viewer", "operator", "admin"}
USERNAME = re.compile(r"[A-Za-z0-9_.@-]{3,80}\Z")
PUBLIC_VERSION = 2


def load_public_environment(root, keys=None):
    path = root / ".env.public"
    allowed = {"MYAPP_PUBLIC_ORIGIN", "MYAPP_ACCESS_DB", "MYAPP_DEVICE_ID", "TUNNEL_TOKEN",
               "PUBLIC_ACCESS_EMAILS", "CLOUDFLARED_BIN"}
    if keys is not None:
        allowed &= set(keys)
    if path.exists():
        if os.name != "nt":
            path.chmod(0o600)
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            if not line.strip() or line.lstrip().startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            if key.strip() in allowed:
                os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


@dataclass
class Settings:
    database: Path
    outputs: Path
    public: bool = False
    origin: str = ""
    device: str = "robot-1"
    session_seconds: int = 8 * 3600
    idle_seconds: int = 30 * 60
    retention_days: int = 30
    local_auth: bool = False

    @property
    def protected(self):
        return self.public or self.local_auth

    @property
    def cookie_name(self):
        return "inspection_local_session" if self.local_auth else COOKIE

    @property
    def session_realm(self):
        return "local-debug" if self.local_auth else "public"

    @classmethod
    def from_environment(cls, root):
        public = os.environ.get("MYAPP_PUBLIC_MODE", "0") == "1"
        local_auth = os.environ.get("MYAPP_LOCAL_AUTH", "0") == "1"
        if public and local_auth:
            raise ValueError("公网模式和本机登录调试模式不能同时启用")
        origin = "http://127.0.0.1:8001" if local_auth else os.environ.get("MYAPP_PUBLIC_ORIGIN", "").rstrip("/")
        parsed = urlsplit(origin)
        if public and (not re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?", origin)
                       or parsed.scheme != "https" or not parsed.hostname or parsed.username
                       or parsed.password or parsed.path or parsed.query or parsed.fragment):
            raise ValueError("公网模式需要 MYAPP_PUBLIC_ORIGIN=https://实际访问域名")
        return cls(Path(os.environ.get("MYAPP_ACCESS_DB", str(root / "logs/access.sqlite3"))),
                   root / "outputs", public, origin,
                   os.environ.get("MYAPP_DEVICE_ID", "robot-1"), local_auth=local_auth)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def hash_password(password, salt=None):
    if not isinstance(password, str) or not 12 <= len(password) <= 128:
        raise ValueError("密码长度需要为 12～128 个字符")
    salt = salt or secrets.token_bytes(16)
    key = hashlib.scrypt(password.encode(), salt=salt, n=32768, r=8, p=3, maxmem=64 * 1024 * 1024)
    return "scrypt$" + salt.hex() + "$" + key.hex()


def check_password(password, encoded):
    try:
        _, salt, _ = encoded.split("$")
        return hmac.compare_digest(hash_password(password, bytes.fromhex(salt)), encoded)
    except (TypeError, ValueError):
        return False


class Store:
    def __init__(self, settings):
        self.settings = settings
        settings.database.parent.mkdir(parents=True, exist_ok=True)
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS users (
                    username TEXT PRIMARY KEY, password TEXT NOT NULL,
                    role TEXT NOT NULL, devices TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1);
                CREATE TABLE IF NOT EXISTS sessions (
                    token_hash TEXT PRIMARY KEY, username TEXT NOT NULL,
                    csrf TEXT NOT NULL, created REAL NOT NULL, touched REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS session_realms (
                    token_hash TEXT PRIMARY KEY, realm TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS audit (
                    id INTEGER PRIMARY KEY, time REAL NOT NULL, actor TEXT NOT NULL,
                    action TEXT NOT NULL, target TEXT NOT NULL, result TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS files (
                    id TEXT PRIMARY KEY, path TEXT NOT NULL, device TEXT NOT NULL,
                    task TEXT NOT NULL, created REAL NOT NULL, UNIQUE(path, device, task));
                CREATE TABLE IF NOT EXISTS reports (
                    id TEXT PRIMARY KEY, device TEXT NOT NULL,
                    metadata TEXT NOT NULL, created REAL NOT NULL);
            """)
        if os.name != "nt":
            settings.database.chmod(0o600)
        # Equal-cost password verification for unknown usernames.
        self.dummy_password = hash_password(secrets.token_urlsafe(24))

    def db(self):
        class Connection:
            def __enter__(inner):
                inner.connection = sqlite3.connect(self.settings.database, timeout=5)
                inner.connection.row_factory = sqlite3.Row
                return inner.connection

            def __exit__(inner, kind, value, tb):
                try:
                    if kind is None:
                        inner.connection.commit()
                    else:
                        inner.connection.rollback()
                finally:
                    inner.connection.close()
        return Connection()

    def user(self, username):
        with self.db() as db:
            row = db.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
        if row is None:
            return None
        return {"username": row["username"], "role": row["role"],
                "devices": json.loads(row["devices"]), "enabled": bool(row["enabled"])}

    def create_user(self, username, password, role="viewer", devices=None):
        if not isinstance(username, str) or not USERNAME.fullmatch(username) or not isinstance(role, str) or role not in ROLES:
            raise ValueError("账号须为 3～80 位字母、数字或 _.@-，角色为 viewer/operator/admin")
        devices = self.validate_devices(devices)
        encoded = hash_password(password)
        try:
            with self.db() as db:
                db.execute("INSERT INTO users(username,password,role,devices) VALUES (?,?,?,?)",
                           (username, encoded, role, json.dumps(devices)))
        except sqlite3.IntegrityError as exc:
            raise ValueError("账号已存在") from exc

    @staticmethod
    def validate_devices(devices):
        if not isinstance(devices, list) or len(devices) > 100 or any(
                not isinstance(item, str) or not 1 <= len(item) <= 80 for item in devices):
            raise ValueError("devices 需要为设备编号列表")
        return sorted(set(devices))

    def update_user(self, username, *, enabled, role, devices):
        if not isinstance(enabled, bool) or not isinstance(role, str) or role not in ROLES:
            raise ValueError("enabled 须为布尔值，角色为 viewer/operator/admin")
        devices = self.validate_devices(devices)
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
                raise ValueError("账号不存在")
            if not enabled or role != "admin":
                other = db.execute("SELECT COUNT(*) FROM users WHERE enabled=1 AND role='admin' AND username!=?",
                                   (username,)).fetchone()[0]
                current = db.execute("SELECT role,enabled FROM users WHERE username=?", (username,)).fetchone()
                if current["role"] == "admin" and current["enabled"] and not other:
                    raise ValueError("请至少保留一个启用的管理员账号")
            db.execute("UPDATE users SET enabled=?,role=?,devices=? WHERE username=?",
                       (int(enabled), role, json.dumps(devices), username))
            db.execute("DELETE FROM sessions WHERE username=?", (username,))

    def reset_password(self, username, password):
        encoded = hash_password(password)
        with self.db() as db:
            if not db.execute("UPDATE users SET password=? WHERE username=?", (encoded, username)).rowcount:
                raise ValueError("账号不存在")
            db.execute("DELETE FROM sessions WHERE username=?", (username,))

    def authenticate(self, username, password):
        with self.db() as db:
            row = db.execute("SELECT password FROM users WHERE username=?", (username,)).fetchone()
        valid = check_password(password, row["password"] if row else self.dummy_password)
        user = self.user(username) if valid and row else None
        return user if user and user["enabled"] else None

    def create_session(self, username):
        token, csrf, now = secrets.token_urlsafe(32), secrets.token_urlsafe(32), time.time()
        with self.db() as db:
            db.execute("""DELETE FROM sessions WHERE created<? OR touched<? OR
                       (username=? AND COALESCE((SELECT realm FROM session_realms r
                         WHERE r.token_hash=sessions.token_hash),'public')=?)""",
                       (now - self.settings.session_seconds, now - self.settings.idle_seconds,
                        username, self.settings.session_realm))
            db.execute("DELETE FROM session_realms WHERE token_hash NOT IN (SELECT token_hash FROM sessions)")
            db.execute("INSERT INTO sessions VALUES (?,?,?,?,?)", (digest(token), username, csrf, now, now))
            db.execute("INSERT INTO session_realms VALUES (?,?)", (digest(token), self.settings.session_realm))
        return token, csrf

    def session(self, token, touch=False):
        if not token or len(token) > 128:
            return None
        now = time.time()
        with self.db() as db:
            row = db.execute("""SELECT s.* FROM sessions s LEFT JOIN session_realms r
                             ON r.token_hash=s.token_hash WHERE s.token_hash=?
                             AND COALESCE(r.realm,'public')=?""",
                             (digest(token), self.settings.session_realm)).fetchone()
            if row is None:
                return None
            if now - row["created"] >= self.settings.session_seconds or now - row["touched"] >= self.settings.idle_seconds:
                db.execute("DELETE FROM sessions WHERE token_hash=?", (digest(token),))
                return None
            if touch:
                db.execute("UPDATE sessions SET touched=? WHERE token_hash=?", (now, digest(token)))
        user = self.user(row["username"])
        if not user or not user["enabled"]:
            return None
        return {**user, "csrf": row["csrf"]}

    def logout(self, token):
        with self.db() as db:
            db.execute("DELETE FROM sessions WHERE token_hash=?", (digest(token),))

    def has_admin(self):
        with self.db() as db:
            return bool(db.execute("SELECT 1 FROM users WHERE role='admin' AND enabled=1").fetchone())

    def audit(self, actor, action, target="", result="ok"):
        with self.db() as db:
            db.execute("INSERT INTO audit(time,actor,action,target,result) VALUES (?,?,?,?,?)",
                       (time.time(), actor[:80], action[:80], target[:200], result[:80]))
            db.execute("DELETE FROM audit WHERE time<? OR id <= (SELECT COALESCE(MAX(id),0)-10000 FROM audit)",
                       (time.time() - self.settings.retention_days * 86400,))

    def register_file(self, path, device, task=""):
        path = Path(path).resolve()
        if not path.is_relative_to(self.settings.outputs.resolve()) or not path.is_file():
            raise ValueError("只允许发布 outputs 内的文件")
        if path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".pdf", ".mp4", ".wav"}:
            raise ValueError("只允许发布图片、PDF、MP4 或 WAV")
        with self.db() as db:
            db.execute("INSERT INTO files VALUES (?,?,?,?,?) ON CONFLICT(path,device,task) DO UPDATE SET created=excluded.created",
                       (secrets.token_urlsafe(18), str(path), device, task, time.time()))
            db.execute("DELETE FROM files WHERE created<? OR id IN (SELECT id FROM files ORDER BY created DESC LIMIT -1 OFFSET 10000)",
                       (time.time() - self.settings.retention_days * 86400,))
            return db.execute("SELECT id FROM files WHERE path=? AND device=? AND task=?",
                              (str(path), device, task)).fetchone()[0]

    def archive_report(self, report):
        report = dict(report)
        report_id = str(report.get("report_id") or report.get("task_id") or secrets.token_hex(12))
        report["report_id"] = report_id
        device = str(report.get("device_id") or self.settings.device)
        raw = json.dumps(report, ensure_ascii=False)
        if len(raw.encode()) > 2 * 1024 * 1024:
            raise ValueError("报告元数据超过 2MB")
        with self.db() as db:
            db.execute("INSERT INTO reports VALUES (?,?,?,?) ON CONFLICT(id) DO UPDATE SET metadata=excluded.metadata",
                       (report_id, device, raw, time.time()))
            db.execute("DELETE FROM reports WHERE created<? OR id IN (SELECT id FROM reports ORDER BY created DESC LIMIT -1 OFFSET 1000)",
                       (time.time() - self.settings.retention_days * 86400,))
        return report_id


class RateLimit:
    def __init__(self):
        self.entries = OrderedDict()

    def allow(self, key, maximum, seconds=60):
        now = time.monotonic()
        history = self.entries.setdefault(key, deque())
        self.entries.move_to_end(key)
        while history and history[0] <= now - seconds:
            history.popleft()
        if len(self.entries) > 4096:
            self.entries.popitem(last=False)
        if len(history) >= maximum:
            return False
        history.append(now)
        return True


class AccessControl:
    def __init__(self, settings):
        self.settings = settings
        self.store = Store(settings)
        self.rate = RateLimit()
        self.connections = {}
        self.inflight = {}
        self.replays = ReplayCache()
        self.control_lock = asyncio.Lock()
        self.task_nonces = {}

    def device_allowed(self, user, device=None):
        return self.is_admin(user) or (device or self.settings.device) in user["devices"] or "*" in user["devices"]

    def is_admin(self, user):
        return bool(self.settings.protected and user and user["role"] == "admin")

    def can_operate(self, user):
        return bool(self.settings.protected and user
                    and user["role"] in {"admin", "operator"} and self.device_allowed(user))

    def router(self, frontend):
        router = APIRouter()

        @router.get("/healthz")
        async def health():
            return {"service": "inspection", "security_version": PUBLIC_VERSION,
                    "public_mode": self.settings.public, "local_auth": self.settings.local_auth,
                    "read_only": False, "authorization": "role-based",
                    "origin": self.settings.origin}

        @router.get("/login")
        async def login_page():
            return FileResponse(frontend / "login.html")

        @router.post("/api/auth/login")
        async def login(request: Request):
            if not self.settings.protected:
                return JSONResponse({"error": "请先启用登录保护模式"}, 400)
            body = await request.json()
            username, password = body.get("username"), body.get("password")
            if not isinstance(username, str) or not isinstance(password, str):
                return JSONResponse({"error": "请输入账号和密码"}, 400)
            peer = request.client.host if request.client else "unknown"
            if not self.rate.allow(("login-peer", peer), 30) or not self.rate.allow(("login-user", username[:80]), 8):
                return JSONResponse({"error": "尝试次数过多，请稍后再试"}, 429)
            user = await asyncio.to_thread(self.store.authenticate, username, password)
            if not user:
                self.store.audit(username, "login", result="denied")
                return JSONResponse({"error": "账号或密码不正确"}, 401)
            token, csrf = self.store.create_session(username)
            response = JSONResponse({"ok": True, "csrf": csrf})
            response.set_cookie(self.settings.cookie_name, token, secure=not self.settings.local_auth, httponly=True, samesite="strict",
                                max_age=self.settings.session_seconds, path="/")
            self.store.audit(username, "login")
            return response

        @router.get("/api/auth/me")
        async def me(request: Request):
            if not self.settings.protected:
                return {"public_mode": False, "read_only": False}
            return {**request.scope["access_user"], "public_mode": self.settings.public,
                    "local_auth": self.settings.local_auth,
                    "admin_full": self.is_admin(request.scope["access_user"]),
                    "read_only": not self.can_operate(request.scope["access_user"]),
                    "device": self.settings.device}

        @router.post("/api/auth/logout")
        async def logout(request: Request):
            self.store.logout(request.cookies.get(self.settings.cookie_name, ""))
            self.store.audit(request.scope["access_user"]["username"], "logout")
            response = JSONResponse({"ok": True})
            response.delete_cookie(self.settings.cookie_name, secure=not self.settings.local_auth,
                                   httponly=True, samesite="strict", path="/")
            return response

        @router.get("/api/admin/users")
        async def users():
            with self.store.db() as db:
                names = [r[0] for r in db.execute("SELECT username FROM users ORDER BY username")]
            return {"users": [self.store.user(name) for name in names]}

        @router.post("/api/admin/users")
        async def create_user(request: Request):
            data = await request.json()
            try:
                await asyncio.to_thread(self.store.create_user, data.get("username"), data.get("password"),
                                        data.get("role", "viewer"), data.get("devices", []))
            except ValueError as exc:
                return JSONResponse({"error": str(exc)}, 400)
            self.store.audit(request.scope["access_user"]["username"], "user_create", data["username"])
            return {"ok": True}

        @router.patch("/api/admin/users/{username}")
        async def update_user(username: str, request: Request):
            data = await request.json()
            try:
                self.store.update_user(username, enabled=data.get("enabled"), role=data.get("role"), devices=data.get("devices"))
            except ValueError as exc:
                return JSONResponse({"error": str(exc)}, 400)
            self.store.audit(request.scope["access_user"]["username"], "user_update", username)
            return {"ok": True}

        @router.get("/api/admin/audit")
        async def audit():
            with self.store.db() as db:
                rows = db.execute("SELECT * FROM audit ORDER BY id DESC LIMIT 200").fetchall()
            return {"events": [dict(row) for row in rows]}

        @router.get("/api/files/{file_id}")
        async def file(file_id: str, request: Request):
            with self.store.db() as db:
                row = db.execute("SELECT * FROM files WHERE id=? AND created>=?", (file_id, time.time() - self.settings.retention_days * 86400)).fetchone()
            if not row or not self.device_allowed(request.scope["access_user"], row["device"]):
                return JSONResponse({"error": "文件不存在或无权访问"}, 404)
            path = Path(row["path"]).resolve()
            if not path.is_relative_to(self.settings.outputs.resolve()) or not path.is_file():
                return JSONResponse({"error": "文件不存在"}, 404)
            self.store.audit(request.scope["access_user"]["username"], "file_download", file_id)
            return FileResponse(path)

        @router.get("/api/reports")
        async def reports(request: Request):
            with self.store.db() as db:
                rows = db.execute("SELECT id,device,created FROM reports WHERE created>=? ORDER BY created DESC LIMIT 1000",
                                  (time.time() - self.settings.retention_days * 86400,)).fetchall()
            return {"reports": [dict(row) for row in rows if self.device_allowed(request.scope["access_user"], row["device"])]}

        return router


class PublicBoundary:
    def __init__(self, app, access):
        self.app, self.access = app, access
        self.settings = access.settings
        self.csp = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                    "img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self' "
                    + self.settings.origin.replace("https:", "wss:", 1).replace("http:", "ws:", 1)
                    + "; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'").encode()

    async def __call__(self, scope, receive, send):
        if self.settings.local_auth and scope["type"] in {"http", "websocket"} and (scope.get("client") or (None,))[0] not in {"127.0.0.1", "::1"}:
            if scope["type"] == "websocket":
                return await send({"type": "websocket.close", "code": 4403})
            return await JSONResponse({"error": "本机登录调试只接受本机连接"}, 403)(scope, receive, send)
        if not self.settings.protected and scope["type"] == "http" and scope["path"].startswith(("/api/admin/", "/api/files/", "/api/reports", "/api/auth/logout", "/admin")):
            return await JSONResponse({"error": "此入口仅在公网登录模式启用"}, 404)(scope, receive, send)
        if not self.settings.protected or scope["type"] not in {"http", "websocket"}:
            return await self.app(scope, receive, send)
        if scope["type"] == "websocket":
            return await self.websocket(scope, receive, send)
        await self.http(scope, receive, send)

    async def http(self, scope, receive, send):
        request = Request(scope)
        path, method = scope["path"], scope["method"]
        operating = False
        full_admin = False
        public = (method == "GET" and path in {"/healthz", "/login", "/static/login.js"}) or (method == "POST" and path == "/api/auth/login")
        async def secure_send(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers.extend([(b"cache-control", b"no-store"), (b"x-content-type-options", b"nosniff"),
                                (b"x-frame-options", b"DENY"), (b"referrer-policy", b"no-referrer"),
                                (b"permissions-policy", b"camera=(self), microphone=(self), geolocation=()" if full_admin else
                                 b"camera=(), microphone=(self), geolocation=()" if operating else b"camera=(), microphone=(), geolocation=()"),
                                (b"content-security-policy", self.csp)])
                if self.settings.public:
                    headers.append((b"strict-transport-security", b"max-age=31536000"))
                message = {**message, "headers": headers}
            await send(message)
        async def reject(code, error):
            await JSONResponse({"error": error}, code)(scope, receive, secure_send)

        host = request.headers.get("host", "").lower()
        local_hosts = {"127.0.0.1:8000", "localhost:8000", "[::1]:8000"}
        if (self.settings.public and method == "GET" and path in {"/", "/login", "/admin"} and host in local_hosts
                and request.client and request.client.host in {"127.0.0.1", "::1"}):
            from starlette.responses import RedirectResponse
            return await RedirectResponse(self.settings.origin + path, 303)(scope, receive, secure_send)
        if path != "/healthz" and host != urlsplit(self.settings.origin).netloc.lower():
            return await reject(400, "访问域名不匹配")
        if public and not self.access.rate.allow(("public", request.client.host if request.client else "unknown"), 180):
            return await reject(429, "请求过于频繁")
        user = None if public else self.access.store.session(request.cookies.get(self.settings.cookie_name), touch=True)
        if not public and not user:
            if method == "GET" and path in {"/", "/admin"}:
                from starlette.responses import RedirectResponse
                return await RedirectResponse("/login", 303)(scope, receive, secure_send)
            return await reject(401, "请先登录")
        if user:
            scope["access_user"] = user
            operating = self.access.can_operate(user)
            full_admin = self.access.is_admin(user)
            if (path.startswith("/api/admin/") or path == "/admin") and user["role"] != "admin":
                return await reject(403, "需要管理员权限")
            if not path.startswith(("/api/auth/", "/api/admin/", "/admin", "/static/", "/api/files/", "/api/reports")) and not self.access.device_allowed(user):
                return await reject(403, "没有此设备的查看权限")
            if not self.access.rate.allow(("http", user["username"]), 600 if full_admin else 120):
                return await reject(429, "请求过于频繁")
        if method not in {"GET", "HEAD"}:
            if request.headers.get("origin") != self.settings.origin:
                return await reject(403, "请求来源不匹配")
            if user and not hmac.compare_digest(request.headers.get("x-csrf-token", "").encode(), user["csrf"].encode()):
                return await reject(403, "请求验证失效，请刷新页面")
        allowed_get = path in {"/", "/admin", "/api/auth/me", "/api/camera/snapshot", "/api/camera/config", "/api/camera/ptz", "/api/map/floors", "/api/report/latest.pdf", "/api/reports", "/api/admin/users", "/api/admin/audit", "/static/security.js", "/static/admin.js", "/static/megaphone-audio.js", "/static/app.js", "/static/pcm-recorder.js", "/static/megaphone.js", "/static/megaphone-extra.js", "/static/megaphone-advanced.js", "/static/workspace.js", "/static/workspace.css", "/api/megaphone/status"} or bool(re.fullmatch(r"/api/(?:files/[^/]+|reports/[^/]+(?:/pdf)?|map/[^/]+/image)", path))
        allowed_write = (method == "POST" and path in {"/api/auth/logout", "/api/admin/users"}) or (method == "PATCH" and bool(re.fullmatch(r"/api/admin/users/[^/]+", path)))
        acoustic_read_paths = {
            "/api/acoustic-camera/connection", "/api/acoustic-camera/catalog", "/api/acoustic-camera/overview",
            "/static/acoustic-camera.js", "/static/acoustic-camera.css",
        }
        acoustic_queries = {
            "/api/acoustic-camera/rtc", "/api/acoustic-camera/run/device-sysInfo",
            "/api/acoustic-camera/run/image-imrData", "/api/acoustic-camera/run/alarm-records",
            "/api/acoustic-camera/run/alarm-record", "/api/acoustic-camera/run/alarm-statistics",
        }
        gas_read_paths = {
            "/api/gas-monitor/status", "/api/gas-monitor/history", "/api/gas-monitor/alarms",
            "/api/gas-monitor/export.csv", "/static/gas-monitor.js", "/static/gas-monitor.css",
        }
        allowed_get = allowed_get or path in acoustic_read_paths or path in gas_read_paths or path in {
            "/static/nav_preflight.js", "/static/nav_confirm.css",
        }
        allowed_write = allowed_write or (method == "POST" and path in acoustic_queries)
        local_body_limits = {"/api/recognize": 2 * 1024 * 1024,
                             "/api/water/detect": 8 * 1024 * 1024}
        if full_admin:
            local_body_limits["/api/camera/upload"] = 5 * 1024 * 1024
            local_body_limits["/api/megaphone/files/upload"] = 10 * 1024 * 1024
        local_operation = operating and method == "POST" and path in local_body_limits
        allowed_write = allowed_write or local_operation
        if full_admin:
            allowed_get = True
            allowed_write = method in {"POST", "PUT", "PATCH", "DELETE"}
        if not public and not ((method in {"GET", "HEAD"} and allowed_get) or allowed_write):
            self.access.store.audit(user["username"], "request_denied", path, "read_only")
            return await reject(404 if path.startswith(("/outputs", "/static", "/docs", "/openapi")) else 403, "当前查看模式不提供此操作")
        # Authenticated, allowed page assets load in parallel during navigation.
        # They must not consume the four slots reserved for device/API requests.
        if method in {"GET", "HEAD"} and path.startswith("/static/"):
            return await self.app(scope, receive, secure_send)
        key = user["username"] if user else "anonymous"
        if self.access.inflight.get(key, 0) >= 4 or sum(self.access.inflight.values()) >= 32:
            return await reject(429, "当前请求较多，请稍后再试")
        self.access.inflight[key] = self.access.inflight.get(key, 0) + 1
        try:
            if full_admin and method == "POST" and path == "/api/acoustic-camera/firmware":
                # This endpoint enforces its own stream size and timeout while spooling to disk.
                return await self.app(scope, receive, secure_send)
            if method not in {"GET", "HEAD"}:
                body = bytearray()
                try:
                    async def collect_body():
                        while True:
                            message = await receive()
                            if message["type"] == "http.disconnect":
                                raise ConnectionError()
                            body.extend(message.get("body", b""))
                            if len(body) > (local_body_limits[path] if local_operation else 16384):
                                raise OverflowError()
                            if not message.get("more_body"):
                                break
                    await asyncio.wait_for(collect_body(), timeout=30 if path == "/api/megaphone/files/upload" else 10)
                except ConnectionError:
                    return
                except OverflowError:
                    return await reject(413, "请求内容超过大小限制")
                except asyncio.TimeoutError:
                    return await reject(408, "请求读取超时")
                if not local_operation:
                    try:
                        data = json.loads(body)
                        if not isinstance(data, dict):
                            raise ValueError()
                    except (ValueError, UnicodeError):
                        return await reject(400, "请求需要是 JSON 对象")
                original_receive, delivered = receive, False
                async def buffered_receive():
                    nonlocal delivered
                    if delivered:
                        # Subsequent is_disconnected() calls must see the real ASGI channel.
                        return await original_receive()
                    delivered = True
                    return {"type": "http.request", "body": bytes(body), "more_body": False}
                receive = buffered_receive
                control_path = path in {"/api/robot/teleop", "/api/robot/initialpose", "/api/nav/point", "/api/nav/cancel", "/api/camera/ptz"}
                dry_run = False if path == "/api/camera/ptz" else data.get("dryRun", data.get("dry_run", True)) if control_path else True
                if isinstance(dry_run, str):
                    dry_run = dry_run.strip().lower()
                if self.settings.public and method == "POST" and control_path and dry_run in (False, 0, "false", "0", "no", "n", "off"):
                    request_id = request.headers.get("x-request-id", "")
                    client_id = request.headers.get("x-control-client", "")
                    if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", request_id) or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", client_id):
                        return await reject(400, "请刷新页面，获取新的控制请求编号")
                    async def execute_once():
                        messages, length = [], 0
                        async def collect(message):
                            nonlocal length
                            length += len(message.get("body", b""))
                            if length > 256 * 1024:
                                raise RuntimeError("control response too large")
                            messages.append(message)
                        # Endpoint reservations reject competing actions immediately.
                        # Do not put stop behind a long navigation/status request.
                        await self.app(scope, receive, collect)
                        status = next((m["status"] for m in messages if m["type"] == "http.response.start"), 500)
                        self.access.store.audit(user["username"], "control_request", path, f"http_{status}")
                        return messages
                    try:
                        messages = await self.access.replays.run(
                            (user["username"], digest(request.cookies.get(self.settings.cookie_name, "")), request_id),
                            path.encode() + b"\0" + bytes(body), execute_once)
                    except ControlError as exc:
                        return await reject(exc.status, str(exc))
                    for message in messages:
                        await secure_send(message)
                    return
            await self.app(scope, receive, secure_send)
        finally:
            self.access.inflight[key] -= 1
            if not self.access.inflight[key]:
                del self.access.inflight[key]

    async def websocket(self, scope, receive, send):
        from starlette.requests import HTTPConnection
        request = HTTPConnection(scope)
        token = request.cookies.get(self.settings.cookie_name)
        user = self.access.store.session(token)
        if not user:
            return await send({"type": "websocket.close", "code": 4401})
        allowed_paths = {"/ws", "/ws/camera", "/ws/robot"} if self.settings.public else {"/ws"}
        allowed_paths.add("/ws/acoustic-camera")
        if self.access.can_operate(user):
            allowed_paths.add("/ws/recognize")
        if self.access.is_admin(user):
            allowed_paths.update({"/ws/camera", "/ws/robot", "/ws/megaphone"})
        if (request.headers.get("origin") != self.settings.origin or not self.access.device_allowed(user)
                or scope["path"] not in allowed_paths):
            return await send({"type": "websocket.close", "code": 4403})
        name = user["username"]
        limit = 7 if scope["path"] == "/ws/acoustic-camera" else 6 if self.access.is_admin(user) else 4
        if self.access.connections.get(name, 0) >= limit or sum(self.access.connections.values()) >= 32:
            return await send({"type": "websocket.close", "code": 4429})
        self.access.connections[name] = self.access.connections.get(name, 0) + 1
        closed = False
        voice_started, voice_bytes = False, 0
        opened_at = time.monotonic()
        camera_preview = scope["path"] == "/ws/camera" and b"format=jpeg" in scope.get("query_string", b"").split(b"&")
        async def checked_send(message):
            nonlocal closed
            if not closed:
                if message["type"] == "websocket.close":
                    closed = True
                await send(message)

        async def checked_receive():
            nonlocal voice_started, voice_bytes
            while True:
                message = await receive()
                if message["type"] != "websocket.receive":
                    return message
                if camera_preview and message.get("text") == '{"type":"camera_frame_ready"}':
                    # Read-only credit for the existing stream. watch_session continues to enforce the session.
                    return message
                fresh = self.access.store.session(token, touch=True)
                if not fresh or not self.access.device_allowed(fresh):
                    await checked_send({"type": "websocket.close", "code": 4401})
                    return {"type": "websocket.disconnect", "code": 4401}
                text = message.get("text", "")
                binary = message.get("bytes")
                if scope["path"] == "/ws/acoustic-camera":
                    if text == '{"type":"ping"}':
                        continue
                    await checked_send({"type": "websocket.close", "code": 4403})
                    return {"type": "websocket.disconnect", "code": 4403}
                if len(binary if binary is not None else text.encode()) > 8192:
                    await checked_send({"type": "websocket.close", "code": 1009})
                    return {"type": "websocket.disconnect", "code": 1009}
                if binary is not None:
                    if scope["path"] == "/ws/megaphone" and self.access.is_admin(fresh):
                        if not self.access.rate.allow(("megaphone_audio", name), 1200):
                            await checked_send({"type":"websocket.close","code":4429})
                            return {"type":"websocket.disconnect","code":4429}
                        return message
                    voice_bytes += len(binary)
                    if (scope["path"] != "/ws/recognize" or not voice_started
                            or not self.access.can_operate(fresh) or voice_bytes > 2 * 1024 * 1024
                            or not self.access.rate.allow(("voice", name), 1200)):
                        await checked_send({"type": "websocket.close", "code": 4403})
                        return {"type": "websocket.disconnect", "code": 4403}
                    return message
                if not self.access.rate.allow(("ws", name), 120):
                    await checked_send({"type": "websocket.close", "code": 4429})
                    return {"type": "websocket.disconnect", "code": 4429}
                try:
                    data = json.loads(text)
                    if not isinstance(data, dict):
                        raise ValueError()
                except (ValueError, UnicodeError):
                    await checked_send({"type": "websocket.close", "code": 4400})
                    return {"type": "websocket.disconnect", "code": 4400}
                if scope["path"] == "/ws/megaphone" and self.access.is_admin(fresh):
                    return message
                if scope["path"] == "/ws" and data.get("type") == "ping":
                    return message
                if self.access.can_operate(fresh):
                    if scope["path"] == "/ws" and data.get("type") in {"task", "stop"}:
                        if data["type"] == "task" and (not isinstance(data.get("text"), str) or len(data["text"]) > 4096):
                            await checked_send({"type": "websocket.close", "code": 4400})
                            return {"type": "websocket.disconnect", "code": 4400}
                        if self.settings.public and data["type"] == "task":
                            nonce = data.get("request_id", "")
                            if not isinstance(nonce, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", nonce):
                                await checked_send({"type":"websocket.send", "text":json.dumps({"type":"error", "message":"请刷新页面后重新提交任务"},ensure_ascii=False)})
                                continue
                            now = time.monotonic()
                            for old, stamp in list(self.access.task_nonces.items()):
                                if now - stamp > 60: del self.access.task_nonces[old]
                            key = (name, digest(token), nonce)
                            if key in self.access.task_nonces or len(self.access.task_nonces) >= 4096:
                                await checked_send({"type":"websocket.send", "text":json.dumps({"type":"error", "message":"重复任务已忽略，请等待当前任务结果"},ensure_ascii=False)})
                                continue
                            self.access.task_nonces[key] = now
                        self.access.store.audit(name, data["type"], self.settings.device)
                        return message
                    if scope["path"] == "/ws/recognize" and data.get("type") in {"start", "finish"}:
                        if data["type"] == "start" and voice_started:
                            await checked_send({"type": "websocket.close", "code": 4400})
                            return {"type": "websocket.disconnect", "code": 4400}
                        voice_started = True
                        self.access.store.audit(name, "voice_" + data["type"], self.settings.device)
                        return message
                self.access.store.audit(name, "ws_operation_denied", scope["path"], "read_only")
                await checked_send({"type": "websocket.send", "text": json.dumps({"type": "error", "message": "当前查看模式未开放任务和控制"}, ensure_ascii=False)})

        async def watch_session():
            while True:
                await asyncio.sleep(2)
                fresh = self.access.store.session(token)
                if not fresh or not self.access.device_allowed(fresh):
                    await checked_send({"type": "websocket.close", "code": 4401})
                    return
                if scope["path"] == "/ws/recognize" and (not self.access.can_operate(fresh) or time.monotonic() - opened_at > 45):
                    await checked_send({"type": "websocket.close", "code": 4403})
                    return

        app_task = asyncio.create_task(self.app(scope, checked_receive, checked_send))
        watch_task = asyncio.create_task(watch_session())
        self.access.store.audit(name, "ws_open", scope["path"])
        try:
            done, _ = await asyncio.wait({app_task, watch_task}, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in (app_task, watch_task):
                task.cancel()
            await asyncio.gather(app_task, watch_task, return_exceptions=True)
            self.access.connections[name] -= 1
            if not self.access.connections[name]:
                del self.access.connections[name]
            self.access.store.audit(name, "ws_close", scope["path"])
