from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from refinery_watch.extract import validate as validate_module
from refinery_watch.extract.matching import RefineryHit, RefineryRef, UnitRef
from refinery_watch.extract.prompt import DocumentText, document_text
from refinery_watch.extract.reference import SourceRef
from refinery_watch.extract.schema import ExtractedEvent
from refinery_watch.extract.validate import Candidate, Rejected, comparable, validate_event

PUB = date(2026, 9, 4)
FIRST_SENTENCE = (
    "Test Oil Co said the 120,000 bpd crude unit at Testville shut on Thursday after a fire."
)
LEFT, RIGHT, APOSTROPHE = chr(0x201C), chr(0x201D), chr(0x2019)
BODY = (
    "Test Oil Co said the 120,000 bpd crude unit at Testville shut on Thursday after a fire.\n"
    f"A spokesman said the plant {LEFT}will restart  soon{RIGHT}, and the company{APOSTROPHE}s"
    " vacuum unit was also taken offline.\n"
    "The whole Testville plant was shut by a power loss."
)
REFS = {
    "R9001": RefineryRef(
        "R9001",
        "Testville Refinery",
        (),
        "United States",
        "Test Oil Co",
        Decimal(200),
        "operating",
        {
            "CDU": (UnitRef(11, "", Decimal(120)),),
            "VDU": (UnitRef(12, "", None),),
            "FCC": (UnitRef(13, "1", Decimal(40)), UnitRef(14, "2", Decimal(40))),
        },
    ),
    "R9002": RefineryRef(
        "R9002",
        "Old Harbour Refinery",
        (),
        "Netherlands",
        None,
        Decimal(150),
        "closed_or_converted",
    ),
    "R9003": RefineryRef("R9003", "Samplebay", (), "Singapore", None, None, "operating"),
}
HITS = {
    "R9001": RefineryHit("R9001", 100, "Testville"),
    "R9002": RefineryHit("R9002", 100, "Old Harbour"),
    "R9003": RefineryHit("R9003", 85, "Samplebay"),
}
UNSTATED: dict[str, Any] = {"capacity_affected_kbd": None, "capacity_stated_in_text": False}


def doc(source_tier: int = 1) -> DocumentText:
    return document_text(7, SourceRef("fixture_src", "Fixture", source_tier), "h", BODY, PUB)


def event(**over: Any) -> ExtractedEvent:
    fields: dict[str, Any] = {
        "refinery_id": "R9001",
        "unit_code": "CDU",
        "unit_label": "crude unit",
        "event_type": "unplanned",
        "capacity_affected_kbd": 120.0,
        "capacity_stated_in_text": True,
        "start_date": date(2026, 9, 3),
        "expected_restart_date": None,
        "cause": "fire",
        "evidence": FIRST_SENTENCE,
        "source_kind": "company_statement",
    }
    fields.update(over)
    return ExtractedEvent(**fields)


def check(e: ExtractedEvent, hits: dict[str, RefineryHit] | None = None) -> Candidate | Rejected:
    return validate_event(e, doc(), HITS if hits is None else hits, REFS, extraction_id=99)


def cand(e: ExtractedEvent) -> Candidate:
    out = check(e)
    assert isinstance(out, Candidate), out
    return out


def reason(e: ExtractedEvent, hits: dict[str, RefineryHit] | None = None) -> str:
    out = check(e, hits)
    assert isinstance(out, Rejected), out
    assert out.event == e
    return out.reason


def test_a_good_event_becomes_a_row_and_a_source() -> None:
    out = cand(event())
    assert out.row.refinery_id == "R9001"
    assert out.row.refinery_unit_id == 11
    assert out.row.whole_plant is False
    assert out.row.capacity_basis == "stated"
    assert out.row.capacity_affected_kbd == Decimal("120.0")
    assert out.row.match_score == 100
    assert out.row.confidence == "high"
    assert out.row.known_at is None
    assert out.row.supersedes is None
    assert out.source.raw_document_id == 7
    assert out.source.extraction_id == 99
    assert out.source.source_kind == "company_statement"


def test_refinery_not_in_candidates() -> None:
    assert reason(event(), hits={}) == "refinery_not_in_candidates"
    assert reason(event(refinery_id="R9999")) == "refinery_not_in_candidates"


def test_plant_closed() -> None:
    assert reason(event(refinery_id="R9002", unit_code=None)) == "plant_closed"


def test_evidence_not_verbatim() -> None:
    assert reason(event(evidence="Testville shut its crude unit.")) == "evidence_not_verbatim"


def test_evidence_check_collapses_spaces_and_straightens_quotes() -> None:
    quoted = 'A spokesman said the plant "will restart soon", and the company\'s vacuum unit'
    assert isinstance(check(event(evidence=quoted, unit_code="VDU")), Candidate)
    assert comparable(f"a {LEFT}b{RIGHT}  c{APOSTROPHE}d\n") == 'a "b" c\'d'


@pytest.mark.parametrize("field", ["start_date", "expected_restart_date"])
def test_date_out_of_window(field: str) -> None:
    assert reason(event(**{field: PUB + timedelta(days=91)})) == "date_out_of_window"
    assert isinstance(check(event(**{field: PUB + timedelta(days=90)})), Candidate)


def test_restart_before_start() -> None:
    e = event(start_date=date(2026, 9, 3), expected_restart_date=date(2026, 9, 2))
    assert reason(e) == "restart_before_start"


