"""Strict test adapter for an externally observed, completed Actions run."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from deploy.updater.update_runner import CIJob, CIRun  # noqa: E402

RECORDED_RUN_ID = 47509636544
RECORDED_SHA = "ce9cefecf939591aaf266d094293219a12b2bd94"
RECORDED_ATTEMPT = 2
RECORDED_JOBS = {
    "test (3.10)",
    "test (3.12)",
    "package-candidate",
    "bundle-install-acceptance",
    "installed-runtime-systemd-acceptance",
}
SNAPSHOT_PATH = Path(__file__).parent / "fixtures/actions-run-47509636544.json"


class ConnectorSnapshotClient:
    """Expose only a fixed connector-read run/job snapshot to ReleaseVerifier.

    The snapshot is evidence for this disposable fixture, not live evidence for
    a later release and not a production CLI mode.
    """

    def __init__(self, path: Path = SNAPSHOT_PATH, *, expected_sha: str = RECORDED_SHA):
        document = json.loads(path.read_text(encoding="utf-8"))
        if (
            set(document) != {"schema_version", "source", "run", "jobs"}
            or type(document["schema_version"]) is not int
            or document["schema_version"] != 1
        ):
            raise ValueError("external Actions snapshot schema is invalid")
        source = document["source"]
        if (
            source.get("read_method") != "GitHub read-only connector"
            or source.get("run_url")
            != f"https://api.github.com/repos/Beykus-Y/Jarvis-Core/actions/runs/{RECORDED_RUN_ID}"
            or source.get("jobs_url")
            != f"https://api.github.com/repos/Beykus-Y/Jarvis-Core/actions/runs/{RECORDED_RUN_ID}/jobs"
            or not isinstance(source.get("observed_at"), str)
        ):
            raise ValueError("external Actions snapshot provenance is invalid")
        raw_run = document["run"]
        if (
            raw_run.get("id") != RECORDED_RUN_ID
            or raw_run.get("repository") != "Beykus-Y/Jarvis-Core"
            or raw_run.get("workflow_name") != "CI"
            or raw_run.get("head_sha") != expected_sha
            or raw_run.get("status") != "completed"
            or raw_run.get("conclusion") != "success"
            or raw_run.get("attempt") != RECORDED_ATTEMPT
        ):
            raise ValueError("external Actions run does not match the exact approved candidate")
        raw_jobs = document["jobs"]
        if not isinstance(raw_jobs, list):
            raise ValueError("external Actions jobs must be a list")
        jobs: list[CIJob] = []
        names: set[str] = set()
        for job in raw_jobs:
            if (
                not isinstance(job, dict)
                or job.get("run_id") != RECORDED_RUN_ID
                or type(job.get("id")) is not int
                or not isinstance(job.get("name"), str)
                or job["name"] in names
                or job.get("status") != "completed"
                or job.get("conclusion") != "success"
            ):
                raise ValueError("external Actions job evidence is invalid")
            names.add(job["name"])
            jobs.append(CIJob(job["name"], job["status"], job["conclusion"]))
        if names != RECORDED_JOBS:
            raise ValueError("external Actions job set is incomplete or unexpected")
        self.run = CIRun(
            RECORDED_RUN_ID,
            "Beykus-Y/Jarvis-Core",
            "CI",
            expected_sha,
            "completed",
            "success",
            RECORDED_ATTEMPT,
            tuple(jobs),
        )

    def get_run(self, run_id: int) -> CIRun:
        if run_id != RECORDED_RUN_ID:
            raise ValueError("fixture CI client refuses a different Actions run")
        return self.run
