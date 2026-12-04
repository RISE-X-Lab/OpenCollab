"""Unit tests for env-backed runtime configuration."""

from __future__ import annotations

import os

import pytest

from opencollab.bootstrap import config as config_mod
from opencollab.bootstrap.config import (
    accepted_api_key_envs,
    api_key_env_precedence,
    build_config,
    missing_api_key,
    resolve_thinking_params,
)

_FILTER_ENV = "OPENCOLLAB_FILTER_MESSAGES"

@pytest.fixture(autouse=True)
def _isolate_config_env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(_FILTER_ENV, raising=False)
    monkeypatch.delenv("OPENCOLLAB_CONFIG_FILE", raising=False)
    monkeypatch.delenv("OPENCOLLAB_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.delenv("OPENCOLLAB_LLM_TIMEOUT", raising=False)
    monkeypatch.delenv("OPENCOLLAB_TEMPERATURE", raising=False)
    for name in _ISOLATED_OUTPUT_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)

def test_filter_messages_defaults_off(monkeypatch):
    assert build_config().filter_messages is False

@pytest.mark.parametrize("raw", ["true", "True", "1", "yes", "on"])
def test_filter_messages_truthy_env_values(monkeypatch, raw):
    monkeypatch.setenv(_FILTER_ENV, raw)
    assert build_config().filter_messages is True

@pytest.mark.parametrize("raw", ["false", "False", "0", "no", "off"])
def test_filter_messages_falsy_env_values(monkeypatch, raw):
    monkeypatch.setenv(_FILTER_ENV, raw)
    assert build_config().filter_messages is False

@pytest.mark.parametrize("raw", ["enabled", "truth", "tru", "00"])
def test_thinking_rejects_unknown_boolean_tokens(monkeypatch, raw):
    monkeypatch.setenv("OPENCOLLAB_THINKING", raw)

    with pytest.raises(ValueError, match="boolean configuration"):
        build_config()

def test_filter_messages_surfaces_in_get_config_dict(monkeypatch):
    from opencollab.bootstrap.config import get_config

    monkeypatch.setenv(_FILTER_ENV, "true")
    assert get_config()["filter_messages"] is True

def test_llm_timeout_defaults_to_long_running_provider_window(monkeypatch):
    assert build_config().llm_timeout == 600.0

def test_llm_timeout_reads_env(monkeypatch):
    monkeypatch.setenv("OPENCOLLAB_LLM_TIMEOUT", "120.5")
    assert build_config().llm_timeout == 120.5

@pytest.mark.parametrize("raw", ["0", "-1", "nan", "inf", "-inf"])
def test_llm_timeout_rejects_nonpositive_or_nonfinite_env(monkeypatch, raw):
    monkeypatch.setenv("OPENCOLLAB_LLM_TIMEOUT", raw)

    with pytest.raises(Exception):
        build_config()

def test_temperature_defaults_to_two_tenths(monkeypatch):
    assert build_config().temperature == 0.2

def test_temperature_reads_env(monkeypatch):
    monkeypatch.setenv("OPENCOLLAB_TEMPERATURE", "0.7")
    assert build_config().temperature == 0.7

def test_temperature_allows_zero(monkeypatch):
    monkeypatch.setenv("OPENCOLLAB_TEMPERATURE", "0")
    assert build_config().temperature == 0.0

def test_temperature_rejects_out_of_range(monkeypatch):
    monkeypatch.setenv("OPENCOLLAB_TEMPERATURE", "3.0")
    with pytest.raises(Exception):
        build_config()

def test_temperature_surfaces_in_get_config_dict(monkeypatch):
    from opencollab.bootstrap.config import get_config

    monkeypatch.setenv("OPENCOLLAB_TEMPERATURE", "0.9")
    assert get_config()["temperature"] == 0.9

def test_top_p_defaults_to_none(monkeypatch):
    assert build_config().top_p is None

def test_top_p_reads_env(monkeypatch):
    monkeypatch.setenv("OPENCOLLAB_TOP_P", "0.9")
    assert build_config().top_p == 0.9

def test_top_p_empty_env_is_none(monkeypatch):
    monkeypatch.setenv("OPENCOLLAB_TOP_P", "  ")
    assert build_config().top_p is None

def test_top_p_allows_zero(monkeypatch):
    monkeypatch.setenv("OPENCOLLAB_TOP_P", "0")
    assert build_config().top_p == 0.0

