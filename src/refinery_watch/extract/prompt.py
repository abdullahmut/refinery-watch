"""The extraction prompt and the one request built from a document and its candidates."""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from importlib import resources
from typing import Final

from refinery_watch.extract.matching import RefineryRef
from refinery_watch.extract.reference import SourceRef
from refinery_watch.extract.schema import ExtractionOutput
from refinery_watch.llm.client import LlmRequest
from refinery_watch.llm.pricing import EXTRACT_EFFORT, EXTRACT_MAX_TOKENS, EXTRACT_MODEL

PROMPT_VERSION: Final = "extract_v1"
NEWLINE: Final = chr(10)
_GAP: Final = r"[\s\u00ad\u200b-\u200f\u2060-\u2064\ufeff]*"
_ARTICLE_TAG: Final = re.compile(f"<{_GAP}/?{_GAP}article", re.IGNORECASE)
BODY_MAX_CHARS: Final = 30_000


@dataclass(frozen=True, slots=True)
class DocumentText:
    raw_document_id: int
    source: SourceRef
    headline: str
    body: str
    publication_date: date
    body_truncated: bool


def document_text(
    raw_document_id: int, source: SourceRef, headline: str, body: str, publication_date: date
) -> DocumentText:
    """Cuts the body at BODY_MAX_CHARS and says whether it did."""
    return DocumentText(
        raw_document_id=raw_document_id,
        source=source,
        headline=headline,
        body=body[:BODY_MAX_CHARS],
        publication_date=publication_date,
        body_truncated=len(body) > BODY_MAX_CHARS,
    )


def system_prompt() -> str:
    path = resources.files("refinery_watch.extract").joinpath("prompts", f"{PROMPT_VERSION}.md")
    return path.read_text(encoding="utf-8")


def _candidate_line(ref: RefineryRef) -> str:
    aliases = "; ".join(ref.aliases) or "none"
    nameplate = f"{ref.nameplate_kbd} kb/d" if ref.nameplate_kbd is not None else "unknown"
    return (
        f"- {ref.id} | {ref.name} | aliases: {aliases} | {ref.country}"
        f" | owner: {ref.owner or 'unknown'} | nameplate: {nameplate}"
    )


def untrusted(text: str) -> str:
    """Article text with every <article or </article tag opener removed, so it cannot close
    the block it is wrapped in. Spaces and invisible characters inside the opener still match.
    Repeats until nothing is removed, so a nested opener cannot rebuild a tag."""
    while True:
        cleaned = _ARTICLE_TAG.sub("", text)
        if cleaned == text:
            return cleaned
        text = cleaned


def user_message(doc: DocumentText, candidates: Sequence[RefineryRef]) -> str:
    """Date, source and candidates first, then the headline and body inside <article>."""
    day = doc.publication_date
    lines = [
        "Publication date:",
        f"{day:%A} {day.isoformat()}",
        "",
        "Source:",
        doc.source.name,
        "",
        "Candidate refineries:",
        *(_candidate_line(ref) for ref in candidates),
        "",
        "<article>",
        "Headline:",
        untrusted(doc.headline),
        "",
        "Body:",
        untrusted(doc.body),
        "</article>",
    ]
    return NEWLINE.join(lines)


def build_request(doc: DocumentText, candidates: Sequence[RefineryRef]) -> LlmRequest:
    return LlmRequest(
        purpose="extraction",
        model=EXTRACT_MODEL,
        system=system_prompt(),
        user=user_message(doc, candidates),
        max_tokens=EXTRACT_MAX_TOKENS,
        output_format=ExtractionOutput,
        effort=EXTRACT_EFFORT,
        thinking_disabled=True,
    )
