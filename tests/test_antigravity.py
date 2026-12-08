from __future__ import annotations

import json
from dataclasses import replace

import pytest

from jarvis_core.agents.antigravity import (
    build_launch,
    parse_models,
    parse_output,
    subscription_profile_ready,
    workspace_policy_error,
)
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
    assert launch.argv[-2] == "-p"
    assert launch.argv[-1].startswith("Task specification:\n\n")
    assert launch.argv[-1].endswith("\n\n--dangerously-skip-permissions")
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


@pytest.mark.parametrize(
    "config",
    [
        {"userSettings": {"enableAdc": True}},
        {"userSettings": {"modelProvider": "gemini"}},
        {"userSettings": {"geminiApiEndpoint": "https://example.invalid"}},
        {"userSettings": []},
        "{bad-json",
    ],
)
def test_antigravity_profile_refuses_unverified_or_alternate_auth(tmp_path, config):
    home = tmp_path / "home"
    cli = home / ".gemini" / "antigravity-cli" / "settings.json"
    cli.parent.mkdir(parents=True)
    cli.write_text('{"useG1Credits":false}', encoding="utf-8")
    assert subscription_profile_ready(home)
    shared = home / ".gemini" / "config" / "config.json"
    shared.parent.mkdir()
    shared.write_text(config if isinstance(config, str) else json.dumps(config), encoding="utf-8")
    assert not subscription_profile_ready(home)


@pytest.mark.parametrize("status", ["completed", "failed"])
def test_antigravity_terminal_webhook_omits_response_and_error(settings, status):
    publisher = JarvisRuntime(settings).agents.publisher
    row = {
        "id": "test",
        "run_id": "run_test",
        "executor": "antigravity",
        "provider": "antigravity",
        "subscription": None,
        "model": "antigravity/gemini-4-neon-medium",
        "reasoning": None,
        "session_id": None,
        "status": status,
        "started_at": None,
        "finished_at": None,
        "exit_code": None,
        "result_available": True,
        "stop_reason": status,
        "result_summary": "response-canary",
        "error": "diagnostic-canary",
        "metrics_json": json.dumps(
            {
                "provider_quota": {
                    "before": {"status": "observed", "scope": "account_model_group"},
                    "after": {"status": "unknown", "scope": "account_model_group"},
                }
            }
        ),
    }
    payload = publisher._terminal_payload(row)
    assert payload["result_available"] is True
    assert "canary" not in json.dumps(payload)
    assert payload["provider_quota"] == json.loads(row["metrics_json"])["provider_quota"]


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        ("import time; time.sleep(20)", "timeout"),
        ("print('unrecognized format')", "unrecognized_output"),
        ("print('x' * 8192)", "output_limit_exceeded"),
        ("pass", "empty_output"),
        ("import sys; print('canary', file=sys.stderr); sys.exit(7)", "nonzero_exit"),
        ("import os, time; os.close(1); time.sleep(20)", "timeout"),
        ("import sys; sys.stdout.buffer.write(b'\\xff')", "unrecognized_output"),
    ],
)
def test_antigravity_usage_capture_fails_safely(tmp_path, code, reason):
    import sys

    from jarvis_core.agents.antigravity import observe_quota

    profile = tmp_path / ".gemini" / "antigravity-cli" / "settings.json"
    profile.parent.mkdir(parents=True)
    profile.write_text('{"useG1Credits":false}')
    cli = tmp_path / "fake-agy"
    cli.write_text(f"#!{sys.executable}\n{code}\n")
    cli.chmod(0o755)
    sample = observe_quota(str(cli), tmp_path, timeout=0.5)
    assert sample["status"] == "unknown"
    assert sample["reason"] == reason
    assert sample["groups"] == {}


@pytest.mark.parametrize(("configured", "reason"), [(False, "profile_unverified"), (True, "spawn_failed")])
def test_antigravity_usage_capture_never_launches_unverified_profile(tmp_path, configured, reason):
    from jarvis_core.agents.antigravity import observe_quota

    if configured:
        profile = tmp_path / ".gemini" / "antigravity-cli" / "settings.json"
        profile.parent.mkdir(parents=True)
        profile.write_text('{"useG1Credits":false}')
    sample = observe_quota(str(tmp_path / "nonexistent-agy"), tmp_path)
    assert sample["status"] == "unknown"
    assert sample["reason"] == reason


def test_workspace_policy_accepts_only_existing_exact_owner_trust(tmp_path):
    home = tmp_path / "home"
    settings = home / ".gemini" / "antigravity-cli" / "settings.json"
    settings.parent.mkdir(parents=True)
    workdir = tmp_path / "worktrees" / "task"
    workdir.mkdir(parents=True)
    for config, reason in [
        ({}, "antigravity_workspace_untrusted"),
        ({"trustedWorkspaces": [str(workdir)]}, None),
        ({"trustedWorkspaces": [str(workdir.parent)]}, "antigravity_policy_unverified"),
        ({"trustedWorkspaces": [str(workdir.parent / "*")]}, "antigravity_policy_unverified"),
        ({"toolPermission": "always-proceed", "trustedWorkspaces": [str(workdir)]}, "antigravity_policy_unverified"),
        ({"allowNonWorkspaceAccess": True, "trustedWorkspaces": [str(workdir)]}, "antigravity_policy_unverified"),
    ]:
        settings.write_text(json.dumps(config), encoding="utf-8")
        before = settings.read_bytes()
        assert workspace_policy_error(home, workdir, require_trusted=True) == reason
        assert settings.read_bytes() == before


