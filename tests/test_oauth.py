from __future__ import annotations

import base64
import hashlib
import secrets
from dataclasses import replace
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from conftest import TEST_SECRET, modern_params, read_json, rpc

from jarvis_core.auth import DEFAULT_SCOPES, MAINTENANCE_SCOPE, hash_password

OWNER_PASSWORD = "correct horse battery staple"
REDIRECT_URI = "http://127.0.0.1:49152/callback"


@pytest.fixture
def oauth_settings(settings):
    return replace(
        settings,
        auth_mode="oauth",
        oauth_password_hash=hash_password(OWNER_PASSWORD),
        oauth_subject="owner",
    )


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    return verifier, challenge


async def register_client(
    http: httpx2.AsyncClient,
    base_url: str,
    *,
    scope: str | None = "jarvis.read jarvis.write",
    redirect_uri: str = REDIRECT_URI,
) -> dict:
    payload = {
        "client_name": "pytest oauth client",
        "redirect_uris": [redirect_uri],
        "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
    }
    if scope is not None:
        payload["scope"] = scope
    response = await http.post(base_url + "/register", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


async def start_authorize(
    http: httpx2.AsyncClient,
    base_url: str,
    client_id: str,
    *,
    scope: str,
    challenge: str,
    resource: str,
    redirect_uri: str = REDIRECT_URI,
    state: str = "state-value",
) -> str:
    response = await http.get(
        base_url + "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
            "scope": scope,
            "resource": resource,
        },
    )
    assert response.status_code == 302, response.text
    location = response.headers["location"]
    assert location.startswith(base_url + "/oauth/login?")
    return location


async def login(
    http: httpx2.AsyncClient,
    base_url: str,
    login_url: str,
    *,
    password: str = OWNER_PASSWORD,
):
    page = await http.get(login_url)
    assert page.status_code == 200, page.text
    assert "Authorize Jarvis Core" in page.text
    assert "Owner password" in page.text
    csp = page.headers["content-security-policy"]
    assert "form-action 'self' https://chatgpt.com/connector_platform_oauth_redirect" in csp
    assert "form-action *" not in csp
    request_id = parse_qs(urlsplit(login_url).query)["request_id"][0]
    response = await http.post(
        base_url + "/oauth/login",
        data={"request_id": request_id, "password": password},
    )
    return response


async def authorization_code(
    http: httpx2.AsyncClient,
    base_url: str,
    client_id: str,
    *,
    scope: str = "jarvis.read jarvis.write",
) -> tuple[str, str, str]:
    verifier, challenge = pkce_pair()
    login_url = await start_authorize(
        http,
        base_url,
        client_id,
        scope=scope,
        challenge=challenge,
        resource=base_url + "/mcp",
    )
    response = await login(http, base_url, login_url)
    assert response.status_code == 303, response.text
    query = parse_qs(urlsplit(response.headers["location"]).query)
    assert query["state"] == ["state-value"]
    assert query["iss"] == [base_url + "/"]
    return query["code"][0], verifier, challenge


