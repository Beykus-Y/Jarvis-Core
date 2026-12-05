"""Read-only probe for the disposable workflow's existing GITHUB_TOKEN."""

from __future__ import annotations

import http.client
import json
import os
import sys

REPOSITORY = "Beykus-Y/Jarvis-Core"
RUN_ID = 47518746919
RUN_SHA = "3ae8a8636ba8008f46becd39e0e927f6364a8cfb"
ATTEMPT = 1
EXPECTED_JOBS = {
    "test (3.10)",
    "test (3.12)",
    "package-candidate",
    "bundle-install-acceptance",
    "installed-runtime-systemd-acceptance",
}
EXPECTED_ARTIFACTS = {
    15932187412: (
        f"jarvis-core-offline-candidate-{RUN_SHA}",
        "sha256:3a0faf22cf6678df2c75c84888c8822c5a2e8dfd94c9e86a6d60b0fe40f2b7d4",
    ),
    15932626310: (
        f"jarvis-core-updater-runtime-{RUN_SHA}",
        "sha256:e4404332f25ad5307807c4ab65eeb4ac6a31864b9bce7704a5d0aba55895bad0",
    ),
    15932261852: (
        f"jarvis-core-candidate-{RUN_SHA}",
        "sha256:a02e5534172a5be30c52f440212b00bbd694a1a651d7e836c9f63bb2c5c7464d",
    ),
}
MAX_RESPONSE_BYTES = 2 * 1024 * 1024


def _get(connection: http.client.HTTPSConnection, path: str, token: str) -> tuple[int, bytes]:
    connection.request(
        "GET",
        path,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "jarvis-disposable-actions-read-probe",
        },
    )
    response = connection.getresponse()
    # Do not follow redirects or print/forward response headers or bodies on errors.
    body = response.read(MAX_RESPONSE_BYTES + 1)
    if len(body) > MAX_RESPONSE_BYTES:
        return response.status, b""
    return response.status, body


def main() -> int:
    token = os.environ.get("GH_TOKEN", "")
    if not token:
        print(json.dumps({"status": "blocked", "reason": "workflow token is unavailable"}, sort_keys=True))
        return 0
    connection = http.client.HTTPSConnection("api.github.com", timeout=10)
    try:
        base = f"/repos/{REPOSITORY}/actions/runs/{RUN_ID}"
        run_status, run_body = _get(connection, base, token)
        if run_status != 200:
            print(json.dumps({"status": "denied_or_unavailable", "run_http_status": run_status}, sort_keys=True))
            return 0
        jobs_status, jobs_body = _get(connection, base + "/jobs", token)
        if jobs_status != 200:
            print(
                json.dumps(
                    {"status": "denied_or_unavailable", "run_http_status": 200, "jobs_http_status": jobs_status},
                    sort_keys=True,
                )
            )
            return 0
        artifacts_status, artifacts_body = _get(connection, base + "/artifacts", token)
        if artifacts_status != 200:
            print(
                json.dumps(
                    {
                        "status": "denied_or_unavailable",
                        "run_http_status": 200,
                        "jobs_http_status": 200,
                        "artifacts_http_status": artifacts_status,
                    },
                    sort_keys=True,
                )
            )
            return 0
        try:
            run = json.loads(run_body)
            jobs_doc = json.loads(jobs_body)
            jobs = jobs_doc["jobs"]
            artifacts_doc = json.loads(artifacts_body)
            artifacts = artifacts_doc["artifacts"]
        except (json.JSONDecodeError, KeyError, TypeError):
            print(json.dumps({"status": "invalid_api_response"}, sort_keys=True))
            return 0
        observed_jobs = {
            item.get("name")
            for item in jobs
            if isinstance(item, dict)
            and item.get("run_id") == RUN_ID
            and item.get("status") == "completed"
            and item.get("conclusion") == "success"
        }
        observed_artifacts = {}
        if isinstance(artifacts, list):
            observed_artifacts = {
                item["id"]: item for item in artifacts if isinstance(item, dict) and type(item.get("id")) is int
            }
        exact_artifacts = set(observed_artifacts) == set(EXPECTED_ARTIFACTS) and all(
            isinstance(observed_artifacts[artifact_id].get("workflow_run"), dict)
            and observed_artifacts[artifact_id].get("name") == name
            and observed_artifacts[artifact_id].get("digest") == digest
            and observed_artifacts[artifact_id].get("expired") is False
            and observed_artifacts[artifact_id].get("workflow_run", {}).get("id") == RUN_ID
            and observed_artifacts[artifact_id].get("workflow_run", {}).get("head_sha") == RUN_SHA
            for artifact_id, (name, digest) in EXPECTED_ARTIFACTS.items()
        )
        exact = (
            isinstance(run, dict)
            and run.get("id") == RUN_ID
            and run.get("head_sha") == RUN_SHA
            and run.get("run_attempt") == ATTEMPT
            and run.get("status") == "completed"
            and run.get("conclusion") == "success"
            and observed_jobs >= EXPECTED_JOBS
            and exact_artifacts
        )
        print(
            json.dumps(
                {
                    "status": "exact_producer_readable" if exact else "producer_response_mismatch",
                    "repository": REPOSITORY,
                    "run_id": RUN_ID,
                    "attempt": ATTEMPT,
                    "sha": RUN_SHA,
                    "run_http_status": run_status,
                    "jobs_http_status": jobs_status,
                    "required_jobs_verified": bool(observed_jobs >= EXPECTED_JOBS),
                    "artifacts_http_status": artifacts_status,
                    "exact_artifacts_verified": exact_artifacts,
                    "artifact_ids": sorted(observed_artifacts),
                },
                sort_keys=True,
            )
        )
    except (OSError, http.client.HTTPException):
        print(json.dumps({"status": "network_unavailable"}, sort_keys=True))
    finally:
        connection.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
