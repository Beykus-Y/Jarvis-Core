"""Narrow local RPC from the read-only MCP process to its supervisor."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import struct
import time
from pathlib import Path
from typing import Any

from ..errors import AgentValidationError

SOCKET_NAME = "agent-git-sync.sock"
MAX_FRAME = 4096
RPC_TIMEOUT_SECONDS = 75


def socket_path(data_dir: Path) -> Path | bytes:
    candidate = data_dir / SOCKET_NAME
    if len(os.fsencode(candidate)) < 100:
        return candidate
    digest = hashlib.sha256(os.fsencode(os.path.abspath(data_dir))).hexdigest()[:24]
    # Abstract AF_UNIX sockets avoid pathname limits and PrivateTmp isolation.
    return f"\0jarvis-core-{os.getuid()}-{digest}".encode()


def request_sync(data_dir: Path, project: str, branch: str) -> dict[str, Any]:
    """Ask the trusted supervisor to sync one configured project branch."""
    if not project or len(project) > 128 or not project.replace("-", "").replace("_", "").isalnum():
        raise AgentValidationError("project sync request is invalid")
    if not branch or len(branch) > 128:
        raise AgentValidationError("project sync request is invalid")
    payload = (
        json.dumps({"version": 1, "action": "sync_project", "project": project, "branch": branch}).encode() + b"\n"
    )
    path = socket_path(data_dir)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(RPC_TIMEOUT_SECONDS)
            client.connect(path if isinstance(path, bytes) else str(path))
            if not hasattr(socket, "SO_PEERCRED"):
                raise AgentValidationError("project sync supervisor identity is unavailable")
            _pid, peer_uid, _gid = struct.unpack(
                "3i", client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            )
            if peer_uid != os.getuid():
                raise AgentValidationError("project sync supervisor identity is not trusted")
            client.sendall(payload)
            response = bytearray()
            deadline = time.monotonic() + RPC_TIMEOUT_SECONDS
            while len(response) <= MAX_FRAME:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("project sync response timed out")
                client.settimeout(remaining)
                chunk = client.recv(min(1024, MAX_FRAME + 1 - len(response)))
                if not chunk:
                    break
                response.extend(chunk)
                if b"\n" in response:
                    break
    except (OSError, TimeoutError) as exc:
        raise AgentValidationError("project sync supervisor is unavailable or timed out") from exc
    if len(response) > MAX_FRAME or not response.endswith(b"\n"):
        raise AgentValidationError("project sync supervisor returned an invalid response")
    try:
        result = json.loads(response[:-1])
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AgentValidationError("project sync supervisor returned an invalid response") from exc
    if not isinstance(result, dict) or set(result) != {"ok", "evidence", "error"}:
        raise AgentValidationError("project sync supervisor returned an invalid response")
    if result["ok"] is not True:
        message = result["error"]
        if message == "maintenance_fenced":
            raise AgentValidationError("Project sync is fenced by maintenance")
        raise AgentValidationError("project sync supervisor rejected the request")
    evidence = result["evidence"]
    if not isinstance(evidence, dict) or set(evidence) != {"before_sha", "after_sha", "result", "reason"}:
        raise AgentValidationError("project sync supervisor returned invalid sync evidence")
    return evidence


def same_user(peer_uid: int) -> bool:
    return peer_uid == os.getuid()
