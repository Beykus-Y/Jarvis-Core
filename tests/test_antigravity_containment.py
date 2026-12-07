import os
from types import SimpleNamespace

import pytest

from jarvis_core.agents import antigravity_containment as containment
from jarvis_core.agents.worker_process_readiness import idle_process_evidence


@pytest.mark.parametrize("defect", [None, "descendant", "subgroup", "alias", "privileged", "unreadable", "writable"])
def test_worker_containment_uses_full_service_membership_not_child_process_groups(tmp_path, monkeypatch, defect):
    service = tmp_path / "jarvisworkers.slice/jarvis-core-worker.service"
    service.mkdir(parents=True)
    (service / "cgroup.stat").write_text(f"nr_descendants {int(defect == 'subgroup')}\n")
    pid = os.getpid()
    # Membership of such a descendant matters regardless of its process
    # group, cwd, or whether the worker can inspect /proc/<pid>.
    (service / "cgroup.procs").write_text(f"{pid}\n" + ("987654\n" if defect == "descendant" else ""))
    membership = tmp_path / "membership"
    membership.write_text("0::/jarvisworkers.slice/jarvis-core-worker.service\n")
    if defect == "unreadable":
        (service / "cgroup.procs").unlink()
    monkeypatch.setattr(containment, "_CGROUP_MOUNT", tmp_path)
    monkeypatch.setattr(
        containment.os, "statvfs", lambda _path: SimpleNamespace(f_flag=0 if defect == "writable" else os.ST_RDONLY)
    )

    def read(path, _limit):
        if path.name == "mountinfo":
            contents = f"1 0 0:1 / {tmp_path} ro - cgroup2 cgroup rw\n"
            return contents + ("2 1 0:1 / /tmp/alias rw - cgroup2 cgroup rw\n" if defect == "alias" else "")
        return f"NoNewPrivs: {0 if defect == 'privileged' else 1}\nCapEff: 0\nCapPrm: 0\nCapBnd: 0\n"

    monkeypatch.setattr(containment, "_read", read)
    monkeypatch.setattr(
        containment,
        "idle_process_evidence",
        lambda **kw: idle_process_evidence(**kw, membership=membership, mount=tmp_path),
    )
    assert containment.exclusive_cgroup_empty() is (defect is None)