async def exchange_code(
    http: httpx2.AsyncClient,
    base_url: str,
    client_id: str,
    code: str,
    verifier: str,
) -> dict:
    response = await http.post(
        base_url + "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.asyncio
async def test_oauth_discovery_and_authentication_challenge(oauth_settings, server_factory):
    server = server_factory(oauth_settings, public_url_from_bind=True)
    async with httpx2.AsyncClient() as http:
        for path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"):
            resource_metadata = await http.get(server.base_url + path)
            assert resource_metadata.status_code == 200, resource_metadata.text
            metadata = resource_metadata.json()
            assert metadata["resource"] == server.url
            assert [str(item).rstrip("/") for item in metadata["authorization_servers"]] == [server.base_url]
            assert set(metadata["scopes_supported"]) == {"jarvis.read", "jarvis.write", "jarvis.maintenance"}

        as_metadata = await http.get(server.base_url + "/.well-known/oauth-authorization-server")
        assert as_metadata.status_code == 200
        auth_server = as_metadata.json()
        assert auth_server["issuer"] == server.base_url + "/"
        assert auth_server["authorization_endpoint"] == server.base_url + "/authorize"
        assert auth_server["token_endpoint"] == server.base_url + "/token"
        assert auth_server["registration_endpoint"] == server.base_url + "/register"
        assert "S256" in auth_server["code_challenge_methods_supported"]
        assert "jarvis.write" in auth_server["scopes_supported"]
        assert MAINTENANCE_SCOPE in auth_server["scopes_supported"]
        assert MAINTENANCE_SCOPE not in DEFAULT_SCOPES
        assert "none" in auth_server["token_endpoint_auth_methods_supported"]
        assert auth_server["authorization_response_iss_parameter_supported"] is True

        default_client = await register_client(http, server.base_url, scope=None)
        assert MAINTENANCE_SCOPE not in (default_client.get("scope") or "").split()

        unauthorized = await rpc(http, server.url, "server/discover", modern_params())
        assert unauthorized.status_code == 401
        challenge = unauthorized.headers.get("www-authenticate", "")
        assert "resource_metadata=" in challenge
        assert "/.well-known/oauth-protected-resource/mcp" in challenge


@pytest.mark.asyncio
async def test_full_oauth_flow_scopes_refresh_and_revocation(oauth_settings, server_factory, callback_receiver):
    server = server_factory(oauth_settings, public_url_from_bind=True)
    async with httpx2.AsyncClient() as http:
        client = await register_client(http, server.base_url)
        code, verifier, _challenge = await authorization_code(http, server.base_url, client["client_id"])
        tokens = await exchange_code(http, server.base_url, client["client_id"], code, verifier)
        assert tokens["token_type"] == "Bearer"
        assert tokens["refresh_token"]
        assert set(tokens["scope"].split()) == {"jarvis.read", "jarvis.write"}
        assert MAINTENANCE_SCOPE not in tokens["scope"].split()

        headers = {"Authorization": f"Bearer {tokens['access_token']}"}
        listed = await rpc(
            http,
            server.url,
            "tools/list",
            modern_params(),
            extra_headers=headers,
        )
        assert listed.status_code == 200, listed.text
        tools_payload = read_json(listed)["result"]["tools"]
        tools_by_name = {tool["name"]: tool for tool in tools_payload}
        assert "ping" in tools_by_name
        assert tools_by_name["ping"]["_meta"]["securitySchemes"][0]["scopes"] == ["jarvis.read"]
        assert tools_by_name["register_test_task"]["_meta"]["securitySchemes"][0]["scopes"] == [
            "jarvis.read",
            "jarvis.write",
        ]
        assert tools_by_name["begin_maintenance"]["_meta"]["securitySchemes"][0]["scopes"] == [
            "jarvis.read",
            MAINTENANCE_SCOPE,
        ]

        terminal_subscription = await rpc(
            http,
            server.url,
            "events/subscribe",
            modern_params(
                {
                    "name": "update.terminal",
                    "arguments": {},
                    "delivery": {
                        "mode": "webhook",
                        "url": callback_receiver.url,
                        "secret": TEST_SECRET,
                    },
                }
            ),
            extra_headers=headers,
        )
        assert terminal_subscription.status_code == 200, terminal_subscription.text

        ordinary_info = await rpc(
            http,
            server.url,
            "tools/call",
            modern_params({"name": "get_server_info", "arguments": {}}),
            extra_headers={**headers, "Mcp-Name": "get_server_info"},
        )
        advertised = read_json(ordinary_info)["result"]["structuredContent"]["capabilities"]["tools"]
        assert "begin_maintenance" not in advertised
        blocked_drain = await rpc(
            http,
            server.url,
            "tools/call",
            modern_params({"name": "begin_maintenance", "arguments": {"timeout_seconds": 0}}),
            extra_headers={**headers, "Mcp-Name": "begin_maintenance"},
        )
        assert read_json(blocked_drain)["result"]["isError"] is True
        assert "jarvis.maintenance" in read_json(blocked_drain)["result"]["content"][0]["text"]

        called = await rpc(
            http,
            server.url,
            "tools/call",
            modern_params({"name": "ping", "arguments": {}}),
            extra_headers={**headers, "Mcp-Name": "ping"},
        )
        assert called.status_code == 200
        assert read_json(called)["result"]["structuredContent"]["status"] == "ok"

        created = await rpc(
            http,
            server.url,
            "tools/call",
            modern_params({"name": "register_test_task", "arguments": {"delay_seconds": 0.1}}),
            extra_headers={**headers, "Mcp-Name": "register_test_task"},
        )
        assert created.status_code == 200
        created_result = read_json(created)["result"]
        assert created_result["isError"] is False
        assert created_result["structuredContent"]["status"] == "scheduled"

        # Authorization codes are single-use.
        reused = await http.post(
            server.base_url + "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
                "client_id": client["client_id"],
                "code_verifier": verifier,
            },
        )
        assert reused.status_code == 400
        assert reused.json()["error"] == "invalid_grant"

        refreshed = await http.post(
            server.base_url + "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
                "client_id": client["client_id"],
            },
        )
        assert refreshed.status_code == 200, refreshed.text
        refreshed_tokens = refreshed.json()
        assert refreshed_tokens["access_token"] != tokens["access_token"]

        replay = await http.post(
            server.base_url + "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
                "client_id": client["client_id"],
            },
        )
        assert replay.status_code == 400

        revoked = await http.post(
            server.base_url + "/revoke",
            data={"token": refreshed_tokens["access_token"], "client_id": client["client_id"], "client_secret": ""},
        )
        assert revoked.status_code == 200

        revoked_refresh = await http.post(
            server.base_url + "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refreshed_tokens["refresh_token"],
                "client_id": client["client_id"],
            },
        )
        assert revoked_refresh.status_code == 400

        token_hashes = {
            row["token_hash"]
            for row in server.application.runtime.db.fetchall("SELECT token_hash FROM oauth_access_tokens")
        }
        assert hashlib.sha256(refreshed_tokens["access_token"].encode()).hexdigest() in token_hashes
        assert refreshed_tokens["access_token"] not in token_hashes

        after_revoke = await rpc(
            http,
            server.url,
            "tools/list",
            modern_params(),
            extra_headers={"Authorization": f"Bearer {refreshed_tokens['access_token']}"},
        )
        assert after_revoke.status_code == 401


