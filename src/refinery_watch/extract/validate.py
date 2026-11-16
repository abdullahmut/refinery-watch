"""Checks that need the article or the reference data, then the row write_event receives.

Row rules (restart fields, flags against confidence, capacity against basis, match score) are
not repeated here. write_event runs the schema's validate() on the row first.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Final

from refinery_watch.db.events import CapacityBasis, NewEventRow, SourceLink
from refinery_watch.extract.confidence import compute_confidence
from refinery_watch.extract.matching import RefineryHit, RefineryRef, UnitRef
from refinery_watch.extract.prompt import DocumentText
from refinery_watch.extract.schema import ExtractedEvent

DATE_WINDOW: Final = timedelta(days=90)
CAPACITY_SCALE: Final = Decimal("0.1")
WHOLE_PLANT_CODE: Final = "UTIL"
_QUOTES: Final = str.maketrans(
    {
        **dict.fromkeys((0x2018, 0x2019, 0x201A, 0x201B, 0x2032), "'"),
        **dict.fromkeys((0x201C, 0x201D, 0x201E, 0x201F, 0x2033), '"'),
    }
)
_SPACE = re.compile(r"\s+")


@dataclass(frozen=True, slots=True)
class Candidate:
    row: NewEventRow
    source: SourceLink
    event: ExtractedEvent


@dataclass(frozen=True, slots=True)
class Rejected:
    reason: str
    detail: str
    event: ExtractedEvent


def comparable(text: str) -> str:
    """Whitespace collapsed and quotes straightened, for the verbatim evidence check."""
    return _SPACE.sub(" ", text.translate(_QUOTES)).strip()


def _late(day: date | None, publication: date) -> bool:
    return day is not None and day > publication + DATE_WINDOW


def _stated_kbd(event: ExtractedEvent) -> Decimal | None:
    if not event.capacity_stated_in_text or event.capacity_affected_kbd is None:
        return None
    return Decimal(str(event.capacity_affected_kbd)).quantize(CAPACITY_SCALE)


def _check(
    event: ExtractedEvent,
    doc: DocumentText,
    hits: Mapping[str, RefineryHit],
    refs: Mapping[str, RefineryRef],
) -> tuple[str, str] | None:
    """The first failed check as (reason, detail), or None."""
    rid = event.refinery_id
    if rid not in hits or rid not in refs:
        return "refinery_not_in_candidates", f"{rid} was not sent as a candidate"
    ref = refs[rid]
    if ref.status != "operating":
        return "plant_closed", f"{rid} is {ref.status}"
    quote = comparable(event.evidence)
    if not quote or quote not in comparable(doc.body):
        return "evidence_not_verbatim", "evidence is not a quote from the body"
    for name, day in (
        ("start_date", event.start_date),
        ("expected_restart_date", event.expected_restart_date),
    ):
        if _late(day, doc.publication_date):
            return "date_out_of_window", f"{name} {day} is over 90 days after publication"
    start, restart = event.start_date, event.expected_restart_date
    if start is not None and restart is not None and restart < start:
        return "restart_before_start", f"expected restart {restart} is before start {start}"
    code = event.unit_code
    if code is not None and code != WHOLE_PLANT_CODE:
        units = ref.units.get(code, ())
        if not units:
            return "unit_not_in_reference", f"{rid} has no {code} in the reference"
        if len(units) > 1:
            return "ambiguous_unit", f"{rid} has {len(units)} {code} rows"
    stated = _stated_kbd(event)
    if stated is not None:
        limit = _capacity_limit(event, ref)
        if limit is not None and stated > limit:
            return "capacity_over_nameplate", f"{stated} kb/d is over {limit} kb/d"
    return None


def _unit(event: ExtractedEvent, ref: RefineryRef) -> UnitRef | None:
    code = event.unit_code
    if code is None or code == WHOLE_PLANT_CODE:
        return None
    return ref.units[code][0]


def _capacity_limit(event: ExtractedEvent, ref: RefineryRef) -> Decimal | None:
    if event.unit_code == WHOLE_PLANT_CODE:
        return ref.nameplate_kbd
    unit = _unit(event, ref)
    return unit.capacity_kbd if unit is not None else None


def _capacity(
    event: ExtractedEvent, unit: UnitRef | None, whole_plant: bool, ref: RefineryRef
) -> tuple[CapacityBasis, Decimal | None]:
    """docs/definitions.md capacity rules 1 to 3, first match wins."""
    stated = _stated_kbd(event)
    if stated is not None:
        return "stated", stated
    if unit is not None and unit.capacity_kbd is not None:
        return "unit_reference", unit.capacity_kbd
    if whole_plant and event.event_type != "restart" and ref.nameplate_kbd is not None:
        return "plant_nameplate", ref.nameplate_kbd
    return "not_stated", None


def validate_event(
    event: ExtractedEvent,
    doc: DocumentText,
    hits: Mapping[str, RefineryHit],
    refs: Mapping[str, RefineryRef],
    extraction_id: int,
) -> Candidate | Rejected:
    failed = _check(event, doc, hits, refs)
    if failed is not None:
        return Rejected(failed[0], failed[1], event)
    ref = refs[event.refinery_id]
    unit = _unit(event, ref)
    whole_plant = event.unit_code == WHOLE_PLANT_CODE
    start_unknown = event.start_date is None
    start = event.start_date or doc.publication_date
    old_start = start < doc.publication_date - DATE_WINDOW
    basis, kbd = _capacity(event, unit, whole_plant, ref)
    score = hits[event.refinery_id].score
    confidence = compute_confidence(
        source_kind=event.source_kind,
        source_tier=doc.source.tier,
        match_score=score,
        unit_named=unit is not None,
        whole_plant=whole_plant,
        capacity_basis=basis,
        corroborations=0,
        start_unknown=start_unknown,
        old_start=old_start,
    )
    row = NewEventRow(
        event_type=event.event_type,
        refinery_id=event.refinery_id,
        refinery_unit_id=unit.id if unit is not None else None,
        whole_plant=whole_plant,
        start_date=start,
        confidence=confidence,
        capacity_basis=basis,
        match_score=score,
        capacity_affected_kbd=kbd,
        unit_label=event.unit_label,
        start_unknown=start_unknown,
        old_start=old_start,
        expected_restart_date=event.expected_restart_date,
        cause=event.cause,
    )
    source = SourceLink(doc.raw_document_id, event.source_kind, event.evidence, extraction_id)
    return Candidate(row, source, event)