def test_unit_not_in_reference() -> None:
    assert reason(event(unit_code="HCU")) == "unit_not_in_reference"


def test_ambiguous_unit() -> None:
    assert reason(event(unit_code="FCC", capacity_affected_kbd=10.0)) == "ambiguous_unit"


def test_capacity_over_unit_capacity() -> None:
    assert reason(event(capacity_affected_kbd=120.1)) == "capacity_over_nameplate"


def test_capacity_over_plant_nameplate_for_whole_plant() -> None:
    assert reason(event(unit_code="UTIL", capacity_affected_kbd=201.0)) == (
        "capacity_over_nameplate"
    )
    assert isinstance(check(event(unit_code="UTIL", capacity_affected_kbd=200.0)), Candidate)


def test_capacity_with_no_known_limit_passes() -> None:
    assert isinstance(check(event(unit_code="VDU", capacity_affected_kbd=999.0)), Candidate)


def test_null_outage_start_is_the_publication_date_and_at_most_medium() -> None:
    out = cand(event(start_date=None))
    assert out.row.start_date == PUB
    assert out.row.start_unknown is True
    assert out.row.confidence == "medium"


def test_old_start_outage_is_low() -> None:
    out = cand(event(start_date=PUB - timedelta(days=137)))
    assert out.row.old_start is True
    assert out.row.confidence == "low"
    assert not cand(event(start_date=PUB - timedelta(days=90))).row.old_start


def test_restart_rows_keep_what_the_model_said() -> None:
    restart: dict[str, Any] = {"event_type": "restart", **UNSTATED}
    unknown = cand(event(**restart, start_date=None))
    assert unknown.row.start_unknown is True
    old = cand(event(**restart, start_date=PUB - timedelta(days=120)))
    assert old.row.old_start is True
    later = cand(event(**restart, expected_restart_date=date(2026, 9, 10)))
    assert later.row.expected_restart_date == date(2026, 9, 10)


@pytest.mark.parametrize("event_type", ["unplanned", "restart"])
def test_util_is_whole_plant_with_no_unit(event_type: str) -> None:
    out = cand(
        event(
            event_type=event_type,
            unit_code="UTIL",
            evidence="The whole Testville plant was shut by a power loss.",
            **UNSTATED,
        )
    )
    assert out.row.whole_plant is True
    assert out.row.refinery_unit_id is None


def test_null_unit_sets_neither() -> None:
    out = cand(event(unit_code=None))
    assert out.row.whole_plant is False
    assert out.row.refinery_unit_id is None


def test_capacity_rules_in_order() -> None:
    unit = cand(event(**UNSTATED)).row
    assert (unit.capacity_basis, unit.capacity_affected_kbd) == ("unit_reference", Decimal(120))
    whole = cand(event(**UNSTATED, unit_code="UTIL")).row
    assert (whole.capacity_basis, whole.capacity_affected_kbd) == ("plant_nameplate", Decimal(200))
    whole_restart = cand(event(**UNSTATED, unit_code="UTIL", event_type="restart")).row
    assert (whole_restart.capacity_basis, whole_restart.capacity_affected_kbd) == (
        "not_stated",
        None,
    )
    no_ref = cand(event(**UNSTATED, unit_code="VDU")).row
    assert (no_ref.capacity_basis, no_ref.capacity_affected_kbd) == ("not_stated", None)


def test_a_figure_not_stated_in_text_is_dropped() -> None:
    out = cand(event(unit_code="VDU", capacity_affected_kbd=50.0, capacity_stated_in_text=False))
    assert out.row.capacity_basis == "not_stated"
    assert out.row.capacity_affected_kbd is None


def test_capacity_is_quantised_from_its_text_form() -> None:
    out = cand(event(capacity_affected_kbd=155.1, unit_code="UTIL"))
    assert out.row.capacity_affected_kbd == Decimal("155.1")
    assert str(out.row.capacity_affected_kbd) == "155.1"


def test_match_score_feeds_confidence() -> None:
    low = cand(event(refinery_id="R9003", unit_code=None))
    assert low.row.match_score == 85
    assert low.row.confidence == "low"


def test_source_tier_feeds_confidence() -> None:
    e = event(**UNSTATED, source_kind="other_media")
    tier_two = validate_event(e, doc(2), HITS, REFS, extraction_id=1)
    tier_three = validate_event(e, doc(3), HITS, REFS, extraction_id=1)
    assert isinstance(tier_two, Candidate)
    assert isinstance(tier_three, Candidate)
    assert (tier_two.row.confidence, tier_three.row.confidence) == ("medium", "low")


def test_rejected_events_never_reach_a_writer() -> None:
    written: list[object] = []
    events = [event(), event(refinery_id="R9002", unit_code=None), event(unit_code="HCU")]
    for e in events:
        out = check(e)
        if isinstance(out, Candidate):
            written.append(out.row)
    assert len(written) == 1
    source = Path(validate_module.__file__ or "").read_text(encoding="utf-8")
    assert "import write_event" not in source
    assert "write_event(" not in source
    assert "execute(" not in source


@pytest.mark.parametrize("blank", ["   ", "\t\n", " " * 5])
def test_blank_evidence_is_not_verbatim(blank: str) -> None:
    assert reason(event(evidence=blank)) == "evidence_not_verbatim"
