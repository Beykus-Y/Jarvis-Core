from __future__ import annotations

import os
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from jarvis_core.agents.antigravity import build_launch
from jarvis_core.agents.antigravity_pool import AntigravityPool
from jarvis_core.agents.worktrees import WorktreeManager
from jarvis_core.config import Settings
from jarvis_core.errors import ConfigurationError, WorktreeError


def git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(path), "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def task(name: str, sha: str) -> dict:
    return {
        "id": name,
        "run_id": f"run_{name}",
        "base_sha": sha,
        "model": "antigravity/gemini-4-neon-medium",
        "prompt": f"isolated test {name}",
    }


@pytest.fixture
def pool_env(tmp_path):
    project, worker, data = (tmp_path / name for name in ("project", "worker", "data"))
    for directory in (project, worker, data, worker / "worktrees"):
        directory.mkdir()
    slot_parent = worker / "worktrees" / ".antigravity-slots"
    slot_parent.mkdir()
    slot_parent.chmod(0o2750)
    git(project, "init", "-q")
    (project / "tracked").write_text("base only")
    git(project, "add", ".")
    git(project, "commit", "-qm", "base")
    sha = git(project, "rev-parse", "HEAD")
    git(project, "update-ref", "refs/remotes/origin/DEV", sha)
    settings = Settings(
        data_dir=data,
        worker_root=worker,
        executor_user="jarvis-test",
        antigravity_binary="/usr/bin/agy",
        antigravity_allowed_models=("antigravity/gemini-4-neon-medium",),
        antigravity_pool_size=2,
    )
    ended: set[str] = set()
    archives: dict[str, str] = {}

    def pool(config=settings):
        return AntigravityPool(
            config,
            WorktreeManager(config),
            stopped=lambda old: old["run_id"] in ended,
            set_archive=lambda old, checkout: archives.setdefault(old["task_id"], checkout),
        )

    return project, settings, sha, pool, ended, archives


def test_recycles_exact_paths_after_restart_but_preserves_all_previous_work(pool_env):
    project, _, sha, pool, ended, archives = pool_env
    a, b, c = (task(name, sha) for name in ("first", "second", "third"))
    slot_a, _, _ = pool().prepare(a, project, retry_worktree=None)
    (slot_a / "tracked").write_text("staged change")
    git(slot_a, "add", "tracked")
    (slot_a / "private-nonce").write_text("not for another task")
    with pytest.raises(WorktreeError, match="no safely reusable slot"):
        pool().prepare(b, project, retry_worktree=None)

    ended.add(a["run_id"])
    slot_b, _, _ = pool().prepare(b, project, retry_worktree=None)
    assert slot_a != slot_b
    assert not (slot_b / "private-nonce").exists()
    assert git(slot_b, "rev-parse", "HEAD") == sha
    ended.add(b["run_id"])
    slot_c, _, _ = pool().prepare(c, project, retry_worktree=None)
    assert slot_c == slot_a
    assert git(slot_c, "status", "--short") == ""
    assert git(slot_c, "rev-parse", "HEAD") == sha
    assert not (slot_c / "private-nonce").exists()
    assert (slot_c / "tracked").read_text() == "base only"
    archive = Path(archives[a["id"]])
    assert archive != slot_c
    assert (archive / "private-nonce").is_file()
    assert (archive / "tracked").read_text() == "staged change"
    assert git(archive, "diff", "--cached", "--name-only") == "tracked"
    argv = build_launch("/usr/bin/agy", c, slot_c).argv
    assert "-c" not in argv and "--continue" not in argv and "--conversation" not in argv
    assert "private-nonce" not in argv[-1]


def test_single_lane_enforced_and_unknown_checkout_preserved(pool_env):
    project, settings, sha, pool, ended, archives = pool_env
    with pytest.raises(ConfigurationError, match="exactly one"):
        replace(settings, agent_max_concurrency=2)
    a, b, c = (task(name, sha) for name in ("first", "second", "third"))
    slot_a, _, _ = pool().prepare(a, project, retry_worktree=None)
    ended.add(a["run_id"])
    slot_b, _, _ = pool().prepare(b, project, retry_worktree=None)
    assert slot_a != slot_b
    ended.add(b["run_id"])

    for slot in (slot_a, slot_b):
        slot.rename(slot.parent / f"moved-{slot.name}")
        slot.mkdir()
        (slot / "unknown").write_text("leave intact")
    with pytest.raises(WorktreeError, match="could not be archived"):
        pool().prepare(c, project, retry_worktree=None)
    assert (slot_a / "unknown").is_file() and (slot_b / "unknown").is_file()
    assert not archives


def test_refuses_non_dev_commit_without_creating_a_checkout(pool_env):
    project, _, sha, pool, _, _ = pool_env
    git(project, "commit", "--allow-empty", "-qm", "unreviewed fork")
    fork = git(project, "rev-parse", "HEAD")
    assert fork != sha
    pilot = pool()
    with pytest.raises(WorktreeError, match="verified origin/DEV"):
        pilot.prepare(task("outside_dev", fork), project, retry_worktree=None)
    assert not (pilot.slots_root / "slot-1").exists()


def test_pooled_checkout_requires_no_setgid_chmod(pool_env, monkeypatch):
    project, _, sha, pool, _, _ = pool_env
    original = os.chmod
    rejected = []

    def prohibit_setgid(path, mode, *args, **kwargs):
        if mode & 0o2000:
            rejected.append(path)
            raise PermissionError("RestrictSUIDSGID fixture")
        return original(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "chmod", prohibit_setgid)
    slot, _, _ = pool().prepare(task("restricted", sha), project, retry_worktree=None)
    assert rejected == []
    assert slot.stat().st_mode & 0o7777 == 0o2770
    assert (slot / "tracked").stat().st_mode & 0o777 == 0o660


@pytest.mark.parametrize("configured", [False, True])
def test_pool_parent_must_be_provisioned_without_repair(pool_env, configured):
    project, _, sha, pool, _, _ = pool_env
    parent = pool().slots_root
    if configured:
        parent.chmod(0o0750)
    else:
        parent.rmdir()
    with pytest.raises(WorktreeError, match="mode 2750"):
        pool().prepare(task("bad_parent", sha), project, retry_worktree=None)
    assert parent.exists() is configured
    if configured:
        assert parent.stat().st_mode & 0o7777 == 0o0750
        assert list(parent.iterdir()) == []
