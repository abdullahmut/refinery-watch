"""write_candidate against a migrated, seeded schema, as the app role."""

from collections.abc import Iterator
from dataclasses import replace
from datetime import date, timedelta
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
from refinery_watch.extract.resolve import Corroborated, write_candidate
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
