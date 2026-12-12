"""Deterministic local admission policy for public web queries (spec 0040)."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from secrets import token_bytes
from typing import Literal

PrivacyReason = Literal[
    "sensitive_identifier",
    "private_context",
    "ambiguous_specificity",
    "invalid_text",
    "policy_unavailable",
    "refinement_limit",
]

_MAX_CHARACTERS = 400
_MAX_WORDS = 75
_MAX_PRIVATE_CHARACTERS = 128_000
_MAX_PRIVATE_FINGERPRINTS = 32_000
_MAX_REFINEMENTS = 2
_PERSONAL_CONTEXT = re.compile(
    r"\b(?:my|our|client|customer|internal|mio|mi|mis|nuestro|nuestra|nuestros|"
    r"nuestras|cliente|privado|privada|notre|nos|mon|mes|interne|unser|unsere|"
    r"mein|meine|vertraulich)\b|社内|我司|内部"
)

_CJK = r"\u3040-\u30ff\u3400-\u9fff"
_WORD = re.compile(rf"[{_CJK}]|[^\W_{_CJK}]+")
# These patterns are intentionally local. Check raw and compatibility-normalized
# forms before splitting into words, including disguised credential field labels.
_IDENTIFIER = re.compile(
    r"@|https?\s*:\s*/|www\.|\bsite\s*:|%[0-9a-f]{2}|"
    r"\b(?:[a-z0-9-]+\.)+[a-z]{2,24}\b|"
    r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b|"
    r"\b(?:\d{3}[- .]\d{2}[- .]\d{4}|\d{1,3}(?:\.\d{1,3}){3})\b|"
    r"(?:\d[ ()+.-]?){7,}\d|"
    r"\b(?:aki[a-z]|asia)[a-z0-9]{12,}\b|"
    r"\b(?:sk|ghp|github_pat|xoxb)[-_][a-z0-9_-]{10,}\b|"
    r"\beyj[a-z0-9_-]{8,}\.[a-z0-9_-]+\.[a-z0-9_-]+\b|"
    r"\b(?:p[\W_]*a[\W_]*s[\W_]*s[\W_]*w[\W_]*o[\W_]*r[\W_]*d|"
    r"a[\W_]*p[\W_]*i[\W_]*k[\W_]*e[\W_]*y|"
    r"(?:access|refresh|bearer|auth)[\W_]*token|ssn|sin|"
    r"(?:employee|member|patient|account|customer)[\W_]*(?:id|number)|"
    r"(?:identifiant|numero) de (?:securite sociale|dossier)|contrasena|passwort)\s*[:=]|"
    r"\b\d{1,6}\s+[\w -]{2,35}\s+(?:st|street|road|rd|avenue|ave|lane|rue)\b",
    re.IGNORECASE,
)
_PRIVATE_MARKER = re.compile(
    r"\b(?:confidential|internal only|employee record|medical record|client matter|"
    r"customer account|incident ticket|code name|private key|secret key|bearer token|"
    r"personal address|social security|company secrets|document interne|"
    r"expediente interno|numero de identificacion|confidencial|"
    r"vertraulich|personalausweis|mitarbeiterakte)\b|機密|社内限定|身份证|内部资料"
)
_QUOTED = re.compile(r'["“”«»„「」『』]')
_PUBLIC_WORDS = frozenset(
    """
    government regulation regulations legislation laws documentation docs
    standard standards news history weather forecast forecasted release releases
    scientific science research study studies encyclopedia tutorial guide statistics
    python javascript programming climate recipes translation quarterly results
    downloads package library libraries software flights currency elections wikipedia
    pricing price reference population geography cuisine sports distance temperature reports
    gobierno regulacion normativa documentacion noticias historia clima
    meteorologia guia estadisticas tutorial investigacion publicada
    gouvernement reglement legislation documentation
    nouvelles actualites histoire meteo recherche tutoriel statistiques
    gesetz gesetze regierung dokumentation wetter nachrichten
    geschichte statistik anleitung forschung
    """.split()
)
_PUBLIC_CJK = ("天气", "法规", "天气预报", "ニュース", "天気", "歴史", "研究", "ドキュメント")
_TITLE_CASE_PAIR = re.compile(r"\b[A-ZÀ-ÖØ-Þ][^\W\d_]+[ -][A-ZÀ-ÖØ-Þ][^\W\d_]+\b")
_CODE_NAME = re.compile(
    r"\b(?:project|initiative|operation|proyecto|projet|projekt)[\s:_-]+"
    r"(?:(?:private|internal|confidential|privad[oa]|intern[eo]|confidentiel|"
    r"vertraulich|secreto)[\s:_-]+)?([a-z][a-z0-9_-]{2,47})\b"
)
_GENERIC_CODE_SUFFIX = frozenset(
    """
    management planning plan scope template templates documentation requirements tracking
    reporting timeline cost accounting governance results priorities methodology process
    politique gestion gestionnaire planification projektmanagement administration
    administracion informacion planificacion publicaciones estatisticas
    """.split()
)
_PRIVATE_AFFAIR = re.compile(
    r"\b(?:medical leave|sick leave|medical condition|medical diagnosis|pregnancy leave|"
    r"employee discipline|disciplinary record|personnel complaint|baja medica|"
    r"licencia medica|diagnostico medico|conge maladie|dossier medical|arret maladie|"
    r"krankschreibung|medizinische diagnose|krankheitsurlaub)\b"
)
_GENERAL_AFFAIR_WORDS = frozenset(
    """
    about access acts application apply benefits definitions employees employers
    eligibility federal for general governmental guidelines how in labor labour
    legal of on official policies policy public requirements rights rules state the to
    what when work workers disposiciones derechos requisitos para del los aux
    quelles conditions dus lors droits conge duration days minimum
    """.split()
)

_SCOPING_DETAIL = re.compile(
    r"\b(?:\d{1,2}[./-]\d{1,2}|(?:19|20)\d{2}|" r"(?:in|at|near|from|chez|cerca de|bei)\s+\w+)\b",
    re.IGNORECASE,
)
_ALLOWED_LETTERS = ("LATIN ", "CJK ", "HIRAGANA ", "KATAKANA ")


@dataclass(frozen=True, slots=True)
class PrivacyDenial:
    reason: PrivacyReason
    retry: bool

    @property
    def code(self) -> str:
        if self.reason == "policy_unavailable":
            return "web_search_privacy_unavailable"
        if self.retry:
            return "web_search_privacy_refine"
        return "web_search_privacy_exhausted"

    @property
    def instruction(self) -> str:
        if self.retry:
            return (
                "Web search withheld this query. Use a general public topic or source. "
                "Remove identifying details, quotations and private context."
            )
        return "Web search is unavailable for this answer. Continue with the permitted sources."


def _fold(text: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFKD", text.casefold()) if not unicodedata.combining(c)
    )


def _words(text: str) -> list[str]:
    return _WORD.findall(_fold(text))


def _code_names(normalized: str) -> Iterator[str]:
    for match in _CODE_NAME.finditer(normalized):
        name = match.group(1)
        if name not in _GENERIC_CODE_SUFFIX:
            yield name


def _identifying_affair(normalized: str) -> bool:
    if not _PRIVATE_AFFAIR.search(normalized):
        return False
    surrounding_words = _WORD.findall(_PRIVATE_AFFAIR.sub(" ", normalized))
    return any(
        word not in _PUBLIC_WORDS and word not in _GENERAL_AFFAIR_WORDS
        for word in surrounding_words
    )


def assess_public_query(query: str) -> PrivacyReason | None:
    """Check process-local public signals for exactly the text eligible to leave."""
    if not query.strip() or len(query) > _MAX_CHARACTERS:
        return "invalid_text"
    if any(unicodedata.category(char).startswith("C") for char in query):
        return "invalid_text"
    if any(
        char.isalpha() and not unicodedata.name(char, "").startswith(_ALLOWED_LETTERS)
        for char in query
    ):
        return "ambiguous_specificity"
    normalized = _fold(query)
    if _IDENTIFIER.search(normalized):
        return "sensitive_identifier"
    if (
        _PRIVATE_MARKER.search(normalized)
        or _QUOTED.search(query)
        or next(_code_names(normalized), None) is not None
        or _identifying_affair(normalized)
    ):
        return "private_context"
    words = _WORD.findall(normalized)
    if not words or len(words) > _MAX_WORDS:
        return "invalid_text"
    if _TITLE_CASE_PAIR.search(query) and _SCOPING_DETAIL.search(query):
        return "ambiguous_specificity"
    if not (_PUBLIC_WORDS.intersection(words) or any(term in normalized for term in _PUBLIC_CJK)):
        return "ambiguous_specificity"
    return None


def _windows(words: list[str], size: int) -> Iterator[str]:
    for start in range(len(words) - size + 1):
        yield " ".join(words[start : start + size])


def _private_fragments(text: str, *, name: bool) -> Iterator[str]:
    stem = re.sub(r"\.[a-z0-9]{2,5}$", "", text, flags=re.I) if name else text
    words = _words(stem)
    if name and len(words) == 1 and len(words[0]) >= 3 and words[0] not in _PUBLIC_WORDS:
        yield words[0]
    for size in (2, 3) if name else (3,):
        yield from _windows(words, size)
    yield from _code_names(_fold(text))
    for match in _TITLE_CASE_PAIR.finditer(text):
        yield from _windows(_words(match.group()), 2)


class WebQueryPrivacy:
    """Transient private-context fingerprints and one answer's refinement budget."""

    def __init__(self) -> None:
        self._key = token_bytes(16)
        self._fingerprints: set[bytes] = set()
        self._private_length = 0
        self._refinements = 0
        self._closed = False
        self._available = True

    def _fingerprint(self, text: str) -> bytes:
        return hashlib.blake2s(text.encode(), key=self._key, digest_size=16).digest()

    def remember(self, text: str, *, name: bool = False) -> None:
        """Record what the agent saw without retaining new copies of the source text."""
        if not self._available or not text:
            return
        self._private_length += len(text)
        if self._private_length > _MAX_PRIVATE_CHARACTERS:
            self._available = False
            return
        try:
            for part in _private_fragments(text, name=name):
                if len(self._fingerprints) >= _MAX_PRIVATE_FINGERPRINTS:
                    self._available = False
                    return
                self._fingerprints.add(self._fingerprint(part))
        except Exception:  # noqa: BLE001 — incomplete evidence must deny dispatch
            self._available = False

    def remember_private_question(self, question: str) -> None:
        if len(question) > _MAX_PRIVATE_CHARACTERS:
            self._available = False
            return
        normalized = _fold(question)
        if (
            _PERSONAL_CONTEXT.search(normalized)
            or _PRIVATE_MARKER.search(normalized)
            or _identifying_affair(normalized)
            or next(_code_names(normalized), None) is not None
        ):
            self.remember(question)

    def assess(self, query: str) -> PrivacyDenial | None:
        if not self._available:
            return PrivacyDenial("policy_unavailable", retry=False)
        if self._closed:
            return PrivacyDenial("refinement_limit", retry=False)
        try:
            reason = assess_public_query(query)
            if reason is None:
                words = _words(query)
                if any(
                    self._fingerprint(part) in self._fingerprints
                    for size in (1, 2, 3)
                    for part in _windows(words, size)
                ):
                    reason = "private_context"
        except Exception:  # noqa: BLE001 — an unavailable check must deny without content
            self._available = False
            return PrivacyDenial("policy_unavailable", retry=False)
        if reason is None:
            return None
        if self._refinements >= _MAX_REFINEMENTS:
            self._closed = True
            return PrivacyDenial("refinement_limit", retry=False)
        self._refinements += 1
        return PrivacyDenial(reason, retry=True)
