"""Test-only preflight and consumer for one completed updater producer run.

This script deliberately does not download artifacts or mint credentials. The
operator obtains the pinned artifacts/evidence through an approved read-only
connector. The installed updater remains responsible for its normal signatures,
CI gate, maintenance fence, rollback, and terminal outbox.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
PIN_FILE = ROOT / "tests/fixtures/producer-consumer-a150781.json"
EXPECTED_REPOSITORY = "Beykus-Y/Jarvis-Core"
EXPECTED_SHA = "a1507815c03b3a5ac230db2ec2959b11f70925e6"
EXPECTED_RUN_ID = 47512625271
EXPECTED_ATTEMPT = 1
EXPECTED_JOBS = frozenset(
    {
        "test (3.10)",
        "test (3.12)",
        "package-candidate",
        "bundle-install-acceptance",
        "installed-runtime-systemd-acceptance",
    }
)
EXPECTED_ARTIFACTS = {
    "offline_bundle": {
        "id": 15929418807,
        "name": f"jarvis-core-offline-candidate-{EXPECTED_SHA}",
        "zip_sha256": "557b3232531bd5a56de012e0e6763fad03de45474948c15f6ff56e073624d9ff",
        "size_bytes": 16750929,
        "expires_at": "2026-12-19T11:08:49Z",
    },
    "updater_runtime": {
        "id": 15929631651,
        "name": f"jarvis-core-updater-runtime-{EXPECTED_SHA}",
        "zip_sha256": "0bf373ec8ebd0a08248b57123ee70ecb547d10b698dc7d4cb6efa57f90a79378",
        "size_bytes": 9513264,
        "expires_at": "2026-12-19T11:08:46Z",
    },
    "candidate_metadata": {
        "id": 15930095699,
        "name": f"jarvis-core-candidate-{EXPECTED_SHA}",
        "zip_sha256": "ca91841e676bb152d63a1410f1e09ebe225347d46b822549856964770b0eebb6",
        "size_bytes": 127887,
        "expires_at": "2026-12-19T11:08:48Z",
    },
}
MAX_ARTIFACT_ZIP_BYTES = 32 * 1024 * 1024
MAX_MEMBER_BYTES = 20 * 1024 * 1024
MAX_TOTAL_UNPACKED_BYTES = 40 * 1024 * 1024
SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
STAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,95}$")
SCENARIO_STATUS = {"success": "succeeded", "forced_rollback": "rolled_back"}
UPDATER_CLI_ROOT = Path("/opt/jarvis-core-updater/releases")


class ConsumerInputError(ValueError):
    """Producer evidence or artifact bytes do not match the fixed consumer pins."""


class ConsumerExecutionBlocked(RuntimeError):
    """The disposable root-only command cannot be executed in this environment."""


@dataclass(frozen=True)
class ValidatedInputs:
    commit: str
    producer_run_id: int
    producer_attempt: int
    artifact_paths: dict[str, Path]
    bundle_path: Path
    bundle_sha256: str
    scenario_stages: dict[str, str]


def _read_json(path: Path, *, max_bytes: int = 256 * 1024) -> dict[str, Any]:
    try:
        info = path.lstat()
    except OSError as exc:
        raise ConsumerInputError("producer evidence is unavailable") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
        raise ConsumerInputError("producer evidence is not a bounded regular file")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ConsumerInputError("producer evidence is not valid JSON") from exc
    if not isinstance(value, dict):
        raise ConsumerInputError("producer evidence root must be an object")
    return value


def _sha256_file(path: Path, *, max_bytes: int) -> str:
    try:
        info = path.lstat()
    except OSError as exc:
        raise ConsumerInputError("producer artifact is unavailable") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
        raise ConsumerInputError("producer artifact is not a bounded regular file")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _archive_bytes(archive: zipfile.ZipFile, expected_names: set[str]) -> dict[str, bytes]:
    infos = archive.infolist()
    names: set[str] = set()
    total_size = 0
    for info in infos:
        path = PurePosixPath(info.filename)
        mode = info.external_attr >> 16
        if (
            not info.filename
            or "\\" in info.filename
            or path.is_absolute()
            or path.as_posix() != info.filename
            or any(part in {"", ".", ".."} for part in path.parts)
            or info.filename in names
            or stat.S_ISLNK(mode)
            or info.file_size < 0
            or info.file_size > MAX_MEMBER_BYTES
        ):
            raise ConsumerInputError("producer artifact ZIP contains an unsafe or duplicate member")
        names.add(info.filename)
        total_size += info.file_size
        if total_size > MAX_TOTAL_UNPACKED_BYTES:
            raise ConsumerInputError("producer artifact ZIP exceeds its total unpacked size limit")
    if names != expected_names:
        raise ConsumerInputError("producer artifact ZIP has missing or unexpected files")
    result: dict[str, bytes] = {}
    for name in expected_names:
        info = archive.getinfo(name)
        if info.file_size > MAX_MEMBER_BYTES:
            raise ConsumerInputError("producer artifact ZIP member exceeds its unpacked size limit")
        with archive.open(info) as source:
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = source.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > info.file_size or total > MAX_MEMBER_BYTES:
                    raise ConsumerInputError("producer artifact ZIP member exceeded declared size")
                chunks.append(chunk)
        if total != info.file_size:
            raise ConsumerInputError("producer artifact ZIP member was truncated")
        result[name] = b"".join(chunks)
    return result


def validate_inputs(
    evidence_path: Path,
    artifact_paths: dict[str, Path],
    *,
    pins_path: Path = PIN_FILE,
) -> ValidatedInputs:
    """Validate the completed producer run, all job/artifact IDs, and bytes."""
    evidence = _read_json(evidence_path)
    pins = _read_json(pins_path)
    if pins != evidence:
        # The source snapshot and the reviewed exact pins are one immutable input.
        raise ConsumerInputError("external producer evidence differs from the reviewed exact-pin fixture")
    if set(evidence) != {"schema_version", "source", "producer", "jobs", "artifacts", "scenario_stages"}:
        raise ConsumerInputError("producer evidence has missing or unknown root fields")
    if type(evidence["schema_version"]) is not int or evidence["schema_version"] != 1:
        raise ConsumerInputError("producer evidence schema is unsupported")
    producer = evidence["producer"]
    if producer != {
        "id": EXPECTED_RUN_ID,
        "attempt": EXPECTED_ATTEMPT,
        "repository": EXPECTED_REPOSITORY,
        "sha": EXPECTED_SHA,
        "status": "completed",
        "conclusion": "success",
    }:
        raise ConsumerInputError("producer must be the completed successful run for the pinned SHA and attempt")
    source = evidence["source"]
    if not isinstance(source, dict):
        raise ConsumerInputError("producer evidence provenance is invalid")
    expected_base = f"https://api.github.com/repos/{EXPECTED_REPOSITORY}/actions/runs/{EXPECTED_RUN_ID}"
    if (
        source.get("read_method") != "GitHub read-only connector"
        or source.get("run_url") != expected_base
        or source.get("jobs_url") != expected_base + "/jobs"
        or source.get("artifacts_url") != expected_base + "/artifacts"
        or not isinstance(source.get("observed_at"), str)
    ):
        raise ConsumerInputError("producer evidence provenance is invalid")
    jobs = evidence["jobs"]
    if not isinstance(jobs, list):
        raise ConsumerInputError("producer jobs must be a list")
    names: set[str] = set()
    for job in jobs:
        if (
            not isinstance(job, dict)
            or type(job.get("id")) is not int
            or type(job.get("run_id")) is not int
            or job.get("run_id") != EXPECTED_RUN_ID
            or not isinstance(job.get("name"), str)
            or job["name"] in names
            or job.get("status") != "completed"
            or job.get("conclusion") != "success"
        ):
            raise ConsumerInputError("producer job evidence is incomplete, duplicated, or unsuccessful")
        names.add(job["name"])
    if names != EXPECTED_JOBS:
        raise ConsumerInputError("producer job set does not match the required acceptance jobs")
    raw_artifacts = evidence["artifacts"]
    if not isinstance(raw_artifacts, dict) or set(raw_artifacts) != set(EXPECTED_ARTIFACTS):
        raise ConsumerInputError("producer artifact roles are incomplete or unexpected")
    if set(artifact_paths) != set(EXPECTED_ARTIFACTS):
        raise ConsumerInputError("local consumer artifact set does not match the pinned producer")
    checked_archives: dict[str, dict[str, bytes]] = {}
    for role, expected in EXPECTED_ARTIFACTS.items():
        metadata = raw_artifacts[role]
        expected_workflow = {"id": EXPECTED_RUN_ID, "head_sha": EXPECTED_SHA}
        expires_at = expected["expires_at"]
        try:
            expiry = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
        except (AttributeError, ValueError) as exc:
            raise ConsumerInputError("fixed artifact expiry pin is invalid") from exc
        if (
            not isinstance(metadata, dict)
            or set(metadata) != {"id", "name", "zip_sha256", "size_bytes", "expired", "expires_at", "workflow_run"}
            or metadata.get("id") != expected["id"]
            or metadata.get("name") != expected["name"]
            or metadata.get("zip_sha256") != expected["zip_sha256"]
            or metadata.get("size_bytes") != expected["size_bytes"]
            or metadata.get("expired") is not False
            or metadata.get("expires_at") != expires_at
            or expiry.tzinfo is None
            or expiry <= datetime.now(timezone.utc)
            or metadata.get("workflow_run") != expected_workflow
        ):
            raise ConsumerInputError("producer artifact metadata does not match the fixed ID/digest/expiry pins")
        path = Path(artifact_paths[role])
        if _sha256_file(path, max_bytes=MAX_ARTIFACT_ZIP_BYTES) != expected["zip_sha256"]:
            raise ConsumerInputError(f"{role} ZIP digest does not match the producer pin")
        try:
            with zipfile.ZipFile(path) as archive:
                if role == "offline_bundle":
                    expected_names = {
                        "candidate-evidence.json",
                        f"jarvis-core-offline-{EXPECTED_SHA}.tar.zst",
                    }
                elif role == "updater_runtime":
                    expected_names = {
                        "updater-evidence.json",
                        f"jarvis-core-updater-runtime-{EXPECTED_SHA}.tar.zst",
                    }
                else:
                    expected_names = {
                        "release-manifest.json",
                        "wheel/jarvis_core-0.2.0-py3-none-any.whl",
                    }
                checked_archives[role] = _archive_bytes(archive, expected_names)
        except (OSError, zipfile.BadZipFile) as exc:
            raise ConsumerInputError(f"{role} ZIP cannot be safely opened") from exc
    offline = checked_archives["offline_bundle"]
    updater = checked_archives["updater_runtime"]
    candidate = checked_archives["candidate_metadata"]
    bundle_name = f"jarvis-core-offline-{EXPECTED_SHA}.tar.zst"
    updater_name = f"jarvis-core-updater-runtime-{EXPECTED_SHA}.tar.zst"
    candidate_evidence = json.loads(offline["candidate-evidence.json"])
    updater_evidence = json.loads(updater["updater-evidence.json"])
    release_manifest = json.loads(candidate["release-manifest.json"])
    bundle_hash = hashlib.sha256(offline[bundle_name]).hexdigest()
    updater_hash = hashlib.sha256(updater[updater_name]).hexdigest()
    wheel_hash = hashlib.sha256(candidate["wheel/jarvis_core-0.2.0-py3-none-any.whl"]).hexdigest()
    if (
        candidate_evidence.get("repository") != EXPECTED_REPOSITORY
        or candidate_evidence.get("commit") != EXPECTED_SHA
        or candidate_evidence.get("kind") != "unsigned-offline-bundle-candidate"
        or candidate_evidence.get("workflow_run")
        != {"attempt": EXPECTED_ATTEMPT, "conclusion": "unknown", "id": EXPECTED_RUN_ID}
        or candidate_evidence.get("artifact") != {"id": bundle_name, "sha256": bundle_hash}
        or updater_evidence.get("repository") != EXPECTED_REPOSITORY
        or updater_evidence.get("commit") != EXPECTED_SHA
        or updater_evidence.get("kind") != "unsigned-updater-runtime-ci-candidate"
        or updater_evidence.get("workflow_run")
        != {"attempt": EXPECTED_ATTEMPT, "conclusion": "unknown", "id": EXPECTED_RUN_ID}
        or updater_evidence.get("artifact") != {"id": updater_name, "sha256": updater_hash}
        or updater_evidence.get("candidate_bundle") != {"id": bundle_name, "sha256": bundle_hash}
        or release_manifest.get("repository") != EXPECTED_REPOSITORY
        or release_manifest.get("commit") != EXPECTED_SHA
        or release_manifest.get("attestations", {}).get("ci") != {"conclusion": "unknown", "run_id": EXPECTED_RUN_ID}
        or release_manifest.get("artifact")
        != {
            "id": "jarvis_core-0.2.0-py3-none-any.whl",
            "sha256": wheel_hash,
        }
    ):
        raise ConsumerInputError("candidate evidence does not bind the exact artifacts and SHA")
    stages = evidence["scenario_stages"]
    if (
        not isinstance(stages, dict)
        or set(stages) != set(SCENARIO_STATUS)
        or any(not isinstance(stage, str) or not STAGE_RE.fullmatch(stage) for stage in stages.values())
        or len(set(stages.values())) != len(stages)
    ):
        raise ConsumerInputError("consumer scenario stage IDs are invalid or reused")
    return ValidatedInputs(
        EXPECTED_SHA,
        EXPECTED_RUN_ID,
        EXPECTED_ATTEMPT,
        {role: Path(path).resolve(strict=True) for role, path in artifact_paths.items()},
        Path("/var/lib/jarvis-core-updater/staged") / stages["success"] / bundle_name,
        bundle_hash,
        dict(stages),
    )


def apply_scenario(inputs: ValidatedInputs, scenario: str) -> dict[str, Any]:
    """Invoke one case on its own prepared disposable runner."""
    if scenario not in SCENARIO_STATUS:
        raise ConsumerExecutionBlocked("consumer scenario is not one of the two fixed cases")
    if os.geteuid() != 0:
        raise ConsumerExecutionBlocked("isolated consumer requires root to invoke jarvis-core-update --apply")
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise ConsumerExecutionBlocked("apply consumer is restricted to a disposable GitHub-hosted runner")
    cli = UPDATER_CLI_ROOT / inputs.commit / ".venv/bin/jarvis-core-update"
    try:
        cli_info = cli.lstat()
    except OSError as exc:
        raise ConsumerExecutionBlocked("pinned installed updater CLI is unavailable") from exc
    if stat.S_ISLNK(cli_info.st_mode) or not stat.S_ISREG(cli_info.st_mode) or not os.access(cli, os.X_OK):
        raise ConsumerExecutionBlocked("pinned installed updater CLI is not a regular executable")
    command = [str(cli), "--apply", inputs.scenario_stages[scenario]]
    completed = subprocess.run(command, check=False, capture_output=True, text=True, timeout=240, env=os.environ.copy())
    try:
        result = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise ConsumerExecutionBlocked(f"{scenario} CLI result was not a safe status object") from exc
    if not isinstance(result, dict) or result.get("status") != SCENARIO_STATUS[scenario] or completed.returncode != 0:
        raise ConsumerExecutionBlocked(f"{scenario} CLI did not reach its expected terminal status")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate one fixed producer and run the disposable updater consumer.")
    parser.add_argument("--evidence", type=Path, default=PIN_FILE)
    parser.add_argument("--offline-bundle-zip", type=Path, required=True)
    parser.add_argument("--updater-runtime-zip", type=Path, required=True)
    parser.add_argument("--candidate-metadata-zip", type=Path, required=True)
    parser.add_argument("--apply", action="store_true", help="invoke one prepared disposable scenario")
    parser.add_argument("--scenario", choices=tuple(SCENARIO_STATUS))
    args = parser.parse_args(argv)
    try:
        if args.apply != (args.scenario is not None):
            raise ConsumerInputError("--apply requires exactly one fixed --scenario")
        inputs = validate_inputs(
            args.evidence,
            {
                "offline_bundle": args.offline_bundle_zip,
                "updater_runtime": args.updater_runtime_zip,
                "candidate_metadata": args.candidate_metadata_zip,
            },
        )
        if args.apply:
            result = apply_scenario(inputs, args.scenario)
            print(
                json.dumps(
                    {
                        "status": "completed",
                        "scenario": args.scenario,
                        "commit": inputs.commit,
                        "producer_run_id": inputs.producer_run_id,
                        "result": result,
                    },
                    sort_keys=True,
                )
            )
        else:
            print(
                json.dumps(
                    {
                        "status": "inputs_verified",
                        "commit": inputs.commit,
                        "producer_run_id": inputs.producer_run_id,
                        "producer_attempt": inputs.producer_attempt,
                        "bundle_sha256": inputs.bundle_sha256,
                        "scenario_stages": inputs.scenario_stages,
                        "apply_started": False,
                    },
                    sort_keys=True,
                )
            )
        return 0
    except (ConsumerInputError, ConsumerExecutionBlocked, OSError) as exc:
        print(json.dumps({"status": "blocked", "reason": str(exc)}, sort_keys=True), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
