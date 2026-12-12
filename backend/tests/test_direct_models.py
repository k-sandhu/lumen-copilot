"""Direct-provider isolation and registration (spec 0050)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.core.config import CANONICAL_EMBEDDING_MODEL
from app.core.errors import AppError
from app.domain.llm import ChatMessage, Role
from app.llm.context import litellm_max_input_tokens
from app.llm.gateway import LLMGateway
from tests.test_llm_gateway import _settings

OPEN = "direct/openai/gpt-6-luna"
SONNET = "direct/anthropic/claude-sonnet-5-5"
GOOGLE = "direct/google/gemini-3.8-flash"
MESSAGES = [ChatMessage(role=Role.USER, content="Reply OK")]
KEYS = {
    "LUMEN_DIRECT_OPENAI_KEY": "sk-synthetic-a",
    "LUMEN_DIRECT_ANTHROPIC_KEY": "sk-synthetic-b",
    "LUMEN_DIRECT_GOOGLE_KEY": "sk-synthetic-c",
}
PROFILE = {"LUMEN_DIRECT_CHAT_MODELS": json.dumps([OPEN, SONNET, GOOGLE]), **KEYS}


def test_profile_registers_one_default_and_keeps_free_embedding_identity():
    conf = {"LLM_EMBEDDING_MODEL": CANONICAL_EMBEDDING_MODEL, "LLM_EMBEDDING_DIMENSIONS": "2048"}
    before = _settings(**conf)
    after = _settings(**PROFILE, **conf)
    assert [m.id for m in after.chat_model_registry[:3]] == [OPEN, SONNET, GOOGLE]
    assert [m.id for m in after.chat_model_registry if m.is_default] == [OPEN]
    assert after.llm_embedding_model == CANONICAL_EMBEDDING_MODEL
    assert after.embedding_space_fingerprint == before.embedding_space_fingerprint
    assert all(litellm_max_input_tokens(m) == 64000 for m in (OPEN, SONNET, GOOGLE))
    assert not any(k in repr(after) or k in after.model_dump_json() for k in KEYS.values())
    assert _settings(**KEYS).chat_model_registry == before.chat_model_registry
    assert [m.id for m in _settings(**PROFILE, OPENROUTER_API_KEY="").chat_model_registry] == [
        OPEN,
        SONNET,
        GOOGLE,
    ]
    custom = json.dumps(
        [
            {
                "id": "managed-existing",
                "provider": "custom",
                "tier": "fast",
                "label": "Selected",
                "is_default": True,
            }
        ]
    )
    assert [m.id for m in _settings(**PROFILE, CHAT_MODEL_REGISTRY=custom).chat_model_registry] == [
        "managed-existing"
    ]


@pytest.mark.parametrize(
    "override",
    [
        {"LUMEN_DIRECT_OPENAI_KEY": " "},
        {"LUMEN_DIRECT_CHAT_MODELS": json.dumps([OPEN, OPEN])},
        {"LUMEN_DIRECT_CHAT_MODELS": json.dumps(["direct/google/unreviewed"])},
        {"LLM_EMBEDDING_MODEL": OPEN},
    ],
)
def test_invalid_direct_configuration_is_refused(override):
    with pytest.raises(ValidationError):
        _settings(**{**PROFILE, **override})


async def test_mismatched_routes_never_fall_through(monkeypatch):
    import litellm

    async def trap(**kwargs):
        pytest.fail("unconfigured provider must not get the router key")

    monkeypatch.setattr(litellm, "acompletion", trap)
    for conf, model, kwargs in [
        ({}, OPEN, {}),
        (PROFILE, "direct/openai/unknown", {}),
        (PROFILE, OPEN, {"api_key": "test"}),
        (PROFILE, OPEN, {"api_base": "https://invalid.example"}),
    ]:
        with pytest.raises(AppError):
            await LLMGateway(_settings(**conf)).chat(MESSAGES, model=model, **kwargs)


async def test_ephemeral_units_are_isolated_on_nested_calls_and_teardown():
    from app.llm.direct_replay import direct_answer_scope, replay_items

    with direct_answer_scope():
        outer = replay_items("example")
        outer["id"] = "opaque"
        with direct_answer_scope():
            assert not replay_items("example")
        assert replay_items("example") == outer and not replay_items("other")
    assert not outer and not replay_items("example")


@pytest.mark.parametrize(
    ("model", "expected"),
    [(OPEN, "sk-synthetic-a"), (SONNET, "sk-synthetic-b"), (GOOGLE, "sk-synthetic-c")],
)
async def test_direct_gateway_uses_exact_credential_only(monkeypatch, model, expected):
    import app.llm.direct as direct

    seen = []

    class Fake:
        async def completion(self, **kwargs):
            assert kwargs["model"] == model.split("/")[-1]
            assert not {
                "api_key",
                "api_base",
                "logger_fn",
                "extra_body",
                "num_retries",
                "stream_options",
            } & set(kwargs)
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(message=SimpleNamespace(content="ok"), finish_reason="stop")
                ]
            )

    def transport(vendor, key):
        seen.append((vendor, key))
        return Fake()

    monkeypatch.setattr(direct, "transport", transport)
    result = await LLMGateway(_settings(**PROFILE, OPENROUTER_API_KEY="")).chat(
        MESSAGES, model=model
    )
    assert result.content == "ok" and result.model == model
    assert seen == [(model.split("/")[1], expected)]


def test_latest_astra_is_an_explicit_choice():
    route = "direct/openai/gpt-6.3-astra"
    settings = _settings(**{**PROFILE, "LUMEN_DIRECT_CHAT_MODELS": json.dumps([OPEN, route])})
    assert [m.id for m in settings.chat_model_registry[:2]] == [OPEN, route]
    assert litellm_max_input_tokens(route) == 64000


def test_profile_preserves_local_free_routes_and_pinned_embedding_space():
    custom = json.dumps(
        [
            {
                "id": "openrouter/previous",
                "label": "Current",
                "tier": "fast",
                "provider": "current",
                "is_default": True,
            }
        ]
    )
    config = {
        "CHAT_MODEL_REGISTRY": custom,
        "LLM_EMBEDDING_MODEL": "openai/nvidia/nemotron-3.5-embed-1b:free",
        "LLM_EMBEDDING_DIMENSIONS": "2048",
    }
    before = _settings(**config)
    profile = _settings(**config, **PROFILE, LUMEN_DIRECT_PROMOTE="true")
    assert [m.id for m in profile.chat_model_registry] == [
        OPEN,
        SONNET,
        GOOGLE,
        "openrouter/previous",
    ]
    assert [m.id for m in profile.chat_model_registry if m.is_default] == [OPEN]
    assert before.embedding_space_fingerprint == profile.embedding_space_fingerprint


def test_promoting_direct_chat_keeps_existing_background_summarizer():
    from app.tasks.summarize import _config_summary_model

    original = _settings()
    after = _settings(**PROFILE, LUMEN_DIRECT_PROMOTE="true")
    assert _config_summary_model(after) == _config_summary_model(original)
    pinned = _settings(**PROFILE, LUMEN_DIRECT_PROMOTE="true", CHAT_SUMMARY_MODEL="already-pinned")
    assert _config_summary_model(pinned) == "already-pinned"


def test_gemini_keeps_signed_turn_prefix_or_refuses_overflow():
    from app.domain.llm import ToolCall
    from app.llm.context import ContextConfig, fit_transcript

    messages = [ChatMessage(Role.SYSTEM, "System"), *MESSAGES]
    for key in ("first", "second"):
        messages += [
            ChatMessage(
                Role.ASSISTANT, "", tool_calls=(ToolCall(id=key, name="lookup", arguments={}),)
            ),
            ChatMessage(Role.TOOL, "x" * 9000, tool_call_id=key, name="lookup"),
        ]

    def fit(size):
        return fit_transcript(
            messages,
            model=GOOGLE,
            counter=len,
            max_input_resolver=lambda model: size,
            config=ContextConfig(
                proactive_compaction_enabled=True,
                compaction_digest_chars=80,
                output_headroom_tokens=1000,
            ),
            cited_snippets={"first": ("x",)},
        )

    assert fit(64000) == messages
    with pytest.raises(AppError) as exc:
        fit(8200)
    assert exc.value.code == "context_too_large"
