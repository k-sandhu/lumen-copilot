"""Deterministic auto-title for an untitled chat session (#379).

Pure — no I/O, no framework imports (backend/AGENTS.md: ``domain/`` is pure).

A session created without a title takes one from its first user message so the
history sidebar (and its title search) is not a wall of "Untitled chat". The
title is a plain truncation of that message: whitespace collapsed to single
spaces, control/format characters dropped, cut on a word boundary with a
trailing ellipsis when it would exceed :data:`AUTO_TITLE_MAX_CHARS`. Same input,
same title — no model call (an LLM-summarised title is a separate follow-up).

The title is derived from text the caller themselves typed into their own
session, so it discloses nothing they could not already read (INV-1/INV-2).
"""

from __future__ import annotations

import unicodedata

#: Upper bound on a derived title, ellipsis included. Well inside the
#: ``chat_sessions.title`` column (``String(200)``) and the API's 200-char rename
#: limit; the sidebar clips visually anyway, but title search sees all of it.
AUTO_TITLE_MAX_CHARS = 80

_ELLIPSIS = "…"
# Unicode categories removed outright: control (Cc), format (Cf — zero-width
# spaces, bidi overrides), private-use (Co), surrogates (Cs), unassigned (Cn).
_DROPPED_CATEGORIES = frozenset({"Cc", "Cf", "Co", "Cs", "Cn"})


def _normalise(content: str) -> str:
    chars: list[str] = []
    for ch in content:
        if ch.isspace():
            chars.append(" ")
        elif unicodedata.category(ch) not in _DROPPED_CATEGORIES:
            chars.append(ch)
    return " ".join("".join(chars).split())


def derive_session_title(content: str) -> str:
    """The auto-title for a session whose first user message is ``content``.

    Returns ``""`` when nothing printable remains (the session then stays
    untitled). Otherwise at most :data:`AUTO_TITLE_MAX_CHARS` characters: the
    whole normalised message if it fits, else its longest whole-word prefix plus
    ``…`` (a single over-long word is hard-cut).
    """
    text = _normalise(content)
    if len(text) <= AUTO_TITLE_MAX_CHARS:
        return text
    budget = AUTO_TITLE_MAX_CHARS - len(_ELLIPSIS)
    cut = text[:budget]
    if text[budget] != " ":
        boundary = cut.rfind(" ")
        if boundary > 0:
            cut = cut[:boundary]
    return cut.rstrip() + _ELLIPSIS
