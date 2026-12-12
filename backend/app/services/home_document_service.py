"""Home document feed orchestration and principal-bound keyset pagination."""

from __future__ import annotations

import base64
import binascii
import hmac
import struct
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.principal import Principal
from app.core.errors import ValidationError
from app.db.repositories import GroupRepository
from app.domain.audit import AuditAction, AuditActor
from app.domain.entities import AuditOutcome
from app.retrieval.permissions import AllowSet
from app.retrieval.queries import HomeDocumentRow, list_home_documents
from app.services.audit import AuditSink

HomeFeed = Literal["uploads", "additions"]

_CURSOR_PAYLOAD = struct.Struct(">Bq16s")
_CURSOR_VERSION = 1
_SIGNATURE_BYTES = 32
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)


@dataclass(frozen=True, slots=True)
class HomeDocumentPage:
    items: list[HomeDocumentRow]
    next_cursor: str | None


def _base64_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


class HomeDocumentService:
    def __init__(
        self,
        session: AsyncSession,
        *,
        principal: Principal,
        audit: AuditSink,
        cursor_secret: str,
        request_id: str,
        source_ip: str,
    ) -> None:
        self._session = session
        self._principal = principal
        self._groups = GroupRepository(session, principal.tenant_id)
        self._audit = audit
        self._cursor_key = hmac.digest(
            cursor_secret.encode(), b"lumen/home/document-feed/cursor", "sha256"
        )
        self._request_id = request_id
        self._source_ip = source_ip

    async def list_page(
        self,
        *,
        feed: HomeFeed,
        cursor: str | None,
        limit: int,
    ) -> HomeDocumentPage:
        boundary = self._decode_cursor(cursor, feed) if cursor is not None else None
        group_ids, external_group_ids = await self._groups.user_group_principals(
            self._principal.user_id
        )
        rows = await list_home_documents(
            self._session,
            allow_set=AllowSet.for_principal(
                self._principal,
                group_ids=group_ids,
                external_group_ids=external_group_ids,
            ),
            uploads=feed == "uploads",
            before=boundary,
            limit=limit + 1,
        )
        items = rows[:limit]
        next_cursor = self._encode_cursor(items[-1], feed) if len(rows) > limit else None
        await self._audit.emit(
            action=AuditAction.RETRIEVAL_QUERY,
            actor=AuditActor.user(self._principal.user_id),
            resource_type="home_document_feed",
            resource_id=feed,
            outcome=AuditOutcome.ALLOWED,
            request_id=self._request_id,
            source_ip=self._source_ip,
            metadata={"feed": feed, "result_count": len(items)},
        )
        return HomeDocumentPage(items, next_cursor)

    def _signature(self, payload: bytes, feed: HomeFeed) -> bytes:
        binding = self._principal.tenant_id.bytes + self._principal.user_id.bytes + feed.encode()
        return hmac.digest(self._cursor_key, payload + binding, "sha256")

    def _encode_cursor(self, row: HomeDocumentRow, feed: HomeFeed) -> str:
        elapsed = (row.created_at - _EPOCH) // _MICROSECOND
        payload = _CURSOR_PAYLOAD.pack(_CURSOR_VERSION, elapsed, row.id.bytes)
        return _base64_encode(payload + self._signature(payload, feed))

    def _decode_cursor(self, token: str, feed: HomeFeed) -> tuple[datetime, UUID]:
        try:
            value = base64.b64decode(token + "=" * (-len(token) % 4), altchars=b"-_", validate=True)
            if (
                len(value) == _CURSOR_PAYLOAD.size + _SIGNATURE_BYTES
                and _base64_encode(value) == token
            ):
                payload, signature = value[:-_SIGNATURE_BYTES], value[-_SIGNATURE_BYTES:]
                if hmac.compare_digest(signature, self._signature(payload, feed)):
                    version, elapsed, document_id = _CURSOR_PAYLOAD.unpack(payload)
                    if version == _CURSOR_VERSION:
                        return _EPOCH + elapsed * _MICROSECOND, UUID(bytes=document_id)
        except (ValueError, binascii.Error, OverflowError):
            pass
        raise ValidationError("Invalid continuation cursor.", code="invalid_cursor")