@pytest.mark.asyncio
async def test_read_only_scope_blocks_writes_and_event_subscriptions(oauth_settings, server_factory):
    server = server_factory(oauth_settings, public_url_from_bind=True)
    async with httpx2.AsyncClient() as http:
        client = await register_client(http, server.base_url, scope="jarvis.read")
        code, verifier, _challenge = await authorization_code(
            http, server.base_url, client["client_id"], scope="jarvis.read"
        )
        tokens = await exchange_code(http, server.base_url, client["client_id"], code, verifier)
        assert tokens["scope"] == "jarvis.read"
        headers = {"Authorization": f"Bearer {tokens['access_token']}"}

        written = await rpc(
            http,
            server.url,
            "tools/call",
            modern_params({"name": "register_test_task", "arguments": {"delay_seconds": 0.1}}),
            extra_headers={**headers, "Mcp-Name": "register_test_task"},
        )
        assert written.status_code == 200
        result = read_json(written)["result"]
        assert result["isError"] is True
        assert "Insufficient scope" in result["content"][0]["text"]

        subscribed = await rpc(
            http,
            server.url,
            "events/subscribe",
            modern_params(
                {
                    "name": "task.completed",
                    "arguments": {},
                    "delivery": {
                        "mode": "webhook",
                        "url": "https://example.com/hook",
                        "secret": TEST_SECRET,
                    },
                }
            ),
            extra_headers=headers,
        )
        assert subscribed.status_code == 200
        error = read_json(subscribed)["error"]
        assert error["code"] == -32024
        assert error["data"]["required_scope"] == "jarvis.write"

        listed = await rpc(
            http,
            server.url,
            "events/list",
            modern_params(),
            extra_headers=headers,
        )
        assert listed.status_code == 200
        assert read_json(listed)["result"]["events"][0]["name"] == "task.completed"


