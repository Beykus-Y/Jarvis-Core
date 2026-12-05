"""Exercise MCP-to-supervisor project sync under distinct systemd write fences."""

from __future__ import annotations

import asyncio
import grp
import os
import pwd
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from jarvis_core.agents.git_sync_ipc import socket_path  # noqa: E402
from mcp import Client  # noqa: E402


def _run(argv: list[str], *, check: bool = True, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    if check and result.returncode:
        detail = (result.stderr or result.stdout).strip()[-1000:]
        raise RuntimeError(f"fixture command failed ({result.returncode}): {' '.join(argv[:4])}; {detail}")
    return result


def _git(path: Path, *args: str) -> str:
    return _run(["git", "-C", str(path), *args]).stdout.strip()


def _systemd_run(
    unit: str,
    command: list[str],
    *,
    project: Path,
    state: Path,
    writable: list[Path],
    env: dict[str, str],
    wait: bool = False,
    readonly_project: bool = True,
) -> subprocess.CompletedProcess[str]:
    args = ["sudo", "-n", "systemd-run", "--unit", unit, "--property=Type=exec"]
    if wait:
        args.extend(["--wait", "--pipe"])
    write_paths = list(dict.fromkeys([state, *writable]))
    args.extend(
        [
            "--property=User=" + pwd.getpwuid(os.getuid()).pw_name,
            "--property=Group=" + grp.getgrgid(os.getgid()).gr_name,
            "--property=ProtectSystem=strict",
            "--property=PrivateTmp=true",
            "--property=NoNewPrivileges=true",
            "--property=ReadWritePaths=" + " ".join(map(str, write_paths)),
            "--working-directory=" + str(project),
        ]
    )
    if readonly_project:
        args.append("--property=ReadOnlyPaths=" + str(project))
    args.extend(f"--setenv={key}={value}" for key, value in env.items())
    args.append("--")
    args.extend(command)
    return _run(args, check=True, timeout=120 if wait else 30)


def _wait_active(unit: str, expected: str, timeout: float = 15) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = _run(["systemctl", "is-active", unit], check=False).stdout.strip()
        if state == expected:
            return
        time.sleep(0.1)
    raise RuntimeError(f"systemd unit did not become {expected}: {unit}")


def _wait_tcp(port: int, timeout: float = 15) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError("systemd MCP HTTP listener did not become ready")


def _unit_property(unit: str, name: str) -> str:
    return _run(["systemctl", "show", "--property=" + name, "--value", unit]).stdout.strip()


def _start_unit(*args, unit: str, **kwargs) -> None:
    try:
        _systemd_run(unit, *args, **kwargs)
    except RuntimeError as exc:
        status = _run(["sudo", "-n", "systemctl", "status", "--no-pager", unit], check=False).stdout
        journal = _run(
            ["sudo", "-n", "journalctl", "--no-pager", "-u", unit, "-n", "30"], check=False
        ).stdout
        detail = (status + "\n" + journal).strip()[-4000:]
        raise RuntimeError(f"unit start failed: {exc}; diagnostics:\n{detail}") from exc


async def _exercise(project: Path, state: Path, remote_sha: str, port: int, initial_sha: str) -> None:
    async with Client(f"http://127.0.0.1:{port}/mcp") as client:
        info = await client.call_tool("get_server_info", {})
        capability = info.structured_content["execution"]["agent_runtime"]["project_sync"]
        assert capability["tool"] == "sync_project" and capability["supported"] is True

        deadline = time.monotonic() + 15
        while True:
            synced = await client.call_tool("sync_project", {"project": "demo", "branch": "DEV"})
            if not synced.is_error:
                break
            message = synced.content[0].text.lower() if synced.content else ""
            if "supervisor is unavailable" not in message or time.monotonic() >= deadline:
                raise AssertionError(f"sync_project did not reach the supervisor: {synced.content}")
            await asyncio.sleep(0.1)
        assert synced.structured_content["after_sha"] == remote_sha
        assert _git(project, "rev-parse", "refs/remotes/origin/DEV") == remote_sha

        mismatch = await client.call_tool(
            "start_agent_task",
            {
                "project": "demo",
                "executor": "opencode",
                "model": "opencode/test-model",
                "prompt": "A mismatched expected SHA must not queue.",
                "task_id": "systemd-wrong-sha",
                "base_ref": "refs/remotes/origin/DEV",
                "expected_base_sha": "0" * 40,
            },
        )
        assert mismatch.is_error
        assert "base ref mismatch" in mismatch.content[0].text.lower(), mismatch.content
        absent = await client.call_tool("get_agent_task_status", {"task_id": "systemd-wrong-sha"})
        assert absent.is_error
        assert _git(project, "rev-parse", "refs/remotes/origin/DEV") == remote_sha

        accepted = await client.call_tool(
            "start_agent_task",
            {
                "project": "demo",
                "executor": "opencode",
                "model": "opencode/test-model",
                "prompt": "Verify the exact canonical remote base.",
                "task_id": "systemd-exact-base",
                "branch": "jarvis/systemd-exact-base",
                "base_ref": "refs/remotes/origin/DEV",
                "expected_base_sha": remote_sha,
            },
        )
        assert not accepted.is_error, accepted.content
        assert accepted.structured_content["base_sha"] == remote_sha
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            status = await client.call_tool(
                "get_agent_task_status", {"task_id": "systemd-exact-base"}
            )
            assert not status.is_error, status.content
            if status.structured_content["status"] in {"completed", "failed", "interrupted"}:
                break
            await asyncio.sleep(0.1)
        assert status.structured_content["status"] == "completed", status.structured_content
        assert status.structured_content["base_sha"] == remote_sha
        assert _git(project, "rev-parse", "HEAD") == initial_sha
        assert _git(project, "status", "--porcelain") == ""


async def _assert_unavailable_supervisor_does_not_queue(port: int) -> None:
    async with Client(f"http://127.0.0.1:{port}/mcp") as client:
        unavailable = await client.call_tool(
            "start_agent_task",
            {
                "project": "demo",
                "executor": "opencode",
                "model": "opencode/test-model",
                "prompt": "An unavailable supervisor must not queue.",
                "task_id": "systemd-supervisor-unavailable",
                "base_ref": "refs/remotes/origin/DEV",
                "expected_base_sha": "0" * 40,
            },
        )
        assert unavailable.is_error
        no_queue = await client.call_tool(
            "get_agent_task_status", {"task_id": "systemd-supervisor-unavailable"}
        )
        assert no_queue.is_error


def main() -> None:
    if os.geteuid() == 0:
        raise RuntimeError("run this fixture as the hosted runner user; systemd-run uses sudo only for units")
    runner_home = Path.home()
    temp_base = Path(os.environ.get("RUNNER_TEMP", tempfile.gettempdir()))
    temp_base.mkdir(parents=True, exist_ok=True)
    long_prefix = "jarvis-systemd-git-sync-" + "x" * 72
    with tempfile.TemporaryDirectory(prefix=long_prefix, dir=temp_base) as temp:
        root = Path(temp)
        project = root / "projects" / "demo"
        project.parent.mkdir()
        state = root / "state"
        worktrees = root / "worktrees"
        artifacts = root / "artifacts"
        fake_bin = root / "fake-bin"
        remote = root / "remote.git"
        for directory in (state, worktrees, artifacts, fake_bin):
            directory.mkdir(parents=True, exist_ok=True)
        if not isinstance(socket_path(state), bytes):
            raise RuntimeError("acceptance fixture did not exercise the abstract AF_UNIX socket path")
        _run(["git", "init", "-q", "--bare", str(remote)])
        project.mkdir()
        _run(["git", "init", "-q", "-b", "DEV", str(project)])
        _run(["git", "-C", str(project), "config", "user.name", "CI Fixture"])
        _run(["git", "-C", str(project), "config", "user.email", "ci@example.invalid"])
        (project / "README.md").write_text("# fenced fixture\n", encoding="utf-8")
        _run(["git", "-C", str(project), "add", "README.md"])
        _run(["git", "-C", str(project), "commit", "-qm", "initial"])
        initial_sha = _git(project, "rev-parse", "HEAD")
        _run(["git", "-C", str(project), "remote", "add", "origin", str(remote)])
        _run(["git", "-C", str(project), "push", "-u", "origin", "DEV"])
        _run(["git", "--git-dir", str(remote), "symbolic-ref", "HEAD", "refs/heads/DEV"])
        publisher = root / "publisher"
        _run(["git", "clone", "-q", str(remote), str(publisher)])
        _run(["git", "-C", str(publisher), "config", "user.name", "CI Fixture"])
        _run(["git", "-C", str(publisher), "config", "user.email", "ci@example.invalid"])
        (publisher / "remote.txt").write_text("remote advance\n", encoding="utf-8")
        _run(["git", "-C", str(publisher), "add", "remote.txt"])
        _run(["git", "-C", str(publisher), "commit", "-qm", "remote advance"])
        _run(["git", "-C", str(publisher), "push", "origin", "DEV"])
        remote_sha = _git(publisher, "rev-parse", "HEAD")

        fake = fake_bin / "fake-opencode"
        fake.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "if '--version' in sys.argv: print('fake-opencode 1.0'); raise SystemExit(0)\n"
            "if len(sys.argv) > 1 and sys.argv[1] == 'run':\n"
            " print(json.dumps({'type':'step_start','sessionID':'ci-fixture','part':{'type':'step-start'}}), flush=True)\n"
            " print(json.dumps({'type':'text','sessionID':'ci-fixture','part':{'type':'text','text':'OK'}}), flush=True)\n"
            " print(json.dumps({'type':'step_finish','sessionID':'ci-fixture','part':{'type':'step-finish','reason':'stop','cost':0.0,'tokens':{'input':1,'output':1}}}), flush=True)\n"
            " raise SystemExit(0)\n"
            "print('{}'); raise SystemExit(0)\n",
            encoding="utf-8",
        )
        fake.chmod(0o755)

        port_sock = socket.socket()
        port_sock.bind(("127.0.0.1", 0))
        port = port_sock.getsockname()[1]
        port_sock.close()
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": str(runner_home),
            "PYTHONPATH": str(ROOT / "src"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "JARVIS_DATA_DIR": str(state),
            "JARVIS_DB_PATH": str(state / "jarvis.db"),
            "JARVIS_PROJECTS_ROOT": str(project.parent),
            "JARVIS_WORKTREES_ROOT": str(worktrees),
            "JARVIS_ARTIFACTS_ROOT": str(artifacts),
            "JARVIS_OPENCODE_BIN": str(fake),
            "JARVIS_OPENCODE_ALLOWED_MODELS": "opencode/test-model",
            "JARVIS_AGENT_MIN_TIMEOUT_SECONDS": "1",
            "JARVIS_AGENT_DEFAULT_TIMEOUT_SECONDS": "3",
            "JARVIS_AGENT_MAX_TIMEOUT_SECONDS": "30",
            "JARVIS_AGENT_HEARTBEAT_SECONDS": "1",
            "JARVIS_AGENT_STALE_AFTER_SECONDS": "10",
            "JARVIS_AGENT_EXPORT_SESSION": "0",
            "JARVIS_SUPERVISOR_POLL_SECONDS": "0.05",
            "JARVIS_AUTH_MODE": "none",
            "JARVIS_ALLOW_LOOPBACK_HTTP_WEBHOOKS": "1",
        }
        common_write = [state]
        supervisor_write = [state, project, worktrees, artifacts]
        # Prove a fetch attempted under the MCP unit's exact read-only project
        # fence fails, with the existing tracking ref unchanged.
        probe = (
            "from pathlib import Path; from jarvis_core.agents.git_sync import ProjectGitSync; "
            f"p=Path({str(project)!r}); r=ProjectGitSync().sync(p,'DEV'); "
            "assert r['result']=='failed' and r['reason'] in {'fetch_rejected','fetch_unavailable'}, r"
        )
        _systemd_run(
            "jarvis-git-sync-readonly-probe",
            [sys.executable, "-c", probe],
            project=project,
            state=state,
            writable=common_write,
            env=env,
            wait=True,
        )
        assert _git(project, "rev-parse", "refs/remotes/origin/DEV") == initial_sha

        supervisor = "jarvis-git-sync-supervisor-fixture"
        mcp = "jarvis-git-sync-mcp-fixture"
        try:
            _start_unit(
                [
                    sys.executable,
                    "-m",
                    "jarvis_core.cli",
                    "serve",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--data-dir",
                    str(state),
                ],
                unit=mcp,
                project=project,
                state=state,
                writable=common_write,
                env=env,
            )
            _wait_active(mcp, "active")
            _wait_tcp(port)
            asyncio.run(_assert_unavailable_supervisor_does_not_queue(port))
            _start_unit(
                [sys.executable, "-m", "jarvis_core.cli", "supervisor", "--data-dir", str(state)],
                unit=supervisor,
                project=project,
                state=state,
                writable=supervisor_write,
                env=env,
                readonly_project=False,
            )
            _wait_active(supervisor, "active")
            assert _unit_property(mcp, "ProtectSystem") == "strict"
            assert str(project) in _unit_property(mcp, "ReadOnlyPaths")
            assert str(project) not in _unit_property(mcp, "ReadWritePaths")
            assert _unit_property(supervisor, "ProtectSystem") == "strict"
            assert str(project) in _unit_property(supervisor, "ReadWritePaths")
            assert _unit_property(mcp, "User") == _unit_property(supervisor, "User")
            asyncio.run(_exercise(project, state, remote_sha, port, initial_sha))
        finally:
            _run(["sudo", "-n", "systemctl", "stop", mcp, supervisor], check=False, timeout=30)
        print("systemd MCP read-only fence, supervisor sync, mismatch/unavailable rejection, and exact-base start passed")


if __name__ == "__main__":
    main()
