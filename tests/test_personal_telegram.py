from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from jarvis_core.telegram import TelegramService


class Transport:
    def __init__(self):
        self.items = {}
        self.sent = []
        self.authed = False

    async def start(self, session, handler):
        self.authed = bool(session)
        self.handler = handler

    async def stop(self):
        pass

    async def authorized(self):
        return self.authed

    async def account_id(self):
        return 42

    def session(self):
        return "test-sensitive-session"

    async def auth_begin(self, phone):
        return {"status": "code_required"}

    async def auth_code(self, code):
        return {"status": "password_required"}

    async def auth_password(self, password):
        self.authed = True

    async def logout(self):
        self.authed = False

    async def chats(self):
        return [{"id": 1, "title": "test"}]

    async def history(self, chat_id, limit):
        return self.items.get(chat_id, [])[-limit:]

    async def send(self, chat_id, text, reply_to):
        self.sent.append((chat_id, text, reply_to))

    async def incoming(self, chat_id, msg_id, text="hello", outgoing=False, bot=False):
        event = {"chat_id": chat_id, "id": msg_id, "text": text, "outgoing": outgoing, "directed": True, "bot": bot}
        self.items.setdefault(chat_id, []).append(event)
        await self.handler(event)


async def settled(service):
    while service.pending:
        await asyncio.gather(*list(service.pending.values()), return_exceptions=True)


async def test_auth_isolated_chat_approval_and_restart(tmp_path: Path):
    transport = Transport()
    calls = []

    async def generate(model, reasoning, messages, max_tokens):
        calls.append(messages)
        return "reply"

    db = tmp_path / "telegram.db"
    s = TelegramService(db, b"x" * 32, transport, generate)
    await s.start()
    assert not (await s.status())["enabled"]
    assert (await s.auth_begin("+10000000000"))["status"] == "code_required"
    assert (await s.auth_code("12345"))["status"] == "password_required"
    assert (await s.auth_password("test-password"))["status"] == "authorized"
    await s.set_chat_settings(1, {"allowed": True, "mode": "approval", "model": "test", "delay_seconds": 0})
    await s.set_memory(2, "private", "other chat only")
    await s.set_enabled(True)
    await transport.incoming(2, 1, "other")
    await transport.incoming(1, 1)
    await settled(s)
    assert len(calls) == 1
    assert "other chat only" not in str(calls)
    draft = (await s.list_drafts())[0]
    assert not transport.sent and draft["status"] == "pending"
    await s.approve_draft(draft["id"])
    assert transport.sent[0][0] == 1 and transport.sent[0][2] == 1
    assert transport.sent[0][1].startswith("[Джарвис")
    await s.stop()
    assert b"test-sensitive-session" not in db.read_bytes()
    assert b"other chat only" not in db.read_bytes()
    reopened = TelegramService(db, b"x" * 32, Transport(), generate)
    await reopened.start()
    assert (await reopened.status())["authorized"]
    assert (await reopened.get_chat_settings(1))["mode"] == "approval"
    assert (await reopened.list_memory(2))[0]["value"] == "other chat only"
    await reopened.stop()


async def test_manual_participation_debounce_kill_switch_and_maintenance(tmp_path):
    t = Transport()
    active = True

    async def generator(*args):
        return "reply"

    s = TelegramService(tmp_path / "test.db", b"x" * 32, t, generator, admit=lambda: active)
    await s.start()
    await s.auth_password("password")
    await s.set_chat_settings(1, {"allowed": True, "mode": "approval", "model": "test", "delay_seconds": 0})
    await s.set_enabled(True)
    await t.incoming(1, 1)
    await t.incoming(1, 2)
    await settled(s)
    draft = (await s.list_drafts())[0]
    assert draft["reply_to"] == 2
    active = False
    with pytest.raises(ValueError):
        await s.approve_draft(draft["id"])
    active = True
    await t.incoming(1, 3, "manual", outgoing=True)
    with pytest.raises(ValueError):
        await s.approve_draft(draft["id"])
    await t.incoming(1, 4)
    await settled(s)
    assert not t.sent
    await s.set_enabled(False)
    await s.stop()


async def test_auto_opt_in_bot_marker_and_rate_limit(tmp_path):
    t = Transport()
    calls = []

    async def generator(*args):
        calls.append(args)
        return "reply"

    s = TelegramService(tmp_path / "test.db", b"x" * 32, t, generator)
    await s.start()
    await s.auth_password("test")
    await s.set_chat_settings(1, {"allowed": True, "mode": "auto", "model": "test", "delay_seconds": 0})
    await t.incoming(1, 1)
    await settled(s)
    assert not calls
    await s.set_enabled(True)
    await t.incoming(1, 2, bot=True)
    await t.incoming(1, 3, "[Джарвис · ИИ]\nloop")
    await settled(s)
    assert not calls
    await t.incoming(1, 4)
    await settled(s)
    await t.incoming(1, 5)
    await settled(s)
    await t.incoming(1, 6)
    await settled(s)
    assert len(calls) == len(t.sent) == 2
    assert all(chat_id == 1 for chat_id, _, _ in t.sent)
    await s.stop()


async def test_kill_switch_wins_while_approval_checks_live_history(tmp_path):
    class BlockingTransport(Transport):
        block = False

        def __init__(self):
            super().__init__()
            self.entered = asyncio.Event()
            self.release = asyncio.Event()

        async def history(self, chat_id, limit):
            if self.block:
                self.entered.set()
                await self.release.wait()
            return await super().history(chat_id, limit)

    async def generator(*args):
        return "reply"

    t = BlockingTransport()
    s = TelegramService(tmp_path / "test.db", b"x" * 32, t, generator)
    await s.start()
    await s.auth_password("test")
    await s.set_chat_settings(1, {"allowed": True, "mode": "approval", "model": "test", "delay_seconds": 0})
    await s.set_enabled(True)
    await t.incoming(1, 1)
    await settled(s)
    draft = (await s.list_drafts())[0]
    t.block = True
    approving = asyncio.create_task(s.approve_draft(draft["id"]))
    await t.entered.wait()
    disabling = asyncio.create_task(s.set_enabled(False))
    await asyncio.sleep(0)
    t.release.set()
    with pytest.raises(ValueError):
        await approving
    await disabling
    assert not t.sent
    assert not (await s.status())["enabled"]
    await s.stop()


async def test_kill_switch_before_provider_while_history_pending(tmp_path):
    class BlockingTransport(Transport):
        def __init__(self):
            super().__init__()
            self.entered = asyncio.Event()
            self.release = asyncio.Event()

        async def history(self, chat_id, limit):
            self.entered.set()
            await self.release.wait()
            return await super().history(chat_id, limit)

    calls = []

    async def generator(*args):
        calls.append(args)
        return "reply"

    t = BlockingTransport()
    s = TelegramService(tmp_path / "test.db", b"x" * 32, t, generator)
    await s.start()
    await s.auth_password("test")
    await s.set_chat_settings(1, {"allowed": True, "mode": "auto", "model": "test", "delay_seconds": 0})
    await s.set_enabled(True)
    await t.incoming(1, 1)
    await t.entered.wait()
    await s.set_enabled(False)
    t.release.set()
    await settled(s)
    assert not calls and not t.sent
    await s.stop()
