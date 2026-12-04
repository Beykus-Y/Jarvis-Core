"""Local operator verification entrypoint; applying remains explicitly unavailable.

The repository currently defines a trusted maintenance-token *interface*, but
does not install a local capability provider that can satisfy it. This module
therefore accepts only a staged release id, runs the existing verifier, and
stops before constructing an apply target or requesting a token.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence

from .update_runner import ReleaseVerifier, RunnerPaths, UpdateVerificationError, _cli_paths

APPLY_STOP_REASON = "trusted local maintenance capability is not installed; apply was not attempted"


def verify_stage(stage_id: str, paths: RunnerPaths) -> dict[str, object]:
    """Verify one local stage and return a dry-run result; never apply it."""
    release = ReleaseVerifier(paths).verify(stage_id)
    return {
        "status": "verified_dry_run",
        "apply_enabled": False,
        "stop_reason": APPLY_STOP_REASON,
        "commit": release.commit,
        "artifact": release.artifact_id,
        "artifact_sha256": release.artifact_sha256,
        "approval_id": release.approval_id,
        "approval_expires_at": release.approval_expires_at,
        "ci_run_id": release.ci_run.run_id,
        "ci_attempt": release.ci_run.attempt,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify a staged release locally; apply is unavailable without an installed trusted capability."
    )
    parser.add_argument("stage_id", help="local staged release identifier")
    args = parser.parse_args(argv)
    try:
        result = verify_stage(args.stage_id, _cli_paths())
    except UpdateVerificationError as exc:
        print(json.dumps({"status": "rejected", "reason": str(exc)}, sort_keys=True), file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
