from __future__ import annotations

from dataclasses import replace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from mcp import Client
from mcp.client.auth.oauth2 import OAuthClientProvider
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import (
    AuthorizationCodeResult,
    OAuthClientInformationFull,
    OAuthClientMetadata,
    OAuthToken,
)

from jarvis_core.auth import hash_password

OWNER_PASSWORD = "sdk client owner password"
REDIRECT_URI = "http://127.0.0.1:49153/callback"


class MemoryTokenStorage:
    def __init__(self) -> None:
        self.tokens: OAuthToken | None = None
        self.client_info: OAuthClientInformationFull | None = None

    async def get_tokens(self) -> OAuthToken | None:
        return self.tokens

    async def set_tokens(self, tokens: OAuthToken) -> None:
        self.tokens = tokens

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        return self.client_info

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        self.client_info = client_info


@pytest.mark.asyncio
async def test_sdk_oauth_client_completes_full_flow(settings, server_factory):
    oauth_settings = replace(
        settings,
        auth_mode="oauth",
        oauth_password_hash=hash_password(OWNER_PASSWORD),
    )
    server = server_factory(oauth_settings, public_url_from_bind=True)
    storage = MemoryTokenStorage()
    captured: dict[str, Any] = {}

    async def redirect_handler(authorization_url: str) -> None:
        async with httpx2.AsyncClient(follow_redirects=False) as browser:
            authorize = await browser.get(authorization_url)
            assert authorize.status_code == 302, authorize.text
            login_url = authorize.headers["location"]
            page = await browser.get(login_url)
            assert page.status_code == 200, page.text
            request_id = parse_qs(urlsplit(login_url).query)["request_id"][0]
            submitted = await browser.post(
                server.base_url + "/oauth/login",
                data={"request_id": request_id, "password": OWNER_PASSWORD},
            )
            assert submitted.status_code == 303, submitted.text
            query = parse_qs(urlsplit(submitted.headers["location"]).query)
            captured["result"] = AuthorizationCodeResult(
                code=query["code"][0],
                state=query.get("state", [None])[0],
                iss=query.get("iss", [None])[0],
            )

    async def callback_handler() -> AuthorizationCodeResult:
        return captured["result"]

    oauth = OAuthClientProvider(
        server_url=server.url,
        client_metadata=OAuthClientMetadata(
            client_name="pytest SDK OAuth client",
            redirect_uris=[REDIRECT_URI],
            token_endpoint_auth_method="none",
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            scope="jarvis.read jarvis.write",
        ),
        storage=storage,
        redirect_handler=redirect_handler,
        callback_handler=callback_handler,
    )
    async with (
        httpx2.AsyncClient(auth=oauth, follow_redirects=False) as http_client,
        Client(streamable_http_client(server.url, http_client=http_client)) as client,
    ):
        assert client.protocol_version == "2026-07-28"
        tools = {tool.name for tool in (await client.list_tools()).tools}
        assert "ping" in tools
        assert (await client.call_tool("ping")).structured_content["status"] == "ok"
    assert storage.tokens is not None
    assert storage.client_info is not None
    assert storage.tokens.access_token
