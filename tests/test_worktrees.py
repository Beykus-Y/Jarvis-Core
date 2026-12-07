from __future__ import annotations

import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from jarvis_core.agents.worktrees import WorktreeManager
from jarvis_core.errors import WorktreeError


def _git(path: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(path), *args], text=True, stderr=subprocess.PIPE).strip()


@pytest.fixture
def prepared(settings, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    _git(project, "init")
    _git(project, "config", "user.name", "Fixture")
    _git(project, "config", "user.email", "fixture@example.invalid")
    (project / "tracked").write_text("initial", encoding="utf-8")
    _git(project, "add", "tracked")
    _git(project, "commit", "-m", "initial")
    cfg = replace(settings, worktrees_root=tmp_path / "worktrees")
    manager = WorktreeManager(cfg)
    arguments = dict(
        task_id="fixture-task",
        run_id="run_first",
        project_path=project,
        branch=None,
        worktree_label=None,
        base_sha=_git(project, "rev-parse", "HEAD"),
    )
    return manager, arguments, cfg.resolved_worktrees_root / arguments["task_id"]


def test_reuse_requires_the_same_run_and_the_persisted_retry_path(prepared):
    manager, args, path = prepared
    assert manager.prepare(**args)[0] == path
    reopened = WorktreeManager(manager.settings)
    # A fresh claim, even with the same task and run ID, may not claim an
    # already occupied path without the supervisor's persisted retry path.
    with pytest.raises(WorktreeError, match="already exists"):
        reopened.prepare(**args)
    assert reopened.prepare(**args, retry_worktree=str(path))[0] == path
    with pytest.raises(WorktreeError, match="not owned"):
        reopened.prepare(**{**args, "run_id": "run_other"}, retry_worktree=str(path))
    assert _git(path, "rev-parse", "HEAD") == args["base_sha"]


@pytest.mark.parametrize("kind", ["tracked", "staged", "untracked"])
def test_dirty_owned_worktree_cannot_be_reused_or_changed(prepared, kind):
    manager, args, path = prepared
    manager.prepare(**args)
    file = path / ("untracked" if kind == "untracked" else "tracked")
    file.write_text("keep it", encoding="utf-8")
    if kind == "staged":
        _git(path, "add", "tracked")
    status = _git(path, "status", "--porcelain")
    with pytest.raises(WorktreeError, match="local modifications"):
        manager.prepare(**args, retry_worktree=str(path))
    assert file.read_text(encoding="utf-8") == "keep it"
    assert _git(path, "status", "--porcelain") == status


def test_unknown_directory_and_symlink_are_untouched(prepared):
    manager, args, path = prepared
    path.mkdir(parents=True)
    file = path / "untracked"
    file.write_text("foreign", encoding="utf-8")
    with pytest.raises(WorktreeError, match="not owned"):
        manager.prepare(**args, retry_worktree=str(path))
    assert file.read_text(encoding="utf-8") == "foreign"
    real = path.with_name("unrelated")
    path.rename(real)
    path.symlink_to(real, target_is_directory=True)
    with pytest.raises(WorktreeError, match="not owned"):
        manager.prepare(**args, retry_worktree=str(path))
    assert path.is_symlink() and (real / "untracked").read_text(encoding="utf-8") == "foreign"


def test_refuses_wrong_sha_even_if_worktree_has_a_valid_git_head(prepared):
    manager, args, path = prepared
    wrong = {**args, "base_sha": "f" * 40}
    with pytest.raises(WorktreeError, match="not available"):
        manager.prepare(**wrong)
    assert not path.exists()
    manager.prepare(**args)
    _git(path, "commit", "--allow-empty", "-m", "move head")
    moved = _git(path, "rev-parse", "HEAD")
    with pytest.raises(WorktreeError, match="registration, branch or base commit changed"):
        manager.prepare(**args, retry_worktree=str(path))
    assert _git(path, "rev-parse", "HEAD") == moved != args["base_sha"]


def test_foreign_registered_worktree_with_exact_sha_is_not_adopted(prepared):
    manager, args, path = prepared
    _git(args["project_path"], "worktree", "add", "-b", "jarvis/fixture-task", str(path), args["base_sha"])
    before = _git(args["project_path"], "worktree", "list", "--porcelain")
    with pytest.raises(WorktreeError, match="not owned"):
        manager.prepare(**args, retry_worktree=str(path))
    assert _git(args["project_path"], "worktree", "list", "--porcelain") == before
    assert _git(path, "rev-parse", "HEAD") == args["base_sha"]


def test_replacing_prepared_path_with_symlink_does_not_authorize_target(prepared):
    manager, args, path = prepared
    manager.prepare(**args)
    moved = path.with_name("moved")
    path.rename(moved)
    path.symlink_to(moved, target_is_directory=True)
    with pytest.raises(WorktreeError, match="not a real directory"):
        manager.prepare(**args, retry_worktree=str(path))
    assert path.is_symlink() and (moved / "tracked").read_text(encoding="utf-8") == "initial"


@pytest.mark.parametrize(
    ("command", "failure", "category"),
    [
        ("worktree", "timeout", "git_registration_timeout"),
        ("status", "timeout", "git_status_timeout"),
        ("status", "permission", "git_status_permission_denied (exit 128)"),
    ],
)
def test_retry_git_failure_identifies_stage_without_disclosing_diagnostics(
    prepared, monkeypatch, command, failure, category
):
    manager, args, path = prepared
    manager.prepare(**args)
    real_run = subprocess.run
    private_path = "/fixture/private/repository"

    def fail_check(argv, *args, **kwargs):
        if command in argv:
            if failure == "timeout":
                raise subprocess.TimeoutExpired(argv, timeout=30, stderr=private_path)
            raise subprocess.CalledProcessError(
                128, argv, stderr=f"fatal: Permission denied: {private_path}".encode()
            )
        return real_run(argv, *args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(subprocess, "run", fail_check)
        with pytest.raises(WorktreeError) as exc:
            manager.prepare(**args, retry_worktree=str(path))
        assert str(exc.value) == f"could not validate the prepared worktree: {category}"
        assert private_path not in str(exc.value)
    # Rejection does not change, recreate, or dirty the same clean checkout.
    assert _git(path, "status", "--porcelain") == ""
    assert manager.prepare(**args, retry_worktree=str(path))[0] == path
