from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from deploy.updater.apply_adapter import SYSTEM_UNITS as ADAPTER_SYSTEM_UNITS
from deploy.updater.apply_adapter import TargetPaths
from deploy.updater.operator_config import (
    SYSTEM_UNITS,
    TARGET_PATHS,
    VERIFICATION_PATHS,
    example_config,
    load_owner_apply_config,
)
from deploy.updater.update_runner import (
    UpdateApplyDisabled,
    UpdateVerificationError,
    _PinnedReleaseVerifier,
    main,
)

COMMIT = "c" * 40
ARTIFACT_SHA256 = "d" * 64


def _write_config(path: Path, value: dict[str, object], *, mode: int = 0o400) -> Path:
    path.write_text(json.dumps(value, sort_keys=True), encoding="utf-8")
    path.chmod(mode)
    return path


def test_owner_config_accepts_only_fixed_candidate_and_layout(tmp_path):
    path = _write_config(tmp_path / "operator.json", example_config(COMMIT, ARTIFACT_SHA256))

    config = load_owner_apply_config(path, owner_uid=os.getuid())

    assert config.commit == COMMIT
    assert config.artifact_sha256 == ARTIFACT_SHA256
    assert len(config.config_sha256) == 64
    assert config.enabled is True


def test_owner_config_layout_matches_adapter_fixed_target():
    paths = TargetPaths.system()
    actual_target_paths = {name: str(getattr(paths, name)) for name in TARGET_PATHS}

    assert actual_target_paths == TARGET_PATHS
    assert SYSTEM_UNITS == ADAPTER_SYSTEM_UNITS
    assert VERIFICATION_PATHS["maintenance_token"] == "/etc/jarvis-core-updater/maintenance-token"


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (
            lambda value: value.update(target_paths={**value["target_paths"], "database": "/tmp/other.db"}),
            "target paths",
        ),
        (lambda value: value.update(system_units=["user-provided.service"]), "service units"),
        (lambda value: value.update(commit="not-a-commit"), "commit pin"),
        (lambda value: value.update(artifact_sha256="not-a-digest"), "digest pin"),
        (lambda value: value.update(surprise=True), "unknown fields"),
    ],
)
def test_owner_config_rejects_unpinned_paths_or_unknown_fields(tmp_path, mutate, message):
    value = example_config(COMMIT, ARTIFACT_SHA256)
    mutate(value)
    path = _write_config(tmp_path / "operator.json", value)

    with pytest.raises(UpdateVerificationError, match=message):
        load_owner_apply_config(path, owner_uid=os.getuid())


def test_owner_config_rejects_disabled_or_unprotected_file(tmp_path):
    value = example_config(COMMIT, ARTIFACT_SHA256)
    value["apply_enabled"] = False
    disabled = _write_config(tmp_path / "disabled.json", value)
    with pytest.raises(UpdateApplyDisabled, match="not enabled"):
        load_owner_apply_config(disabled, owner_uid=os.getuid())

    unprotected = _write_config(tmp_path / "unprotected.json", example_config(COMMIT, ARTIFACT_SHA256), mode=0o600)
    with pytest.raises(UpdateVerificationError, match="ownership or mode"):
        load_owner_apply_config(unprotected, owner_uid=os.getuid())


def test_owner_config_rejects_symlink(tmp_path):
    actual = _write_config(tmp_path / "actual.json", example_config(COMMIT, ARTIFACT_SHA256))
    link = tmp_path / "operator.json"
    link.symlink_to(actual)

    with pytest.raises(UpdateVerificationError, match="ownership or mode"):
        load_owner_apply_config(link, owner_uid=os.getuid())


def test_pinned_verifier_rejects_different_sha_or_artifact_digest():
    release = SimpleNamespace(commit=COMMIT, artifact_sha256=ARTIFACT_SHA256)

    class Verifier:
        def verify(self, _stage_id):
            return release

    verifier = _PinnedReleaseVerifier(Verifier(), commit=COMMIT, artifact_sha256=ARTIFACT_SHA256)
    assert verifier.verify("candidate") is release

    verifier = _PinnedReleaseVerifier(Verifier(), commit="e" * 40, artifact_sha256=ARTIFACT_SHA256)
    with pytest.raises(UpdateVerificationError, match="owner-pinned candidate"):
        verifier.verify("candidate")


def test_apply_cli_requires_root_before_loading_owner_files(monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 12345)
    stderr = io.StringIO()
    with contextlib.redirect_stderr(stderr):
        result = main(["--apply", "candidate_12345678"])

    assert result == 2
    assert json.loads(stderr.getvalue())["status"] == "rejected"
    assert "requires root" in stderr.getvalue()
