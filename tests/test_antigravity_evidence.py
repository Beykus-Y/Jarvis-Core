import os
import subprocess

from jarvis_core.agents import antigravity_evidence as evidence


def _git(path, *args):
    subprocess.run(
        ["git", "-C", str(path), "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
        check=True,
        capture_output=True,
    )


def test_evidence_tracks_only_observed_clean_diff_or_commits(tmp_path):
    worktree = tmp_path / "checkout"
    worktree.mkdir()
    _git(worktree, "init", "-q")
    _git(worktree, "commit", "--allow-empty", "-qm", "base")
    env = {"PATH": os.defpath, "HOME": str(tmp_path)}
    before = evidence.snapshot(worktree, env)
    assert before is not None
    assert evidence.delivery_evidence(
        before, evidence.snapshot(worktree, env, expected=before), response_present=True
    ) == {
        "worktree": "no_changes",
        "patch": "none",
        "response_present": True,
    }
    (worktree / "artifact.txt").write_text("only test data")
    dirty = evidence.snapshot(worktree, env, expected=before)
    assert dirty is not None and dirty.dirty
    assert evidence.delivery_evidence(before, dirty, response_present=False)["worktree"] == "changes_present"
    assert evidence.delivery_evidence(before, dirty, response_present=False)["patch"] == "none"
    assert evidence.delivery_evidence(dirty, dirty, response_present=True)["worktree"] == "unknown"
    _git(worktree, "add", "artifact.txt")
    _git(worktree, "commit", "-qm", "deliver")
    after = evidence.snapshot(worktree, env, expected=before)
    assert after is not None and not after.dirty
    assert evidence.delivery_evidence(before, after, response_present=False)["worktree"] == "changes_present"
    assert evidence.delivery_evidence(before, after, response_present=False)["patch"] == "observed"


def test_evidence_will_not_reprobe_replaced_workspace(tmp_path):
    worktree = tmp_path / "checkout"
    worktree.mkdir()
    _git(worktree, "init", "-q")
    _git(worktree, "commit", "--allow-empty", "-qm", "base")
    env = {"PATH": os.defpath, "HOME": str(tmp_path)}
    before = evidence.snapshot(worktree, env)
    assert before is not None
    worktree.rename(tmp_path / "original")
    worktree.symlink_to(tmp_path / "original", target_is_directory=True)
    assert evidence.snapshot(worktree, env, expected=before) is None


def test_linked_evidence_uses_no_repo_config_and_rejects_redirect(tmp_path):
    project, worktree = tmp_path / "project", tmp_path / "worktree"
    project.mkdir()
    _git(project, "init", "-q")
    (project / "tracked").write_text("before")
    (project / ".gitattributes").write_text("tracked filter=evidence-canary\n")
    _git(project, "add", ".")
    _git(project, "commit", "-qm", "base")
    _git(project, "worktree", "add", "-qb", "agent-branch", str(worktree))
    env = {"PATH": os.defpath, "HOME": str(tmp_path)}
    before = evidence.snapshot(worktree, env)
    assert before is not None and not before.dirty

    # Legacy status against a repository config may invoke a clean driver.
    # This fixture uses only a local side-effect sentinel and never contacts a service.
    sentinel = tmp_path / "ran-filter"
    _git(project, "config", "filter.evidence-canary.clean", f"touch '{sentinel}'; cat")
    _git(project, "config", "filter.evidence-canary.required", "true")
    (worktree / "tracked").write_text("after")
    after = evidence.snapshot(worktree, env, expected=before)
    assert after is not None and after.dirty
    assert not sentinel.exists()

    admin = project / ".git/worktrees/worktree"
    (admin / "commondir").write_text(str(tmp_path) + "\n")
    assert evidence.snapshot(worktree, env, expected=before) is None