def test_top_p_rejects_out_of_range(monkeypatch):
    monkeypatch.setenv("OPENCOLLAB_TOP_P", "1.5")
    with pytest.raises(Exception):
        build_config()

def test_top_p_surfaces_in_get_config_dict(monkeypatch):
    from opencollab.bootstrap.config import get_config

    assert get_config()["top_p"] is None
    monkeypatch.setenv("OPENCOLLAB_TOP_P", "0.85")
    assert get_config()["top_p"] == 0.85

def test_max_output_tokens_defaults_and_reads_env(monkeypatch):
    assert build_config().max_output_tokens == 8192
    monkeypatch.setenv("OPENCOLLAB_MAX_OUTPUT_TOKENS", "32768")
    assert build_config().max_output_tokens == 32768

@pytest.mark.parametrize(
    "field",
    ["budget", "temperature", "top_p", "max_output_tokens", "llm_timeout"],
)
@pytest.mark.parametrize("value", [True, False])
def test_numeric_config_rejects_boolean_overrides(field, value):
    with pytest.raises(Exception, match="must not be booleans"):
        build_config(overrides={field: value})

def test_numeric_config_keeps_canonical_numeric_strings():
    cfg = build_config(
        overrides={
            "budget": "1000",
            "temperature": "0.5",
            "top_p": "0.9",
            "max_output_tokens": "256",
            "llm_timeout": "30",
        }
    )
    assert (
        cfg.budget,
        cfg.temperature,
        cfg.top_p,
        cfg.max_output_tokens,
        cfg.llm_timeout,
    ) == (1000, 0.5, 0.9, 256, 30.0)

def test_provider_override_reselects_provider_specific_api_key(monkeypatch, tmp_path):
    cfg_file = tmp_path / "provider.env"
    cfg_file.write_text(
        "OPENCOLLAB_PROVIDER=openai\n"
        "OPENAI_API_KEY=file-openai\n"
        "ANTHROPIC_API_KEY=file-anthropic\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENCOLLAB_CONFIG_FILE", str(cfg_file))

    cfg = build_config(overrides={"provider": "anthropic"})

    assert cfg.provider == "anthropic"
    assert cfg.api_key == "file-anthropic"

def test_anthropic_does_not_inherit_openai_base_url(monkeypatch):
    monkeypatch.setenv("OPENCOLLAB_PROVIDER", "anthropic")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://openai-proxy.invalid/v1")
    monkeypatch.delenv("OPENCOLLAB_BASE_URL", raising=False)
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)

    assert build_config().base_url is None

def test_anthropic_uses_its_provider_specific_base_url(monkeypatch):
    monkeypatch.setenv("OPENCOLLAB_PROVIDER", "anthropic")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://openai-proxy.invalid/v1")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://anthropic-proxy.invalid")

    assert build_config().base_url == "https://anthropic-proxy.invalid"

def test_cli_resolved_config_keeps_max_output_tokens(monkeypatch, tmp_path):
    from opencollab.adapters.cli.config_resolve import resolve_config

    cfg_file = tmp_path / "runtime.env"
    cfg_file.write_text(
        "OPENCOLLAB_API_KEY=k\nOPENCOLLAB_MAX_OUTPUT_TOKENS=32768\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENCOLLAB_CONFIG_FILE", str(cfg_file))

    cfg = resolve_config(str(tmp_path), None, None, None, None, None)

    assert cfg["max_output_tokens"] == 32_768

@pytest.mark.parametrize("cli_override", [False, True])
def test_cli_resolved_config_preserves_complete_runtime_configuration(
    monkeypatch, tmp_path, cli_override,
):
    from opencollab.adapters.cli.config_resolve import resolve_config

    config_file = tmp_path / "runtime.env"
    config_file.write_text(
        "\n".join((
            "OPENCOLLAB_MODEL=file-model",
            "OPENCOLLAB_API_KEY=fixture-key",
            "OPENCOLLAB_WIRE_PROTOCOL=responses",
            "OPENCOLLAB_CONTEXT_WINDOW=64000",
            "OPENCOLLAB_REASONING_EFFORT=xhigh",
            "OPENCOLLAB_LLM_MAX_RETRIES=0",
            "OPENCOLLAB_LLM_CONNECT_TIMEOUT=2",
            "OPENCOLLAB_LLM_FIRST_EVENT_TIMEOUT=3",
            "OPENCOLLAB_LLM_STREAM_IDLE_TIMEOUT=4",
            "OPENCOLLAB_LLM_STREAM_CHAT=true",
            "OPENCOLLAB_PROVIDER_ERROR_TIME_BUDGET=5",
            "",
        )),
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENCOLLAB_CONFIG_FILE", str(config_file))
    model = "cli-model" if cli_override else None
    budget = 12345 if cli_override else None

    resolved = resolve_config(str(tmp_path), model, None, None, None, budget)
    expected = build_config(str(tmp_path), overrides={"model": model, "budget": budget})

    assert resolved == expected.model_dump()
    assert resolved["wire_protocol"] == "responses"
    assert resolved["llm_max_retries"] == 0

def test_dashscope_key_is_not_used_without_dashscope_endpoint(monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "dashscope-key")
    assert build_config().api_key is None

def test_dashscope_base_url_prefers_dashscope_key(monkeypatch):
    monkeypatch.setenv("OPENCOLLAB_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1")
    monkeypatch.setenv("OPENCOLLAB_API_KEY", "generic-key")
    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "dashscope-key")

    assert build_config().api_key == "dashscope-key"

