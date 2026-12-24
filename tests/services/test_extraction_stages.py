from services.extraction.stages import StageKind, StageResult, StageSpec


def test_stage_contract_distinguishes_control_and_optional_work():
    spec = StageSpec("cite", StageKind.BOUNDED_OPTIONAL)
    result = StageResult(spec=spec, status="degraded", reason="budget_exhausted")

    assert result.is_degraded
    assert result.spec.kind is StageKind.BOUNDED_OPTIONAL
    assert result.reason == "budget_exhausted"
