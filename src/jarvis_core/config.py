"""Local and reverse-proxy configuration.

Jarvis Core binds only to 127.0.0.1. A public deployment is expected behind a
TLS reverse proxy and must use OAuth; public URLs without OAuth are rejected.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from .errors import ConfigurationError

LOOPBACK_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
LOOPBACK_NAMES = frozenset({"127.0.0.1", "::1", "localhost"})


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _validate_public_base_url(value: str) -> str:
    value = value.strip().rstrip("/")
    try:
        parsed = urlsplit(value)
    except ValueError as exc:
        raise ConfigurationError("public_base_url is not a valid URL") from exc
    if parsed.scheme not in {"http", "https"}:
        raise ConfigurationError("public_base_url must use http or https")
    if not parsed.hostname:
        raise ConfigurationError("public_base_url must include a hostname")
    if parsed.username or parsed.password:
        raise ConfigurationError("public_base_url must not contain credentials")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise ConfigurationError("public_base_url must be an origin only (no path, query, or fragment)")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ConfigurationError("public_base_url has an invalid port") from exc
    if port is not None and not 1 <= port <= 65535:
        raise ConfigurationError("public_base_url has an invalid port")
    if parsed.hostname not in LOOPBACK_NAMES and parsed.scheme != "https":
        raise ConfigurationError("public_base_url must use HTTPS outside loopback")
    return value


@dataclass(frozen=True)
class Settings:
    """Immutable runtime settings.

    ``allow_loopback_http_webhooks`` exists only for local development and
    automated tests. Production callbacks must use HTTPS.
    """

    host: str = LOOPBACK_HOST
    port: int = DEFAULT_PORT
    data_dir: Path = field(default_factory=lambda: Path.home() / ".local" / "share" / "jarvis-core")
    db_path: Path | None = None
    public_base_url: str = f"http://{LOOPBACK_HOST}:{DEFAULT_PORT}"
    auth_mode: str = "none"
    oauth_password_hash: str | None = None
    oauth_subject: str = "owner"
    oauth_access_token_ttl_seconds: int = 3600
    oauth_refresh_token_ttl_seconds: int = 30 * 86_400
    oauth_code_ttl_seconds: int = 300
    oauth_pending_ttl_seconds: int = 600
    oauth_max_clients: int = 100
    oauth_login_max_failures: int = 10
    oauth_login_window_seconds: int = 300
    trust_proxy_headers: bool = False
    allow_loopback_http_webhooks: bool = False
    projects_root: Path | None = None
    worktrees_root: Path | None = None
    artifacts_root: Path | None = None
    opencode_binary: str = "opencode"
    opencode_allowed_models: tuple[str, ...] = ("opencode/deepseek-v4.1-flash-free",)
    agent_max_concurrency: int = 1
    agent_cpu_limit: int = 2
    agent_memory_limit_mb: int = 2048
    agent_default_timeout_seconds: int = 1800
    agent_min_timeout_seconds: int = 10
    agent_max_timeout_seconds: int = 7200
    agent_heartbeat_seconds: int = 2
    agent_stale_after_seconds: int = 30
    agent_cancel_grace_seconds: int = 10
    agent_export_session: bool = True
    agent_session_export_timeout_seconds: int = 20
    agent_log_tail_bytes: int = 32 * 1024
    quota_cache_ttl_seconds: int = 60
    quota_history_limit: int = 200
    quota_refresh_timeout_seconds: float = 20.0
    quota_rate_limit_cooldown_seconds: int = 60
    quota_opencode_enabled: bool = True
    codex_quota_enabled: bool = False
    codex_quota_binary: str = "codex"
    codex_quota_home: Path | None = None
    codex_quota_scope: str = "codex-local"
    supervisor_poll_seconds: float = 0.5
    worker_root: Path | None = None
    executor_user: str | None = None
    executor_group: str = "jarvis-worker"
    worker_start_timeout_seconds: int = 30
    worker_heartbeat_stale_seconds: int = 30
    worker_poll_seconds: float = 0.5
    callback_verification_ttl_seconds: int = 600
    callback_challenge_ttl_seconds: int = 300
    subscription_default_ttl_seconds: int = 3600
    subscription_min_ttl_seconds: int = 60
    subscription_max_ttl_seconds: int = 86_400
    max_subscriptions: int = 100
    webhook_timeout_seconds: float = 10.0
    webhook_max_attempts: int = 5
    webhook_retry_base_seconds: float = 2.0
    webhook_retry_max_seconds: float = 60.0
    webhook_max_payload_bytes: int = 256 * 1024
    webhook_secret_rotation_grace_seconds: int = 900
    event_worker_poll_seconds: float = 0.25
    task_min_delay_seconds: float = 0.1
    task_max_delay_seconds: float = 60.0
    log_level: str = "INFO"
    max_request_body_bytes: int = 1024 * 1024
    max_http_sessions: int = 100

    def __post_init__(self) -> None:
        if self.host != LOOPBACK_HOST:
            raise ConfigurationError(
                "Jarvis Core may bind only to 127.0.0.1; public exposure is provided by the reverse proxy."
            )
        if not 1 <= self.port <= 65535:
            raise ConfigurationError(f"Invalid port: {self.port}")
        if self.auth_mode not in {"none", "oauth"}:
            raise ConfigurationError("auth_mode must be 'none' or 'oauth'")
        public_base_url = _validate_public_base_url(self.public_base_url)
        public_host = urlsplit(public_base_url).hostname or ""
        if public_host not in LOOPBACK_NAMES and self.auth_mode != "oauth":
            raise ConfigurationError("A non-loopback public URL requires OAuth authorization")
        if self.auth_mode == "oauth" and not self.oauth_password_hash:
            raise ConfigurationError("OAuth mode requires JARVIS_OAUTH_PASSWORD_HASH")
        if not self.opencode_allowed_models:
            raise ConfigurationError("At least one allowed OpenCode model is required")
        model_pattern = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
        for model in self.opencode_allowed_models:
            if not model_pattern.fullmatch(model):
                raise ConfigurationError(f"Invalid allowed OpenCode model: {model!r}")
        if self.agent_max_concurrency < 1:
            raise ConfigurationError("agent_max_concurrency must be at least 1")
        if self.agent_cpu_limit < 1 or self.agent_memory_limit_mb < 128:
            raise ConfigurationError("Agent CPU/memory limits are invalid")
        if not 1 <= self.agent_min_timeout_seconds <= self.agent_default_timeout_seconds:
            raise ConfigurationError("Agent timeout defaults are invalid")
        if self.agent_default_timeout_seconds > self.agent_max_timeout_seconds:
            raise ConfigurationError("Agent default timeout exceeds the maximum")
        if self.agent_heartbeat_seconds < 1 or self.agent_stale_after_seconds <= self.agent_heartbeat_seconds:
            raise ConfigurationError("Agent heartbeat/stale settings are invalid")
        if not self.is_loopback_public and (self.worker_root is None or not self.executor_user):
            raise ConfigurationError(
                "Public deployment requires JARVIS_WORKER_ROOT and JARVIS_EXECUTOR_USER for UID isolation"
            )
        if not self.executor_group:
            raise ConfigurationError("JARVIS_EXECUTOR_GROUP must not be empty")
        if self.worker_root is not None:
            object.__setattr__(self, "worker_root", Path(self.worker_root).expanduser().resolve())
        if self.worker_start_timeout_seconds < 5 or self.worker_heartbeat_stale_seconds <= 5:
            raise ConfigurationError("Agent worker timeout/staleness settings are invalid")
        if self.oauth_access_token_ttl_seconds <= 0 or self.oauth_refresh_token_ttl_seconds <= 0:
            raise ConfigurationError("OAuth token lifetimes must be positive")
        if self.max_subscriptions <= 0:
            raise ConfigurationError("max_subscriptions must be positive")
        if self.webhook_max_attempts < 1:
            raise ConfigurationError("webhook_max_attempts must be at least 1")
        if self.webhook_max_payload_bytes > 256 * 1024:
            raise ConfigurationError("Webhook payloads above the MCP Events limit (256 KiB) are not supported")
        if self.task_min_delay_seconds > self.task_max_delay_seconds:
            raise ConfigurationError("task delay bounds are inverted")
        if self.quota_cache_ttl_seconds < 1 or not 1 <= self.quota_history_limit <= 1000:
            raise ConfigurationError("Quota cache/history settings are invalid")
        if not 1.0 <= self.quota_refresh_timeout_seconds <= 120.0:
            raise ConfigurationError("Quota refresh timeout must be between 1 and 120 seconds")
        if self.quota_rate_limit_cooldown_seconds < 1:
            raise ConfigurationError("Quota rate-limit cooldown must be positive")
        if not re.fullmatch(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$", self.codex_quota_scope):
            raise ConfigurationError("codex_quota_scope must be an opaque local identifier")
        if self.codex_quota_enabled and self.codex_quota_home is None:
            raise ConfigurationError("Codex quota collection requires a separate private HOME")
        if not self.codex_quota_binary or "/" in self.codex_quota_binary or self.codex_quota_binary.startswith("-"):
            raise ConfigurationError("codex_quota_binary must be a plain executable name")
        object.__setattr__(self, "public_base_url", public_base_url)
        object.__setattr__(self, "data_dir", Path(self.data_dir).expanduser().resolve())
        if self.db_path is None:
            object.__setattr__(self, "db_path", self.data_dir / "jarvis.db")
        else:
            object.__setattr__(self, "db_path", Path(self.db_path).expanduser().resolve())
        if self.projects_root is not None:
            object.__setattr__(self, "projects_root", Path(self.projects_root).expanduser().resolve())
        if self.worktrees_root is not None:
            object.__setattr__(self, "worktrees_root", Path(self.worktrees_root).expanduser().resolve())
        if self.artifacts_root is not None:
            object.__setattr__(self, "artifacts_root", Path(self.artifacts_root).expanduser().resolve())
        if self.codex_quota_home is not None:
            object.__setattr__(self, "codex_quota_home", Path(self.codex_quota_home).expanduser().resolve())

    @property
    def database_path(self) -> Path:
        assert self.db_path is not None
        return self.db_path

    @property
    def resolved_projects_root(self) -> Path | None:
        return self.projects_root

    @property
    def worker_isolated(self) -> bool:
        return self.worker_root is not None and bool(self.executor_user)

    @property
    def resolved_worktrees_root(self) -> Path:
        if self.worktrees_root is not None:
            return self.worktrees_root
        if self.worker_root is not None:
            return self.worker_root / "worktrees"
        return self.data_dir / "agent-worktrees"

    @property
    def resolved_artifacts_root(self) -> Path:
        if self.artifacts_root is not None:
            return self.artifacts_root
        if self.worker_root is not None:
            return self.worker_root / "tasks"
        return self.data_dir / "agent-tasks"

    @property
    def secret_key_path(self) -> Path:
        return self.data_dir / "secrets.key"

    @property
    def public_mcp_url(self) -> str:
        return self.public_base_url + "/mcp"

    @property
    def public_host(self) -> str:
        return urlsplit(self.public_base_url).netloc

    @property
    def public_origin(self) -> str:
        parsed = urlsplit(self.public_base_url)
        return f"{parsed.scheme}://{parsed.netloc}"

    @property
    def is_loopback_public(self) -> bool:
        return (urlsplit(self.public_base_url).hostname or "") in LOOPBACK_NAMES

    @classmethod
    def from_env(cls) -> Settings:
        data_dir = Path(os.environ.get("JARVIS_DATA_DIR", Path.home() / ".local" / "share" / "jarvis-core"))
        db_raw = os.environ.get("JARVIS_DB_PATH")
        port = int(os.environ.get("JARVIS_PORT", DEFAULT_PORT))
        allow_http = _env_bool("JARVIS_ALLOW_LOOPBACK_HTTP_WEBHOOKS", False)
        return cls(
            host=os.environ.get("JARVIS_HOST", LOOPBACK_HOST),
            port=port,
            data_dir=data_dir,
            db_path=Path(db_raw) if db_raw else None,
            public_base_url=os.environ.get("JARVIS_PUBLIC_BASE_URL", f"http://{LOOPBACK_HOST}:{port}"),
            auth_mode=os.environ.get("JARVIS_AUTH_MODE", "none"),
            oauth_password_hash=os.environ.get("JARVIS_OAUTH_PASSWORD_HASH"),
            oauth_subject=os.environ.get("JARVIS_OAUTH_SUBJECT", "owner"),
            oauth_access_token_ttl_seconds=int(os.environ.get("JARVIS_OAUTH_ACCESS_TOKEN_TTL_SECONDS", 3600)),
            oauth_refresh_token_ttl_seconds=int(os.environ.get("JARVIS_OAUTH_REFRESH_TOKEN_TTL_SECONDS", 30 * 86_400)),
            trust_proxy_headers=_env_bool("JARVIS_TRUST_PROXY_HEADERS", False),
            allow_loopback_http_webhooks=allow_http,
            projects_root=Path(os.environ["JARVIS_PROJECTS_ROOT"]) if os.environ.get("JARVIS_PROJECTS_ROOT") else None,
            worktrees_root=Path(os.environ["JARVIS_WORKTREES_ROOT"])
            if os.environ.get("JARVIS_WORKTREES_ROOT")
            else None,
            artifacts_root=Path(os.environ["JARVIS_ARTIFACTS_ROOT"])
            if os.environ.get("JARVIS_ARTIFACTS_ROOT")
            else None,
            opencode_binary=os.environ.get("JARVIS_OPENCODE_BIN", "opencode"),
            opencode_allowed_models=tuple(
                model.strip()
                for model in os.environ.get(
                    "JARVIS_OPENCODE_ALLOWED_MODELS", "opencode/deepseek-v4.1-flash-free"
                ).split(",")
                if model.strip()
            ),
            agent_max_concurrency=int(os.environ.get("JARVIS_AGENT_MAX_CONCURRENCY", 1)),
            agent_cpu_limit=int(os.environ.get("JARVIS_AGENT_CPU_LIMIT", 2)),
            agent_memory_limit_mb=int(os.environ.get("JARVIS_AGENT_MEMORY_LIMIT_MB", 2048)),
            agent_min_timeout_seconds=int(os.environ.get("JARVIS_AGENT_MIN_TIMEOUT_SECONDS", 10)),
            agent_default_timeout_seconds=int(os.environ.get("JARVIS_AGENT_DEFAULT_TIMEOUT_SECONDS", 1800)),
            agent_max_timeout_seconds=int(os.environ.get("JARVIS_AGENT_MAX_TIMEOUT_SECONDS", 7200)),
            agent_heartbeat_seconds=int(os.environ.get("JARVIS_AGENT_HEARTBEAT_SECONDS", 2)),
            agent_stale_after_seconds=int(os.environ.get("JARVIS_AGENT_STALE_AFTER_SECONDS", 30)),
            agent_cancel_grace_seconds=int(os.environ.get("JARVIS_AGENT_CANCEL_GRACE_SECONDS", 10)),
            agent_export_session=_env_bool("JARVIS_AGENT_EXPORT_SESSION", True),
            quota_cache_ttl_seconds=int(os.environ.get("JARVIS_QUOTA_CACHE_TTL_SECONDS", 60)),
            quota_history_limit=int(os.environ.get("JARVIS_QUOTA_HISTORY_LIMIT", 200)),
            quota_refresh_timeout_seconds=float(os.environ.get("JARVIS_QUOTA_REFRESH_TIMEOUT_SECONDS", 20)),
            quota_rate_limit_cooldown_seconds=int(os.environ.get("JARVIS_QUOTA_RATE_LIMIT_COOLDOWN_SECONDS", 60)),
            quota_opencode_enabled=_env_bool("JARVIS_QUOTA_OPENCODE_ENABLED", True),
            codex_quota_enabled=_env_bool("JARVIS_CODEX_QUOTA_ENABLED", False),
            codex_quota_binary=os.environ.get("JARVIS_CODEX_QUOTA_BIN", "codex"),
            codex_quota_home=Path(os.environ["JARVIS_CODEX_QUOTA_HOME"])
            if os.environ.get("JARVIS_CODEX_QUOTA_HOME")
            else None,
            codex_quota_scope=os.environ.get("JARVIS_CODEX_QUOTA_SCOPE", "codex-local"),
            supervisor_poll_seconds=float(os.environ.get("JARVIS_SUPERVISOR_POLL_SECONDS", 0.5)),
            worker_root=Path(os.environ["JARVIS_WORKER_ROOT"]) if os.environ.get("JARVIS_WORKER_ROOT") else None,
            executor_user=os.environ.get("JARVIS_EXECUTOR_USER"),
            executor_group=os.environ.get("JARVIS_EXECUTOR_GROUP", "jarvis-worker"),
            worker_start_timeout_seconds=int(os.environ.get("JARVIS_WORKER_START_TIMEOUT_SECONDS", 30)),
            worker_heartbeat_stale_seconds=int(os.environ.get("JARVIS_WORKER_HEARTBEAT_STALE_SECONDS", 30)),
            worker_poll_seconds=float(os.environ.get("JARVIS_WORKER_POLL_SECONDS", 0.5)),
            log_level=os.environ.get("JARVIS_LOG_LEVEL", "INFO").upper(),
        )
