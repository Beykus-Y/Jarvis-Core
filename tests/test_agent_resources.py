from __future__ import annotations

import tempfile
from pathlib import Path

from jarvis_core.agents.opencode import OpenCodeAdapter, parse_jsonl_stdout
from jarvis_core.agents.resources import ProcessSample, ResourceGovernor
from jarvis_core.config import Settings


def test_resource_governor_uses_shared_total_limits():
    governor = ResourceGovernor(cpu_limit=2, memory_limit_mb=2048)
    assert len(governor.cpus) <= 2
    assert governor.memory_exceeded(ProcessSample(pid_count=1, rss_bytes=2049 * 1024 * 1024, cpu_seconds=0))
    assert not governor.memory_exceeded(ProcessSample(pid_count=1, rss_bytes=2048 * 1024 * 1024, cpu_seconds=0))


def test_supervisor_unit_has_total_resource_budget():
    path = Path(__file__).resolve().parents[1] / "deploy" / "systemd" / "jarvis-core-supervisor.service.example"
    text = path.read_text()
    assert "MemoryMax=2G" in text
    assert "CPUQuota=200%" in text
    assert text.count("MemoryMax=2G") == 1
    assert text.count("CPUQuota=200%") == 1
    assert "KillMode=control-group" in text


def test_opencode_launch_uses_verified_flags_and_sanitized_env():
    settings = Settings(data_dir=Path(tempfile.mkdtemp()), opencode_binary="/opt/opencode/bin/opencode")
    adapter = OpenCodeAdapter(settings)
    task = {
        "id": "agent_test",
        "model": "opencode/deepseek-v4.1-flash-free",
        "reasoning": "high",
        "prompt": "Do the work",
    }
    launch = adapter.build_launch(task=task, workdir=Path("/tmp"), tmpdir=Path("/tmp"))
    assert launch.argv[:2] == ["/opt/opencode/bin/opencode", "run"]
    for flag in ("--standalone", "--auto", "--archived", "--format", "json"):
        assert flag in launch.argv
    assert launch.argv[launch.argv.index("--model") + 1] == "opencode/deepseek-v4.1-flash-free#high"
    assert "JARVIS_OAUTH_PASSWORD_HASH" not in launch.env
    assert "JARVIS_DB_PATH" not in launch.env
    assert launch.argv[-1].startswith("Task specification:")


def test_jsonl_parser_extracts_stable_ids_tokens_and_text(tmp_path):
    path = tmp_path / "stdout.log"
    path.write_text(
        "\n".join(
            [
                '{"type":"step_start","sessionID":"ses_test"}',
                '{"type":"text","sessionID":"ses_test","part":{"type":"text","text":"DONE"}}',
                '{"type":"step_finish","sessionID":"ses_test","part":{"reason":"stop","cost":0.25,'
                '"tokens":{"input":10,"output":4,"reasoning":2,"cache":{"read":3,"write":1}}}}',
            ]
        )
    )
    usage = parse_jsonl_stdout(path)
    assert usage.session_id == "ses_test"
    assert usage.summary == "DONE"
    assert usage.input_tokens == 10
    assert usage.output_tokens == 4
    assert usage.reasoning_tokens == 2
    assert usage.cache_tokens == 4
    assert usage.cost_usd == 0.25
    assert usage.steps == 1


def test_session_export_parser(tmp_path):
    path = tmp_path / "session.json"
    path.write_text(
        '{"info":{"id":"ses_x","model":{"providerID":"opencode","id":"deepseek-v4.1-flash-free",'
        '"variant":"default"},"tokens":{"input":10,"output":2,"reasoning":3,"cache":{"read":4,"write":1}},'
        '"cost":0.5,"outcome":"succeeded"},"messages":[{"id":"m1"},{"id":"m2"}]}'
    )
    info = OpenCodeAdapter(Settings(data_dir=tmp_path)).session_export_info(path)
    assert info["session_id"] == "ses_x"
    assert info["actual_model"] == "opencode/deepseek-v4.1-flash-free"
    assert info["actual_variant"] == "default"
    assert info["input_tokens"] == 10
    assert info["cache_tokens"] == 5
    assert info["cost_usd"] == 0.5
    assert info["message_count"] == 2
