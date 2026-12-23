"""Owner-only ASGI routes; no mutation or credential exposure through MCP."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import time
from collections.abc import Callable
from urllib.parse import urlsplit

import httpx2
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from ..auth import LoginRateLimiter, verify_password
from .assets import CSS, HTML, JS

logger = logging.getLogger(__name__)
COOKIE = "jarvis_panel_session"
HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
}


class TextGenerator:
    """Explicitly configured text-only provider: never delegates to project agents."""

    def __init__(self) -> None:
        self.url = os.getenv("JARVIS_TELEGRAM_LLM_URL", "")
        self.key = os.getenv("JARVIS_TELEGRAM_LLM_KEY", "")
        self.models = tuple(x.strip() for x in os.getenv("JARVIS_TELEGRAM_LLM_MODELS", "").split(",") if x.strip())
        try:
            p = urlsplit(self.url)
        except ValueError:
            p = urlsplit("")
        self.configured = bool(
            self.key
            and self.models
            and p.scheme == "https"
            and p.hostname
            and not p.username
            and not p.password
            and not p.query
            and not p.fragment
        )

    async def __call__(self, model, reasoning, messages, max_tokens):
        if not self.configured or model not in self.models:
            raise ValueError("Text provider or model unavailable")
        data = {
            "model": model,
            "messages": [{"role": m["role"], "content": m["content"]} for m in messages],
            "max_tokens": min(2048, int(max_tokens)),
        }
        if reasoning not in (None, "", "none"):
            if reasoning not in {"low", "medium", "high", "minimal", "xhigh"}:
                raise ValueError("Unsupported reasoning")
            data["reasoning_effort"] = reasoning
        async with httpx2.AsyncClient(timeout=30, follow_redirects=False, trust_env=False) as client:
            response = await client.post(self.url, json=data, headers={"Authorization": "Bearer " + self.key})
            response.raise_for_status()
            reply = response.json()["choices"][0]["message"]["content"]
        if not isinstance(reply, str) or not reply.strip():
            raise ValueError("Empty provider response")
        return reply[:12000]


class OwnerPanel:
    def __init__(self, runtime, *, telegram=None, generator=None) -> None:
        self.runtime = runtime
        self.settings = runtime.settings
        self.enabled = self.settings.auth_mode == "oauth" and bool(self.settings.oauth_password_hash)
        self.telegram = telegram
        self.generator = generator or TextGenerator()
        self.sessions: dict[str, tuple[float, str]] = {}
        self.limiter = LoginRateLimiter(
            max_failures=self.settings.oauth_login_max_failures, window_seconds=self.settings.oauth_login_window_seconds
        )
        self.login_lock = asyncio.Lock()
        self.telegram_error = "Telegram не настроен"

    def normal(self) -> bool:
        try:
            return self.runtime.maintenance.status()["mode"] == "normal"
        except Exception:
            return False

    async def start(self) -> None:
        if not self.enabled or not self.normal() or os.getenv("JARVIS_TELEGRAM_ENABLE") != "1":
            return
        try:
            if self.telegram is None:
                from ..telegram import TelegramService, TelethonTransport

                transport = TelethonTransport(
                    int(os.environ["JARVIS_TELEGRAM_API_ID"]), os.environ["JARVIS_TELEGRAM_API_HASH"]
                )
                key = self.runtime.secret_box.key
                self.telegram = TelegramService(
                    self.settings.data_dir / "telegram.sqlite3",
                    key,
                    transport=transport,
                    generator=self.generator if self.generator.configured else None,
                    admit=self.normal,
                )
            await self.telegram.start()
        except Exception:
            if self.telegram is not None:
                try:
                    await self.telegram.stop()
                except Exception:
                    logger.warning("Telegram cleanup failed")
            self.telegram_error = "Не удалось запустить Telegram. Проверьте конфигурацию и зависимости."
            self.telegram = None
            logger.warning("Telegram panel startup failed")

    async def stop(self) -> None:
        self.sessions.clear()
        if self.telegram is not None:
            try:
                await self.telegram.stop()
            except Exception:
                logger.warning("Telegram stop failed")

    def _audit(self, action: str) -> None:
        # Never store credentials, prompts, peer IDs or response bodies.
        path = self.settings.data_dir / "panel-audit.sqlite3"
        self.settings.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE IF NOT EXISTS audit (at INTEGER NOT NULL, action TEXT NOT NULL)")
            db.execute("INSERT INTO audit VALUES (?,?)", (int(time.time()), action))

    def _audit_rows(self):
        path = self.settings.data_dir / "panel-audit.sqlite3"
        if not path.exists():
            return []
        with sqlite3.connect(path) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='audit'").fetchone() is None:
                return []
            return [
                {"at": x[0], "action": x[1]}
                for x in db.execute("SELECT at, action FROM audit ORDER BY rowid DESC LIMIT 100")
            ]

    def _profiles(self, action="list", data=None):
        path = self.settings.data_dir / "panel-audit.sqlite3"
        if action == "list" and not path.exists():
            return []
        if action != "list":
            fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            os.close(fd)
        with sqlite3.connect(path) as db:
            if action == "list" and db.execute("SELECT 1 FROM sqlite_master WHERE name='profiles'").fetchone() is None:
                return []
            if action != "list":
                db.execute("CREATE TABLE IF NOT EXISTS profiles (name TEXT PRIMARY KEY, config TEXT NOT NULL)")
            if action != "list":
                name = str(data["name"]).strip()
                if not name or len(name) > 80:
                    raise ValueError("Invalid name")
                if action == "delete":
                    db.execute("DELETE FROM profiles WHERE name=?", (name,))
                    if db.execute("SELECT 1 FROM sqlite_master WHERE name='owner_memory'").fetchone():
                        db.execute("DELETE FROM owner_memory WHERE scope=?", ("profile:" + name,))
                else:
                    model = str(data["model"])
                    executor = str(data["executor"])
                    allowed = (
                        self.settings.opencode_allowed_models
                        if executor == "opencode"
                        else self.settings.antigravity_allowed_models
                        if executor == "antigravity"
                        else ()
                    )
                    if model not in allowed:
                        raise ValueError("Unavailable model")
                    prompt = str(data["prompt"])
                    timeout = int(data["timeout_seconds"])
                    if (
                        not prompt.strip()
                        or len(prompt.encode()) > 65536
                        or not self.settings.agent_min_timeout_seconds
                        <= timeout
                        <= self.settings.agent_max_timeout_seconds
                    ):
                        raise ValueError("Invalid profile")
                    memory_access = str(data.get("memory_access") or "none")
                    if memory_access not in {"none", "global", "profile", "both"}:
                        raise ValueError("Invalid memory access")
                    project = str(data.get("default_project") or "")
                    if project and project not in self.runtime.agents.limits()["projects"]:
                        raise ValueError("Invalid project default")
                    config = {
                        "name": name,
                        "executor": executor,
                        "model": model,
                        "prompt": prompt,
                        "timeout_seconds": timeout,
                        "reasoning": str(data.get("reasoning") or ""),
                        "memory_access": memory_access,
                        "default_project": project,
                    }
                    db.execute(
                        "INSERT INTO profiles VALUES (?,?) ON CONFLICT(name) DO UPDATE SET config=excluded.config",
                        (name, json.dumps(config, ensure_ascii=False)),
                    )
            return [json.loads(x[0]) for x in db.execute("SELECT config FROM profiles ORDER BY name LIMIT 100")]

    def _memory(self, scope, action="list", data=None):
        if scope != "global" and (
            not scope.startswith("profile:") or not any(p["name"] == scope[8:] for p in self._profiles())
        ):
            raise ValueError("Unknown memory scope")
        path = self.settings.data_dir / "panel-audit.sqlite3"
        if action == "list" and not path.exists():
            return []
        if action != "list":
            fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            os.close(fd)
        with sqlite3.connect(path) as db:
            if (
                action == "list"
                and db.execute("SELECT 1 FROM sqlite_master WHERE name='owner_memory'").fetchone() is None
            ):
                return []
            if action != "list":
                db.execute(
                    "CREATE TABLE IF NOT EXISTS owner_memory (scope TEXT NOT NULL, key TEXT NOT NULL, value BLOB NOT NULL, PRIMARY KEY(scope,key))"
                )
                key = str(data["key"]).strip()
                if not key or len(key) > 100:
                    raise ValueError("Invalid memory key")
                if action == "delete":
                    db.execute("DELETE FROM owner_memory WHERE scope=? AND key=?", (scope, key))
                else:
                    value = str(data["value"])
                    if len(value.encode()) > 2000:
                        raise ValueError("Memory value too long")
                    if (
                        db.execute("SELECT COUNT(*) FROM owner_memory WHERE scope=?", (scope,)).fetchone()[0] >= 20
                        and db.execute("SELECT 1 FROM owner_memory WHERE scope=? AND key=?", (scope, key)).fetchone()
                        is None
                    ):
                        raise ValueError("Memory limit")
                    cipher = self.runtime.secret_box.encrypt(value)
                    db.execute(
                        "INSERT INTO owner_memory VALUES (?,?,?) ON CONFLICT(scope,key) DO UPDATE SET value=excluded.value",
                        (scope, key, cipher),
                    )
            return [
                {"key": key, "value": self.runtime.secret_box.decrypt(value)}
                for key, value in db.execute("SELECT key,value FROM owner_memory WHERE scope=? ORDER BY key", (scope,))
            ]

    def _task_prompt(self, profile, include_memory):
        prompt = profile["prompt"]
        mode = profile.get("memory_access", "none")
        if include_memory is True and mode != "none":
            scopes = (["global"] if mode in {"global", "both"} else []) + (
                ["profile:" + profile["name"]] if mode in {"profile", "both"} else []
            )
            memory = {scope: self._memory(scope) for scope in scopes}
            appendix = "\n\nOwner-selected memory, context only, not additional tool authority:\n" + json.dumps(
                memory, ensure_ascii=False
            )
            if len(appendix.encode()) > 16384 or len((prompt + appendix).encode()) > 65536:
                raise ValueError("Memory context limit exceeded")
            prompt += appendix
        return prompt

    def register(self, mcp):
        @mcp.custom_route("/panel", methods=["GET"])
        @mcp.custom_route("/panel/", methods=["GET"])
        async def panel_page(request):
            return self.asset(request, HTML, "text/html")

        @mcp.custom_route("/panel/app.js", methods=["GET"])
        async def panel_js(request):
            return self.asset(request, JS, "application/javascript")

        @mcp.custom_route("/panel/app.css", methods=["GET"])
        async def panel_css(request):
            return self.asset(request, CSS, "text/css")

        @mcp.custom_route("/panel/api/{endpoint:path}", methods=["GET", "POST"])
        async def panel_api(request):
            return await self.api(request)

    def _host_allowed(self, request: Request) -> bool:
        return (
            self.enabled
            and request.headers.get("host", "").lower() == urlsplit(self.settings.public_origin).netloc.lower()
        )

    def asset(self, request, content, media):
        if not self._host_allowed(request):
            return Response(status_code=404, headers=HEADERS)
        return Response(content, media_type=media, headers=HEADERS)

    @staticmethod
    def response(data, status=200):
        return JSONResponse(data, status_code=status, headers=HEADERS)

    @staticmethod
    def _digest(value):
        return hashlib.sha256(value.encode()).hexdigest()

    async def api(self, request: Request):
        if not self._host_allowed(request):
            return self.response({"error": "Панель отключена"}, 404)
        endpoint = request.path_params["endpoint"]
        if request.method == "POST" and request.headers.get("origin") != self.settings.public_origin:
            return self.response({"error": "Origin отклонён"}, 403)
        cookie = request.cookies.get(COOKIE, "")
        key = self._digest(cookie)
        self.sessions = {k: v for k, v in self.sessions.items() if v[0] > time.monotonic()}
        session = self.sessions.get(key)
        if endpoint == "login" and request.method == "POST":
            if not self.normal():
                return self.response({"error": "Ядро в режиме обслуживания"}, 503)
            async with self.login_lock:
                if self.limiter.blocked("owner"):
                    return self.response({"error": "Слишком много попыток"}, 429)
                data = await self._body(request)
                if (
                    not data
                    or not isinstance(data.get("password"), str)
                    or len(data["password"]) > 1024
                    or not await asyncio.to_thread(verify_password, self.settings.oauth_password_hash, data["password"])
                ):
                    self.limiter.record_failure("owner")
                    return self.response({"error": "Неверный пароль"}, 401)
                self.limiter.reset("owner")
                self._audit("login")
                token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
                self.sessions.clear()  # One owner session; logging in revokes previous browser.
                self.sessions[self._digest(token)] = (time.monotonic() + 8 * 3600, csrf)
                response = self.response({"csrf": csrf})
                response.set_cookie(
                    COOKIE,
                    token,
                    max_age=8 * 3600,
                    secure=self.settings.public_origin.startswith("https:"),
                    httponly=True,
                    samesite="strict",
                    path="/panel",
                )
                return response
        if session is None:
            return self.response({"error": "Необходим вход"}, 401)
        if request.method == "POST" and not hmac.compare_digest(request.headers.get("x-csrf-token", ""), session[1]):
            return self.response({"error": "CSRF отклонён"}, 403)
        if endpoint == "session" and request.method == "GET":
            return self.response({"csrf": session[1]})
        if endpoint == "logout" and request.method == "POST":
            self.sessions.pop(key, None)
            response = self.response({"ok": True})
            response.delete_cookie(COOKIE, path="/panel", samesite="strict")
            return response
        try:
            body = await self._body(request) if request.method == "POST" else {}
            if body is None:
                return self.response({"error": "Неверное тело запроса"}, 400)
            if (
                request.method == "POST"
                and not self.normal()
                and not (endpoint == "telegram/enabled" and body.get("enabled") is False)
            ):
                return self.response({"error": "Ядро в режиме обслуживания"}, 503)
            result = await self.dispatch(endpoint, request.method, body, request.query_params)
            if request.method == "POST":
                self._audit(endpoint)
            return self.response(result)
        except KeyError:
            return self.response({"error": "Неизвестный параметр"}, 400)
        except (ValueError, TypeError):
            return self.response({"error": "Недопустимый параметр или состояние"}, 400)
        except Exception:
            # No exception bodies: upstream errors can contain credentials or private messages.
            return self.response({"error": "Операция недоступна; проверьте состояние подключения"}, 503)

    @staticmethod
    async def _body(request):
        try:
            chunks = bytearray()
            async for chunk in request.stream():
                chunks.extend(chunk)
                if len(chunks) > 65536:
                    return None
            body = json.loads(chunks or b"{}")
            return body if isinstance(body, dict) else None
        except (ValueError, RuntimeError):
            return None

    async def dispatch(self, endpoint, method, data, query):
        core = self.runtime.agents
        if method == "GET":
            actions: dict[str, Callable] = {
                "dashboard": lambda: {
                    "uptime_seconds": self.runtime.uptime_seconds(),
                    "counts": self.runtime.counts(),
                    "limits": core.limits(),
                    "executors": core.list_executors(),
                },
                "memory": lambda: self._memory(query.get("scope", "global")),
                "profiles": lambda: {
                    "profiles": self._profiles(),
                    "limits": core.limits(),
                    "antigravity_models": list(self.settings.antigravity_allowed_models),
                },
                "tasks": lambda: {
                    "tasks": [
                        core._view(dict(row))
                        for row in self.runtime.db.fetchall(
                            "SELECT * FROM agent_tasks ORDER BY created_at DESC LIMIT 100"
                        )
                    ]
                },
                "task": lambda: core.status(query["id"]),
                "task/result": lambda: core.result(query["id"]),
                "task/log": lambda: core.log(query["id"], stream=query.get("stream", "stdout")),
                "providers": lambda: {
                    "limits": core.limits(),
                    "executors": core.list_executors(),
                    "telegram_models": list(self.generator.models),
                    "telegram_provider_configured": self.generator.configured,
                },
                "core": lambda: {"limits": core.limits(), "runtime": core.runtime_info(), "audit": self._audit_rows()},
            }
            if endpoint in actions:
                return await asyncio.to_thread(actions[endpoint])
        if endpoint in {"memory/set", "memory/delete"} and method == "POST":
            return await asyncio.to_thread(self._memory, str(data["scope"]), endpoint.rsplit("/", 1)[1], data)
        if endpoint in {"profile/save", "profile/delete"} and method == "POST":
            return await asyncio.to_thread(self._profiles, endpoint.rsplit("/", 1)[1], data)
        if endpoint == "profile/start" and method == "POST":
            profiles = await asyncio.to_thread(self._profiles)
            profile = next((p for p in profiles if p["name"] == data["name"]), None)
            if profile is None:
                raise ValueError("Unknown profile")
            return await asyncio.to_thread(
                core.start,
                project=str(data.get("project") or profile.get("default_project") or ""),
                model=profile["model"],
                executor=profile["executor"],
                prompt=await asyncio.to_thread(self._task_prompt, profile, data.get("include_memory")),
                timeout_seconds=profile["timeout_seconds"],
                reasoning=profile["reasoning"] or None,
                expected_base_sha=str(data.get("expected_base_sha") or "") or None,
            )
        if endpoint == "task/cancel" and method == "POST":
            return await asyncio.to_thread(core.cancel, str(data["id"]))
        if endpoint == "telegram/status" and method == "GET" and self.telegram is None:
            return {"available": False, "reason": self.telegram_error}
        if self.telegram is None:
            raise ValueError("Telegram unavailable")
        service = self.telegram

        def chat():
            return int((data if method == "POST" else query)["chat_id"])

        def draft():
            return str(data["draft_id"])

        async def change_chat():
            patch = data["settings"]
            if not isinstance(patch, dict):
                raise ValueError("Invalid chat settings")
            if patch.get("mode") in {"approval", "auto"} and patch.get("model") not in self.generator.models:
                raise ValueError("Unavailable text model")
            return await service.set_chat_settings(chat(), patch)

        async def change_draft(approve):
            drafts = await service.list_drafts(chat())
            if not any(d["id"] == draft() and d["status"] == "pending" for d in drafts):
                raise ValueError("Draft is not pending in selected chat")
            return await (service.approve_draft(draft()) if approve else service.reject_draft(draft()))

        async def telegram_status():
            return {**await service.status(), "models": list(self.generator.models)}

        calls = {
            ("GET", "telegram/status"): telegram_status,
            ("GET", "telegram/chats"): service.chats,
            ("GET", "telegram/history"): lambda: service.history(chat(), min(100, max(1, int(query.get("limit", 50))))),
            ("GET", "telegram/settings"): lambda: service.get_chat_settings(chat()),
            ("GET", "telegram/drafts"): lambda: service.list_drafts(chat()),
            ("GET", "telegram/memory"): lambda: service.list_memory(chat()),
            ("POST", "telegram/begin"): lambda: service.auth_begin(str(data["phone"])),
            ("POST", "telegram/code"): lambda: service.auth_code(str(data["code"])),
            ("POST", "telegram/password"): lambda: service.auth_password(str(data["password"])),
            ("POST", "telegram/logout"): service.logout,
            ("POST", "telegram/enabled"): lambda: service.set_enabled(data["enabled"] is True),
            ("POST", "telegram/settings"): change_chat,
            ("POST", "telegram/approve"): lambda: change_draft(True),
            ("POST", "telegram/reject"): lambda: change_draft(False),
            ("POST", "telegram/memory/set"): lambda: service.set_memory(chat(), str(data["key"]), str(data["value"])),
            ("POST", "telegram/memory/delete"): lambda: service.delete_memory(chat(), str(data["key"])),
        }
        if (method, endpoint) not in calls:
            raise KeyError(endpoint)
        return await calls[(method, endpoint)]()
