from __future__ import annotations

import json
import os

from jarvis_core import installed_identity


def _write(path, document):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(json.dumps(document, sort_keys=True, separators=(",", ":")).encode())


def test_core_identity_requires_matching_fixed_prefix_manifest(monkeypatch, tmp_path):
    monkeypatch.setattr(installed_identity, "IDENTITY_PATH", tmp_path / "share/jarvis-core/installed-identity.json")
    monkeypatch.setattr(installed_identity.sys, "prefix", str(tmp_path))
    monkeypatch.setattr(installed_identity, "_package_version", lambda: "0.2.4")
    missing = installed_identity.get_installed_identity()["core"]
    assert missing == {"version": "0.2.4", "commit": "unknown", "identity_status": "missing_or_invalid_manifest"}

    _write(
        installed_identity.IDENTITY_PATH,
        {
            "schema_version": 1,
            "kind": "installed-core",
            "repository": "Beykus-Y/Jarvis-Core",
            "version": "0.2.4",
            "commit": "a" * 40,
        },
    )
    assert installed_identity.get_installed_identity()["core"] == {
        "version": "0.2.4",
        "commit": "a" * 40,
        "identity_status": "installed_manifest",
    }
    _write(
        installed_identity.IDENTITY_PATH,
        {
            "schema_version": 1,
            "kind": "installed-core",
            "repository": "Beykus-Y/Jarvis-Core",
            "version": "0.2.3",
            "commit": "b" * 40,
        },
    )
    assert installed_identity.get_installed_identity()["core"]["commit"] == "unknown"


def test_updater_identity_reads_only_fixed_current_install_and_keeps_lineage_separate(monkeypatch, tmp_path):
    releases = tmp_path / "releases"
    release = releases / ("c" * 40)
    release.mkdir(parents=True)
    current = tmp_path / "current"
    current.symlink_to(release, target_is_directory=True)
    monkeypatch.setattr(installed_identity, "TRUSTED_INSTALL_OWNER_UID", os.getuid())
    _write(
        release / "updater-runtime.json",
        {
            "schema_version": 1,
            "kind": "independent-owner-updater-runtime",
            "repository": "Beykus-Y/Jarvis-Core",
            "commit": "c" * 40,
            "version": "0.2.4",
            "install_root": "/opt/jarvis-core-updater/releases/{commit}",
        },
    )
    monkeypatch.setattr(installed_identity, "UPDATER_CURRENT", current)
    updater = installed_identity.get_installed_identity()["updater"]
    assert updater == {"version": "0.2.4", "commit": "c" * 40, "identity_status": "installed_manifest"}


def test_legacy_core_identity_uses_only_the_fixed_immutable_release_path(monkeypatch, tmp_path):
    releases = tmp_path / "core-releases"
    release = releases / ("e" * 40)
    prefix = release / ".venv"
    prefix.mkdir(parents=True)
    monkeypatch.setattr(installed_identity, "CORE_RELEASES_ROOT", releases)
    monkeypatch.setattr(installed_identity, "TRUSTED_INSTALL_OWNER_UID", os.getuid())
    monkeypatch.setattr(installed_identity.sys, "prefix", str(prefix))
    monkeypatch.setattr(installed_identity, "IDENTITY_PATH", prefix / "share/jarvis-core/installed-identity.json")
    monkeypatch.setattr(installed_identity, "_package_version", lambda: "0.2.3")
    assert installed_identity.get_installed_identity()["core"] == {
        "version": "0.2.3",
        "commit": "e" * 40,
        "identity_status": "installed_release_path",
    }


def test_old_or_missing_updater_version_is_explicitly_unknown(monkeypatch, tmp_path):
    releases = tmp_path / "releases"
    release = releases / ("d" * 40)
    release.mkdir(parents=True)
    current = tmp_path / "current"
    current.symlink_to(release, target_is_directory=True)
    monkeypatch.setattr(installed_identity, "TRUSTED_INSTALL_OWNER_UID", os.getuid())
    _write(
        release / "updater-runtime.json",
        {
            "schema_version": 1,
            "kind": "independent-owner-updater-runtime",
            "repository": "Beykus-Y/Jarvis-Core",
            "commit": "d" * 40,
            "install_root": "/opt/jarvis-core-updater/releases/{commit}",
        },
    )
    monkeypatch.setattr(installed_identity, "UPDATER_CURRENT", current)
    assert installed_identity.get_installed_identity()["updater"] == {
        "version": "unknown",
        "commit": "d" * 40,
        "identity_status": "version_unknown",
    }
