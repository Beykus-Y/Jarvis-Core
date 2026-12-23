from types import SimpleNamespace

import httpx2
import pytest
from starlette.applications import Starlette
from starlette.routing import Route

from jarvis_core.auth import hash_password
from jarvis_core.config import Settings
from jarvis_core.panel.web import COOKIE, OwnerPanel


class FakeTelegram:
    async def status(self):
        return {"available": True}

    async def set_enabled(self, enabled):
        self.enabled = enabled
        return {"enabled": enabled}

    async def list_drafts(self, chat_id):
        return [{"id": "draft-a", "status": "pending"}] if chat_id == 1 else []

    async def approve_draft(self, draft_id):
        self.approved = draft_id
        return {"status": "sent"}

    def __getattr__(self, _):
        async def unknown(*args):
            raise AssertionError("Unexpected Telegram call")

        return unknown


@pytest.mark.asyncio
async def test_panel_owner_login_csrf_and_maintenance(tmp_path):
    runtime = SimpleNamespace(
        settings=Settings(data_dir=tmp_path, auth_mode="oauth", oauth_password_hash=hash_password("correct")),
        maintenance=SimpleNamespace(status=lambda: {"mode": "normal"}),
        agents=SimpleNamespace(),
    )
    telegram = FakeTelegram()
    panel = OwnerPanel(runtime, telegram=telegram)
    app = Starlette(routes=[Route("/panel/api/{endpoint:path}", panel.api, methods=["GET", "POST"])])
    origin = runtime.settings.public_origin
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=origin) as client:
        assert (await client.get("/panel/api/telegram/status")).status_code == 401
        assert (await client.post("/panel/api/login", json={"password": "correct"})).status_code == 403
        r = await client.post("/panel/api/login", json={"password": "correct"}, headers={"Origin": origin})
        assert r.status_code == 200 and COOKIE in client.cookies
        csrf = r.json()["csrf"]
        assert "HttpOnly" in r.headers["set-cookie"] and "SameSite=strict" in r.headers["set-cookie"]
        assert (await client.post("/panel/api/logout", headers={"Origin": origin})).status_code == 403
        assert (await client.get("/panel/api/telegram/status")).json()["available"] is True
        headers = {"Origin": origin, "X-CSRF-Token": csrf}
        assert (await client.post("/panel/api/telegram/enabled", json={"enabled": True}, headers=headers)).json() == {
            "enabled": True
        }
        runtime.maintenance.status = lambda: {"mode": "draining"}
        assert (
            await client.post("/panel/api/telegram/enabled", json={"enabled": True}, headers=headers)
        ).status_code == 503
        assert (await client.post("/panel/api/telegram/enabled", json={"enabled": False}, headers=headers)).is_success
        assert telegram.enabled is False
        runtime.maintenance.status = lambda: {"mode": "normal"}
        wrong = await client.post(
            "/panel/api/telegram/approve", json={"chat_id": 2, "draft_id": "draft-a"}, headers=headers
        )
        assert wrong.status_code == 400
        correct = await client.post(
            "/panel/api/telegram/approve", json={"chat_id": 1, "draft_id": "draft-a"}, headers=headers
        )
        assert correct.json() == {"status": "sent"} and telegram.approved == "draft-a"
        r = await client.post("/panel/api/logout", headers={"Origin": origin, "X-CSRF-Token": csrf})
        assert r.is_success
        assert (await client.get("/panel/api/session")).status_code == 401


@pytest.mark.asyncio
async def test_auth_none_has_no_panel(tmp_path):
    runtime = SimpleNamespace(settings=Settings(data_dir=tmp_path))
    panel = OwnerPanel(runtime)
    app = Starlette(routes=[Route("/panel/api/{endpoint:path}", panel.api)])
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url=runtime.settings.public_origin
    ) as client:
        assert (await client.get("/panel/api/session")).status_code == 404


@pytest.mark.asyncio
async def test_registered_app_panel_routes(tmp_path):
    from jarvis_core.app import create_application

    settings = Settings(data_dir=tmp_path, auth_mode="oauth", oauth_password_hash=hash_password("correct"))
    application = create_application(settings)
    await application.start()
    try:
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=application.app), base_url=settings.public_origin
        ) as client:
            page = await client.get("/panel/")
            assert page.status_code == 200 and "Панель владельца" in page.text
            assert (await client.get("/panel/app.js")).status_code == 200
            assert (await client.get("/panel/api/dashboard")).status_code == 401
            login = await client.post(
                "/panel/api/login", headers={"Origin": settings.public_origin}, json={"password": "correct"}
            )
            assert login.status_code == 200
            assert (await client.get("/panel/api/telegram/status")).json()["available"] is False
    finally:
        await application.stop()


def test_persistent_project_profiles_and_memory(tmp_path):
    from jarvis_core.secrets import SecretBox

    secret_box = SecretBox(tmp_path / "key")
    secret_box.load()
    runtime = SimpleNamespace(
        settings=Settings(data_dir=tmp_path, auth_mode="oauth", oauth_password_hash=hash_password("correct")),
        agents=SimpleNamespace(limits=lambda: {"projects": ["test-project"]}),
        secret_box=secret_box,
    )
    panel = OwnerPanel(runtime)
    profile = {
        "name": "first",
        "executor": "opencode",
        "model": runtime.settings.opencode_allowed_models[0],
        "prompt": "work",
        "timeout_seconds": 60,
        "default_project": "test-project",
        "memory_access": "both",
    }
    saved = panel._profiles("save", profile)[0]
    panel._memory("global", "set", {"key": "global", "value": "global-example"})
    panel._memory("profile:first", "set", {"key": "specific", "value": "profile-example"})
    panel._profiles("save", {**profile, "name": "second", "memory_access": "profile"})
    panel._memory("profile:second", "set", {"key": "private", "value": "second-example"})
    assert panel._task_prompt(saved, False) == "work"
    prompt = panel._task_prompt(saved, True)
    assert "global-example" in prompt and "profile-example" in prompt and "second-example" not in prompt
    assert b"profile-example" not in (tmp_path / "panel-audit.sqlite3").read_bytes()
    reopened = OwnerPanel(runtime)
    assert reopened._profiles()[0]["default_project"] == "test-project"
    assert reopened._memory("profile:first")[0]["value"] == "profile-example"
    reopened._profiles("delete", {"name": "first"})
    reopened._profiles("save", profile)
    assert reopened._memory("profile:first") == []