def test_dashscope_file_key_beats_generic_export(monkeypatch, tmp_path):
    cfg_file = tmp_path / "dashscope.env"
    cfg_file.write_text(
        "\n".join(
            [
                "OPENCOLLAB_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1",
                "DASHSCOPE_API_KEY=dashscope-key",
            ]
        )
    )
    monkeypatch.setenv("OPENCOLLAB_CONFIG_FILE", str(cfg_file))
    monkeypatch.setenv("OPENCOLLAB_API_KEY", "generic-key")
    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")

    assert build_config().api_key == "dashscope-key"

def test_dashscope_export_beats_same_name_file_value(monkeypatch, tmp_path):
    cfg_file = tmp_path / "dashscope.env"
    cfg_file.write_text(
        "\n".join(
            [
                "OPENCOLLAB_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1",
                "DASHSCOPE_API_KEY=real-file-key",
            ]
        )
    )
    monkeypatch.setenv("OPENCOLLAB_CONFIG_FILE", str(cfg_file))
    monkeypatch.setenv("DASHSCOPE_API_KEY", "stale-shell-key")

    assert build_config().api_key == "stale-shell-key"  # pragma: allowlist secret

def test_environment_key_beats_same_name_config_file_value(monkeypatch, tmp_path):
    cfg_file = tmp_path / "openai.env"
    cfg_file.write_text("OPENAI_API_KEY=file-key\n", encoding="utf-8")
    monkeypatch.setenv("OPENCOLLAB_CONFIG_FILE", str(cfg_file))
    monkeypatch.setenv("OPENAI_API_KEY", "environment-key")

    assert build_config().api_key == "environment-key"  # pragma: allowlist secret

def test_anthropic_file_key_beats_generic_export(monkeypatch, tmp_path):
    cfg_file = tmp_path / "anthropic.env"
    cfg_file.write_text(
        "\n".join(
            [
                "OPENCOLLAB_PROVIDER=anthropic",
                "ANTHROPIC_API_KEY=anthropic-file-key",
            ]
        )
    )
    monkeypatch.setenv("OPENCOLLAB_CONFIG_FILE", str(cfg_file))
    monkeypatch.setenv("OPENCOLLAB_API_KEY", "generic-key")
    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")

    assert build_config().api_key == "anthropic-file-key"

def test_config_repr_does_not_include_api_key(monkeypatch):
    monkeypatch.setenv("OPENCOLLAB_API_KEY", "secret-key")
    assert "secret-key" not in repr(build_config())

def test_missing_explicit_config_file_fails_fast(monkeypatch, tmp_path):
    missing = tmp_path / "missing.env"
    monkeypatch.setenv("OPENCOLLAB_CONFIG_FILE", str(missing))

    with pytest.raises(ValueError, match="explicit config env path does not exist"):
        build_config()

def test_empty_high_priority_file_value_does_not_hide_lower_value(
    monkeypatch,
    tmp_path,
):
    configs = tmp_path / "configs"
    configs.mkdir()
    (configs / ".env").write_text("OPENCOLLAB_MODEL=\n", encoding="utf-8")
    (tmp_path / ".env").write_text(
        "OPENCOLLAB_MODEL=lower-priority-model\n",  # pragma: allowlist secret
        encoding="utf-8",
    )

    assert build_config(str(tmp_path)).model == "lower-priority-model"

@pytest.mark.parametrize("value", ["gpt-4o-mini", None])
def test_unknown_override_key_fails_fast(value):
    with pytest.raises(Exception, match="modle"):
        build_config(overrides={"modle": value})

