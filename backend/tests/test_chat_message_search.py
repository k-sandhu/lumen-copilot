# ruff: noqa: F811
"""Personal conversation message search (#977): own-only, paginated, audited."""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.repositories import AuditEventRepository, ChatSessionRepository, MessageRepository
from app.domain.entities import MessageRole
from tests.test_chat_api import (  # noqa: F401  (fixtures reused)
    _auth,
    _login,
    _Seeded,
    app,
    backplane,
    client,
    seeded,
    sessionmaker,
)

URL = "/api/v1/chat/messages/search"


async def _seed(
    sm: async_sessionmaker[AsyncSession],
    tenant: uuid.UUID,
    owner: uuid.UUID,
    title: str,
    texts: list[str],
) -> tuple[uuid.UUID, list[uuid.UUID]]:
    async with sm() as s:
        chat = await ChatSessionRepository(s, tenant).create(owner_id=owner, model="m", title=title)
        repo = MessageRepository(s, tenant)
        ids = []
        for i, t in enumerate(texts):
            role = MessageRole.USER if i % 2 == 0 else MessageRole.ASSISTANT
            ids.append((await repo.add(session_id=chat.id, role=role, content=t)).id)
        await s.commit()
        return chat.id, ids


async def test_finds_own_message_with_bounded_snippet(
    client: AsyncClient, seeded: _Seeded, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    long = "x" * 300 + " Quarterly Budget " + "y" * 300
    sid, ids = await _seed(sessionmaker, seeded.tenant_a, seeded.alice_id, "Old chat", [long])
    tok = await _login(client, seeded.alice_email)
    r = await client.get(URL, params={"q": "quarterly budget"}, headers=_auth(tok))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] == 1 and body["has_more"] is False
    hit = body["items"][0]
    assert hit["session_id"] == str(sid) and hit["message_id"] == str(ids[0])
    assert hit["session_title"] == "Old chat" and hit["role"] == "user"
    assert len(hit["snippet"]) < 250
    assert hit["snippet"][hit["match_start"] : hit["match_end"]] == "Quarterly Budget"


async def test_pagination(
    client: AsyncClient, seeded: _Seeded, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    await _seed(
        sessionmaker, seeded.tenant_a, seeded.alice_id, "t", [f"needle {i}" for i in range(5)]
    )
    tok = await _login(client, seeded.alice_email)
    p1 = (await client.get(URL, params={"q": "needle", "limit": 2}, headers=_auth(tok))).json()
    p3 = (
        await client.get(URL, params={"q": "needle", "limit": 2, "offset": 4}, headers=_auth(tok))
    ).json()
    assert p1["total"] == 5 and len(p1["items"]) == 2 and p1["has_more"] is True
    assert len(p3["items"]) == 1 and p3["has_more"] is False


async def test_wildcards_are_literal(
    client: AsyncClient, seeded: _Seeded, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    await _seed(sessionmaker, seeded.tenant_a, seeded.alice_id, "t", ["plain text"])
    tok = await _login(client, seeded.alice_email)
    r = await client.get(URL, params={"q": "%"}, headers=_auth(tok))
    assert r.json()["total"] == 0


async def test_other_user_same_tenant_gets_zero_hits(
    client: AsyncClient, seeded: _Seeded, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    await _seed(sessionmaker, seeded.tenant_a, seeded.bob_id, "bob", ["secret-merger-plan"])
    tok = await _login(client, seeded.alice_email)
    r = await client.get(URL, params={"q": "secret-merger"}, headers=_auth(tok))
    assert r.status_code == 200
    assert r.json() == {"items": [], "total": 0, "has_more": False}


async def test_cross_tenant_gets_zero_hits(
    client: AsyncClient, seeded: _Seeded, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    await _seed(sessionmaker, seeded.tenant_b, seeded.carol_id, "carol", ["globex-roadmap"])
    tok = await _login(client, seeded.alice_email)
    r = await client.get(URL, params={"q": "globex-roadmap"}, headers=_auth(tok))
    assert r.json()["total"] == 0


async def test_deleted_session_messages_not_returned(
    client: AsyncClient, seeded: _Seeded, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    sid, _ = await _seed(sessionmaker, seeded.tenant_a, seeded.alice_id, "t", ["ephemeral-note"])
    tok = await _login(client, seeded.alice_email)
    assert (
        await client.delete(f"/api/v1/chat/sessions/{sid}", headers=_auth(tok))
    ).status_code == 204
    r = await client.get(URL, params={"q": "ephemeral-note"}, headers=_auth(tok))
    assert r.json()["total"] == 0


async def test_unauthenticated_is_401(client: AsyncClient) -> None:
    assert (await client.get(URL, params={"q": "x"})).status_code == 401


@pytest.mark.parametrize(
    "params", [{}, {"q": ""}, {"q": "   "}, {"q": "a", "limit": 0}, {"q": "a", "limit": 999}]
)
async def test_invalid_query_is_422(
    client: AsyncClient, seeded: _Seeded, params: dict[str, object]
) -> None:
    tok = await _login(client, seeded.alice_email)
    r = await client.get(URL, params=params, headers=_auth(tok))
    assert r.status_code == 422


async def test_search_is_audited_with_hash_only(
    client: AsyncClient,
    seeded: _Seeded,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    await _seed(sessionmaker, seeded.tenant_a, seeded.alice_id, "t", ["private-phrase here"])
    tok = await _login(client, seeded.alice_email)
    r = await client.get(URL, params={"q": "private-phrase"}, headers=_auth(tok))
    assert r.status_code == 200
    async with sessionmaker() as db:
        events = await AuditEventRepository(db, seeded.tenant_a).list_recent(limit=50)
    logs = [e for e in events if e.resource_type == "chat_message_search"]
    assert len(logs) == 1
    ev = logs[0]
    assert ev.action == "retrieval.query" and ev.actor_id == seeded.alice_id
    assert ev.metadata["hit_count"] == 1
    assert "private-phrase" not in repr(ev)
