"""Pure domain types, signature verification, and reply formatters for Slack & Teams bots (#1132).

Pure module (ADR-0004): zero I/O, zero FastAPI/SQLAlchemy/jwt imports.
Owns:
* Slack HMAC-SHA256 webhook signature & 5-minute replay-window verification;
* Mention stripping and thread-summary intent detection;
* Slack Block Kit and Microsoft Teams Adaptive Card cited reply builders with
  ephemeral vs. public visibility rules (spec 0054 / AC-2).
"""

from __future__ import annotations

import hashlib
import hmac
import re
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any
from uuid import UUID


class BotPlatform(str, Enum):
    """Supported enterprise chat bot surfaces."""

    SLACK = "slack"
    TEAMS = "teams"


class BotConversationScope(str, Enum):
    """Whether the interaction is a 1:1 DM or a multi-user shared channel."""

    DIRECT_MESSAGE = "dm"
    SHARED_CHANNEL = "channel"


class BotIntent(str, Enum):
    """Classified user intent for a bot interaction."""

    QA = "qa"
    THREAD_SUMMARY = "thread_summary"


class BotReplyVisibility(str, Enum):
    """Audience visibility of a formatted bot reply (AC-2)."""

    PUBLIC = "public"
    EPHEMERAL = "ephemeral"


class BotSignatureError(ValueError):
    """Raised when an inbound webhook signature or timestamp fails verification."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True, slots=True)
class BotThreadMessage:
    """One normalized message in a Slack or Teams thread transcript."""

    author: str
    text: str
    timestamp: str | None = None


@dataclass(frozen=True, slots=True)
class BotCitation:
    """One verified, permission-checked citation backing a bot reply (INV-3)."""

    index: int
    document_id: UUID
    chunk_id: UUID
    document_name: str
    snippet: str
    url: str
    char_start: int | None = None
    char_end: int | None = None


@dataclass(frozen=True, slots=True)
class BotAnswer:
    """Normalized answer produced by BotService before platform formatting."""

    text: str
    citations: tuple[BotCitation, ...]
    visibility: BotReplyVisibility
    intent: BotIntent
    private_sources_withheld: bool = False
    answer_found: bool = True


@dataclass(frozen=True, slots=True)
class BotPolicyStatus:
    """Effective per-tenant enablement state for one bot platform."""

    platform: BotPlatform
    deployment_enabled: bool
    tenant_enabled: bool
    effective_enabled: bool
    is_default: bool


# --- Slack signature verification (HMAC-SHA256 + replay window) -------------

DEFAULT_SLACK_REPLAY_WINDOW_SECONDS = 300
_SLACK_SIG_VERSION = "v0"


def compute_slack_signature(
    *,
    signing_secret: str,
    timestamp: str | int,
    raw_body: bytes,
) -> str:
    """Compute Slack's ``v0=<hex>`` HMAC-SHA256 signature over ``v0:{ts}:{body}``."""
    base = f"{_SLACK_SIG_VERSION}:{timestamp}:".encode() + raw_body
    digest = hmac.new(signing_secret.encode("utf-8"), base, hashlib.sha256).hexdigest()
    return f"{_SLACK_SIG_VERSION}={digest}"


def verify_slack_signature(
    *,
    signing_secret: str,
    timestamp_header: str | None,
    signature_header: str | None,
    raw_body: bytes,
    now_epoch: float | None = None,
    replay_window_seconds: int = DEFAULT_SLACK_REPLAY_WINDOW_SECONDS,
) -> None:
    """Verify a Slack Events API / Slash Command webhook signature fail-closed.

    Raises:
        BotSignatureError: if the signing secret is unconfigured, headers are
            missing/malformed, the timestamp falls outside ``replay_window_seconds``,
            or the HMAC-SHA256 digest does not match in constant time.
    """
    if not signing_secret or not signing_secret.strip():
        raise BotSignatureError("slack_signing_secret_not_configured")
    if not timestamp_header or not timestamp_header.strip():
        raise BotSignatureError("missing_slack_timestamp")
    if not signature_header or not signature_header.strip():
        raise BotSignatureError("missing_slack_signature")

    ts_raw = timestamp_header.strip()
    try:
        ts_val = int(ts_raw)
    except ValueError as exc:
        raise BotSignatureError("invalid_slack_timestamp") from exc

    now_val = time.time() if now_epoch is None else now_epoch
    if abs(now_val - ts_val) > replay_window_seconds:
        raise BotSignatureError("slack_timestamp_expired")

    sig_clean = signature_header.strip()
    if not sig_clean.startswith(f"{_SLACK_SIG_VERSION}="):
        raise BotSignatureError("invalid_slack_signature_version")

    expected = compute_slack_signature(
        signing_secret=signing_secret,
        timestamp=ts_raw,
        raw_body=raw_body,
    )
    if not hmac.compare_digest(expected, sig_clean):
        raise BotSignatureError("slack_signature_mismatch")