def test_api_key_env_precedence_is_provider_and_endpoint_specific():
    assert api_key_env_precedence("openai") == (
        "OPENCOLLAB_API_KEY",
        "OPENAI_API_KEY",
    )
    assert api_key_env_precedence("anthropic") == (
        "ANTHROPIC_API_KEY",
        "OPENCOLLAB_API_KEY",
    )
    assert api_key_env_precedence(
        "openai", "https://dashscope.aliyuncs.com/compatible-mode/v1"
    ) == ("DASHSCOPE_API_KEY", "OPENCOLLAB_API_KEY")

def test_accepted_api_key_envs_reproduces_hint_order():
    assert accepted_api_key_envs("openai") == ["OPENCOLLAB_API_KEY", "OPENAI_API_KEY"]
    assert accepted_api_key_envs("anthropic") == [
        "OPENCOLLAB_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
    ]
    assert accepted_api_key_envs(
        "openai", "https://dashscope.aliyuncs.com/compatible-mode/v1"
    ) == ["OPENCOLLAB_API_KEY", "DASHSCOPE_API_KEY"]

def test_missing_api_key_true_when_no_key_anywhere(monkeypatch):
    assert missing_api_key("openai", None) is True

def test_missing_api_key_false_for_resolved_key(monkeypatch):
    assert missing_api_key("openai", "resolved-key") is False

@pytest.mark.parametrize("provider", ["anthropic", "openai", "deepseek"])
@pytest.mark.parametrize("token", ["resolved-bearer", " \t "])
def test_missing_api_key_checks_resolved_bearer_for_native_provider(provider, token):
    expected_missing = provider != "anthropic" or not token.strip()
    assert missing_api_key(provider, None, auth_token=token) is expected_missing

@pytest.mark.parametrize("environment", [None, " \t ", "environment-bearer"])
def test_dotenv_bearer_uses_existing_source_precedence(monkeypatch, tmp_path, environment):
    (tmp_path / ".env").write_text("ANTHROPIC_AUTH_TOKEN=file-bearer\n")
    if environment is not None:
        monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", environment)
    config = build_config(str(tmp_path), overrides={"provider": "anthropic"})
    assert config.api_key is None
    assert config.auth_token == (
        environment if environment and environment.strip() else "file-bearer"
    )
    explicit = build_config(str(tmp_path), overrides={
        "provider": "anthropic", "auth_token": "explicit-bearer",
    })
    assert explicit.auth_token == "explicit-bearer"

def test_missing_api_key_treats_whitespace_only_key_as_missing(monkeypatch):
    assert missing_api_key("openai", "   ") is True
    monkeypatch.setenv("OPENAI_API_KEY", "   ")
    assert missing_api_key("openai", None) is True

@pytest.mark.parametrize("kind", ["fifo", "symlink", "oversized"])
def test_config_file_rejects_unsafe_or_oversized_input(tmp_path, monkeypatch, kind):
    config = tmp_path / "config.env"
    if kind == "fifo":
        os.mkfifo(config)
    elif kind == "symlink":
        real = tmp_path / "real.env"
        real.write_text("OPENCOLLAB_MODEL=secret\n", encoding="utf-8")
        config.symlink_to(real)
    else:
        config.write_text("x" * 65, encoding="utf-8")
        monkeypatch.setattr(config_mod, "MAX_DOTENV_BYTES", 64)
    monkeypatch.setenv("OPENCOLLAB_CONFIG_FILE", str(config))

    with pytest.raises(ValueError, match="config env|read target exceeds"):
        build_config()

def test_missing_api_key_honors_dashscope_endpoint(monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "dashscope-key")
    base_url = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    assert missing_api_key("openai", None, base_url) is False

@pytest.mark.parametrize(
    ("provider", "foreign_key"),
    [
        ("openai", "ANTHROPIC_API_KEY"),
        ("openai", "DASHSCOPE_API_KEY"),
        ("anthropic", "OPENAI_API_KEY"),
        ("anthropic", "DASHSCOPE_API_KEY"),
    ],
)
def test_foreign_provider_keys_do_not_satisfy_selected_provider(
    monkeypatch,
    provider,
    foreign_key,
):
    monkeypatch.setenv(foreign_key, "foreign-key")

    config = build_config(overrides={"provider": provider})

    assert config.api_key is None
    assert missing_api_key(provider, config.api_key) is True

