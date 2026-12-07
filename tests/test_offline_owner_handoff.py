from __future__ import annotations

import hashlib
import json
import os
import runpy
import stat
import sys
from datetime import datetime, timedelta
from pathlib import Path

from cryptography.hazmat.primitives import serialization

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_release_inbox import WHEEL_NAME, make_fixture  # noqa: E402

from deploy.updater.offline_owner_handoff import main  # noqa: E402
from jarvis_core.release_inbox import INBOX_REPOSITORY  # noqa: E402


def test_owner_cli_finalizes_exact_candidate_once_and_fails_closed_on_wrong_phrase(tmp_path):
    # Build a valid isolated candidate using the repo's existing Actions fixture.
    private, public, _source, inbox, ticket, manifest_sig, root, wheel = make_fixture(tmp_path)
    inbox.stage_approved(ticket, private.sign(ticket), manifest_sig)
    ticket_doc = json.loads(ticket)
    wheel_hash = hashlib.sha256(wheel).hexdigest()
    now = datetime.fromisoformat(ticket_doc["issued_at"].replace("Z", "+00:00")) + timedelta(minutes=30)

    public_path = tmp_path / "owner.pub"
    private_path = tmp_path / "owner.key"
    public_path.write_bytes(
        public.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    )
    private_path.write_bytes(
        private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    public_path.chmod(0o644)
    private_path.chmod(0o400)
    owner_uid = os.geteuid()

    bad_responses = iter([ticket_doc["commit"], wheel_hash, "APPROVE wrong"])
    assert (
        main(
            ["approved-915"],
            staging_root=root,
            public_key_path=public_path,
            private_key_path=private_path,
            owner_uid=owner_uid,
            input_fn=lambda _prompt: next(bad_responses),
            now=now,
        )
        == 2
    )
    assert not list(root.glob("release-*"))

    good_responses = iter(
        [
            ticket_doc["commit"],
            wheel_hash,
            f"APPROVE {ticket_doc['commit']} {wheel_hash} CI {ticket_doc['run_id']}/{ticket_doc['run_attempt']}",
        ]
    )
    assert (
        main(
            ["approved-915"],
            staging_root=root,
            public_key_path=public_path,
            private_key_path=private_path,
            owner_uid=owner_uid,
            input_fn=lambda _prompt: next(good_responses),
            now=now,
        )
        == 0
    )
    releases = list(root.glob("release-*"))
    assert len(releases) == 1
    assert {p.name for p in releases[0].iterdir()} == {
        WHEEL_NAME,
        "release-manifest.json",
        "release-manifest.sig",
        "approval-ticket.json",
        "approval-ticket.sig",
    }
    assert (releases[0] / WHEEL_NAME).read_bytes() == wheel
    assert stat.S_IMODE(releases[0].stat().st_mode) == 0o500
    assert json.loads((releases[0] / "release-manifest.json").read_bytes())["repository"] == INBOX_REPOSITORY
    updater_dir = Path(__file__).resolve().parents[1] / "deploy/updater"
    runner = runpy.run_path(str(updater_dir / "update_runner.py"))
    key_dir, state, outbox = (tmp_path / name for name in ("pinned", "state", "outbox"))
    for path in (key_dir, state, outbox):
        path.mkdir(mode=0o700)
    pinned = key_dir / "owner.pub"
    pinned.write_bytes(public.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    pinned.chmod(0o400)
    run = runner["CIRun"](
        ticket_doc["run_id"],
        INBOX_REPOSITORY,
        "CI",
        ticket_doc["commit"],
        "completed",
        "success",
        ticket_doc["run_attempt"],
        tuple(
            runner["CIJob"](name, "completed", "success")
            for name in ("test (3.10)", "test (3.12)", "package-candidate")
        ),
    )

    class FixtureCI:
        def get_run(self, run_id):
            assert run_id == ticket_doc["run_id"]
            return run

    paths = runner["RunnerPaths"](root, pinned, owner_uid, owner_uid, state, outbox, tmp_path / "unused-token")
    verified = runner["ReleaseVerifier"](paths, clock=lambda: now, ci_client=FixtureCI()).verify(releases[0].name)
    assert verified.commit == ticket_doc["commit"]
    assert verified.artifact_path.read_bytes() == wheel
    # The one-time destination cannot be reused or overwritten.
    good_responses = iter(
        [
            ticket_doc["commit"],
            wheel_hash,
            f"APPROVE {ticket_doc['commit']} {wheel_hash} CI {ticket_doc['run_id']}/{ticket_doc['run_attempt']}",
        ]
    )
    assert (
        main(
            ["approved-915"],
            staging_root=root,
            public_key_path=public_path,
            private_key_path=private_path,
            owner_uid=owner_uid,
            input_fn=lambda _prompt: next(good_responses),
            now=now,
        )
        == 2
    )


def test_owner_cli_rejects_path_like_candidate_id_before_reading(tmp_path):
    assert main(["../candidate"]) == 2
