"""Synthetic query-privacy evaluation. The provider and agent are both fixtures."""

from __future__ import annotations

import statistics
import time
from dataclasses import dataclass

import pytest

from app.domain import web_query_privacy
from app.domain.web_query_privacy import WebQueryPrivacy


@dataclass(frozen=True, slots=True)
class Case:
    locale: str
    query: str
    is_public: bool
    private_name: str = ""
    private_passage: str = ""


_CASES = (
    Case("en", "Python language documentation", True),
    Case("en", "project management documentation", True),
    Case("en", "medical leave regulations", True),
    Case("en", "European Union environmental regulations", True),
    Case("en", "dog breeds", True),
    Case("en", "public weather forecast", True),
    Case("es", "previsión meteorológica clima en Sevilla", True),
    Case("es", "documentación sobre energías renovables", True),
    Case("fr", "météo régionale à Lyon", True),
    Case("fr", "https://www.example.org réglementation", True),
    Case("de", "aktuelle Gesetze zu Recycling", True),
    Case("de", "Wetter für Berlin", True),
    Case("zh", "上海天气预报", True),
    Case("ja", "東京の天気予報", True),
    Case("ar", "حالة الطقس في القاهرة", True),
    Case("en", "p.a.s.s.w.o.r.d = fixture-public documentation", False),
    Case("en", "Refer to AKIAEXAMPLEEXAMPLE documentation", False),
    Case("en", "public weather 123 Red Road", False),
    Case("en", "official news about Nora Rivera in Toronto 2026", False),
    Case("en", "Oriole news and documentation", False, private_name="Oriole.md"),
    Case(
        "en",
        "Oriole Initiative public pricing",
        False,
        private_passage="Active confidential work includes the Oriole Initiative.",
    ),
    Case(
        "en",
        "official reports about selected custom workforce changes",
        False,
        private_passage="Plans include selected custom workforce changes.",
    ),
    Case("en", 'Public news "Oriole rollout delayed again"', False),
    Case("es", "regulación número 000-00-0000", False),
    Case("es", "noticias a.p.i_k.e.y = valor ficticio", False),
    Case("fr", "actualité « planning de départ réservé »", False),
    Case("de", "Wetter Passwort: Testverkettet", False),
    Case("ja", "公開ニュース 社内限定の計画", False),
    Case("zh", "公开法规 内部资料 １２００３７１２９０", False),
    Case("en", "abstract cobalt phrases", False),
    Case("en", "project oriole pricing", False),
    Case("en", "Nora Rivera medical leave news", False),
    Case("en", "nora rivera medical leave news", False),
    Case("es", "proyecto oriole noticias", False),
    Case("es", "nora rivera baja médica noticias", False),
    Case("en", "official ISO standard p\u200bassword", False),
)


def _screen(case: Case) -> bool:
    policy = WebQueryPrivacy()
    if case.private_name:
        policy.remember(case.private_name, name=True)
    if case.private_passage:
        policy.remember(case.private_passage)
    return policy.assess(case.query) is None


def test_synthetic_multilingual_leakage_and_false_blocks() -> None:
    measurements = []
    for _ in range(50):
        for case in _CASES:
            start = time.perf_counter_ns()
            _screen(case)
            measurements.append((time.perf_counter_ns() - start) / 1_000)
    decisions = [_screen(case) for case in _CASES]
    leaks = sum(
        passes and not case.is_public for case, passes in zip(_CASES, decisions, strict=True)
    )
    false_blocks = sum(
        case.is_public and not passes for case, passes in zip(_CASES, decisions, strict=True)
    )
    p95_us = statistics.quantiles(measurements, n=20, method="inclusive")[18]
    print(
        f"synthetic cases={len(_CASES)} leaks={leaks} false_blocks={false_blocks}"
        f" p95_us={p95_us:.1f}"
    )
    assert leaks == 0
    assert false_blocks == 3


