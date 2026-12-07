"""SSH-free self-update coordination with owner password confirmation.

Flow:
1. Jarvis calls MCP tool ``check_core_updates`` or ``request_core_update(target="latest")``.
2. Core queries GitHub Releases for the fixed repository ``Beykus-Y/Jarvis-Core``,
   validates the offline bundle asset and its SHA-256 from ``SHA256SUMS``, and
   creates a short-lived pending confirmation record.
3. Core returns a confirmation URL under ``/oauth/update-confirm`` (already
   proxied by Nginx with rate limiting).
4. The owner opens the link, reviews the target release/commit/SHA-256, and
   confirms with the existing Jarvis owner password (``JARVIS_OAUTH_PASSWORD_HASH``).
5. Core writes the confirmed request atomically to ``<data_dir>/update-requests/<id>.json``.
6. The independent root-owned ``jarvis-core-updater`` systemd path/service picks
   up the request, downloads and verifies the release from GitHub, applies it
   under the maintenance fence (with automatic rollback on failure), and writes
   a ``TerminalOutcome`` to ``/var/lib/jarvis-core-updater/update-outbox``.
7. Core imports the outbox file and delivers ``update.terminal`` via webhook.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import http.client
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlencode, urlsplit

from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

from . import __version__
from .auth import verify_password
from .config import Settings
from .installed_identity import get_installed_identity
from .timeutil import iso_in, isoformat, parse_iso, utcnow
from .update_events import UPDATE_EVENT_NAME, UpdateOutcomeError, read_update_outbox

logger = logging.getLogger(__name__)

GITHUB_REPOSITORY = "Beykus-Y/Jarvis-Core"
GITHUB_API_HOST = "api.github.com"
GITHUB_READ_TOKEN_FILE = Path("/etc/jarvis-core-updater/github-read-token")
GH_AUTH_HELP = (
    "GitHub CLI (gh) is not authenticated for private repository Beykus-Y/Jarvis-Core. "
    "Authenticate with 'gh auth login' (with 'repo' scope) and re-run bootstrap-install.sh."
)
ALLOWED_DOWNLOAD_HOSTS = frozenset(
    {
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
        "api.github.com",
    }
)
APP_ASSET_RE = re.compile(r"^jarvis-core-offline-([a-f0-9]{40})\.tar\.zst$")
UPDATER_ASSET_RE = re.compile(r"^jarvis-core-updater-runtime-([a-f0-9]{40})\.tar\.zst$")
SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
COMMIT_RE = re.compile(r"^[a-f0-9]{40}$")
UPDATE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,95}$")
TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
PENDING_TTL_SECONDS = 30 * 60
MAX_PENDING_REQUESTS = 16
MAX_GITHUB_JSON_BYTES = 1024 * 1024
MAX_SUMS_BYTES = 64 * 1024
STABLE_VERSION_RE = re.compile(r"^v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")


def _stable_version_tuple(value: str) -> tuple[int, int, int] | None:
    """Parse only stable numeric release versions; unknown formats stay conservative."""
    match = STABLE_VERSION_RE.fullmatch(value.strip())
    return tuple(map(int, match.groups())) if match else None


class SelfUpdateError(ValueError):
    """Raised when release lookup or update request validation fails."""


@dataclass(frozen=True)
class ReleaseCandidate:
    tag: str
    commit: str
    asset_name: str
    asset_sha256: str
    updater_asset_name: str | None
    updater_asset_sha256: str | None
    published_at: str
    html_url: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "repository": GITHUB_REPOSITORY,
            "tag": self.tag,
            "commit": self.commit,
            "asset_name": self.asset_name,
            "asset_sha256": self.asset_sha256,
            "updater_asset_name": self.updater_asset_name,
            "updater_asset_sha256": self.updater_asset_sha256,
            "published_at": self.published_at,
            "html_url": self.html_url,
        }


class ReleaseSource(Protocol):
    def resolve_release(self, target: str = "latest") -> ReleaseCandidate: ...


def _https_get_bytes(
    url: str, *, accept: str = "application/octet-stream", timeout: float = 15.0, max_bytes: int
) -> bytes:
    """Fetch HTTPS URL from fixed GitHub hosts only, following at most 3 safe redirects."""
    current = url
    for _ in range(4):
        parsed = urlsplit(current)
        if parsed.scheme != "https" or parsed.hostname not in ALLOWED_DOWNLOAD_HOSTS:
            raise SelfUpdateError(f"Disallowed release host: {parsed.hostname}")
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        conn = http.client.HTTPSConnection(parsed.hostname, parsed.port or 443, timeout=timeout)
        try:
            headers = {
                "Accept": accept,
                "User-Agent": f"jarvis-core/{__version__}",
            }
            if parsed.hostname == GITHUB_API_HOST:
                headers["X-GitHub-Api-Version"] = "2022-11-28"
            conn.request("GET", path, headers=headers)
            resp = conn.getresponse()
            if resp.status in {301, 302, 303, 307, 308}:
                location = resp.getheader("Location")
                resp.read()
                if not location:
                    raise SelfUpdateError("GitHub redirect missing Location header")
                current = location
                continue
            if resp.status != 200:
                resp.read()
                raise SelfUpdateError(f"GitHub returned HTTP {resp.status} for release metadata")
            raw = resp.read(max_bytes + 1)
            if len(raw) > max_bytes:
                raise SelfUpdateError("GitHub release metadata exceeded size limit")
            return raw
        except (OSError, http.client.HTTPException) as exc:
            raise SelfUpdateError("Unable to reach GitHub Releases") from exc
        finally:
            conn.close()
    raise SelfUpdateError("Too many redirects while fetching GitHub Release metadata")


def parse_sha256sums(text: str) -> dict[str, str]:
    sums: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        digest = parts[0].lower()
        filename = parts[-1].lstrip("*")
        if SHA256_RE.fullmatch(digest):
            sums[Path(filename).name] = digest
    return sums


def _read_github_token(token_file: Path | None) -> str | None:
    if token_file is None or not token_file.is_file() or token_file.is_symlink():
        return None
    try:
        token = token_file.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return token or None


def _gh_subprocess_env(token_file: Path | None) -> dict[str, str]:
    env = os.environ.copy()
    token = _read_github_token(token_file)
    if token:
        env["GH_TOKEN"] = token
    env.setdefault("GH_PROMPT_DISABLED", "1")
    return env


class GitHubReleaseSource:
    """Read-only GitHub Releases lookup for the fixed Jarvis-Core repository.

    Prefers GitHub CLI (``gh api`` and ``gh release download``) so private
    repositories work seamlessly with existing ``gh`` authentication or the
    bootstrap-provisioned read token at ``/etc/jarvis-core-updater/github-read-token``.
    """

    def __init__(
        self,
        *,
        timeout_seconds: float = 20.0,
        token_file: Path | None = GITHUB_READ_TOKEN_FILE,
        gh_bin: str | None = None,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.token_file = token_file
        self._gh_bin = gh_bin

    def _resolve_gh(self) -> str | None:
        if self._gh_bin is not None:
            return self._gh_bin or None
        return shutil.which("gh")

    def _run_gh(self, args: list[str]) -> subprocess.CompletedProcess[bytes]:
        gh = self._resolve_gh()
        if not gh:
            raise SelfUpdateError("GitHub CLI (gh) is not installed")
        try:
            proc = subprocess.run(
                [gh, *args],
                env=_gh_subprocess_env(self.token_file),
                capture_output=True,
                timeout=self.timeout_seconds,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SelfUpdateError("Unable to reach GitHub Releases via gh CLI") from exc
        if proc.returncode != 0:
            stderr = proc.stderr.decode("utf-8", errors="replace").strip().lower()
            if any(hint in stderr for hint in ("not logged into", "authentication", "401", "403", "404", "not found")):
                raise SelfUpdateError(GH_AUTH_HELP)
            raise SelfUpdateError("GitHub CLI release lookup failed")
        return proc

    def _get_json(self, api_path: str) -> Any:
        if self._resolve_gh():
            proc = self._run_gh(["api", "-H", "Accept: application/vnd.github+json", api_path])
            if len(proc.stdout) > MAX_GITHUB_JSON_BYTES:
                raise SelfUpdateError("GitHub release metadata exceeded size limit")
            try:
                return json.loads(proc.stdout.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise SelfUpdateError("GitHub Releases API returned invalid JSON") from exc

        url = f"https://{GITHUB_API_HOST}{api_path}"
        raw = _https_get_bytes(
            url,
            accept="application/vnd.github+json",
            timeout=self.timeout_seconds,
            max_bytes=MAX_GITHUB_JSON_BYTES,
        )
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SelfUpdateError("GitHub Releases API returned invalid JSON") from exc

    def _download_sums(self, tag: str, fallback_url: str) -> str:
        if self._resolve_gh():
            with tempfile.TemporaryDirectory(prefix="jarvis-gh-sums-") as tmp:
                self._run_gh(
                    [
                        "release",
                        "download",
                        tag,
                        "--repo",
                        GITHUB_REPOSITORY,
                        "--pattern",
                        "SHA256SUMS",
                        "--dir",
                        tmp,
                    ]
                )
                sums_path = Path(tmp) / "SHA256SUMS"
                if not sums_path.is_file() or sums_path.stat().st_size > MAX_SUMS_BYTES:
                    raise SelfUpdateError(f"Release {tag} SHA256SUMS is missing or oversized")
                return sums_path.read_text(encoding="utf-8")

        sums_raw = _https_get_bytes(fallback_url, timeout=self.timeout_seconds, max_bytes=MAX_SUMS_BYTES)
        return sums_raw.decode("utf-8")

    def _candidate_from_release(self, release: Mapping[str, Any]) -> ReleaseCandidate:
        tag = str(release.get("tag_name") or "").strip()
        if not TAG_RE.fullmatch(tag):
            raise SelfUpdateError("Release tag is missing or invalid")
        assets = release.get("assets")
        if not isinstance(assets, list):
            raise SelfUpdateError("Release has no assets list")

        app_name: str | None = None
        commit: str | None = None
        updater_name: str | None = None
        sums_url: str | None = None

        for asset in assets:
            if not isinstance(asset, dict):
                continue
            name = str(asset.get("name") or "")
            download_url = str(asset.get("browser_download_url") or "")
            app_match = APP_ASSET_RE.fullmatch(name)
            if app_match:
                app_name = name
                commit = app_match.group(1)
            updater_match = UPDATER_ASSET_RE.fullmatch(name)
            if updater_match:
                updater_name = name
            if name == "SHA256SUMS" and download_url:
                sums_url = download_url

        if not app_name or not commit:
            raise SelfUpdateError(f"Release {tag} does not contain an Ubuntu 22.04 / Python 3.10 offline bundle")
        if not sums_url:
            raise SelfUpdateError(f"Release {tag} is missing SHA256SUMS")

        sums_text = self._download_sums(tag, sums_url)
        sums = parse_sha256sums(sums_text)
        app_sha = sums.get(app_name)
        if not app_sha:
            raise SelfUpdateError(f"SHA256SUMS for release {tag} does not include {app_name}")
        updater_sha = sums.get(updater_name) if updater_name else None
        if updater_name and not updater_sha:
            updater_name = None

        return ReleaseCandidate(
            tag=tag,
            commit=commit,
            asset_name=app_name,
            asset_sha256=app_sha,
            updater_asset_name=updater_name,
            updater_asset_sha256=updater_sha,
            published_at=str(release.get("published_at") or ""),
            html_url=str(release.get("html_url") or f"https://github.com/{GITHUB_REPOSITORY}/releases/tag/{tag}"),
        )

    def resolve_release(self, target: str = "latest") -> ReleaseCandidate:
        normalized = (target or "latest").strip()
        if normalized == "latest":
            release = self._get_json(f"/repos/{GITHUB_REPOSITORY}/releases/latest")
            if not isinstance(release, dict):
                raise SelfUpdateError("Latest release response is not an object")
            return self._candidate_from_release(release)
        if COMMIT_RE.fullmatch(normalized):
            releases = self._get_json(f"/repos/{GITHUB_REPOSITORY}/releases?per_page=20")
            if not isinstance(releases, list):
                raise SelfUpdateError("Releases list response is invalid")
            for release in releases:
                if not isinstance(release, dict):
                    continue
                try:
                    candidate = self._candidate_from_release(release)
                except SelfUpdateError:
                    continue
                if candidate.commit == normalized:
                    return candidate
            raise SelfUpdateError(f"No published GitHub Release found for commit {normalized}")
        if TAG_RE.fullmatch(normalized):
            release = self._get_json(f"/repos/{GITHUB_REPOSITORY}/releases/tags/{normalized}")
            if not isinstance(release, dict):
                raise SelfUpdateError(f"Release {normalized} not found")
            return self._candidate_from_release(release)
        raise SelfUpdateError("Target must be 'latest', a valid release tag, or a 40-char commit SHA")


class SelfUpdateManager:
    """Manages pending update requests, owner password confirmation, and updater handoff."""

    def __init__(
        self,
        settings: Settings,
        *,
        release_source: ReleaseSource | None = None,
    ) -> None:
        self.settings = settings
        self.release_source: ReleaseSource = release_source or GitHubReleaseSource()
        self.pending_dir = settings.data_dir / "update-pending"
        self.requests_dir = settings.data_dir / "update-requests"
        self._login_attempts: dict[str, deque[float]] = {}

    def _ensure_dirs(self) -> None:
        self.pending_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.requests_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    def _cleanup_expired_pending(self) -> None:
        if not self.pending_dir.is_dir():
            return
        now = utcnow()
        for path in list(self.pending_dir.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if parse_iso(data["expires_at"]) <= now:
                    path.unlink(missing_ok=True)
            except Exception:  # noqa: BLE001
                path.unlink(missing_ok=True)

    @staticmethod
    def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(prefix=".upd-", suffix=".tmp", dir=path.parent)
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(raw)
                handle.flush()
                os.fchmod(handle.fileno(), 0o600)
                os.fsync(handle.fileno())
            os.replace(tmp_path, path)
        finally:
            tmp_path.unlink(missing_ok=True)

    def check_updates(self, target: str = "latest") -> dict[str, Any]:
        candidate = self.release_source.resolve_release(target)
        installed = get_installed_identity()
        current_commit = installed["core"]["commit"]
        is_current = candidate.commit == current_commit if current_commit != "unknown" else None
        current_version = installed["core"]["version"]
        current_version_tuple = _stable_version_tuple(current_version)
        candidate_version_tuple = _stable_version_tuple(candidate.tag)
        installed_is_newer = (
            current_version_tuple is not None
            and candidate_version_tuple is not None
            and current_version_tuple > candidate_version_tuple
        )
        release_payload = candidate.to_dict()
        return {
            "current_version": current_version,
            "installed": installed,
            "candidate": release_payload if is_current is False and not installed_is_newer else None,
            "latest_release": release_payload,
            "candidate_is_installed": is_current,
            "update_available": False if installed_is_newer else (not is_current if is_current is not None else None),
            "update_suppressed_reason": "installed_version_newer" if installed_is_newer else None,
            "webhook_event": UPDATE_EVENT_NAME,
        }

    def create_update_request(self, target: str = "latest", worker_slots: int | None = None) -> dict[str, Any]:
        if worker_slots is not None and (type(worker_slots) is not int or worker_slots not in {1, 2, 3}):
            raise SelfUpdateError("worker_slots must be an integer from 1 through 3")
        self._ensure_dirs()
        self._cleanup_expired_pending()
        if len(list(self.pending_dir.glob("*.json"))) >= MAX_PENDING_REQUESTS:
            raise SelfUpdateError("Too many pending update requests; confirm or wait for expiry")

        candidate = self.release_source.resolve_release(target)
        if worker_slots is not None:
            installed_core = get_installed_identity().get("core", {})
            installed_commit = installed_core.get("commit") if isinstance(installed_core, Mapping) else None
            if not isinstance(installed_commit, str) or not COMMIT_RE.fullmatch(installed_commit):
                raise SelfUpdateError("Cannot change worker slots when the installed release SHA is unknown")
            if candidate.commit == installed_commit:
                raise SelfUpdateError(
                    "Changing worker slots on the currently installed release is unsupported; request a distinct release"
                )
        update_id = f"upd_{secrets.token_hex(12)}"
        confirm_token = secrets.token_urlsafe(24)
        token_hash = hashlib.sha256(confirm_token.encode("utf-8")).hexdigest()
        now = utcnow()
        expires_at = iso_in(PENDING_TTL_SECONDS)

        pending_record = {
            "schema_version": 2 if worker_slots is not None else 1,
            "update_id": update_id,
            "repository": GITHUB_REPOSITORY,
            "release_tag": candidate.tag,
            "commit": candidate.commit,
            "asset_name": candidate.asset_name,
            "asset_sha256": candidate.asset_sha256,
            "updater_asset_name": candidate.updater_asset_name,
            "updater_asset_sha256": candidate.updater_asset_sha256,
            "published_at": candidate.published_at,
            "html_url": candidate.html_url,
            "confirm_token_hash": token_hash,
            "created_at": isoformat(now),
            "expires_at": expires_at,
        }
        if worker_slots is not None:
            pending_record["worker_slots"] = worker_slots
        self._atomic_write_json(self.pending_dir / f"{update_id}.json", pending_record)

        base = self.settings.public_base_url.rstrip("/")
        query = urlencode({"id": update_id, "token": confirm_token})
        confirm_url = f"{base}/oauth/update-confirm?{query}"
        response = {
            "update_id": update_id,
            "status": "pending_owner_confirmation",
            "repository": GITHUB_REPOSITORY,
            "release_tag": candidate.tag,
            "commit": candidate.commit,
            "asset_name": candidate.asset_name,
            "asset_sha256": candidate.asset_sha256,
            "expires_at": expires_at,
            "confirm_url": confirm_url,
            "webhook_event": UPDATE_EVENT_NAME,
            "instructions": (
                "Send confirm_url to the owner. After the owner confirms with their Jarvis password, "
                "the independent updater will apply the update without SSH and emit an update.terminal webhook."
            ),
        }
        if worker_slots is not None:
            response["worker_slots"] = worker_slots
            response["instructions"] += (
                f" Requested worker slots: {worker_slots}; this setting is applied only if the installed "
                "runtime reports matching control and worker limits after restart."
            )
        return response

    def load_pending(self, update_id: str, confirm_token: str) -> dict[str, Any] | None:
        if not UPDATE_ID_RE.fullmatch(update_id) or not confirm_token:
            return None
        path = self.pending_dir / f"{update_id}.json"
        if not path.is_file() or path.is_symlink():
            return None
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return None
        if parse_iso(record["expires_at"]) <= utcnow():
            path.unlink(missing_ok=True)
            return None
        expected_hash = str(record.get("confirm_token_hash") or "")
        actual_hash = hashlib.sha256(confirm_token.encode("utf-8")).hexdigest()
        if not hmac.compare_digest(expected_hash, actual_hash):
            return None
        return record

    def approve_pending(self, update_id: str, confirm_token: str, password: str) -> dict[str, Any]:
        if self.settings.auth_mode == "oauth":
            if not self.settings.oauth_password_hash or not verify_password(
                self.settings.oauth_password_hash, password
            ):
                raise SelfUpdateError("Invalid owner password")
        elif self.settings.oauth_password_hash and not verify_password(self.settings.oauth_password_hash, password):
            raise SelfUpdateError("Invalid owner password")

        record = self.load_pending(update_id, confirm_token)
        if record is None:
            raise SelfUpdateError("Update confirmation link is invalid or expired")
        expected_schema = 2 if "worker_slots" in record else 1
        if type(record.get("schema_version")) is not int or record.get("schema_version") != expected_schema:
            raise SelfUpdateError("Pending update request schema is invalid")
        if "worker_slots" in record and (
            type(record["worker_slots"]) is not int or record["worker_slots"] not in {1, 2, 3}
        ):
            raise SelfUpdateError("Pending worker slot selection is invalid")

        approved_payload = {
            "schema_version": record["schema_version"],
            "update_id": record["update_id"],
            "repository": record["repository"],
            "release_tag": record["release_tag"],
            "commit": record["commit"],
            "asset_name": record["asset_name"],
            "asset_sha256": record["asset_sha256"],
            "updater_asset_name": record.get("updater_asset_name"),
            "updater_asset_sha256": record.get("updater_asset_sha256"),
            "approved_at": isoformat(utcnow()),
            "expires_at": record["expires_at"],
        }
        if "worker_slots" in record:
            approved_payload["worker_slots"] = record["worker_slots"]
        self._ensure_dirs()
        self._atomic_write_json(self.requests_dir / f"{update_id}.json", approved_payload)
        (self.pending_dir / f"{update_id}.json").unlink(missing_ok=True)
        logger.info("Owner confirmed core update %s (%s)", update_id, record["release_tag"])
        return approved_payload

    def cancel_pending(self, update_id: str, confirm_token: str) -> bool:
        record = self.load_pending(update_id, confirm_token)
        if record is None:
            return False
        (self.pending_dir / f"{update_id}.json").unlink(missing_ok=True)
        return True

    def check_rate_limit(self, client_key: str) -> bool:
        now = time.monotonic()
        bucket = self._login_attempts.setdefault(client_key, deque())
        window = float(self.settings.oauth_login_window_seconds)
        while bucket and now - bucket[0] > window:
            bucket.popleft()
        if len(bucket) >= self.settings.oauth_login_max_failures:
            return False
        bucket.append(now)
        return True

    def _read_status_request(self, update_id: str, *, pending: bool) -> dict[str, str] | None:
        directory = self.pending_dir if pending else self.requests_dir
        timestamp = "expires_at" if pending else "approved_at"
        try:
            record = json.loads((directory / f"{update_id}.json").read_text(encoding="utf-8"))
            if not isinstance(record, dict) or record.get("update_id") != update_id:
                return None
            tag = record.get("release_tag")
            commit = record.get("commit")
            time_value = record.get(timestamp)
            if (
                not isinstance(tag, str)
                or not TAG_RE.fullmatch(tag)
                or not isinstance(commit, str)
                or not COMMIT_RE.fullmatch(commit)
                or not isinstance(time_value, str)
            ):
                return None
            parsed = parse_iso(time_value)
            if parsed.tzinfo is None or (pending and parsed <= utcnow()):
                return None
            return {"update_id": update_id, "release_tag": tag, "commit": commit, timestamp: time_value}
        except (OSError, UnicodeError, ValueError, OverflowError):
            return None

    def get_status(self, update_id: str | None = None) -> dict[str, Any]:
        """Report observed records without cleaning pending files or inferring an outcome."""
        if update_id is not None and not UPDATE_ID_RE.fullmatch(update_id):
            raise SelfUpdateError("Invalid update_id")

        outbox_available = True
        try:
            outcomes = read_update_outbox()
        except (OSError, UpdateOutcomeError):
            outbox_available = False
            outcomes = []

        if update_id is not None:
            recovery = {
                "assessment": "indeterminate",
                "terminal_evidence": "not_observed" if outbox_available else "unavailable",
                "writer_exclusivity": "unverified",
            }
            for outcome in outcomes:
                if outcome["update_id"] == update_id:
                    return {
                        "update_id": update_id,
                        "status": outcome["status"],
                        "outcome": outcome,
                        "recovery": {**recovery, "assessment": "terminal_recorded", "terminal_evidence": "persisted"},
                    }
            for pending, status in ((False, "approved_queued"), (True, "pending_owner_confirmation")):
                record = self._read_status_request(update_id, pending=pending)
                if record is not None:
                    return {
                        **record,
                        "status": status,
                        "recovery": {**recovery, "assessment": "request_visible"},
                    }
            # The root updater consumes a request before applying it. No visible
            # record therefore proves neither a nonexistent ID nor a stopped writer.
            return {"update_id": update_id, "status": "not_found", "recovery": recovery}

        def requests(pending: bool) -> list[dict[str, str]]:
            directory = self.pending_dir if pending else self.requests_dir
            return [
                record
                for path in sorted(directory.glob("*.json"))
                if UPDATE_ID_RE.fullmatch(path.stem)
                if (record := self._read_status_request(path.stem, pending=pending)) is not None
            ]

        installed = get_installed_identity()
        return {
            "current_version": installed["core"]["version"],
            "installed": installed,
            "pending": requests(True),
            "queued": requests(False),
            "recent_outcomes": outcomes[-10:],
            "outbox_read": "ok" if outbox_available else "unavailable",
        }


def _render_confirm_page(
    *,
    record: Mapping[str, Any] | None,
    confirm_token: str = "",
    error: str | None = None,
    message: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    if message:
        body = f"<h1>Jarvis Core Update</h1><p class='ok'>{html.escape(message)}</p>"
    elif record is None:
        body = f"<h1>Jarvis Core Update</h1><p class='err'>{html.escape(error or 'Confirmation link is invalid or expired.')}</p>"
    else:
        err_html = f"<p class='err'>{html.escape(error)}</p>" if error else ""
        body = (
            "<h1>Confirm Jarvis Core Update</h1>"
            f"{err_html}"
            "<dl>"
            f"<dt>Release</dt><dd>{html.escape(str(record['release_tag']))}</dd>"
            f"<dt>Commit</dt><dd><code>{html.escape(str(record['commit']))}</code></dd>"
            f"<dt>Bundle</dt><dd><code>{html.escape(str(record['asset_name']))}</code></dd>"
            f"<dt>SHA-256</dt><dd><code>{html.escape(str(record['asset_sha256']))}</code></dd>"
            + (
                f"<dt>Worker slots</dt><dd>{html.escape(str(record['worker_slots']))}</dd>"
                if "worker_slots" in record
                else ""
            )
            + f"<dt>Expires</dt><dd>{html.escape(str(record['expires_at']))}</dd>"
            "</dl>"
            "<form method='post' action='/oauth/update-confirm'>"
            f"<input type='hidden' name='id' value='{html.escape(str(record['update_id']))}'>"
            f"<input type='hidden' name='token' value='{html.escape(confirm_token)}'>"
            "<label for='password'>Owner password</label>"
            "<input id='password' name='password' type='password' autocomplete='current-password' required>"
            "<div class='actions'>"
            "<button type='submit' name='action' value='approve'>Confirm &amp; Apply Update</button>"
            "<button type='submit' name='action' value='cancel' class='secondary'>Cancel</button>"
            "</div>"
            "</form>"
        )
    doc = (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>Jarvis Core Update Confirmation</title>"
        "<style>"
        "body{font-family:system-ui,sans-serif;max-width:560px;margin:48px auto;padding:0 16px;color:#111;}"
        "code{word-break:break-all;background:#f3f4f6;padding:2px 4px;border-radius:4px;font-size:.9em;}"
        "dl{display:grid;grid-template-columns:96px 1fr;gap:8px 12px;margin:20px 0;}"
        "dt{font-weight:600;color:#444;}dd{margin:0;}"
        "label{display:block;font-weight:600;margin:16px 0 6px;}"
        "input[type=password]{width:100%;padding:10px;font-size:16px;box-sizing:border-box;}"
        ".actions{display:flex;gap:12px;margin-top:16px;}"
        "button{padding:10px 16px;font-size:15px;cursor:pointer;background:#111;color:#fff;border:0;border-radius:6px;}"
        "button.secondary{background:#e5e7eb;color:#111;}"
        ".err{color:#b91c1c;font-weight:600;}.ok{color:#15803d;font-weight:600;}"
        "</style></head><body>"
        f"{body}</body></html>"
    )
    return HTMLResponse(
        doc,
        status_code=status_code,
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'",
            "X-Frame-Options": "DENY",
            "X-Content-Type-Options": "nosniff",
        },
    )


def register_update_confirm_route(mcp: Any, manager: SelfUpdateManager) -> None:
    """Register /oauth/update-confirm on the Starlette/MCP app (works with existing Nginx /oauth/ proxy)."""

    def _client_key(request: Request) -> str:
        if manager.settings.trust_proxy_headers:
            forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
            if forwarded:
                return forwarded
        return request.client.host if request.client else "unknown"

    @mcp.custom_route("/oauth/update-confirm", methods=["GET", "POST"])
    async def update_confirm(request: Request) -> Response:
        if request.method == "GET":
            update_id = request.query_params.get("id", "")
            token = request.query_params.get("token", "")
            record = manager.load_pending(update_id, token)
            if record is None:
                return _render_confirm_page(record=None, status_code=404)
            return _render_confirm_page(record=record, confirm_token=token)

        if not manager.check_rate_limit(_client_key(request)):
            return _render_confirm_page(
                record=None,
                error="Too many attempts. Please wait and try again.",
                status_code=429,
            )

        form = await request.form()
        update_id = str(form.get("id") or "")
        token = str(form.get("token") or "")
        action = str(form.get("action") or "approve")
        password = str(form.get("password") or "")

        if action == "cancel":
            cancelled = manager.cancel_pending(update_id, token)
            if not cancelled:
                return _render_confirm_page(record=None, status_code=404)
            return _render_confirm_page(record=None, message="Update request cancelled.")

        try:
            approved = manager.approve_pending(update_id, token, password)
        except SelfUpdateError as exc:
            record = manager.load_pending(update_id, token)
            status = 403 if record is not None else 404
            return _render_confirm_page(record=record, confirm_token=token, error=str(exc), status_code=status)

        return _render_confirm_page(
            record=None,
            message=(
                f"Update {approved['update_id']} ({approved['release_tag']}, "
                f"{approved['commit'][:12]}) approved! The independent updater is applying it now. "
                "Jarvis will receive the result via the update.terminal webhook."
            ),
        )
