"""Strict Google Gemini routing regression tests. All model calls are mocked."""
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.modules.scripts import service as script_module
from app.modules.scripts.service import (
    ClaudeUnavailableError,
    ScriptAnalysisService,
    _ProviderResponseShim,
    _analysis_cache_key,
    _analysis_cache_put,
    reset_analysis_cache,
)


def _settings(**overrides):
    values = {
        "JWT_SECRET_KEY": "x" * 64,
        "LLM_PROVIDER_MODE": "gemini_only",
        # A stale compromised key or fallback setting must never enable it.
        "ANTHROPIC_API_KEY": "test-retired-anthropic",
        "ANTHROPIC_MODEL": "claude-test",
        "OPENAI_API_KEY": "test-retired-openai",
        "OPENAI_MODEL": "openai-test",
        "LLM_FALLBACK_PROVIDERS": "openai,gemini",
        "GEMINI_API_KEY": "test-gemini",
        "GEMINI_MODEL": "gemini-test",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


@pytest.fixture
def exclusive(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("An excluded provider was called in Gemini-only mode")

    monkeypatch.setattr(script_module, "Anthropic", forbidden)
    monkeypatch.setattr(script_module, "OpenAI", forbidden)
    monkeypatch.setattr(script_module, "_gemini_sdk_available", lambda: True)
    return forbidden


def _request(stage="script_chunk"):
    return {
        "system_prompt": "system prompt",
        "user_content": "synthetic screenplay",
        "temperature": 0.1,
        "stage": stage,
    }


def test_mode_rejects_typo():
    with pytest.raises(ValidationError):
        _settings(LLM_PROVIDER_MODE="gemini-only-typo")


def test_preflight_probes_only_gemini_even_with_retired_keys(exclusive, monkeypatch):
    svc = ScriptAnalysisService(_settings(LLM_FALLBACK_PROVIDERS="openai"))
    assert svc.client is None
    assert svc._fallback_chain() == ["gemini"]
    probe = Mock()
    monkeypatch.setattr(svc, "_probe_fallback_provider", probe)
    assert svc.check_available() is None
    probe.assert_called_once_with("gemini", 10)


@pytest.mark.parametrize(
    "stage",
    ["script_chunk", "script_aggregate", "script_analysis", "production_analysis", "investor_copy"],
)
def test_every_stage_routes_directly_to_gemini(exclusive, monkeypatch, stage):
    svc = ScriptAnalysisService(_settings())
    monkeypatch.setattr(svc, "_call_anthropic_with_retry", exclusive)
    monkeypatch.setattr(svc, "_call_openai_with_retry", exclusive)
    result = _ProviderResponseShim(
        text='{"ok": true}', stop_reason="end_turn", input_tokens=5, output_tokens=5
    )
    call = Mock(return_value=result)
    monkeypatch.setattr(svc, "_call_gemini_with_retry", call)
    request = _request(stage)
    assert svc._call_llm_with_retry(**request) is result
    call.assert_called_once_with(**request)
    assert svc._last_llm_provider == "gemini"


@pytest.mark.parametrize("missing", ["GEMINI_API_KEY", "GEMINI_MODEL", "sdk"])
def test_missing_gemini_fails_closed(exclusive, monkeypatch, missing):
    settings = _settings(**({missing: ""} if missing != "sdk" else {}))
    if missing == "sdk":
        monkeypatch.setattr(script_module, "_gemini_sdk_available", lambda: False)
    svc = ScriptAnalysisService(settings)
    monkeypatch.setattr(svc, "_probe_fallback_provider", exclusive)
    monkeypatch.setattr(svc, "_call_gemini_with_retry", exclusive)
    monkeypatch.setattr(svc, "_call_anthropic_with_retry", exclusive)
    monkeypatch.setattr(svc, "_call_openai_with_retry", exclusive)
    assert svc._fallback_chain() == []
    with pytest.raises(ClaudeUnavailableError, match="Gemini-only mode"):
        svc.check_available()
    with pytest.raises(ClaudeUnavailableError, match="Gemini-only mode"):
        svc._call_llm_with_retry(**_request())


def test_direct_retired_client_construction_is_blocked(exclusive):
    svc = ScriptAnalysisService(_settings())
    with pytest.raises(ClaudeUnavailableError, match="Anthropic is disabled"):
        svc._build_client(10)
    with pytest.raises(ClaudeUnavailableError, match="OpenAI is disabled"):
        svc._build_openai_client(10)


def test_failed_probe_blocks_report_creation(exclusive, monkeypatch):
    svc = ScriptAnalysisService(_settings())
    probe = Mock(side_effect=RuntimeError("402 RESOURCE_EXHAUSTED: prepayment credits are depleted"))
    monkeypatch.setattr(svc, "_probe_fallback_provider", probe)
    with pytest.raises(ClaudeUnavailableError, match="Gemini-only mode: Gemini is unavailable"):
        svc.check_available()
    probe.assert_called_once_with("gemini", 10)


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("402 RESOURCE_EXHAUSTED: Your prepayment credits are depleted"),
        RuntimeError("400 INVALID_ARGUMENT: API key not valid"),
        RuntimeError("503 UNAVAILABLE"),
    ],
)
def test_gemini_failure_never_falls_back(exclusive, monkeypatch, error):
    svc = ScriptAnalysisService(_settings())
    monkeypatch.setattr(svc, "_call_anthropic_with_retry", exclusive)
    monkeypatch.setattr(svc, "_call_openai_with_retry", exclusive)
    gemini = Mock(side_effect=error)
    monkeypatch.setattr(svc, "_call_gemini_with_retry", gemini)
    with pytest.raises(ClaudeUnavailableError, match="Gemini-only mode: Gemini is unavailable"):
        svc._call_llm_with_retry(**_request())
    gemini.assert_called_once_with(**_request())


