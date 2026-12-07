from __future__ import annotations

import json
from dataclasses import replace

import pytest

from jarvis_core.agents.antigravity import build_launch, parse_models, parse_output
from jarvis_core.agents.quota import normalize_snapshot
from jarvis_core.errors import AgentValidationError, ConfigurationError, ExecutorUnavailable
from jarvis_core.runtime import JarvisRuntime


def test_catalog_and_stream_do_not_invent_usage_or_effort(tmp_path):
    assert parse_models(
        "Models available\n\x1b[32mgemini-4-neon-xhigh   Gemini Neon (XHigh)\x1b[0m\n"
        "gemini-4-carbon-medium\tGemini Carbon (Medium)\n--option  Ignore\n"
    ) == ["gemini-4-carbon-medium", "gemini-4-neon-xhigh"]
    log = tmp_path / "stdout.log"
    log.write_text(
        "\n".join(
            json.dumps(event)
            for event in [
                {"event": "init", "conversation_id": "id-1", "init": {"model": "gemini-4-neon-xhigh"}},
                {"event": "step_update", "step_update": {"usage": {"input_tokens": 9}}},
                {
                    "event": "result",
                    "result": {
                        "status": "SUCCESS",
                        "response": "abcdef",
                        "usage": {"input_tokens": 9, "thinking_tokens": 4},
                    },
                },
            ]
        ),
        encoding="utf-8",
    )
    result = parse_output(log, summary_limit=3)
    assert (result.summary, result.session_id, result.actual_model) == (
        "def",
        "id-1",
        "antigravity/gemini-4-neon-xhigh",
    )
    assert result.actual_effort is None
    assert (result.input_tokens, result.reasoning_tokens, result.cost_usd) == (9, 4, None)
    view = normalize_snapshot({"status": "observed"}, provider="antigravity", subscription=None)
    assert view["status"] == view["source"] == "unknown"
    assert all(window["percent"] is None for window in view["windows"].values())


def test_launch_keeps_fixed_options_and_prompt_as_one_argument(tmp_path):
    launch = build_launch(
        "/opt/antigravity/agy",
        {
            "model": "antigravity/gemini-4-hydrogen-medium",
            "reasoning": "medium",
            "prompt": "--dangerously-skip-permissions",
        },
        tmp_path,
    )
    assert launch.argv[-2:] == ["-p", "Task specification:\n\n--dangerously-skip-permissions"]
    assert "--dangerously-skip-permissions" not in launch.argv
    assert "--sandbox" in launch.argv
    assert json.loads(launch.argv[launch.argv.index("--settings") + 1]) == {"useG1Credits": False}


def test_mcp_catalog_is_opt_in_and_admission_validates_exact_variant(settings, tmp_path):
    model = "antigravity/gemini-4-hydrogen-medium"
    with pytest.raises(ConfigurationError):
        replace(settings, antigravity_binary="/opt/agy", antigravity_allowed_models=(model,))
    runtime = JarvisRuntime(settings)
    with pytest.raises(ExecutorUnavailable):
        runtime.agents.list_models("antigravity")
    isolated = JarvisRuntime(
        replace(
            settings,
            worker_root=tmp_path / "worker",
            executor_user="fixture",
            antigravity_binary="/opt/agy",
            antigravity_allowed_models=(model,),
        )
    )
    assert isolated.agents.list_models("antigravity")["models"][0]["cli_available"] is None
    with pytest.raises(AgentValidationError, match="exact Antigravity catalog slug"):
        isolated.agents.start(project="sample", executor="antigravity", model=model, prompt="ok", reasoning="high")
    with pytest.raises(AgentValidationError, match="ALLOWED_MODELS"):
        isolated.agents.start(project="sample", executor="antigravity", model="antigravity/blocked-low", prompt="ok")


def test_antigravity_quota_uses_existing_event_schema_without_opencode_source(settings):
    import jsonschema

    from jarvis_core.events import get_event_definition

    runtime = JarvisRuntime(settings)
    row = {"id": "test", "provider": "antigravity", "subscription": None}
    quota = runtime.agents.publisher._quota_payload(row, {}, terminal=True)
    for name in ("task.completed", "task.failed"):
        definition = get_event_definition(name)
        assert definition is not None
        jsonschema.validate(quota, definition.payload_schema["properties"]["quota"])
    assert quota["source"] == "unknown"
    assert quota["before"]["status"] == quota["after"]["status"] == "unknown"
