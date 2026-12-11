"""Auto-title derivation for untitled chat sessions (#379).

Pure-domain tests (zero mocks): the title a session gets from its first user
message is a deterministic truncation — whitespace collapsed, cut on a word
boundary, bounded well inside the ``chat_sessions.title`` column (200 chars).
"""

from __future__ import annotations

import pytest

from app.domain.session_title import AUTO_TITLE_MAX_CHARS, derive_session_title


def test_short_message_is_used_verbatim() -> None:
    assert derive_session_title("What is the 2024 standard deduction?") == (
        "What is the 2024 standard deduction?"
    )


def test_whitespace_and_newlines_collapse_to_single_spaces() -> None:
    assert derive_session_title("  Summarise\n\nthe   Q3\treport  ") == "Summarise the Q3 report"


def test_control_characters_are_dropped() -> None:
    assert derive_session_title("Hello\x00\x07 world​") == "Hello world"


@pytest.mark.parametrize("blank", ["", "   ", "\n\t \r\n", "\x00​"])
def test_blank_message_yields_no_title(blank: str) -> None:
    assert derive_session_title(blank) == ""


def test_long_message_is_cut_on_a_word_boundary_with_an_ellipsis() -> None:
    message = (
        "Compare the onboarding policy for contractors against the employee handbook "
        "and list every difference that affects equipment provisioning"
    )
    title = derive_session_title(message)
    assert len(title) <= AUTO_TITLE_MAX_CHARS
    assert title.endswith("…")
    stem = title.removesuffix("…")
    # A whole-word prefix of the normalised message — never a half word.
    assert message.startswith(stem)
    assert message[len(stem)] == " "
    assert not stem.endswith(" ")


def test_a_single_overlong_word_is_hard_cut() -> None:
    title = derive_session_title("x" * 500)
    assert len(title) == AUTO_TITLE_MAX_CHARS
    assert title == "x" * (AUTO_TITLE_MAX_CHARS - 1) + "…"


def test_exactly_max_chars_is_not_truncated() -> None:
    message = "a" * AUTO_TITLE_MAX_CHARS
    assert derive_session_title(message) == message


def test_bound_fits_the_title_column() -> None:
    # chat_sessions.title is String(200); the derived title must always fit.
    assert AUTO_TITLE_MAX_CHARS <= 200


def test_derivation_is_deterministic() -> None:
    message = "Draft a reply to the vendor about the late invoice " * 4
    assert derive_session_title(message) == derive_session_title(message)
