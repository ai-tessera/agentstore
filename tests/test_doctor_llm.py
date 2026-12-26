"""doctor LLM check single-source-of-truth test: config.yaml literals take priority (fix false 401 when the key
lives only in config.yaml, not in exports/env)"""

from agentstore_cli.commands import doctor


def test_literal_config_key_wins(tmp_path):
    """Portable install: key only in config.yaml -> doctor must use it (old code read env only -> false 401)"""
    st = doctor._llm_settings(
        {"openai_base_url": "https://gw.example.com/", "api_key": "CFGKEY"},
        {},
    )
    assert st["base"] == "https://gw.example.com"
    assert st["key"] == "CFGKEY"


def test_placeholder_resolved_from_env(tmp_path):
    st = doctor._llm_settings(
        {"openai_base_url": "${AIGATEWAY_BASE_URL}", "api_key": "${AIGATEWAY_API_KEY}"},
        {"AIGATEWAY_BASE_URL": "https://gw.example.com", "AIGATEWAY_API_KEY": "ENVKEY"},
    )
    assert st["base"] == "https://gw.example.com"
    assert st["key"] == "ENVKEY"


def test_unresolved_placeholder_falls_back_to_env(tmp_path):
    """${VAR} in config but env missing -> empty, then env var fallback (same chain as _s3_settings)"""
    st = doctor._llm_settings(
        {"openai_base_url": "${MISSING_BASE}", "api_key": "${MISSING_KEY}"},
        {"AIGATEWAY_BASE_URL": "https://gw.example.com", "AIGATEWAY_API_KEY": "ENVKEY"},
    )
    assert st["base"] == "https://gw.example.com"
    assert st["key"] == "ENVKEY"


def test_config_literal_beats_env_var(tmp_path):
    st = doctor._llm_settings(
        {"openai_base_url": "https://gw-config/", "api_key": "CFGKEY"},
        {"AIGATEWAY_BASE_URL": "https://gw-env", "AIGATEWAY_API_KEY": "ENVKEY"},
    )
    assert st["base"] == "https://gw-config"
    assert st["key"] == "CFGKEY"


def test_missing_config_returns_empty(tmp_path):
    st = doctor._llm_settings({}, {})
    assert st["base"] == ""
    assert st["key"] == ""


def test_fastembed_cache_check(monkeypatch):
    from agentstore import fastembed_bootstrap as fb

    monkeypatch.setattr(
        fb,
        "model_cache_status",
        lambda model, cache: {
            "complete": True,
            "snapshot": "/cache/snapshot",
            "cache_dir": "/cache",
        },
    )
    ok = doctor._fastembed_cache_check({"model": "intfloat/multilingual-e5-large"})
    assert ok["ok"] is True and "/cache/snapshot" in ok["detail"]

    monkeypatch.setattr(
        fb,
        "model_cache_status",
        lambda model, cache: {
            "complete": False,
            "snapshot": None,
            "cache_dir": "/cache",
        },
    )
    bad = doctor._fastembed_cache_check({"model": "intfloat/multilingual-e5-large"})
    assert bad["ok"] is False and "embedder prefetch" in bad["detail"]
