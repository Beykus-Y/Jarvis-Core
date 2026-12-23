"""Optional MTProto transport using an in-memory Telethon StringSession."""

from __future__ import annotations

from typing import Any


class TelethonTransport:
    def __init__(self, api_id: int, api_hash: str) -> None:
        self.api_id = api_id
        self.api_hash = api_hash
        self.client: Any = None
        self.phone: str | None = None
        self.phone_hash: str | None = None

    async def start(self, session: str, on_message: Any) -> None:
        from telethon import TelegramClient, events
        from telethon.sessions import StringSession

        self.client = TelegramClient(
            StringSession(session or None), self.api_id, self.api_hash, sequential_updates=True
        )
        self.handler = on_message
        await self.client.connect()

        @self.client.on(events.NewMessage)
        async def handler(event):
            sender = await event.get_sender()
            me = await self.client.get_me()
            directed = bool(event.is_private or event.message.mentioned)
            if event.is_reply and me:
                original = await event.get_reply_message()
                directed = directed or bool(original and original.sender_id == me.id)
            await on_message(
                {
                    "chat_id": event.chat_id,
                    "id": event.id,
                    "text": event.raw_text or "",
                    "outgoing": event.out,
                    "bot": bool(getattr(sender, "bot", False)),
                    "directed": directed and not bool(getattr(event, "is_channel", False) and not event.is_group),
                }
            )

    async def stop(self) -> None:
        if self.client:
            await self.client.disconnect()
            self.client = None

    async def authorized(self) -> bool:
        return bool(self.client and await self.client.is_user_authorized())

    async def account_id(self) -> int:
        return (await self.client.get_me()).id

    def session(self) -> str:
        return self.client.session.save()

    async def auth_begin(self, phone: str) -> dict:
        try:
            sent = await self.client.send_code_request(phone)
        except Exception as exc:
            raise ValueError("Telegram could not request code") from exc
        self.phone, self.phone_hash = phone, sent.phone_code_hash
        return {"status": "code_required"}

    async def auth_code(self, code: str) -> dict:
        from telethon.errors import SessionPasswordNeededError

        if not self.phone or not self.phone_hash:
            raise ValueError("Request a code first")
        try:
            await self.client.sign_in(phone=self.phone, code=code, phone_code_hash=self.phone_hash)
        except SessionPasswordNeededError:
            return {"status": "password_required"}
        except Exception as exc:
            raise ValueError("Telegram rejected code") from exc
        self.phone = self.phone_hash = None
        return {"status": "authorized"}

    async def auth_password(self, password: str) -> dict:
        try:
            await self.client.sign_in(password=password)
        except Exception as exc:
            raise ValueError("Telegram rejected password") from exc
        self.phone = self.phone_hash = None
        return {"status": "authorized"}

    async def logout(self) -> None:
        await self.client.log_out()
        await self.start("", self.handler)
        self.phone = self.phone_hash = None

    async def chats(self) -> list[dict]:
        import base64

        if not await self.authorized():
            raise ValueError("Telegram authorization required")
        result = []
        async for dialog in self.client.iter_dialogs(limit=200):
            photo = None
            try:
                data = await self.client.download_profile_photo(dialog.entity, file=bytes)
                if data and len(data) <= 64 * 1024 and data.startswith(b"\xff\xd8"):
                    photo = "data:image/jpeg;base64," + base64.b64encode(data).decode()
            except Exception:
                pass  # Avatars are optional and never block the chat list.
            result.append({"id": dialog.id, "title": dialog.name, "avatar": photo, "unread_count": dialog.unread_count})
        return result

    async def history(self, chat_id: int, limit: int) -> list[dict]:
        if not await self.authorized():
            raise ValueError("Telegram authorization required")
        messages = await self.client.get_messages(chat_id, limit=limit)
        return [
            {
                "id": m.id,
                "text": m.message or "",
                "outgoing": bool(m.out),
                "reply_to": m.reply_to_msg_id,
                "date": m.date.isoformat(),
            }
            for m in reversed(messages)
        ]

    async def send(self, chat_id: int, text: str, reply_to: int) -> None:
        await self.client.send_message(chat_id, text, reply_to=reply_to, parse_mode=None, link_preview=False)
