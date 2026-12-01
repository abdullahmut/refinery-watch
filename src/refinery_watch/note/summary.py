"""The two-sentence summary. The model sees computed figures and reference names only, never
article text, and every number it writes must be one it was given.
"""

import json
import re
from importlib import resources
from typing import Annotated, Any, Final

from pydantic import BaseModel, ConfigDict, StringConstraints

from refinery_watch.llm.client import LlmRequest
from refinery_watch.llm.pricing import SUMMARY_MODEL
from refinery_watch.note.queries import Figures
from refinery_watch.note.render import number

PROMPT_VERSION: Final = "summary_v1"
SUMMARY_MAX_TOKENS: Final = 400
SUMMARY_TIMEOUT_S: Final = 30.0
SENTENCE_MAX: Final = 200
_NUMBER: Final = re.compile(r"\d+(?:[.,]\d+)*")
_UNSAFE: Final = re.compile(r"[<>\[\]{}`*_#|\\]|https?:|www\.", re.IGNORECASE)
_NUMBER_WORD: Final = re.compile(
    r"\b(zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen"
    r"|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy"
    r"|eighty|ninety|hundred|thousand|million|billion|half|quarter|double|doubled|twice"
    r"|triple|tripled|dozen)\b",
    re.IGNORECASE,
)
_RISE: Final = re.compile(
    r"\b(rose|rise|rises|risen|rising|increased?|increases|higher|gained|gains?)\b", re.IGNORECASE
)
_FALL: Final = re.compile(
    r"\b(fell|fall|falls|fallen|falling|decreased?|decreases|lower|dropped|drops?|declined?)\b",
    re.IGNORECASE,
)
_INNER_STOP: Final = re.compile(r"[.!?]\s")
_UTILISATION: Final = re.compile(r"\butili[sz]ation\b|\bruns?\b|\bEIA\b", re.IGNORECASE)

Sentence = Annotated[str, StringConstraints(min_length=10, max_length=SENTENCE_MAX)]


class SummaryOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    sentence_one: Sentence
    sentence_two: Sentence


def _line(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "refinery": row["refinery"],
        "country": row["country"],
        "unit": row["unit"],
        "kbd": number(row["kbd"]) if row.get("kbd") is not None else None,
    }


def _largest_open(figures: Figures) -> list[dict[str, Any]]:
    """Open outages from ongoing and restarting, by kb/d with not stated last, top 3."""
    rows = [*figures.ongoing, *figures.restarting]
    rows.sort(key=lambda r: (r["kbd"] is None, -r["kbd"] if r["kbd"] is not None else 0))
    return rows[:3]


def facts(figures: Figures) -> dict[str, Any]:
    """Only SQL columns and reference names, as strings. No cause, label or evidence text."""
    t = figures.totals
    out: dict[str, Any] = {
        "offline_kbd": number(t["offline_kbd"]),
        "open_outages": number(t["open_count"]),
        "open_capacity_not_stated": number(t["open_not_stated"]),
        "new_outages": number(t["new_count"]),
        "new_kbd": number(t["new_kbd"]),
        "restarts": number(t["restarted_count"]),
        "largest_new": [_line(r) for r in figures.new[:3]],
        "largest_open": [_line(r) for r in _largest_open(figures)],
        "restarted": [_line(r) for r in figures.restarted[:3]],
    }
    for row in figures.eia:
        out["us_refinery_utilisation_pct"] = number(row["value"])
        if row["change"] is not None:
            change = number(abs(row["change"]))
            out["us_refinery_utilisation_change"] = change
            out["us_refinery_utilisation_direction"] = row["direction"]
            out["us_refinery_utilisation_move"] = (
                "unchanged" if row["direction"] == "unchanged" else f"{row['direction']} {change}"
            )
    return out


def _numbers(value: object) -> set[str]:
    if isinstance(value, str):
        return set(_NUMBER.findall(value))
    if isinstance(value, dict):
        return set().union(*(_numbers(v) for v in value.values())) if value else set()
    if isinstance(value, list):
        return set().union(*(_numbers(v) for v in value)) if value else set()
    return set()


def allowed_numbers(data: dict[str, Any]) -> set[str]:
    """Every number in the facts. A change is given unsigned, with its direction beside it."""
    return _numbers(data)


def _direction_ok(sentence: str, direction: object) -> bool:
    """A sentence may say rose only when utilisation went up, and fell only when it went down."""
    if direction == "up":
        return not _FALL.search(sentence)
    if direction == "down":
        return not _RISE.search(sentence)
    return not (_RISE.search(sentence) or _FALL.search(sentence))


def _move_ok(sentence: str, data: dict[str, Any]) -> bool:
    """A sentence that quotes the utilisation change must say the move as given, such as
    'down 1.1', so no other word for the direction can stand in for it."""
    change = data.get("us_refinery_utilisation_change")
    move = data.get("us_refinery_utilisation_move")
    if not isinstance(change, str) or not isinstance(move, str):
        return True
    if change not in _NUMBER.findall(sentence) and not _UTILISATION.search(sentence):
        return True
    return move.lower() in sentence.lower()


def refusal(output: SummaryOutput, data: dict[str, Any]) -> str | None:
    """The name of the first check a sentence fails, or None when both pass."""
    allowed = allowed_numbers(data)
    for sentence in (output.sentence_one.strip(), output.sentence_two.strip()):
        if not sentence.endswith(".") or "\n" in sentence or "\r" in sentence:
            return "ending"
        if _UNSAFE.search(sentence):
            return "markup"
        if _NUMBER_WORD.search(sentence):
            return "number_word"
        if _INNER_STOP.search(sentence):
            return "two_sentences"
        if not _direction_ok(sentence, data.get("us_refinery_utilisation_direction")):
            return "direction"
        if not _move_ok(sentence, data):
            return "move"
        if any(n not in allowed for n in _NUMBER.findall(sentence)):
            return "number"
    return None


def check(output: SummaryOutput, data: dict[str, Any]) -> str | None:
    """The two sentences joined, or None when any check fails."""
    if refusal(output, data) is not None:
        return None
    return " ".join((output.sentence_one.strip(), output.sentence_two.strip()))


def system_prompt() -> str:
    path = resources.files("refinery_watch.note").joinpath("prompts", f"{PROMPT_VERSION}.md")
    return path.read_text(encoding="utf-8")


def build_request(data: dict[str, Any]) -> LlmRequest:
    return LlmRequest(
        purpose="note_summary",
        model=SUMMARY_MODEL,
        system=system_prompt(),
        user=json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True),
        max_tokens=SUMMARY_MAX_TOKENS,
        output_format=SummaryOutput,
        effort="low",
        thinking_disabled=True,
    )
