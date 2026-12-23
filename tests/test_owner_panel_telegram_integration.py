"""Exercise the complete owner HTTP -> Telegram service using a fake MTProto transport."""

from types import SimpleNamespace

import httpx2
import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from test_personal_telegram import Transport, settled

from jarvis_core.auth import hash_password
from jarvis_core.config import Settings
from jarvis_core.panel.web import OwnerPanel
from jarvis_core.telegram import TelegramService


class Generator:
    models = ("test",)
    configured = True

    def __init__(self):
        self.calls = []

    async def __call__(self, model, reasoning, messages, max_tokens):
        self.calls.append(messages)
        return "marked reply"


@pytest.mark.asyncio
async def test_owner_http_telegram_boundary(tmp_path):
    runtime = SimpleNamespace(
        settings=Settings(data_dir=tmp_path, auth_mode="oauth", oauth_password_hash=hash_password("correct")),
        maintenance=SimpleNamespace(status=lambda: {"mode": "normal"}),
        agents=SimpleNamespace(),
    )
    transport = Transport()
    generator = Generator()
    service = TelegramService(tmp_path / "telegram.sqlite3", b"p" * 32, transport, generator)
    await service.start()
    panel = OwnerPanel(runtime, telegram=service, generator=generator)
    origin = runtime.settings.public_origin
    app = Starlette(routes=[Route("/panel/api/{endpoint:path}", panel.api, methods=["GET", "POST"])])
    try:
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=origin) as client:
            assert (await client.get("/panel/api/telegram/chats")).status_code == 401
            login = await client.post("/panel/api/login", headers={"Origin": origin}, json={"password": "correct"})
            headers = {"Origin": origin, "X-CSRF-Token": login.json()["csrf"]}

            async def post(path, body):
                return await client.post("/panel/api/telegram/" + path, headers=headers, json=body)

            assert (await post("begin", {"phone": "+10000000000"})).json()["status"] == "code_required"
            assert (await post("code", {"code": "12345"})).json()["status"] == "password_required"
            assert (await post("password", {"password": "test-password"})).json()["status"] == "authorized"
            assert (await client.get("/panel/api/telegram/status")).json()["enabled"] is False
            settings = {
                "chat_id": 1,
                "settings": {"allowed": True, "mode": "approval", "delay_seconds": 0, "model": "unknown"},
            }
            assert (await post("settings", settings)).status_code == 400
            settings["settings"]["model"] = "test"
            assert (await post("settings", settings)).is_success
            assert (await post("memory/set", {"chat_id": 2, "key": "private", "value": "other chat"})).is_success
            assert (await post("enabled", {"enabled": True})).is_success
            await transport.incoming(1, 1, "hello")
            await settled(service)
            drafts = (await client.get("/panel/api/telegram/drafts?chat_id=1")).json()
            assert len(drafts) == 1 and not transport.sent and "other chat" not in str(generator.calls)
            draft_id = drafts[0]["id"]
            assert (await post("approve", {"chat_id": 2, "draft_id": draft_id})).status_code == 400
            assert (await post("approve", {"chat_id": 1, "draft_id": draft_id})).is_success
            assert len(transport.sent) == 1 and transport.sent[0][0] == 1
    finally:
        await service.stop()