def test_content_error_is_not_disguised_as_an_availability_failure(exclusive, monkeypatch):
    svc = ScriptAnalysisService(_settings())
    monkeypatch.setattr(svc, "_call_anthropic_with_retry", exclusive)
    monkeypatch.setattr(svc, "_call_openai_with_retry", exclusive)
    monkeypatch.setattr(svc, "_call_gemini_with_retry", Mock(side_effect=ValueError("bad JSON")))
    with pytest.raises(ValueError, match="bad JSON"):
        svc._call_llm_with_retry(**_request())


def test_depleted_prepaid_credits_are_not_retried(exclusive, monkeypatch):
    svc = ScriptAnalysisService(_settings())
    build = Mock(side_effect=RuntimeError("402 RESOURCE_EXHAUSTED: Your prepayment credits are depleted"))
    monkeypatch.setattr(svc, "_build_gemini_client", build)
    monkeypatch.setattr(script_module, "sleep", exclusive)
    with pytest.raises(ClaudeUnavailableError):
        svc._call_llm_with_retry(**_request())
    build.assert_called_once()


def test_mid_script_outage_does_not_return_partial_paid_analysis(exclusive, monkeypatch):
    svc = ScriptAnalysisService(_settings())
    monkeypatch.setattr(svc, "_build_script_chunks_with_stats", lambda _: (["first", "second"], {}))
    extract = Mock(side_effect=[{"locations": []}, ClaudeUnavailableError("Gemini unavailable")])
    monkeypatch.setattr(svc, "_extract_chunk_analysis", extract)
    with pytest.raises(ClaudeUnavailableError, match="during script analysis"):
        svc._analyze_chunked("fictional script", "Demo")


def test_mid_report_outage_does_not_return_skeleton_as_success(exclusive, monkeypatch):
    svc = ScriptAnalysisService(_settings())
    monkeypatch.setattr(
        svc, "_call_llm_with_retry", Mock(side_effect=ClaudeUnavailableError("Gemini unavailable"))
    )
    with pytest.raises(ClaudeUnavailableError, match="during report narrative generation"):
        svc.generate_production_analysis_v2(
            skeleton={}, script_analysis=None, request_metadata={}, datasets={}, is_preview=False
        )


def test_cache_is_separate_from_legacy_analysis(exclusive, monkeypatch):
    svc = ScriptAnalysisService(_settings())
    content = "INT. ROOM - DAY\nA fictional screenplay."
    reset_analysis_cache()
    try:
        legacy = svc._fallback("Legacy", reason="test")
        fresh = svc._fallback("Gemini", reason="test")
        _analysis_cache_put(_analysis_cache_key(svc.settings.ANTHROPIC_MODEL, content), (legacy, {}))
        run = Mock(return_value=fresh)
        monkeypatch.setattr(svc, "_analyze_chunked", run)
        result, _ = svc.analyze_with_meta(content, "Gemini demo")
        assert result is fresh
        run.assert_called_once_with(content, "Gemini demo")
    finally:
        reset_analysis_cache()
