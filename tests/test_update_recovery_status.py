from __future__ import annotations

import json

import pytest

from jarvis_core.self_update import SelfUpdateManager
from jarvis_core.timeutil import iso_in
from jarvis_core.update_events import UpdateOutcomeError

UPDATE_ID = "upd_recovery_test"


def _request(**kwargs):
    return {"update_id": UPDATE_ID, "release_tag": "v0.2.11", "commit": "a" * 40, **kwargs}


def test_missing_request_after_consumption_does_not_imply_terminal_or_idle(settings, monkeypatch):
    monkeypatch.setattr("jarvis_core.self_update.read_update_outbox", lambda: [])
    manager = SelfUpdateManager(settings)
    assert manager.get_status(UPDATE_ID) == {
        "update_id": UPDATE_ID,
        "status": "not_found",
        "recovery": {
            "assessment": "indeterminate",
            "terminal_evidence": "not_observed",
            "writer_exclusivity": "unverified",
        },
    }


def test_unavailable_outbox_is_distinct_without_exposing_raw_error(settings, monkeypatch):
    def unavailable():
        raise UpdateOutcomeError("private diagnostic detail")

    monkeypatch.setattr("jarvis_core.self_update.read_update_outbox", unavailable)
    manager = SelfUpdateManager(settings)
    result = manager.get_status(UPDATE_ID)
    assert result["status"] == "not_found"
    assert result["recovery"]["assessment"] == "indeterminate"
    assert result["recovery"]["terminal_evidence"] == "unavailable"
    assert "private diagnostic detail" not in json.dumps(result)
    assert manager.get_status()["outbox_read"] == "unavailable"


@pytest.mark.parametrize("terminal", ["succeeded", "rolled_back", "manual_recovery"])
def test_persisted_terminal_is_not_inferred_or_downgraded(settings, monkeypatch, terminal):
    outcome = {"update_id": UPDATE_ID, "status": terminal}
    monkeypatch.setattr("jarvis_core.self_update.read_update_outbox", lambda: [outcome])
    manager = SelfUpdateManager(settings)
    result = manager.get_status(UPDATE_ID)
    assert result["status"] == terminal
    assert result["outcome"] == outcome
    assert result["recovery"] == {
        "assessment": "terminal_recorded",
        "terminal_evidence": "persisted",
        "writer_exclusivity": "unverified",
    }


def test_status_preserves_pending_and_queued_contract_without_deleting_expired_request(settings, monkeypatch):
    monkeypatch.setattr("jarvis_core.self_update.read_update_outbox", lambda: [])
    manager = SelfUpdateManager(settings)
    manager._ensure_dirs()
    path = manager.pending_dir / f"{UPDATE_ID}.json"
    pending = _request(expires_at=iso_in(60), confirm_token_hash="not public")
    path.write_text(json.dumps(pending), encoding="utf-8")

    assert manager.get_status(UPDATE_ID)["status"] == "pending_owner_confirmation"
    assert "confirm_token_hash" not in manager.get_status(UPDATE_ID)
    assert len(manager.get_status()["pending"]) == 1

    pending["expires_at"] = iso_in(-60)
    original = json.dumps(pending)
    path.write_text(original, encoding="utf-8")
    assert manager.get_status(UPDATE_ID)["status"] == "not_found"
    assert manager.get_status()["pending"] == []
    assert path.read_text(encoding="utf-8") == original

    queued = _request(approved_at=iso_in(-1))
    (manager.requests_dir / f"{UPDATE_ID}.json").write_text(json.dumps(queued), encoding="utf-8")
    result = manager.get_status(UPDATE_ID)
    assert result["status"] == "approved_queued"
    assert result["recovery"]["assessment"] == "request_visible"
    assert manager.get_status()["queued"] == [queued]
