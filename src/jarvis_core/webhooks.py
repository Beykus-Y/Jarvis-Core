"""Webhook validation, SSRF defence, Standard Webhooks signing, and delivery."""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import ipaddress
import json
import logging
import socket
import ssl
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from .errors import WebhookError
from .timeutil import compact_json

logger = logging.getLogger(__name__)

MAX_WEBHOOK_BODY_BYTES = 256 * 1024
MAX_CALLBACK_RESPONSE_BYTES = 64 * 1024
DEFAULT_HTTPS_PORT = 443
DEFAULT_HTTP_PORT = 80
_LOOPBACK_NAMES = frozenset({"127.0.0.1", "::1", "localhost"})


def decode_webhook_secret(secret: str) -> bytes:
    """Validate the MCP Events/Standard Webhooks ``whsec_`` secret format."""

    if not isinstance(secret, str) or not secret.startswith("whsec_"):
        raise ValueError("Webhook secret must start with 'whsec_'")
    encoded = secret[len("whsec_") :]
    if not encoded or any(ch.isspace() for ch in encoded):
        raise ValueError("Webhook secret payload is invalid")
    try:
        key = base64.b64decode(encoded, validate=True)
    except Exception as exc:  # noqa: BLE001 - normalize into one validation error
        raise ValueError("Webhook secret payload must be valid base64") from exc
    if not 24 <= len(key) <= 64:
        raise ValueError("Webhook secret must decode to 24-64 bytes")
    return key


def sign_webhook(secret: str, webhook_id: str, timestamp: str, body: bytes) -> str:
    key = decode_webhook_secret(secret)
    signed = f"{webhook_id}.{timestamp}.".encode() + body
    digest = hmac.new(key, signed, hashlib.sha256).digest()
    return "v1," + base64.b64encode(digest).decode("ascii")


def webhook_headers(
    *,
    webhook_id: str,
    timestamp: str,
    body: bytes,
    subscription_id: str,
    secrets: list[str],
) -> dict[str, str]:
    signatures = " ".join(sign_webhook(secret, webhook_id, timestamp, body) for secret in secrets)
    return {
        "Content-Type": "application/json",
        "webhook-id": webhook_id,
        "webhook-timestamp": timestamp,
        "webhook-signature": signatures,
        "X-MCP-Subscription-Id": subscription_id,
    }


@dataclass(frozen=True)
class WebhookTarget:
    url: str
    scheme: str
    host: str
    port: int
    ips: tuple[str, ...]
    request_target: str
    host_header: str

    @property
    def is_tls(self) -> bool:
        return self.scheme == "https"