@pytest.mark.asyncio
async def test_explicit_maintenance_scope_is_required_to_drain_and_resume(oauth_settings, server_factory):
    server = server_factory(oauth_settings, public_url_from_bind=True)
    async with httpx2.AsyncClient() as http:
        client = await register_client(http, server.base_url, scope=f"jarvis.read {MAINTENANCE_SCOPE}")
        code, verifier, _challenge = await authorization_code(
            http, server.base_url, client["client_id"], scope=f"jarvis.read {MAINTENANCE_SCOPE}"
        )
        tokens = await exchange_code(http, server.base_url, client["client_id"], code, verifier)
        assert set(tokens["scope"].split()) == {"jarvis.read", MAINTENANCE_SCOPE}
        headers = {"Authorization": f"Bearer {tokens['access_token']}"}

        drained = await rpc(
            http,
            server.url,
            "tools/call",
            modern_params({"name": "begin_maintenance", "arguments": {"timeout_seconds": 2}}),
            extra_headers={**headers, "Mcp-Name": "begin_maintenance"},
        )
        drain_result = read_json(drained)["result"]["structuredContent"]
        assert drain_result["mode"] == "health_only"
        assert drain_result["active"] == 0

        resumed = await rpc(
            http,
            server.url,
            "tools/call",
            modern_params({"name": "resume_maintenance", "arguments": {"generation": drain_result["generation"]}}),
            extra_headers={**headers, "Mcp-Name": "resume_maintenance"},
        )
        assert read_json(resumed)["result"]["structuredContent"]["mode"] == "normal"


@pytest.mark.asyncio
async def test_confidential_client_secret_is_encrypted_and_usable(oauth_settings, server_factory):
    server = server_factory(oauth_settings, public_url_from_bind=True)
    async with httpx2.AsyncClient() as http:
        registration = await http.post(
            server.base_url + "/register",
            json={
                "client_name": "pytest confidential client",
                "redirect_uris": [REDIRECT_URI],
                "token_endpoint_auth_method": "client_secret_post",
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "scope": "jarvis.read",
            },
        )
        assert registration.status_code == 201, registration.text
        client = registration.json()
        assert client["client_secret"]
        row = server.application.runtime.db.fetchone(
            "SELECT client_json_encrypted FROM oauth_clients WHERE client_id=?", (client["client_id"],)
        )
        assert client["client_secret"].encode() not in row["client_json_encrypted"]

        verifier, challenge = pkce_pair()
        login_url = await start_authorize(
            http,
            server.base_url,
            client["client_id"],
            scope="jarvis.read",
            challenge=challenge,
            resource=server.url,
        )
        response = await login(http, server.base_url, login_url)
        code = parse_qs(urlsplit(response.headers["location"]).query)["code"][0]
        token_response = await http.post(
            server.base_url + "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
                "client_id": client["client_id"],
                "client_secret": client["client_secret"],
                "code_verifier": verifier,
            },
        )
        assert token_response.status_code == 200, token_response.text
        assert token_response.json()["scope"] == "jarvis.read"


@pytest.mark.asyncio
async def test_oauth_login_csp_and_303_redirect(oauth_settings, server_factory):
    server = server_factory(oauth_settings, public_url_from_bind=True)
    async with httpx2.AsyncClient() as http:
        client = await register_client(http, server.base_url, scope="jarvis.read")
        _verifier, challenge = pkce_pair()
        login_url = await start_authorize(
            http,
            server.base_url,
            client["client_id"],
            scope="jarvis.read",
            challenge=challenge,
            resource=server.url,
        )
        page = await http.get(login_url)
        csp = page.headers["content-security-policy"]
        assert "form-action 'self' https://chatgpt.com/connector_platform_oauth_redirect" in csp
        assert "https://chatgpt.com/connector_platform_oauth_redirect" in csp
        assert "https://evil.example" not in csp
        assert "form-action *" not in csp
        response = await login(http, server.base_url, login_url)
        assert response.status_code == 303
        assert "code=" in response.headers["location"]


