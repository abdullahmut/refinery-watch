"""write_candidate against a migrated, seeded schema, as the app role."""

from collections.abc import Iterator
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from tests.db.helpers import add_document, open_in_schema

from refinery_watch.db import events
from refinery_watch.db.connect import Conn
from refinery_watch.db.events import NewEventRow, Review, SourceLink, Written
from refinery_watch.extract import resolve
from refinery_watch.extract.matching import RefineryHit
from refinery_watch.extract.prompt import document_text
from refinery_watch.extract.reference import SourceRef, load_refineries
from refinery_watch.extract.resolve import Corroborated, KeptRefused, Revised, write_candidate
from refinery_watch.extract.schema import ExtractedEvent
from refinery_watch.extract.validate import Candidate, validate_event

pytestmark = pytest.mark.integration

EVIDENCE = "quoted text"
UNSTATED: dict[str, Any] = {"capacity_affected_kbd": None, "capacity_stated_in_text": False}
RESTART: dict[str, Any] = {"event_type": "restart", **UNSTATED}


class World:
    """Documents, extractions and candidates on one app connection. Today is the UTC date."""

    def __init__(self, conn: Conn) -> None:
        self.conn = conn
        row = conn.execute("SELECT (clock_timestamp() AT TIME ZONE 'UTC')::date AS d").fetchone()
        assert row is not None
        self.today: date = row["d"]
        self.refs = {r.id: r for r in load_refineries(conn)}
        self.hits = {rid: RefineryHit(rid, 100, rid) for rid in self.refs}
        conn.commit()
        self.n = 0

    def document(self) -> tuple[int, int]:
        self.n += 1
        doc_id = add_document(self.conn, 7000 + self.n)
        found = self.conn.execute(
            "INSERT INTO extraction (raw_document_id, model, prompt_version, tokens_in,"
            " tokens_out, cost_usd, status, output) VALUES (%s, 'm', 'extract_v1', 1, 1, 0, 'ok',"
            " '{}') RETURNING id",
            (doc_id,),
        ).fetchone()
        assert found is not None
        self.conn.commit()
        return doc_id, int(found["id"])

    def event(self, **over: Any) -> ExtractedEvent:
        fields: dict[str, Any] = {
            "refinery_id": "R9001",
            "unit_code": "CDU",
            "unit_label": None,
            "event_type": "unplanned",
            "capacity_affected_kbd": 100.0,
            "capacity_stated_in_text": True,
            "start_date": self.today - timedelta(days=1),
            "expected_restart_date": None,
            "cause": None,
            "evidence": EVIDENCE,
            "source_kind": "company_statement",
        }
        fields.update(over)
        return ExtractedEvent(**fields)

    def candidate(self, doc: tuple[int, int] | None = None, **over: Any) -> Candidate:
        doc_id, extraction_id = doc or self.document()
        text = document_text(
            doc_id, SourceRef("fixture_src", "Fixture source", 2), "h", EVIDENCE, self.today
        )
        out = validate_event(self.event(**over), text, self.hits, self.refs, extraction_id)
        assert isinstance(out, Candidate), out
        return out

    def count(self, table: str) -> int:
        row = self.conn.execute(f"SELECT count(*) AS n FROM {table}").fetchone()
        self.conn.commit()
        assert row is not None
        return int(row["n"])

    def reviews(self) -> list[str]:
        rows = self.conn.execute("SELECT reason FROM review_item ORDER BY id").fetchall()
        self.conn.commit()
        return [r["reason"] for r in rows]


@pytest.fixture
def conn(seeded_schema: str, app_url: str) -> Iterator[Conn]:
    c = open_in_schema(app_url, seeded_schema)
    yield c
    c.close()


@pytest.fixture
def world(conn: Conn) -> World:
    return World(conn)


def written(world: World, cand: Candidate) -> Written:
    out = write_candidate(world.conn, cand)
    assert isinstance(out, Written), out
    return out


