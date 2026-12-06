#!/usr/bin/env python3
"""Reusable, deterministic assertions for the memory-admission runner fixture.

This module deliberately does not start a worker or provider. An integration
acceptance can adapt its real task/reservation reader to ``AdmissionEvidence``
and pass a synthetic reserve predicate to ``wait_for_release``. Marker paths
match ``accept_worker_concurrency_systemd.py``: tasks/<id>/{claimed,
started.json} and active/<id>[.child].
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


class Clock(Protocol):
    def monotonic(self) -> float: ...

    def sleep(self, seconds: float) -> None: ...


class AdmissionContractError(AssertionError):
    """The observed task/provider markers violate memory admission."""


@dataclass(frozen=True)
class AdmissionEvidence:
    task_state: str
    reservation_state: str | None
    task_claimed: bool
    worker_started: bool
    provider_started: bool


class SystemClock:
    def monotonic(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


class SyntheticReserve:
    """Test-only headroom value; it never allocates or reads host memory."""

    def __init__(self, *, threshold_bytes: int, available_bytes: int) -> None:
        if threshold_bytes <= 0 or available_bytes < 0:
            raise ValueError("synthetic reserve values must be non-negative and threshold positive")
        self.threshold_bytes = threshold_bytes
        self.available_bytes = available_bytes

    @property
    def sufficient(self) -> bool:
        return self.available_bytes >= self.threshold_bytes


def evidence_from_markers(
    *,
    task_state: str,
    reservation_state: str | None,
    task_id: str,
    task_dir: Path,
    active_dir: Path,
) -> AdmissionEvidence:
    """Combine the runtime-owned state with markers used by the existing fake CLI."""
    provider_started = (active_dir / task_id).exists() or (active_dir / f"{task_id}.child").exists()
    return AdmissionEvidence(
        task_state=task_state,
        reservation_state=reservation_state,
        task_claimed=(task_dir / "claimed").exists(),
        worker_started=(task_dir / "started.json").exists(),
        provider_started=provider_started,
    )


def assert_queued_without_provider_spawn(evidence: AdmissionEvidence) -> None:
    """Assert memory-blocked work stays queued and hasn't reached worker/provider."""
    if evidence.task_state != "queued":
        raise AdmissionContractError(f"memory-blocked task state is {evidence.task_state!r}, expected 'queued'")
    if evidence.task_claimed:
        raise AdmissionContractError("memory-blocked task was claimed")
    if evidence.worker_started:
        raise AdmissionContractError("memory-blocked task wrote started.json")
    if evidence.provider_started:
        raise AdmissionContractError("fake OpenCode provider marker exists before admission")


def assert_stale_reservation_did_not_spawn(evidence: AdmissionEvidence) -> None:
    """A revoked/expired reservation and its stale spec must never start a provider."""
    if evidence.reservation_state not in {"expired", "revoked"}:
        raise AdmissionContractError(
            f"stale-spec assertion needs expired/revoked reservation, got {evidence.reservation_state!r}"
        )
    if evidence.task_claimed or evidence.worker_started or evidence.provider_started:
        raise AdmissionContractError("stale reservation/spec reached claim, worker start, or provider spawn")


def wait_for_release(
    release_ready: Callable[[], bool],
    *,
    timeout_seconds: float,
    poll_interval_seconds: float,
    clock: Clock | None = None,
) -> bool:
    """Wait boundedly for synthetic/real adapter readiness using an injectable clock.

    ``False`` means the observation window elapsed; it never starts a task or
    changes a reservation. Tests can use millisecond fake-clock steps without
    sleeping for the production 30-second worker-start timeout.
    """
    if timeout_seconds < 0 or poll_interval_seconds <= 0:
        raise ValueError("timeout must be non-negative and poll interval positive")
    timer = clock or SystemClock()
    deadline = timer.monotonic() + timeout_seconds
    while True:
        if release_ready():
            return True
        remaining = deadline - timer.monotonic()
        if remaining <= 0:
            return False
        timer.sleep(min(poll_interval_seconds, remaining))
