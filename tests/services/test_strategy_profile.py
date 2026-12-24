import pytest

from services.extraction.profile import (
    PROFILE_VERSION,
    StrategyProfileError,
    resolve_strategy_profile,
)
from services.extraction.trace import RunTrace


def _spec(**overrides):
    params = {
        "target": "per_doc",
        "extraction_strategy": "full_document",
        "thinking": "disabled",
    }
    params.update(overrides)
    return {"effective_params": params}


def test_profile_v1_resolves_current_policy_and_hash_is_stable():
    first = resolve_strategy_profile(_spec())
    second = resolve_strategy_profile(_spec())

    assert first.version == PROFILE_VERSION
    assert first.to_dict() == second.to_dict()
    assert first.digest() == second.digest()
    assert first.envelope()["sha256"] == first.digest()


def test_frozen_profile_rejects_unknown_version_and_hash_drift():
    with pytest.raises(StrategyProfileError, match="unknown strategy profile"):
        resolve_strategy_profile({"strategy_profile": {"version": "v99", "policy": {}}})

    profile = resolve_strategy_profile(_spec())
    envelope = profile.envelope()
    envelope["sha256"] = "0" * 64
    with pytest.raises(StrategyProfileError, match="hash mismatch"):
        resolve_strategy_profile({"strategy_profile": envelope})


def test_run_trace_is_bounded_and_marks_truncation():
    trace = RunTrace()
    for index in range(40):
        trace.stage_start(f"stage-{index}")
    trace.stage_end("stage-0")

    output = trace.to_dict()
    assert len(output["stages"]) == 32
    assert output["truncated"] is True
    assert output["stages"][0]["status"] == "completed"


from config.settings import settings
from services.extract_service import ExtractFailure, build_execution_spec, resolve_extract_spec


def _definition(strategy="source_page_routed", target="per_doc"):
    return {
        "target": target,
        "extraction_strategy": strategy,
        "data_schema": {"type": "object", "properties": {"name": {"type": "string"}}},
    }


def test_first_pass_tools_follow_adr_0040_tiers_and_are_thinking_independent(monkeypatch):
    monkeypatch.setattr(settings, "EXTRACT_AGENT_TOOLS", True)
    enabled = {"effective_params": {
        "target": "per_doc", "extraction_strategy": "source_page_routed", "thinking": "enabled",
    }}
    assert resolve_strategy_profile(enabled).first_pass_tools is True
    for strategy in ("source_page_routed", "agentic_source_page_routed"):
        spec = {"effective_params": {"extraction_strategy": strategy, "thinking": "enabled"}}
        assert resolve_strategy_profile(spec).first_pass_tools is True
    assert resolve_strategy_profile({"effective_params": {
        "extraction_strategy": "full_document", "thinking": "disabled",
    }}).first_pass_tools is False
    assert resolve_strategy_profile({"effective_params": {
        "extraction_strategy": "source_page_routed", "target": "per_page",
    }}).first_pass_tools is False
    monkeypatch.setattr(settings, "EXTRACT_AGENT_TOOLS", False)
    assert resolve_strategy_profile(enabled).first_pass_tools is False


def test_admission_profile_survives_spec_resolution_and_later_setting_changes(monkeypatch):
    monkeypatch.setattr(settings, "EXTRACT_AGENT_TOOLS", True)
    spec = build_execution_spec(_definition())
    assert spec["strategy_profile"]["policy"]["first_pass_tools"] is True
    monkeypatch.setattr(settings, "EXTRACT_AGENT_TOOLS", False)

    resolved = resolve_extract_spec({"execution_spec": spec})

    assert resolved["strategy_profile"] == spec["strategy_profile"]
    assert resolve_strategy_profile(resolved).first_pass_tools is True


def test_unknown_or_unhashed_frozen_profile_fails_closed(monkeypatch):
    spec = build_execution_spec(_definition())
    spec["strategy_profile"]["version"] = "v99"
    with pytest.raises(ExtractFailure) as caught:
        resolve_extract_spec({"execution_spec": spec})
    assert caught.value.reason == "strategy_profile_invalid"

    envelope = resolve_strategy_profile(_definition()).envelope()
    del envelope["sha256"]
    with pytest.raises(StrategyProfileError):
        resolve_strategy_profile({"strategy_profile": envelope})


def test_run_trace_stable_dict_ignores_wall_clock():
    first = RunTrace(stages=[{"name": "cite", "started_at": "t1", "finished_at": "t2",
                              "status": "completed"}])
    second = RunTrace(stages=[{"name": "cite", "started_at": "t3", "finished_at": "t4",
                               "status": "completed"}])
    assert first.to_dict() != second.to_dict()
    assert first.stable_dict() == second.stable_dict()