# --- Mention normalization & intent classification --------------------------

_SLACK_MENTION_RE = re.compile(r"<@[UWBA][A-Z0-9]+(?:\|[^>]+)?>", re.IGNORECASE)
_TEAMS_MENTION_RE = re.compile(r"<at\b[^>]*>.*?</at>", re.IGNORECASE | re.DOTALL)
_LEADING_BOT_TAG_RE = re.compile(r"^(?:@lumen(?:\s+copilot)?|/lumen)\b[:,\-\s]*", re.IGNORECASE)
_WS_COLLAPSE_RE = re.compile(r"\s+")

_THREAD_SUMMARY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsummariz(?:e|ing)\s+(?:this\s+|the\s+)?thread\b", re.IGNORECASE),
    re.compile(r"\bthread\s+summary\b", re.IGNORECASE),
    re.compile(r"\bsummary\s+of\s+(?:this\s+|the\s+)?thread\b", re.IGNORECASE),
    re.compile(r"\brecap\s+(?:this\s+|the\s+)?thread\b", re.IGNORECASE),
    re.compile(r"\btl;?\s*dr\b", re.IGNORECASE),
    re.compile(r"^summarize(?:\s+this)?\s*[.!?]*$", re.IGNORECASE),
)


def strip_bot_mention(text: str) -> str:
    """Remove Slack ``<@U...>``, Teams ``<at>...</at>``, and leading ``@lumen`` markers."""
    cleaned = _SLACK_MENTION_RE.sub(" ", text)
    cleaned = _TEAMS_MENTION_RE.sub(" ", cleaned)
    cleaned = _WS_COLLAPSE_RE.sub(" ", cleaned).strip()
    cleaned = _LEADING_BOT_TAG_RE.sub("", cleaned).strip()
    return cleaned


def classify_bot_intent(cleaned_text: str, *, has_thread_context: bool = False) -> BotIntent:
    """Detect whether the user is asking for a thread summary or corpus Q&A."""
    if not cleaned_text:
        return BotIntent.THREAD_SUMMARY if has_thread_context else BotIntent.QA
    for pattern in _THREAD_SUMMARY_PATTERNS:
        if pattern.search(cleaned_text):
            return BotIntent.THREAD_SUMMARY
    return BotIntent.QA


def parse_bot_platform(raw: str) -> BotPlatform | None:
    """Normalize a route platform slug to :class:`BotPlatform`, or ``None``."""
    try:
        return BotPlatform(raw.strip().lower())
    except ValueError:
        return None


# --- Slack Block Kit & Teams Adaptive Card formatters -----------------------

_SLACK_SNIPPET_LIMIT = 140
_TEAMS_SNIPPET_LIMIT = 180


def _escape_slack_mrkdwn(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _truncate(text: str, limit: int) -> str:
    compact = _WS_COLLAPSE_RE.sub(" ", text).strip()
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1].rstrip() + "…"


def format_slack_block_kit_reply(
    answer: BotAnswer,
    *,
    thread_ts: str | None = None,
) -> dict[str, Any]:
    """Build a Slack Block Kit reply payload with cited Lumen deep links."""
    response_type = (
        "ephemeral" if answer.visibility == BotReplyVisibility.EPHEMERAL else "in_channel"
    )
    blocks: list[dict[str, Any]] = []

    if answer.intent == BotIntent.THREAD_SUMMARY:
        blocks.append(
            {
                "type": "header",
                "text": {"type": "plain_text", "text": "Thread Summary", "emoji": True},
            }
        )

    blocks.append(
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": answer.text,
            },
        }
    )

    if answer.citations:
        citation_lines = [
            f"<{c.url}|[{c.index}] {_escape_slack_mrkdwn(c.document_name)}> — "
            f"{_escape_slack_mrkdwn(_truncate(c.snippet, _SLACK_SNIPPET_LIMIT))}"
            for c in answer.citations
        ]
        blocks.append({"type": "divider"})
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "*Sources*\n" + "\n".join(citation_lines),
                },
            }
        )

    context_elements: list[dict[str, str]] = []
    if answer.visibility == BotReplyVisibility.EPHEMERAL:
        context_elements.append(
            {
                "type": "mrkdwn",
                "text": (
                    ":lock: *Visible only to you* — includes private or restricted "
                    "sources that cannot be posted publicly in this channel."
                ),
            }
        )
    elif answer.private_sources_withheld:
        context_elements.append(
            {
                "type": "mrkdwn",
                "text": (
                    ":lock: Some private sources were withheld for channel safety. "
                    "DM @lumen for a private cited answer."
                ),
            }
        )
    else:
        context_elements.append(
            {
                "type": "mrkdwn",
                "text": "Grounded by *Lumen Copilot* · Permissioned & audited",
            }
        )

    blocks.append({"type": "context", "elements": context_elements})

    payload: dict[str, Any] = {
        "response_type": response_type,
        "text": answer.text,
        "blocks": blocks,
        "citations": [
            {
                "index": c.index,
                "document_id": str(c.document_id),
                "chunk_id": str(c.chunk_id),
                "document_name": c.document_name,
                "url": c.url,
            }
            for c in answer.citations
        ],
    }
    if thread_ts:
        payload["thread_ts"] = thread_ts
    return payload


