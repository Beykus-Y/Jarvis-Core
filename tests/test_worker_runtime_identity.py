from __future__ import annotations

import grp
import json
import os
import pwd
import signal
import stat
import threading
import time
from dataclasses import replace

import pytest

from jarvis_core.agents.worker import AgentWorker, WorkerConfig
from jarvis_core.agents.worker_protocol import atomic_write_json
from jarvis_core.runtime import JarvisRuntime


def _wait_for(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition was not reached before timeout")


@pytest.mark.asyncio
async def test_single_slot_worker_publishes_fresh_then_stale_identity_and_cleans_up(settings, tmp_path, monkeypatch):
    worker_root = tmp_path / "worker"
    worker_root.mkdir(mode=0o2770)
    os.chmod(worker_root, 0o2770)
    worker_settings = replace(
        settings,
        worker_root=worker_root,
        executor_user=pwd.getpwuid(os.getuid()).pw_name,
        executor_group=grp.getgrgid(os.getgid()).gr_name,
        agent_max_concurrency=1,
        worker_heartbeat_stale_seconds=6,
    )
    worker = AgentWorker(
        WorkerConfig(
            worker_root=worker_root,
            home=str(tmp_path / "worker-home"),
            poll_seconds=0.02,
            heartbeat_seconds=60,
            max_concurrency=1,
        )
    )
    monkeypatch.setattr(signal, "signal", lambda *_args: None)
    identity_path = worker_root / "worker-identity.json"
    worker_thread = threading.Thread(target=worker.run, daemon=True)
    previous_umask = os.umask(0o007)
    try:
        worker_thread.start()
        try:
            _wait_for(identity_path.exists)
        except BaseException:
            worker._stop.set()
            worker_thread.join(timeout=5)
            raise
    finally:
        os.umask(previous_umask)
    runtime = JarvisRuntime(worker_settings)
    try:
        await runtime.start()
        _wait_for(lambda: runtime.agents.limits()["worker_runtime"]["status"] == "ready")
        ready = runtime.agents.limits()["worker_runtime"]
        assert ready["max_concurrency"] == 1
        assert ready["evidence"] == "worker_reported_configuration"
        metadata = identity_path.stat()
        assert stat.S_IMODE(metadata.st_mode) == 0o660

        identity = json.loads(identity_path.read_text(encoding="utf-8"))
        identity["heartbeat_at"] = "2000-01-01T00:00:00+00:00"
        atomic_write_json(identity_path, identity, root=worker_root, mode=0o660)
        stale = runtime.agents.limits()["worker_runtime"]
        assert stale["status"] == "stale"
        assert stale["evidence"] == "reported_stale"
    finally:
        worker._stop.set()
        worker_thread.join(timeout=5)
        await runtime.stop()
    assert not worker_thread.is_alive()
    assert not identity_path.exists()


def test_single_slot_worker_keeps_running_if_optional_identity_cannot_be_written(tmp_path, monkeypatch):
    worker_root = tmp_path / "worker"
    worker_root.mkdir(mode=0o2770)
    worker = AgentWorker(
        WorkerConfig(
            worker_root=worker_root,
            home=str(tmp_path / "worker-home"),
            poll_seconds=0.02,
            heartbeat_seconds=1,
            max_concurrency=1,
        )
    )
    monkeypatch.setattr(signal, "signal", lambda *_args: None)

    def unavailable_identity() -> None:
        raise PermissionError("fixture: identity file is not writable")

    monkeypatch.setattr(worker, "_write_worker_identity", unavailable_identity)
    result: list[int] = []
    worker_thread = threading.Thread(target=lambda: result.append(worker.run()), daemon=True)
    worker_thread.start()
    try:
        _wait_for(lambda: worker._lock_handle is not None)
        assert worker_thread.is_alive()
        assert not (worker_root / "worker-identity.json").exists()
    finally:
        worker._stop.set()
        worker_thread.join(timeout=5)
    assert not worker_thread.is_alive()
    assert result == [0]
