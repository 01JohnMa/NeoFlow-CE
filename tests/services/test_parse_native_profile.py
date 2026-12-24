from services.parse_result import ParseResult
from services.parse_service import annotate_parse_provenance
from config.settings import settings


def test_native_policy_has_distinct_profile_while_historical_hash_stays_stable(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "PARSE_WATERMARK_REPEAT_THRESHOLD", 3)
    path = tmp_path / "source.bin"
    path.write_bytes(b"source")
    params = {"backend": "mineru-task-api", "tier": "standard", "method": "auto",
              "task_service_origin": "http://task.test"}

    def profile(values):
        result = ParseResult(engine={"normalizer": "fixture-v1", "service_origin": "http://task.test"})
        return annotate_parse_provenance(result, str(path), values).engine["parse_profile_hash"]

    historical = profile(params)
    assert historical == "2d507e3c9f23d9f2c082bdc1e4c9515b3dba8c0dbbf939ff0d4b2d30506c349c"
    native_v1 = profile({**params, "source_policy": "native_pdf_first_v1"})
    native_v2 = profile({**params, "source_policy": "native_pdf_first_v2"})
    native_v3 = profile({**params, "source_policy": "native_pdf_first_v3"})
    native_v4 = profile({**params, "source_policy": "native_pdf_first_v4"})
    assert len({historical, native_v1, native_v2, native_v3, native_v4}) == 5
