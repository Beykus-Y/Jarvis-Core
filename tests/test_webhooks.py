from __future__ import annotations

import base64
import hashlib
import hmac
import json
import socket

import pytest
from conftest import TEST_SECRET, TEST_SECRET_BYTES, CallbackReceiver

from jarvis_core.errors import WebhookError
from jarvis_core.webhooks import (
    WebhookPolicy,
    WebhookSender,
    decode_webhook_secret,
    sign_webhook,
    webhook_headers,
)


def test_webhook_secret_format():
    assert decode_webhook_secret(TEST_SECRET) == TEST_SECRET_BYTES
    with pytest.raises(ValueError):
        decode_webhook_secret("secret-without-prefix")
    with pytest.raises(ValueError):
        decode_webhook_secret("whsec_short")
    with pytest.raises(ValueError):
        decode_webhook_secret("whsec_" + base64.b64encode(b"x" * 8).decode())


def test_standard_webhooks_signature_vector():
    body = b'{"eventId":"evt_1","name":"task.completed"}'
    timestamp = "1700000000"
    signature = sign_webhook(TEST_SECRET, "evt_1", timestamp, body)
    expected = base64.b64encode(
        hmac.new(
            TEST_SECRET_BYTES,
            b"evt_1.1700000000." + body,
            hashlib.sha256,
        ).digest()
    ).decode()
    assert signature == "v1," + expected
    headers = webhook_headers(
        webhook_id="evt_1",
        timestamp=timestamp,
        body=body,
        subscription_id="sub_1",
        secrets=[TEST_SECRET],
    )
    assert headers["webhook-id"] == "evt_1"
    assert headers["webhook-timestamp"] == timestamp
    assert headers["webhook-signature"] == signature
    assert headers["X-MCP-Subscription-Id"] == "sub_1"


def test_policy_rejects_private_and_insecure_urls():
    strict = WebhookPolicy()
    with pytest.raises(WebhookError, match="private_address"):
        strict.validate("https://127.0.0.1/hook")
    with pytest.raises(WebhookError, match="private_address"):
        strict.validate("https://10.0.0.7/hook")
    with pytest.raises(WebhookError, match="https_required"):
        strict.validate("http://127.0.0.1/hook")
    with pytest.raises(WebhookError, match="invalid_url"):
        strict.validate("https://user:pass@8.8.8.8/hook")
    with pytest.raises(WebhookError, match="invalid_url"):
        strict.validate("https://8.8.8.8/hook#fragment")
    with pytest.raises(WebhookError, match="https_required"):
        strict.validate("http://example.com/hook")


def test_policy_allows_explicit_loopback_development():
    dev = WebhookPolicy(allow_loopback_http=True)
    target = dev.validate("http://127.0.0.1:8765/hook")
    assert target.ips == ("127.0.0.1",)
    assert target.host_header == "127.0.0.1:8765"
    assert target.request_target == "/hook"
    with pytest.raises(WebhookError, match="https_required"):
        dev.validate("http://192.168.1.5/hook")


def test_policy_rejects_dns_with_mixed_public_and_private_addresses():
    def resolver(host, port, **kwargs):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port)),
        ]

    policy = WebhookPolicy(resolver=resolver)
    with pytest.raises(WebhookError, match="private_address"):
        policy.validate("https://callback.example.test/hook")


def test_public_ip_target_is_accepted():
    policy = WebhookPolicy()
    target = policy.validate("https://8.8.8.8/hook?x=1")
    assert target.is_tls is True
    assert target.request_target == "/hook?x=1"


def test_sender_does_not_follow_redirects():
    receiver = CallbackReceiver(event_status=302)
    try:
        sender = WebhookSender(WebhookPolicy(allow_loopback_http=True), timeout_seconds=2)
        outcome = sender.send_event(
            url=receiver.url,
            subscription_id="sub_test",
            secrets=[TEST_SECRET],
            event={
                "eventId": "evt_test",
                "name": "task.completed",
                "timestamp": "2026-01-01T00:00:00Z",
                "data": {},
                "cursor": None,
            },
        )
        assert outcome.status == 302
        assert outcome.accepted is False
        assert len(receiver.events) == 1
        assert receiver.events[0]["signature_valid"] is True
    finally:
        receiver.close()


def test_sender_verifies_callback():
    receiver = CallbackReceiver()
    try:
        sender = WebhookSender(WebhookPolicy(allow_loopback_http=True), timeout_seconds=2)
        sender.verify_callback(
            url=receiver.url,
            subscription_id="sub_test",
            secret=TEST_SECRET,
            challenge="challenge-value",
        )
        assert len(receiver.verifications) == 1
        assert receiver.verifications[0]["payload"]["challenge"] == "challenge-value"
        assert json.loads(receiver.verifications[0]["body"])["type"] == "verification"
    finally:
        receiver.close()
