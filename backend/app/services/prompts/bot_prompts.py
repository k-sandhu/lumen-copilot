"""Versioned prompts for Slack & Microsoft Teams bot Q&A and thread summaries (#1132).

Prompts live as versioned source under ``app/services/prompts/`` (backend/AGENTS.md)
so grounding rules are reviewable, testable, and never duplicated inline.
"""

from __future__ import annotations

from collections.abc import Sequence

from app.domain.bots import BotThreadMessage
from app.domain.llm import ChatMessage, Role
from app.domain.retrieval import RetrievedPassage

BOT_QA_PROMPT_VERSION = "bot-qa-v1"
BOT_THREAD_SUMMARY_PROMPT_VERSION = "bot-thread-summary-v1"

BOT_NO_SOURCES_FALLBACK = "I couldn't find an answer in the sources you have permission to access."
BOT_PRIVATE_CHANNEL_REDIRECT = (
    "I found matching private documents you can access, but I cannot cite or summarize "
    "private documents in a shared channel. Please message me directly (DM) for a "
    "private cited answer."
)
BOT_EMPTY_THREAD_FALLBACK = "There are no thread messages available to summarize."

_MAX_PASSAGE_CHARS = 800
_MAX_THREAD_MESSAGE_CHARS = 1000
_MAX_THREAD_MESSAGES = 50


def build_bot_qa_messages(
    *,
    question: str,
    passages: Sequence[RetrievedPassage],
    thread_messages: Sequence[BotThreadMessage] = (),
) -> list[ChatMessage]:
    """Build grounded Q&A messages referencing ONLY permitted, audience-checked passages."""
    sources_block = "\n\n".join(
        f"[{idx}] {p.document_name}: {p.text[:_MAX_PASSAGE_CHARS]}"
        for idx, p in enumerate(passages, start=1)
    )
    thread_section = ""
    if thread_messages:
        rendered_thread = "\n".join(
            f"- {m.author}: {m.text[:_MAX_THREAD_MESSAGE_CHARS]}"
            for m in thread_messages[:_MAX_THREAD_MESSAGES]
        )
        thread_section = f"\n\nThread context:\n{rendered_thread}"

    system = (
        "You are Lumen Copilot answering inside an enterprise chat workspace. "
        "Answer the user's question concisely using ONLY the numbered source passages "
        "below (and the provided thread context if relevant). Cite sources inline using "
        "bracket numbers like [1], [2]. Do not invent facts, links, or document names. "
        f"If the sources do not answer the question, reply exactly: {BOT_NO_SOURCES_FALLBACK}"
        f"\n\nSources:\n{sources_block}{thread_section}"
    )
    return [
        ChatMessage(role=Role.SYSTEM, content=system),
        ChatMessage(role=Role.USER, content=question),
    ]


def build_bot_thread_summary_messages(
    *,
    instruction: str,
    thread_messages: Sequence[BotThreadMessage],
) -> list[ChatMessage]:
    """Build a concise, grounded thread-summary prompt over the thread transcript."""
    rendered_thread = "\n".join(
        f"[{idx}] {m.author}: {m.text[:_MAX_THREAD_MESSAGE_CHARS]}"
        for idx, m in enumerate(thread_messages[:_MAX_THREAD_MESSAGES], start=1)
    )
    system = (
        "You are Lumen Copilot summarizing a chat thread. Produce a concise, factual "
        "summary covering key points, decisions, and action items using ONLY the thread "
        "messages below. Do not invent participants, decisions, or external facts.\n\n"
        f"Thread transcript:\n{rendered_thread}"
    )
    user_prompt = instruction.strip() or "Summarize this thread."
    return [
        ChatMessage(role=Role.SYSTEM, content=system),
        ChatMessage(role=Role.USER, content=user_prompt),
    ]


__all__ = [
    "BOT_EMPTY_THREAD_FALLBACK",
    "BOT_NO_SOURCES_FALLBACK",
    "BOT_PRIVATE_CHANNEL_REDIRECT",
    "BOT_QA_PROMPT_VERSION",
    "BOT_THREAD_SUMMARY_PROMPT_VERSION",
    "build_bot_qa_messages",
    "build_bot_thread_summary_messages",
]