@pytest.mark.asyncio
async def test_authorize_error_redirect_includes_issuer(oauth_settings, server_factory):
    server = server_factory(oauth_settings, public_url_from_bind=True)
    async with httpx2.AsyncClient() as http:
        client = await register_client(http, server.base_url, scope="jarvis.read")
        _verifier, challenge = pkce_pair()
        response = await http.get(
            server.base_url + "/authorize",
            params={
                "response_type": "code",
                "client_id": client["client_id"],
                "redirect_uri": REDIRECT_URI,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "error-state",
                "scope": "jarvis.write",
                "resource": server.url,
            },
        )
        assert response.status_code == 302
        query = parse_qs(urlsplit(response.headers["location"]).query)
        assert query["error"] == ["invalid_scope"]
        assert query["state"] == ["error-state"]
        assert query["iss"] == [server.base_url + "/"]


@pytest.mark.asyncio
async def test_invalid_redirect_and_wrong_password_are_rejected(oauth_settings, server_factory):
    server = server_factory(oauth_settings, public_url_from_bind=True)
    async with httpx2.AsyncClient() as http:
        bad_client = await http.post(
            server.base_url + "/register",
            json={
                "client_name": "bad redirect client",
                "redirect_uris": ["http://evil.example/callback"],
                "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code"],
                "response_types": ["code"],
            },
        )
        assert bad_client.status_code == 400
        assert bad_client.json()["error"] == "invalid_redirect_uri"

        client = await register_client(http, server.base_url, scope="jarvis.read")
        verifier, challenge = pkce_pair()
        login_url = await start_authorize(
            http,
            server.base_url,
            client["client_id"],
            scope="jarvis.read",
            challenge=challenge,
            resource=server.url,
        )
        wrong = await login(http, server.base_url, login_url, password="not-the-password")
        assert wrong.status_code == 401
        assert "Invalid password" in wrong.text

        expired = await http.post(
            server.base_url + "/oauth/login",
            data={"request_id": "req_missing", "password": OWNER_PASSWORD},
        )
        assert expired.status_code == 400


def test_public_url_requires_oauth(settings):
    with pytest.raises(Exception, match="OAuth"):
        replace(settings, public_base_url="https://jarvis.beykus.fun", auth_mode="none")
    with pytest.raises(Exception, match="HTTPS"):
        replace(settings, public_base_url="http://jarvis.beykus.fun", auth_mode="none")
    with pytest.raises(Exception, match="UID isolation"):
        replace(
            settings,
            public_base_url="https://jarvis.beykus.fun",
            auth_mode="oauth",
            oauth_password_hash=hash_password(OWNER_PASSWORD),
        )
    production = replace(
        settings,
        public_base_url="https://jarvis.beykus.fun",
        auth_mode="oauth",
        oauth_password_hash=hash_password(OWNER_PASSWORD),
        worker_root=settings.data_dir / "worker",
        executor_user="jarvis-exec",
    )
    assert production.public_mcp_url == "https://jarvis.beykus.fun/mcp"
    assert production.public_origin == "https://jarvis.beykus.fun"
    assert production.is_loopback_public is False


@pytest.mark.asyncio
async def test_production_host_header_and_public_metadata(oauth_settings, server_factory):
    production = replace(
        oauth_settings,
        public_base_url="https://jarvis.beykus.fun",
        worker_root=oauth_settings.data_dir / "worker",
        executor_user="jarvis-exec",
    )
    server = server_factory(production)
    public_host_headers = {"Host": "jarvis.beykus.fun"}
    async with httpx2.AsyncClient() as http:
        metadata = await http.get(
            server.base_url + "/.well-known/oauth-protected-resource/mcp",
            headers=public_host_headers,
        )
        assert metadata.status_code == 200, metadata.text
        assert metadata.json()["resource"] == "https://jarvis.beykus.fun/mcp"

        unauthorized = await rpc(
            http,
            server.url,
            "server/discover",
            modern_params(),
            extra_headers=public_host_headers,
        )
        assert unauthorized.status_code == 401, unauthorized.text
