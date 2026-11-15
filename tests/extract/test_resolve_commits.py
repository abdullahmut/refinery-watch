"""The commit rule on a recording fake connection: write_event is always followed by commit."""

import ast
import inspect
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest

from refinery_watch.db.connect import Conn
from refinery_watch.db.events import Duplicate, NewEventRow, OutageRow, Review, SourceLink, Written
from refinery_watch.extract import resolve
from refinery_watch.extract.resolve import Corroborated, order_for_write, write_candidate
from refinery_watch.extract.schema import ExtractedEvent
from refinery_watch.extract.validate import Candidate


class FakeCursor:
    def fetchone(self) -> dict[str, Any]:
        return {"id": 1}


class RecordingConn:
    def __init__(self, log: list[str]) -> None:
        self.log = log

    def execute(self, sql: str, params: object = None) -> FakeCursor:
        self.log.append("execute:" + sql.split()[0])
        return FakeCursor()

    def commit(self) -> None:
        self.log.append("commit")

    def rollback(self) -> None:
        self.log.append("rollback")


def event(event_type: str = "unplanned") -> ExtractedEvent:
    return ExtractedEvent(
        refinery_id="R9001",
        unit_code="CDU",
        unit_label=None,
        event_type=event_type,  # type: ignore[arg-type]
        capacity_affected_kbd=None,
        capacity_stated_in_text=False,
        start_date=date(2026, 9, 3),
        expected_restart_date=None,
        cause=None,
        evidence="quoted",
        source_kind="company_statement",
    )


def cand(event_type: str = "unplanned", start: date = date(2026, 9, 3)) -> Candidate:
    row = NewEventRow(
        event_type=event_type,  # type: ignore[arg-type]
        refinery_id="R9001",
        refinery_unit_id=11,
        whole_plant=False,
        start_date=start,
        confidence="medium",
        capacity_basis="unit_reference",
        match_score=100,
        capacity_affected_kbd=Decimal(200),
    )
    return Candidate(row, SourceLink(5, "company_statement", "quoted", 9), event(event_type))


CUR: dict[str, Any] = {
    "id": 1,
    "chain_id": 1,
    "supersedes": None,
    "ends_event_id": None,
    "event_type": "unplanned",
    "refinery_id": "R9001",
    "refinery_unit_id": 11,
    "whole_plant": False,
    "unit_label": None,
    "capacity_affected_kbd": Decimal(200),
    "capacity_basis": "unit_reference",
    "start_date": date(2026, 9, 3),
    "start_unknown": False,
    "old_start": False,
    "expected_restart_date": None,
    "cause": None,
    "confidence": "medium",
    "match_score": 100,
    "known_at": None,
}

RESULTS: list[Written | Review | Duplicate] = [
    Written(1, 1, None),
    Review("unit_has_open_outage", "open"),
    Duplicate(1, 1, True),
    Duplicate(1, 1, False),
]


@pytest.mark.parametrize("result", RESULTS)
@pytest.mark.parametrize("event_type", ["unplanned", "restart"])
def test_every_write_event_is_followed_by_commit(
    monkeypatch: pytest.MonkeyPatch, result: Written | Review | Duplicate, event_type: str
) -> None:
    log: list[str] = []
    answers: list[object] = [result, Written(2, 1, None)]

    def fake_write_event(conn: Conn, row: NewEventRow, source: SourceLink) -> object:
        log.append("write_event")
        return answers.pop(0)

    def fake_revision(conn: Conn, c: Candidate, chain_id: int) -> object:
        log.append("revision_reads")
        return (c.row, OutageRow(**CUR), "kept")

    monkeypatch.setattr(resolve, "write_event", fake_write_event)
    monkeypatch.setattr(resolve, "_revision", fake_revision)
    write_candidate(cast(Conn, RecordingConn(log)), cand(event_type))
    if isinstance(result, Duplicate) and result.corroboration_added:
        assert log == ["write_event", "commit", "revision_reads", "write_event", "commit"]
    for i, step in enumerate(log):
        if step == "write_event":
            assert log[i + 1] == "commit", log
    assert log[0] == "write_event", "nothing may come before the write"


def test_restart_goes_straight_to_write_event(monkeypatch: pytest.MonkeyPatch) -> None:
    log: list[str] = []
    seen: list[NewEventRow] = []

    def fake_write_event(conn: Conn, row: NewEventRow, source: SourceLink) -> object:
        log.append("write_event")
        seen.append(row)
        return Written(2, 1, 1)

    monkeypatch.setattr(resolve, "write_event", fake_write_event)
    out = write_candidate(cast(Conn, RecordingConn(log)), cand("restart"))
    assert log == ["write_event", "commit"]
    assert seen[0].event_type == "restart"
    assert out == Written(2, 1, 1)


def _returning(log: list[str], result: object) -> object:
    def fake_write_event(conn: Conn, row: NewEventRow, source: SourceLink) -> object:
        log.append("write_event")
        return result

    return fake_write_event


def test_review_is_written_after_the_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    log: list[str] = []
    review = Review("unit_has_open_outage", "open")
    monkeypatch.setattr(resolve, "write_event", _returning(log, review))
    out = write_candidate(cast(Conn, RecordingConn(log)), cand())
    assert out == review
    assert log == ["write_event", "commit", "execute:INSERT", "commit"]


def test_duplicate_is_corroborated_with_no_review(monkeypatch: pytest.MonkeyPatch) -> None:
    log: list[str] = []
    monkeypatch.setattr(resolve, "write_event", _returning(log, Duplicate(4, 7, False)))
    out = write_candidate(cast(Conn, RecordingConn(log)), cand())
    assert out == Corroborated(4, 7)
    assert log == ["write_event", "commit"]


def test_write_candidate_takes_no_client_and_no_store() -> None:
    assert list(inspect.signature(write_candidate).parameters) == ["conn", "cand"]


def test_resolve_imports_no_client_store_or_http_package() -> None:
    tree = ast.parse(Path(resolve.__file__ or "").read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    banned = (
        "anthropic",
        "refinery_watch.llm",
        "refinery_watch.objects",
        "httpx",
        "httpx2",
        "urllib",
        "requests",
        "minio",
    )
    assert [n for n in names if n.startswith(banned)] == []


def test_order_for_write_puts_outages_first_then_restarts_by_date() -> None:
    r1 = cand("restart", date(2026, 9, 4))
    o2 = cand("planned", date(2026, 9, 5))
    o1 = cand("unplanned", date(2026, 9, 1))
    r0 = cand("restart", date(2026, 9, 2))
    assert order_for_write([r1, o2, o1, r0]) == [o1, o2, r0, r1]
