"""Owner-managed, fixed-target authorization for the local updater CLI.

This module deliberately accepts only one root-owned configuration path and
one compiled target layout. The owner can pin a candidate, but cannot redirect
the updater to another host, service, database, or command.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from .update_runner import REPOSITORY, UpdateApplyDisabled, UpdateVerificationError

OPERATOR_CONFIG = Path("/etc/jarvis-core-updater/operator.json")
MAX_CONFIG_BYTES = 16 * 1024
COMMIT_RE = re.compile(r"^[a-f0-9]{40}$")
SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
SYSTEM_UNITS = (
    "jarvis-core.service",
    "jarvis-core-supervisor.service",
    "jarvis-core-worker.service",
)
VERIFICATION_PATHS = {
    "stage_root": "/var/lib/jarvis-core-updater/staged",
    "pinned_public_key": "/etc/jarvis-core-updater/owner-ed25519.pub",
    "approval_state_root": "/var/lib/jarvis-core-updater/state",
    "update_outbox_root": "/var/lib/jarvis-core-updater/update-outbox",
    "github_actions_token": "/etc/jarvis-core-updater/github-actions-read-token",
    "maintenance_token": "/etc/jarvis-core-updater/maintenance-token",
}
TARGET_PATHS = {
    "release_root": "/opt/jarvis-core-releases",
    "current_link": "/opt/jarvis-core-current",
    "database": "/var/lib/jarvis-core/jarvis.db",
    "encryption_key": "/var/lib/jarvis-core/secrets.key",
    "service_config": "/etc/jarvis-core/jarvis.env",
    "backup_root": "/var/backups/jarvis-core-updater",
    "journal_root": "/var/lib/jarvis-core-updater/apply-journal",
    "terminal_outbox": "/var/lib/jarvis-core-updater/update-outbox",
    "disposable_root": "/etc/jarvis-core-updater/disposable-target",
}


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise UpdateVerificationError("owner updater configuration contains duplicate keys")
        result[key] = value
    return result


def _read_config(path: Path, *, owner_uid: int) -> tuple[dict[str, object], str]:
    try:
        if not path.is_absolute():
            raise UpdateVerificationError("owner updater configuration path must be absolute")
        parent = path.parent
        parents = [parent, *parent.parents]
        for directory in parents:
            directory_info = directory.lstat()
            mode = stat.S_IMODE(directory_info.st_mode)
            sticky_tmp = directory == Path("/tmp") and bool(mode & stat.S_ISVTX)
            isolated_root = directory == Path("/") and not mode & (stat.S_IWGRP | stat.S_IWOTH)
            if (
                stat.S_ISLNK(directory_info.st_mode)
                or not stat.S_ISDIR(directory_info.st_mode)
                or (directory_info.st_uid not in {0, owner_uid} and not sticky_tmp and not isolated_root)
                or (mode & (stat.S_IWGRP | stat.S_IWOTH) and not sticky_tmp)
            ):
                raise UpdateVerificationError("owner updater configuration directory failed trust checks")
        info = path.lstat()
        if (
            stat.S_ISLNK(info.st_mode)
            or not stat.S_ISREG(info.st_mode)
            or info.st_uid != owner_uid
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o400
            or info.st_size > MAX_CONFIG_BYTES
        ):
            raise UpdateVerificationError("owner updater configuration failed ownership or mode checks")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except UpdateVerificationError:
        raise
    except OSError as exc:
        raise UpdateVerificationError("owner updater configuration is unavailable") from exc
    try:
        opened = os.fstat(fd)
        if (
            opened.st_dev != info.st_dev
            or opened.st_ino != info.st_ino
            or opened.st_uid != owner_uid
            or opened.st_nlink != 1
            or stat.S_IMODE(opened.st_mode) != 0o400
            or opened.st_size > MAX_CONFIG_BYTES
        ):
            raise UpdateVerificationError("owner updater configuration changed while opening")
        raw = bytearray()
        while len(raw) <= MAX_CONFIG_BYTES:
            chunk = os.read(fd, min(4096, MAX_CONFIG_BYTES + 1 - len(raw)))
            if not chunk:
                break
            raw.extend(chunk)
        if len(raw) > MAX_CONFIG_BYTES:
            raise UpdateVerificationError("owner updater configuration exceeds its size limit")
    finally:
        os.close(fd)
    try:
        value = json.loads(raw, object_pairs_hook=_object)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UpdateVerificationError("owner updater configuration is invalid JSON") from exc
    if not isinstance(value, dict):
        raise UpdateVerificationError("owner updater configuration must be a JSON object")
    return value, hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class OwnerApplyConfig:
    commit: str
    artifact_sha256: str
    config_sha256: str
    owner_uid: int
    config_path: Path = OPERATOR_CONFIG

    @property
    def enabled(self) -> bool:
        return True


def load_owner_apply_config(
    path: Path = OPERATOR_CONFIG,
    *,
    owner_uid: int = 0,
) -> OwnerApplyConfig:
    """Load and strictly validate the only permitted owner apply config."""
    value, config_digest = _read_config(path, owner_uid=owner_uid)
    expected_fields = {
        "schema_version",
        "apply_enabled",
        "repository",
        "commit",
        "artifact_sha256",
        "verification_paths",
        "target_paths",
        "system_units",
    }
    if set(value) != expected_fields:
        raise UpdateVerificationError("owner updater configuration has missing or unknown fields")
    if type(value["schema_version"]) is not int or value["schema_version"] != 1:
        raise UpdateVerificationError("owner updater configuration schema is unsupported")
    if value["apply_enabled"] is not True:
        raise UpdateApplyDisabled("owner updater configuration has not enabled local apply")
    if value["repository"] != REPOSITORY:
        raise UpdateVerificationError("owner updater configuration repository is not fixed")
    commit = value["commit"]
    artifact_hash = value["artifact_sha256"]
    if not isinstance(commit, str) or not COMMIT_RE.fullmatch(commit):
        raise UpdateVerificationError("owner updater configuration commit pin is invalid")
    if not isinstance(artifact_hash, str) or not SHA256_RE.fullmatch(artifact_hash):
        raise UpdateVerificationError("owner updater configuration digest pin is invalid")
    verification_paths = value["verification_paths"]
    target_paths = value["target_paths"]
    units = value["system_units"]
    if not isinstance(verification_paths, dict) or verification_paths != VERIFICATION_PATHS:
        raise UpdateVerificationError("owner updater verification paths do not match the fixed layout")
    if not isinstance(target_paths, dict) or target_paths != TARGET_PATHS:
        raise UpdateVerificationError("owner updater target paths do not match the fixed layout")
    if not isinstance(units, list) or units != list(SYSTEM_UNITS):
        raise UpdateVerificationError("owner updater service units do not match the fixed allowlist")
    return OwnerApplyConfig(commit, artifact_hash, config_digest, owner_uid, path)


def verify_current_owner_config(config: OwnerApplyConfig) -> None:
    """Refuse apply if the owner changed the gate after preflight began."""
    current = load_owner_apply_config(config.config_path, owner_uid=config.owner_uid)
    if current != config:
        raise UpdateVerificationError("owner updater configuration changed during the operation")


def example_config(commit: str, artifact_sha256: str) -> dict[str, object]:
    """Return the exact schema an owner must review and install manually."""
    if (
        not isinstance(commit, str)
        or not COMMIT_RE.fullmatch(commit)
        or not isinstance(artifact_sha256, str)
        or not SHA256_RE.fullmatch(artifact_sha256)
    ):
        raise ValueError("candidate pin is invalid")
    return {
        "schema_version": 1,
        "apply_enabled": True,
        "repository": REPOSITORY,
        "commit": commit,
        "artifact_sha256": artifact_sha256,
        "verification_paths": VERIFICATION_PATHS.copy(),
        "target_paths": TARGET_PATHS.copy(),
        "system_units": list(SYSTEM_UNITS),
    }