def test_usage_uses_only_model_free_subcommand_with_disabled_slash_prompts(tmp_path):
    import sys

    from jarvis_core.agents.antigravity import observe_quota

    settings = tmp_path / ".gemini" / "antigravity-cli" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text('{"useG1Credits":false,"disableSlashCommands":true}', encoding="utf-8")
    fake = tmp_path / "fake-agy"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "assert sys.argv[1:] == ['usage', '--output-format', 'text']\n"
        "print('arbitrary format must remain unknown')\n"
    )
    fake.chmod(0o755)
    assert observe_quota(str(fake), tmp_path)["reason"] == "unrecognized_output"


def test_model_response_must_not_be_reclassified_as_permission_error(tmp_path):
    output = tmp_path / "output.jsonl"
    output.write_text(
        json.dumps(
            {"event": "result", "result": {"status": "SUCCESS", "response": "Please explain 'permission denied'."}}
        )
    )
    assert parse_output(output).diagnostic is None


def test_tool_diagnostics_require_an_error_field_or_narrow_runtime_envelope(tmp_path):
    output = tmp_path / "output.jsonl"
    for tool, expected in (
        ({"name": "read_file", "output": "customer 429 permission denied"}, None),
        ({"name": "read_file", "output": "permission check failed: user denied permission"}, None),
        ({"name": "run_command", "output": "example: permission check failed: user denied permission"}, None),
        ({"name": "run_command", "output": "429\npermission denied"}, None),
        (
            {"name": "run_command", "output": "permission check failed: user denied permission"},
            "antigravity_permission_denied",
        ),
        ({"name": "run_command", "error": "HTTP status 429"}, "antigravity_quota_or_rate_limit"),
    ):
        step = {"step_type": "tool", "state": "DONE", "tool_info": tool}
        output.write_text(json.dumps({"event": "step_update", "step_update": step}))
        assert parse_output(output).diagnostic == expected


def test_antigravity_profile_failure_codes_use_secure_read(tmp_path):
    from jarvis_core.agents.antigravity import subscription_profile_error

    home = tmp_path / "home"
    cli = home / ".gemini" / "antigravity-cli" / "settings.json"
    cli.parent.mkdir(parents=True)
    assert subscription_profile_error(home) == "antigravity_profile_cli_settings_unreadable"

    profile = tmp_path / "outside.json"
    profile.write_text('{"useG1Credits":false}')
    cli.symlink_to(profile)
    assert subscription_profile_error(home) == "antigravity_profile_cli_settings_unreadable"
    cli.unlink()
    cli.write_text('{"useG1Credits":"false"}')
    assert subscription_profile_error(home) == "antigravity_profile_credits_not_disabled"
    cli.write_text('{"useG1Credits":false,"modelProvider":"canary-not-for-events"}')
    assert subscription_profile_error(home) == "antigravity_profile_cli_provider_unverified"
    cli.write_text('{"useG1Credits":false}')
    assert subscription_profile_error(home) is None

    shared = home / ".gemini" / "config" / "config.json"
    shared.parent.mkdir()
    shared.write_text('{"userSettings":{"enableAdc":true}}')
    assert subscription_profile_error(home) == "antigravity_profile_shared_provider_unverified"
    shared.write_text("malformed")
    assert subscription_profile_error(home) == "antigravity_profile_shared_settings_unreadable"


def test_antigravity_worker_separates_binary_home_and_profile(tmp_path):
    from jarvis_core.agents.worker import AgentWorker, WorkerConfig

    base = dict(worker_root=tmp_path, home=str(tmp_path / "opencode-home"))
    spec = {"argv": ["/opt/agy"]}
    worker = AgentWorker(WorkerConfig(**base))
    assert worker._prepare_antigravity(spec, {}, tmp_path) == "antigravity_worker_binary_unconfigured"
    worker = AgentWorker(WorkerConfig(**base, antigravity_binary="/opt/other"))
    assert worker._prepare_antigravity(spec, {}, tmp_path) == "antigravity_worker_binary_mismatch"
    worker = AgentWorker(
        WorkerConfig(**base, antigravity_binary="/opt/agy", antigravity_home=tmp_path / "opencode-home")
    )
    assert worker._prepare_antigravity(spec, {}, tmp_path) == "antigravity_worker_home_unverified"
    worker = AgentWorker(WorkerConfig(**base, antigravity_binary="/opt/agy", antigravity_home=tmp_path / "agy-home"))
    assert worker._prepare_antigravity(spec, {}, tmp_path) == "antigravity_profile_cli_settings_unreadable"
