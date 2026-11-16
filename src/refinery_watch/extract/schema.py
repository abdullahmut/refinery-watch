"""The extraction output. One Pydantic definition is the API schema and the validator."""

from collections.abc import Mapping
from datetime import date
from typing import Annotated, Final, Literal

import anthropic
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from refinery_watch.db.events import SourceKind

MAX_NOTES: Final = 20

UnitCode = Literal[
    "CDU",
    "VDU",
    "FCC",
    "HCU",
    "COK",
    "REF",
    "HDT_D",
    "HDT_G",
    "RHU",
    "ALK",
    "ISOM",
    "SRU",
    "H2",
    "UTIL",
]


class ExtractedEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    refinery_id: Annotated[str, StringConstraints(pattern=r"^R[0-9]{4}$")]
    unit_code: UnitCode | None
    unit_label: Annotated[str, StringConstraints(max_length=200)] | None
    event_type: Literal["unplanned", "planned", "restart"]
    capacity_affected_kbd: Annotated[float, Field(gt=0, le=2000)] | None
    capacity_stated_in_text: bool
    start_date: date | None
    expected_restart_date: date | None
    cause: Annotated[str, StringConstraints(max_length=200)] | None
    evidence: Annotated[str, StringConstraints(min_length=1, max_length=1000)]
    source_kind: SourceKind


class NonEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    what: Annotated[str, StringConstraints(max_length=200)]
    why: Annotated[str, StringConstraints(max_length=200)]


class ExtractionOutput(BaseModel):
    """Every list but events is capped: more than MAX_NOTES entries is invalid output."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    events: list[ExtractedEvent]
    non_events: Annotated[list[NonEvent], Field(max_length=MAX_NOTES)]
    unmatched: Annotated[list[str], Field(max_length=MAX_NOTES)]
    needs_review: Annotated[list[str], Field(max_length=MAX_NOTES)]


def output_schema() -> dict[str, object]:
    """The schema as sent: keywords structured output rejects are dropped by the SDK's transform.

    Pydantic still enforces them on the returned object.
    """
    schema: dict[str, object] = anthropic.transform_schema(ExtractionOutput.model_json_schema())
    return schema


def parse_output(data: str | Mapping[str, object] | None) -> ExtractionOutput:
    """Validates stored or replayed output. Raises pydantic.ValidationError."""
    if isinstance(data, str):
        return ExtractionOutput.model_validate_json(data)
    return ExtractionOutput.model_validate(data)