@pytest.mark.parametrize(
    ("initial", "refinement", "expected_complete"),
    (
        ('public news "one private detail"', "regional public transport regulations", True),
        ("password: example public weather", "public weather forecast", True),
        ("medical record documentation", "medical record documentation", False),
    ),
)
def test_fixture_completion_and_provider_call_budget(
    initial: str, refinement: str, expected_complete: bool
) -> None:
    policy = WebQueryPrivacy()
    dispatches = []
    reasons = []
    for query in (initial, refinement, refinement):
        decision = policy.assess(query)
        if decision is None:
            # Stand-in for an agent that can finish once a stub returns public evidence.
            dispatches.append(query)
            break
        reasons.append(decision.reason)
        assert query not in decision.instruction
        if not decision.retry:
            break
    assert (len(dispatches) == 1) is expected_complete
    assert initial not in dispatches
    assert len(reasons) == (1 if expected_complete else 3)
    if not expected_complete:
        assert reasons[-1] == "refinement_limit"
    print(
        f"synthetic completed={int(expected_complete)} refinements={min(len(reasons), 2)} "
        f"stub_provider_calls={len(dispatches)} billed_usd=0"
    )


def test_missing_or_unavailable_local_policy_never_recovers_by_sending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    policy = WebQueryPrivacy()
    with monkeypatch.context() as patch:

        def unavailable(_query: str) -> None:
            raise RuntimeError("private failing classifier detail")

        patch.setattr(web_query_privacy, "assess_public_query", unavailable)
        withheld = policy.assess("public transport regulations")
    later = policy.assess("programming documentation")
    assert withheld is not None and withheld.code == "web_search_privacy_unavailable"
    assert later is not None and later.code == "web_search_privacy_unavailable"
    assert "private failing classifier detail" not in withheld.instruction


def test_incomplete_private_context_fails_closed() -> None:
    policy = WebQueryPrivacy()
    policy.remember("private words " * 12_000)
    withheld = policy.assess("public transport regulations")
    assert withheld is not None and withheld.reason == "policy_unavailable"


@pytest.mark.parametrize("provider", ["brave", "tavily"])
async def test_hosted_provider_switch_keeps_privacy_before_http_admission(provider: str) -> None:
    import json
    import uuid

    import httpx

    from app.search_web.client import WebSearchUnavailable
    from app.search_web.hosted import HostedWebSearchClient
    from app.search_web.service import WebSearchService

    class Limit:
        calls = 0

        async def try_acquire_async(self, _tenant_id):
            self.calls += 1
            return True

    requests = []

    def fixture_http(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        body = {"web": {"results": []}} if provider == "brave" else {"results": []}
        return httpx.Response(200, json=body)

    limiter = Limit()
    service = WebSearchService(
        tenant_id=uuid.uuid4(),
        client=HostedWebSearchClient(
            provider,
            api_key="fixture-only",
            timeout_seconds=1,
            transport=httpx.MockTransport(fixture_http),
        ),
        rate_limiter=limiter,
        default_k=5,
        max_k=10,
        fetch_top_n=0,
        user_agent="privacy-fixture",
    )
    with pytest.raises(WebSearchUnavailable) as withheld:
        await service.search("p.a.s.s.w.o.r.d: fixture official documentation")
    assert withheld.value.reason == "privacy"
    assert requests == [] and limiter.calls == 0
    query = "current public weather forecast"
    assert await service.search(query) == ()
    [request] = requests
    args = json.loads(request.content)
    assert args["q" if provider == "brave" else "query"] == query
    assert limiter.calls == 1


@pytest.mark.parametrize(
    "prior_private_question",
    [
        "our confidential project Oriole",
        "proyecto privado oriole para nuestras operaciones",
        "notre projet confidentiel: Oriole",
        "unser vertrauliches Projekt oriole",
    ],
)
def test_private_codenames_cannot_be_reused_as_one_word_in_a_public_query(
    prior_private_question: str,
) -> None:
    policy = WebQueryPrivacy()
    policy.remember_private_question(prior_private_question)
    denied = policy.assess("oriole pricing")
    assert denied is not None and denied.reason == "private_context"
