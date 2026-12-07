"""Read version and source identity from installed release metadata only."""

from __future__ import annotations

import importlib.metadata
import json
import os
import re
import stat
import sys
from pathlib import Path
from typing import Any

PINNED_REPOSITORY = "Beykus-Y/Jarvis-Core"
UPDATER_CURRENT = Path("/opt/jarvis-core-updater/current")
CORE_RELEASES_ROOT = Path("/opt/jarvis-core-releases")
TRUSTED_INSTALL_OWNER_UID = 0
_SHA40 = re.compile(r"^[0-9a-f]{40}$")
_VERSION = re.compile(r"^[0-9A-Za-z][0-9A-Za-z.+!-]{0,63}$")
_MAX_BYTES = 8 * 1024


def installed_prefix() -> Path:
    """Resolve the venv containing this installed package, including Python 3.10 ``-S`` wrappers."""
    for parent in Path(__file__).resolve().parents:
        if (parent / "pyvenv.cfg").is_file():
            return parent
    return Path(sys.prefix)


IDENTITY_PATH = installed_prefix() / "share" / "jarvis-core" / "installed-identity.json"


def _read_json(path: Path, *, owner_uid: int) -> dict[str, Any] | None:
    descriptor = -1
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != owner_uid
            or info.st_nlink != 1
            or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
            or info.st_size > _MAX_BYTES
        ):
            return None
        with os.fdopen(descriptor, "rb", closefd=True) as stream:
            descriptor = -1
            raw = stream.read(_MAX_BYTES + 1)
        if len(raw) > _MAX_BYTES:
            return None
        value = json.loads(raw)
        canonical = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
        if raw != canonical or not isinstance(value, dict):
            return None
        return value
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _package_version() -> str:
    try:
        value = importlib.metadata.version("jarvis-core")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"
    return value if _VERSION.fullmatch(value) else "unknown"


def _trusted_directory(path: Path, *, owner_uid: int) -> bool:
    try:
        info = path.lstat()
        return (
            stat.S_ISDIR(info.st_mode) and info.st_uid == owner_uid and not info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
        )
    except OSError:
        return False


def _core_identity(version: str) -> dict[str, str]:
    try:
        prefix = installed_prefix()
        owner_uid = prefix.stat().st_uid
    except OSError:
        return {"commit": "unknown", "identity_status": "prefix_unavailable"}
    document = _read_json(IDENTITY_PATH, owner_uid=owner_uid)
    try:
        manifest_exists = IDENTITY_PATH.lstat() is not None
    except FileNotFoundError:
        manifest_exists = False
    except OSError:
        return {"commit": "unknown", "identity_status": "manifest_unavailable"}
    expected = {"schema_version", "kind", "repository", "version", "commit"}
    if (
        document is None
        or set(document) != expected
        or type(document["schema_version"]) is not int
        or document["schema_version"] != 1
        or document["kind"] != "installed-core"
        or document["repository"] != PINNED_REPOSITORY
        or not isinstance(document["version"], str)
        or document["version"] != version
        or not isinstance(document["commit"], str)
        or not _SHA40.fullmatch(document["commit"])
    ):
        # Older immutable releases predate the manifest. Their directory name is
        # the SHA selected by the fixed updater install layout, not a checkout HEAD.
        if manifest_exists:
            return {"commit": "unknown", "identity_status": "missing_or_invalid_manifest"}
        try:
            prefix = prefix.resolve(strict=True)
            release_root = prefix.parent
            release_stat = release_root.stat()
            releases_root = CORE_RELEASES_ROOT
            if (
                prefix.name == ".venv"
                and release_root.parent == releases_root
                and _SHA40.fullmatch(release_root.name)
                and release_stat.st_uid == TRUSTED_INSTALL_OWNER_UID
                and not release_stat.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
                and _trusted_directory(releases_root, owner_uid=TRUSTED_INSTALL_OWNER_UID)
                and _trusted_directory(releases_root.parent, owner_uid=TRUSTED_INSTALL_OWNER_UID)
            ):
                return {"commit": release_root.name, "identity_status": "installed_release_path"}
        except OSError:
            pass
        return {"commit": "unknown", "identity_status": "missing_or_invalid_manifest"}
    return {"commit": document["commit"], "identity_status": "installed_manifest"}


def _updater_identity() -> dict[str, str]:
    """Read the independent updater's installed manifest through its fixed current link."""
    unknown = {"version": "unknown", "commit": "unknown", "identity_status": "missing_or_invalid_manifest"}
    try:
        if not UPDATER_CURRENT.is_symlink():
            return unknown
        current_stat = UPDATER_CURRENT.lstat()
        if current_stat.st_uid != TRUSTED_INSTALL_OWNER_UID or not _trusted_directory(
            UPDATER_CURRENT.parent, owner_uid=TRUSTED_INSTALL_OWNER_UID
        ):
            return unknown
        release_root = UPDATER_CURRENT.resolve(strict=True)
        if release_root.parent != UPDATER_CURRENT.parent / "releases":
            return unknown
        if not _trusted_directory(release_root.parent, owner_uid=TRUSTED_INSTALL_OWNER_UID):
            return unknown
        metadata_path = release_root / "updater-runtime.json"
        document = _read_json(metadata_path, owner_uid=TRUSTED_INSTALL_OWNER_UID)
        if document is None:
            return unknown
        commit = document.get("commit")
        version = document.get("version")
        if (
            type(document.get("schema_version")) is not int
            or document.get("schema_version") != 1
            or document.get("kind") != "independent-owner-updater-runtime"
            or document.get("repository") != PINNED_REPOSITORY
            or document.get("install_root") != "/opt/jarvis-core-updater/releases/{commit}"
            or not isinstance(commit, str)
            or not _SHA40.fullmatch(commit)
            or release_root.name != commit
        ):
            return unknown
        if not isinstance(version, str) or not _VERSION.fullmatch(version):
            return {"version": "unknown", "commit": commit, "identity_status": "version_unknown"}
        return {"version": version, "commit": commit, "identity_status": "installed_manifest"}
    except OSError:
        return unknown


def get_installed_identity() -> dict[str, dict[str, str]]:
    """Return installed Core and updater identities; never inspect Git or candidate metadata."""
    version = _package_version()
    return {
        "core": {"version": version, **_core_identity(version)},
        "updater": _updater_identity(),
    }