class WebhookPolicy:
    """Resolve and validate callback destinations immediately before use.

    All resolved addresses must be public. Loopback HTTP is accepted only when
    the operator explicitly enabled the Stage 0.1 development flag.
    """

    def __init__(self, *, allow_loopback_http: bool = False, resolver=None) -> None:
        self.allow_loopback_http = allow_loopback_http
        self._resolver = resolver or socket.getaddrinfo

    def validate(self, url: str) -> WebhookTarget:
        if not isinstance(url, str) or not url or len(url) > 2048:
            raise WebhookError("invalid_url", "URL is empty or too long", permanent=True)
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
            raise WebhookError("invalid_url", "URL contains control characters", permanent=True)
        try:
            parsed = urlsplit(url)
        except ValueError as exc:
            raise WebhookError("invalid_url", "URL cannot be parsed", permanent=True) from exc
        if parsed.scheme not in {"https", "http"}:
            raise WebhookError("invalid_url", "URL scheme must be https", permanent=True)
        if parsed.username is not None or parsed.password is not None:
            raise WebhookError("invalid_url", "URL must not contain credentials", permanent=True)
        if parsed.fragment:
            raise WebhookError("invalid_url", "URL must not contain a fragment", permanent=True)
        if not parsed.hostname:
            raise WebhookError("invalid_url", "URL has no hostname", permanent=True)
        if parsed.scheme == "http" and not self.allow_loopback_http:
            raise WebhookError("https_required", "Webhook callbacks must use HTTPS", permanent=True)
        if parsed.scheme == "http" and (parsed.hostname or "").lower() not in _LOOPBACK_NAMES:
            raise WebhookError(
                "https_required",
                "Insecure callbacks are limited to explicit loopback development hosts",
                permanent=True,
            )

        host = parsed.hostname.rstrip(".").lower()
        try:
            ascii_host = host.encode("idna").decode("ascii")
        except UnicodeError as exc:
            raise WebhookError("invalid_url", "Hostname is not valid IDNA", permanent=True) from exc
        try:
            port = parsed.port
        except ValueError as exc:
            raise WebhookError("invalid_url", "URL port is invalid", permanent=True) from exc
        if port is None:
            port = DEFAULT_HTTPS_PORT if parsed.scheme == "https" else DEFAULT_HTTP_PORT
        if not 1 <= port <= 65535:
            raise WebhookError("invalid_url", "URL port is out of range", permanent=True)

        addresses = self._resolve(ascii_host, port)
        if not addresses:
            raise WebhookError("dns_error", "Hostname resolved to no addresses", permanent=False)

        loopback_requested = host in _LOOPBACK_NAMES
        for address in addresses:
            ip = ipaddress.ip_address(address)
            if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
                ip = ip.ipv4_mapped
            if ip.is_loopback:
                if not self.allow_loopback_http or parsed.scheme != "http" or not loopback_requested:
                    raise WebhookError("private_address", "Callback address is loopback", permanent=True)
            elif not ip.is_global:
                raise WebhookError("private_address", "Callback address is not public", permanent=True)

        request_target = parsed.path or "/"
        if parsed.query:
            request_target += "?" + parsed.query
        if any(ord(ch) < 0x20 for ch in request_target):
            raise WebhookError("invalid_url", "URL path contains control characters", permanent=True)

        display_host = f"[{ascii_host}]" if ":" in ascii_host else ascii_host
        default_port = DEFAULT_HTTPS_PORT if parsed.scheme == "https" else DEFAULT_HTTP_PORT
        host_header = display_host if port == default_port else f"{display_host}:{port}"
        return WebhookTarget(
            url=url,
            scheme=parsed.scheme,
            host=ascii_host,
            port=port,
            ips=tuple(dict.fromkeys(addresses)),
            request_target=request_target,
            host_header=host_header,
        )

    def _resolve(self, host: str, port: int) -> list[str]:
        try:
            return list(
                dict.fromkeys(
                    str(sockaddr[0])
                    for family, _type, _proto, _canon, sockaddr in self._resolver(host, port, type=socket.SOCK_STREAM)
                    if family in {socket.AF_INET, socket.AF_INET6}
                )
            )
        except socket.gaierror as exc:
            raise WebhookError("dns_error", "Callback hostname could not be resolved", permanent=False) from exc
        except OSError as exc:
            raise WebhookError("dns_error", "Callback hostname lookup failed", permanent=False) from exc


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection to a pre-validated IP while preserving hostname TLS checks."""

    def __init__(self, host: str, ip: str, port: int, *, context: ssl.SSLContext, timeout: float) -> None:
        super().__init__(host, port, timeout=timeout, context=context)
        self._validated_ip = ip

    def connect(self) -> None:
        sock = socket.create_connection((self._validated_ip, self.port), self.timeout)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


@dataclass(frozen=True)
class DeliveryOutcome:
    status: int
    accepted: bool


class WebhookSender:
    """Synchronous webhook sender executed in a worker thread by the dispatcher.

    Redirects are never followed, proxies are never used, DNS is resolved once
    per attempt and the connection is pinned to the validated address.
    """

    def __init__(self, policy: WebhookPolicy, *, timeout_seconds: float = 10.0) -> None:
        self.policy = policy
        self.timeout_seconds = timeout_seconds

    def verify_callback(
        self,
        *,
        url: str,
        subscription_id: str,
        secret: str,
        challenge: str,
    ) -> None:
        target = self.policy.validate(url)
        webhook_id = f"msg_verification_{base64.urlsafe_b64encode(challenge.encode()).decode().rstrip('=')}"
        body = compact_json({"type": "verification", "challenge": challenge})
        timestamp = str(int(time.time()))
        headers = webhook_headers(
            webhook_id=webhook_id,
            timestamp=timestamp,
            body=body,
            subscription_id=subscription_id,
            secrets=[secret],
        )
        try:
            status, response_body = self._post(target, body, headers, limit=MAX_CALLBACK_RESPONSE_BYTES)
        except WebhookError as exc:
            if exc.reason.startswith("http_"):
                raise
            raise WebhookError(exc.reason, exc.detail, permanent=False) from exc
        if not 200 <= status < 300:
            reason = "http_4xx" if 400 <= status < 500 else "http_5xx" if status >= 500 else "challenge_failed"
            raise WebhookError(reason, f"Verification returned HTTP {status}", permanent=False)
        try:
            payload = json.loads(response_body)
        except Exception as exc:  # noqa: BLE001
            raise WebhookError("challenge_failed", "Verification response is not JSON", permanent=False) from exc
        echoed = payload.get("challenge") if isinstance(payload, dict) else None
        if not isinstance(echoed, str) or not hmac.compare_digest(echoed.encode(), challenge.encode()):
            raise WebhookError("challenge_failed", "Verification challenge did not match", permanent=False)

    def send_event(
        self,
        *,
        url: str,
        subscription_id: str,
        secrets: list[str],
        event: dict[str, Any],
    ) -> DeliveryOutcome:
        target = self.policy.validate(url)
        body = compact_json(event)
        if len(body) > MAX_WEBHOOK_BODY_BYTES:
            raise WebhookError("payload_too_large", "Event payload exceeds 256 KiB", permanent=True)
        event_id = event.get("eventId")
        if not isinstance(event_id, str) or not event_id:
            raise WebhookError("invalid_event", "Event is missing eventId", permanent=True)
        timestamp = str(int(time.time()))
        headers = webhook_headers(
            webhook_id=event_id,
            timestamp=timestamp,
            body=body,
            subscription_id=subscription_id,
            secrets=secrets,
        )
        status, _ = self._post(target, body, headers, limit=MAX_CALLBACK_RESPONSE_BYTES)
        return DeliveryOutcome(status=status, accepted=200 <= status < 300)

    def _post(
        self,
        target: WebhookTarget,
        body: bytes,
        headers: dict[str, str],
        *,
        limit: int,
    ) -> tuple[int, bytes]:
        last_error: WebhookError | None = None
        for ip in target.ips:
            connection: http.client.HTTPConnection | None = None
            try:
                if target.is_tls:
                    connection = _PinnedHTTPSConnection(
                        target.host,
                        ip,
                        target.port,
                        context=ssl.create_default_context(),
                        timeout=self.timeout_seconds,
                    )
                else:
                    connection = http.client.HTTPConnection(ip, target.port, timeout=self.timeout_seconds)
                connection.putrequest("POST", target.request_target, skip_host=True, skip_accept_encoding=True)
                connection.putheader("Host", target.host_header)
                for name, value in headers.items():
                    connection.putheader(name, value)
                connection.putheader("Content-Length", str(len(body)))
                connection.endheaders(body)
                response = connection.getresponse()
                response_body = response.read(limit + 1)
                if len(response_body) > limit:
                    raise WebhookError("response_too_large", "Callback response exceeded size limit", permanent=False)
                return response.status, response_body
            except WebhookError:
                raise
            except TimeoutError:
                last_error = WebhookError("timeout", "Webhook request timed out", permanent=False)
                logger.info("Webhook timeout for host %s", target.host)
            except ssl.SSLError as exc:
                last_error = WebhookError("tls_error", "TLS handshake failed", permanent=False)
                logger.warning("Webhook TLS error for host %s: %s", target.host, type(exc).__name__)
            except ConnectionRefusedError:
                last_error = WebhookError("connection_refused", "Connection was refused", permanent=False)
            except ConnectionResetError:
                last_error = WebhookError("connection_reset", "Connection was reset", permanent=False)
            except socket.gaierror:
                last_error = WebhookError("dns_error", "Callback hostname lookup failed", permanent=False)
            except OSError as exc:
                last_error = WebhookError("connection_error", "Webhook network request failed", permanent=False)
                logger.info("Webhook network error for host %s: %s", target.host, type(exc).__name__)
            finally:
                if connection is not None:
                    connection.close()
        raise last_error or WebhookError("connection_error", "No callback address was reachable", permanent=False)