_ISOLATED_OUTPUT_ENV_NAMES = (
    "OPENCOLLAB_TOP_P",
    "OPENCOLLAB_MAX_OUTPUT_TOKENS",
    "OPENCOLLAB_CONTEXT_WINDOW",
    "OPENCOLLAB_THINKING",
    "OPENCOLLAB_THINKING_PARAMS",
    "OPENCOLLAB_WIRE_PROTOCOL",
    "OPENCOLLAB_REASONING_EFFORT",
    "OPENCOLLAB_LLM_MAX_RETRIES",
    "OPENCOLLAB_LLM_CONNECT_TIMEOUT",
    "OPENCOLLAB_LLM_FIRST_EVENT_TIMEOUT",
    "OPENCOLLAB_LLM_STREAM_IDLE_TIMEOUT",
    "OPENCOLLAB_PROVIDER_ERROR_TIME_BUDGET",
)

def test_thinking_reads_provider_native_parameters(monkeypatch):
    monkeypatch.setenv("OPENCOLLAB_THINKING", "true")
    monkeypatch.setenv(
        "OPENCOLLAB_THINKING_PARAMS",
        '{"thinking":{"type":"enabled","budget_tokens":16000}}',
    )

    config = build_config()

    assert config.thinking is True
    assert config.thinking_params == {
        "thinking": {"type": "enabled", "budget_tokens": 16_000}
    }

def test_thinking_params_override_rejects_non_json_values():
    from datetime import date

    with pytest.raises(ValueError, match="JSON-serializable"):
        build_config(overrides={"thinking_params": {"cutoff": date(2026, 8, 7)}})

def test_resolve_thinking_params_preserves_explicit_empty_mapping():
    assert resolve_thinking_params({}) == {}
    assert resolve_thinking_params(None) == {"enable_thinking": True}

@pytest.mark.parametrize("raw", ["not-json", "[]"])
def test_thinking_rejects_invalid_parameter_json(monkeypatch, raw):
    monkeypatch.setenv("OPENCOLLAB_THINKING_PARAMS", raw)

    with pytest.raises(Exception, match="OPENCOLLAB_THINKING_PARAMS"):
        build_config()

def test_responses_configuration_is_loaded_from_environment(monkeypatch):
    monkeypatch.setenv("OPENCOLLAB_WIRE_PROTOCOL", "responses")
    monkeypatch.setenv("OPENCOLLAB_REASONING_EFFORT", "xhigh")
    monkeypatch.setenv("OPENCOLLAB_CONTEXT_WINDOW", "128000")
    monkeypatch.setenv("OPENCOLLAB_LLM_MAX_RETRIES", "4")
    monkeypatch.setenv("OPENCOLLAB_LLM_CONNECT_TIMEOUT", "12")
    monkeypatch.setenv("OPENCOLLAB_LLM_FIRST_EVENT_TIMEOUT", "240")
    monkeypatch.setenv("OPENCOLLAB_LLM_STREAM_IDLE_TIMEOUT", "90")
    monkeypatch.setenv("OPENCOLLAB_PROVIDER_ERROR_TIME_BUDGET", "3600")

    config = build_config()

    assert config.wire_protocol == "responses"
    assert config.reasoning_effort == "xhigh"
    assert config.context_window == 128_000
    assert config.llm_max_retries == 4
    assert config.llm_connect_timeout == 12
    assert config.llm_first_event_timeout == 240
    assert config.llm_stream_idle_timeout == 90
    assert config.provider_error_time_budget == 3600

@pytest.mark.parametrize("value", ["none", "minimal", "low", "medium", "high", "xhigh", "max"])
def test_responses_configuration_accepts_reasoning_effort(monkeypatch, value):
    monkeypatch.setenv("OPENCOLLAB_REASONING_EFFORT", value)
    assert build_config().reasoning_effort == value

@pytest.mark.parametrize("value", ["responses-api", "auto", "unknown"])
def test_unknown_wire_protocol_is_rejected(monkeypatch, value):
    monkeypatch.setenv("OPENCOLLAB_WIRE_PROTOCOL", value)
    with pytest.raises(ValueError, match="wire protocol"):
        build_config()

@pytest.mark.parametrize("value", ["ultra", "1"])
def test_unknown_reasoning_effort_is_rejected(monkeypatch, value):
    monkeypatch.setenv("OPENCOLLAB_REASONING_EFFORT", value)
    with pytest.raises(ValueError, match="reasoning_effort"):
        build_config()