def format_teams_adaptive_card_reply(
    answer: BotAnswer,
    *,
    reply_to_id: str | None = None,
) -> dict[str, Any]:
    """Build a Bot Framework Activity carrying a cited Adaptive Card v1.5."""
    heading = (
        "Lumen Copilot — Thread Summary"
        if answer.intent == BotIntent.THREAD_SUMMARY
        else "Lumen Copilot"
    )
    body: list[dict[str, Any]] = [
        {
            "type": "TextBlock",
            "text": heading,
            "weight": "Bolder",
            "size": "Medium",
            "wrap": True,
        },
        {
            "type": "TextBlock",
            "text": answer.text,
            "wrap": True,
            "spacing": "Small",
        },
    ]

    actions: list[dict[str, Any]] = []
    if answer.citations:
        facts = [
            {
                "title": f"[{c.index}] {c.document_name}",
                "value": _truncate(c.snippet, _TEAMS_SNIPPET_LIMIT),
            }
            for c in answer.citations
        ]
        body.append(
            {
                "type": "TextBlock",
                "text": "Sources",
                "weight": "Bolder",
                "spacing": "Medium",
                "separator": True,
            }
        )
        body.append({"type": "FactSet", "facts": facts})
        for c in answer.citations[:5]:
            actions.append(
                {
                    "type": "Action.OpenUrl",
                    "title": f"[{c.index}] {c.document_name[:40]}",
                    "url": c.url,
                }
            )

    if answer.private_sources_withheld:
        body.append(
            {
                "type": "TextBlock",
                "text": (
                    "Private sources were withheld to protect channel audience permissions. "
                    "Message Lumen Copilot directly in a 1:1 chat for a private cited answer."
                ),
                "isSubtle": True,
                "size": "Small",
                "wrap": True,
                "spacing": "Medium",
            }
        )
    else:
        body.append(
            {
                "type": "TextBlock",
                "text": "Grounded by Lumen Copilot · Permissioned & audited",
                "isSubtle": True,
                "size": "Small",
                "wrap": True,
                "spacing": "Medium",
            }
        )

    card: dict[str, Any] = {
        "type": "AdaptiveCard",
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "version": "1.5",
        "body": body,
    }
    if actions:
        card["actions"] = actions

    activity: dict[str, Any] = {
        "type": "message",
        "text": answer.text,
        "attachments": [
            {
                "contentType": "application/vnd.microsoft.card.adaptive",
                "content": card,
            }
        ],
        "channelData": {
            "visibility": answer.visibility.value,
            "privateSourcesWithheld": answer.private_sources_withheld,
        },
        "citations": [
            {
                "index": c.index,
                "document_id": str(c.document_id),
                "chunk_id": str(c.chunk_id),
                "document_name": c.document_name,
                "url": c.url,
            }
            for c in answer.citations
        ],
    }
    if reply_to_id:
        activity["replyToId"] = reply_to_id
    return activity


__all__ = [
    "DEFAULT_SLACK_REPLAY_WINDOW_SECONDS",
    "BotAnswer",
    "BotCitation",
    "BotConversationScope",
    "BotIntent",
    "BotPlatform",
    "BotPolicyStatus",
    "BotReplyVisibility",
    "BotSignatureError",
    "BotThreadMessage",
    "classify_bot_intent",
    "compute_slack_signature",
    "format_slack_block_kit_reply",
    "format_teams_adaptive_card_reply",
    "parse_bot_platform",
    "strip_bot_mention",
    "verify_slack_signature",
]