def test_a_new_outage_is_written(world: World) -> None:
    out = written(world, world.candidate())
    row = world.conn.execute("SELECT id, confidence FROM outage_event").fetchone()
    world.conn.commit()
    assert row == {"id": out.id, "confidence": "high"}


def test_a_second_report_with_nothing_new_is_corroborated(world: World) -> None:
    first = written(world, world.candidate())
    sources = world.count("event_source")
    out = write_candidate(world.conn, world.candidate(source_kind="other_media"))
    assert out == Corroborated(first.chain_id, first.id)
    assert world.count("event_source") == sources + 1
    assert world.count("outage_event") == 1
    assert world.reviews() == []


def test_the_same_document_twice_is_skipped_without_review(world: World) -> None:
    doc = world.document()
    first = written(world, world.candidate(doc))
    sources = world.count("event_source")
    out = write_candidate(world.conn, world.candidate(doc))
    assert out == Corroborated(first.chain_id, first.id)
    assert world.count("event_source") == sources
    assert world.reviews() == []


def test_shutdown_then_restart_from_one_article(world: World) -> None:
    doc = world.document()
    outage = written(world, world.candidate(doc))
    restart = written(world, world.candidate(doc, start_date=world.today, **RESTART))
    assert restart.ends_event_id == outage.id


def test_whole_plant_restart_ends_a_whole_plant_outage(world: World) -> None:
    outage = written(world, world.candidate(unit_code="UTIL", **UNSTATED))
    restart = written(world, world.candidate(unit_code="UTIL", start_date=world.today, **RESTART))
    assert restart.ends_event_id == outage.id


