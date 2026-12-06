"""Standalone tests for the memory-admission acceptance scaffold."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from worker_memory_admission_fixture import (  # noqa: E402
    AdmissionContractError,
    SyntheticReserve,
    assert_queued_without_provider_spawn,
    assert_stale_reservation_did_not_spawn,
    evidence_from_markers,
    wait_for_release,
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps = 0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps += 1
        self.now += seconds


class MemoryAdmissionFixtureTest(unittest.TestCase):
    def test_waits_until_synthetic_reserve_is_released(self) -> None:
        clock = FakeClock()
        reserve = SyntheticReserve(threshold_bytes=100, available_bytes=50)

        def observe_release() -> bool:
            if clock.sleeps == 2:
                reserve.available_bytes = 100
            return reserve.sufficient

        self.assertTrue(
            wait_for_release(observe_release, timeout_seconds=0.03, poll_interval_seconds=0.01, clock=clock)
        )
        self.assertEqual(clock.sleeps, 2)
        self.assertEqual(clock.now, 0.02)

    def test_wait_timeout_is_bounded_by_fake_clock(self) -> None:
        clock = FakeClock()
        self.assertFalse(
            wait_for_release(lambda: False, timeout_seconds=0.025, poll_interval_seconds=0.01, clock=clock)
        )
        self.assertEqual(clock.now, 0.025)

    def test_queued_task_has_no_claim_start_or_provider_marker(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            task_dir = root / "tasks" / "task-1"
            active_dir = root / "active"
            task_dir.mkdir(parents=True)
            active_dir.mkdir()
            evidence = evidence_from_markers(
                task_state="queued",
                reservation_state="waiting",
                task_id="task-1",
                task_dir=task_dir,
                active_dir=active_dir,
            )
            assert_queued_without_provider_spawn(evidence)
            (active_dir / "task-1.child").write_text("123", encoding="ascii")
            with self.assertRaises(AdmissionContractError):
                assert_queued_without_provider_spawn(
                    evidence_from_markers(
                        task_state="queued",
                        reservation_state="waiting",
                        task_id="task-1",
                        task_dir=task_dir,
                        active_dir=active_dir,
                    )
                )

    def test_stale_reservation_cannot_claim_or_spawn(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            task_dir = root / "tasks" / "task-2"
            active_dir = root / "active"
            task_dir.mkdir(parents=True)
            active_dir.mkdir()
            evidence = evidence_from_markers(
                task_state="queued",
                reservation_state="expired",
                task_id="task-2",
                task_dir=task_dir,
                active_dir=active_dir,
            )
            assert_stale_reservation_did_not_spawn(evidence)
            (task_dir / "started.json").write_text("{}", encoding="utf-8")
            with self.assertRaises(AdmissionContractError):
                assert_stale_reservation_did_not_spawn(
                    evidence_from_markers(
                        task_state="queued",
                        reservation_state="revoked",
                        task_id="task-2",
                        task_dir=task_dir,
                        active_dir=active_dir,
                    )
                )


if __name__ == "__main__":
    unittest.main()