def test_whole_plant_restart_does_not_end_an_unnamed_unit_outage(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    written(world, world.candidate(unit_code=None, **UNSTATED))
    seen: list[NewEventRow] = []
    real = events.write_event

    def spy(conn: Conn, row: NewEventRow, source: SourceLink) -> object:
        seen.append(row)
        return real(conn, row, source)

    monkeypatch.setattr(resolve, "write_event", spy)
    out = write_candidate(
        world.conn, world.candidate(unit_code="UTIL", start_date=world.today, **RESTART)
    )
    assert isinstance(out, Review)
    assert out.reason == "no_restart_match"
    assert seen[0].whole_plant is True
    assert world.reviews() == ["no_restart_match"]


def test_a_second_report_of_a_restart_is_corroborated(world: World) -> None:
    written(world, world.candidate())
    restart = written(world, world.candidate(start_date=world.today, **RESTART))
    out = write_candidate(world.conn, world.candidate(start_date=world.today, **RESTART))
    assert out == Corroborated(restart.chain_id, restart.id)
    row = world.conn.execute(
        "SELECT count(*) AS n FROM event_source WHERE outage_event_id = %s"
        " AND role = 'corroboration'",
        (restart.id,),
    ).fetchone()
    world.conn.commit()
    assert row == {"n": 1}


def test_a_restart_with_no_open_outage_goes_to_review(world: World) -> None:
    out = write_candidate(world.conn, world.candidate(start_date=world.today, **RESTART))
    assert isinstance(out, Review)
    assert out.reason == "no_restart_match"
    assert world.reviews() == ["no_restart_match"]
    assert world.count("outage_event") == 0


def reachable(world: World, reason: str, **over: Any) -> None:
    before = world.count("outage_event")
    out = write_candidate(world.conn, world.candidate(**over))
    assert isinstance(out, Review)
    assert out.reason == reason
    assert world.reviews()[-1] == reason
    assert world.count("outage_event") == before


def test_restart_with_a_null_date(world: World) -> None:
    written(world, world.candidate())
    reachable(world, "restart_date_unknown", start_date=None, **RESTART)


def test_restart_with_an_expected_restart_date(world: World) -> None:
    written(world, world.candidate())
    reachable(
        world,
        "invalid_restart_fields",
        start_date=world.today,
        expected_restart_date=world.today + timedelta(days=5),
        **RESTART,
    )


def test_restart_dated_long_before_publication(world: World) -> None:
    written(world, world.candidate())
    reachable(
        world, "invalid_restart_fields", start_date=world.today - timedelta(days=120), **RESTART
    )


def test_null_unit_report_with_two_open_named_units(world: World) -> None:
    written(world, world.candidate())
    written(world, world.candidate(unit_code="VDU", **UNSTATED))
    reachable(world, "ambiguous_duplicate", unit_code=None, **UNSTATED)


def test_restart_dated_after_today(world: World) -> None:
    written(world, world.candidate())
    # The trigger allows one day of slack for sources east of UTC.
    reachable(world, "restart_in_future", start_date=world.today + timedelta(days=2), **RESTART)


@pytest.mark.parametrize(
    ("over", "reason"),
    [
        ({"start_unknown": True, "confidence": "high"}, "start_unknown_high_confidence"),
        ({"old_start": True, "confidence": "medium"}, "old_start_not_low"),
        ({"whole_plant": True}, "whole_plant_has_unit"),
        ({"capacity_affected_kbd": None}, "invalid_capacity"),
        ({"match_score": 101}, "match_score_out_of_range"),
    ],
)
def test_guard_only_reasons_are_reviews(world: World, over: dict[str, Any], reason: str) -> None:
    good = world.candidate()
    crafted = Candidate(replace(good.row, **over), good.source, good.event)
    out = write_candidate(world.conn, crafted)
    assert isinstance(out, Review)
    assert out.reason == reason
    assert world.reviews() == [reason]
    assert world.count("outage_event") == 0


def test_no_write_lock_is_left_after_write_candidate(
    world: World, seeded_schema: str, app_url: str
) -> None:
    other = open_in_schema(app_url, seeded_schema)
    try:
        for cand in (world.candidate(), world.candidate(source_kind="other_media")):
            write_candidate(world.conn, cand)
            row = other.execute(
                "SELECT pg_try_advisory_xact_lock(%s) AS got", (events.WRITE_LOCK_KEY,)
            ).fetchone()
            other.rollback()
            assert row == {"got": True}
    finally:
        other.close()


def snapshot(world: World, event_id: int) -> dict[str, Any]:
    row = world.conn.execute("SELECT * FROM outage_event WHERE id = %s", (event_id,)).fetchone()
    world.conn.commit()
    assert row is not None
    return dict(row)


def primary_document(world: World, event_id: int) -> int:
    row = world.conn.execute(
        "SELECT raw_document_id FROM event_source WHERE outage_event_id = %s AND role = 'primary'",
        (event_id,),
    ).fetchone()
    world.conn.commit()
    assert row is not None
    return int(row["raw_document_id"])


def test_a_higher_confidence_report_is_kept_as_a_revision(world: World) -> None:
    first = written(world, world.candidate(source_kind="other_media", **UNSTATED))
    before = snapshot(world, first.id)
    assert before["confidence"] == "medium"
    doc = world.document()
    out = write_candidate(
        world.conn, world.candidate(doc, event_type="planned", capacity_affected_kbd=150.0)
    )
    assert isinstance(out, Revised)
    assert out.kind == "kept"
    assert out.superseded == first.id
    new = snapshot(world, out.written.id)
    assert new["supersedes"] == first.id
    assert new["event_type"] == "planned"
    assert new["confidence"] == "high"
    assert new["capacity_affected_kbd"] == Decimal("150.0")
    assert primary_document(world, out.written.id) == doc[0]
    linked = world.conn.execute(
        "SELECT role FROM event_source WHERE outage_event_id = %s AND raw_document_id = %s",
        (first.id, doc[0]),
    ).fetchone()
    world.conn.commit()
    assert linked == {"role": "corroboration"}
    assert snapshot(world, first.id) == before


def test_kept_revision_keeps_facts_the_report_does_not_state(world: World) -> None:
    first = written(
        world,
        world.candidate(
            source_kind="other_media",
            expected_restart_date=world.today + timedelta(days=9),
            **UNSTATED,
        ),
    )
    out = write_candidate(world.conn, world.candidate(capacity_affected_kbd=90.0))
    assert isinstance(out, Revised), out
    assert out.kind == "kept"
    new = snapshot(world, out.written.id)
    old = snapshot(world, first.id)
    assert new["expected_restart_date"] == old["expected_restart_date"]
    assert new["capacity_affected_kbd"] == Decimal("90.0")


def test_a_new_expected_restart_date_is_a_facts_revision(world: World) -> None:
    first = written(world, world.candidate(source_kind="other_media", **UNSTATED))
    out = write_candidate(
        world.conn,
        world.candidate(
            source_kind="other_media",
            expected_restart_date=world.today + timedelta(days=5),
            **UNSTATED,
        ),
    )
    assert isinstance(out, Revised), out
    assert out.kind == "facts"
    new = snapshot(world, out.written.id)
    assert new["expected_restart_date"] == world.today + timedelta(days=5)
    assert new["confidence"] == "medium"
    known = new["known_at"]

    def open_dates(at: datetime) -> list[date | None]:
        rows = world.conn.execute(
            "SELECT expected_restart_date FROM outage_as_of(%s) WHERE chain_id = %s",
            (at, first.chain_id),
        ).fetchall()
        world.conn.commit()
        return [r["expected_restart_date"] for r in rows]

    assert open_dates(known - timedelta(microseconds=1)) == [None]
    assert open_dates(known) == [world.today + timedelta(days=5)]


def test_a_restart_report_with_another_date_is_a_facts_revision(world: World) -> None:
    written(world, world.candidate(start_date=world.today - timedelta(days=3)))
    restart = written(world, world.candidate(start_date=world.today - timedelta(days=1), **RESTART))
    out = write_candidate(world.conn, world.candidate(start_date=world.today, **RESTART))
    assert isinstance(out, Revised), out
    assert out.kind == "facts"
    assert out.superseded == restart.id
    new = snapshot(world, out.written.id)
    assert (new["event_type"], new["start_date"]) == ("restart", world.today)


def test_a_weaker_report_lifts_confidence_through_corroboration(world: World) -> None:
    first = written(world, world.candidate(source_kind="other_media"))
    before = snapshot(world, first.id)
    assert before["confidence"] == "medium"
    out = write_candidate(
        world.conn, world.candidate(source_kind="other_media", unit_code=None, **UNSTATED)
    )
    assert isinstance(out, Revised), out
    assert out.kind == "confidence_lift"
    new = snapshot(world, out.written.id)
    assert new["confidence"] == "high"
    for column in ("refinery_unit_id", "capacity_affected_kbd", "capacity_basis", "start_date"):
        assert new[column] == before[column]


def test_a_chain_moved_after_the_cutoff_refuses_the_kept_revision(
    world: World, seeded_schema: str, app_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = written(world, world.candidate(source_kind="other_media", **UNSTATED))
    other = open_in_schema(app_url, seeded_schema)
    real_cutoff = resolve.cutoff
    other_doc = world.document()

    def cutoff_then_move(conn: Conn) -> datetime:
        c = real_cutoff(conn)
        cur = resolve.current_row(other, first.chain_id, real_cutoff(other))
        moved = events.write_event(
            other,
            replace(
                resolve.revision_of(cur), expected_restart_date=world.today + timedelta(days=4)
            ),
            SourceLink(other_doc[0], "other_media", EVIDENCE, other_doc[1]),
        )
        other.commit()
        assert isinstance(moved, Written)
        return c

    monkeypatch.setattr(resolve, "cutoff", cutoff_then_move)
    try:
        sources = world.count("event_source")
        out = write_candidate(world.conn, world.candidate(capacity_affected_kbd=150.0))
    finally:
        other.close()
    assert isinstance(out, KeptRefused)
    assert out.chain_id == first.chain_id
    assert out.review.reason == "supersedes_not_current"
    assert world.reviews() == ["supersedes_not_current"]
    assert world.count("event_source") == sources + 2
