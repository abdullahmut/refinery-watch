from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest

from refinery_watch.note import render
from refinery_watch.note.queries import Figures, Source, Window
from refinery_watch.note.summary import SummaryOutput, check, facts

WIN = Window(
    as_of=datetime(2026, 11, 30, 2, tzinfo=UTC),
    prev_as_of=datetime(2026, 11, 29, 2, tzinfo=UTC),
    first_note=False,
    note_date=date(2026, 11, 30),
    as_of_time_local="06:00",
    prev_local="06:00 Sun 29 Nov",
)
TOTALS: dict[str, Any] = {
    "offline_kbd": Decimal("255.5"),
    "open_count": 2,
    "open_not_stated": 0,
    "new_count": 1,
    "new_kbd": Decimal("55.5"),
    "restarted_count": 0,
    "regulator_only_count": 0,
}


def outage(**over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "chain_id": 7,
        "refinery": "Samplebay Refinery",
        "country": "Singapore",
        "unit": "HCU",
        "event_type": "unplanned",
        "kbd": Decimal("55.5"),
        "capacity_basis": "stated",
        "start_date": date(2026, 11, 29),
        "start_unknown": False,
        "expected_restart_date": None,
        "confidence": "medium",
        "reported_local": "21:14 Sun 29 Nov",
        "closed": False,
    }
    row.update(over)
    return row


def figures(**over: Any) -> Figures:
    data: dict[str, Any] = {
        "window": WIN,
        "totals": TOTALS,
        "new": [outage()],
        "ongoing": [],
        "restarted": [],
        "restarting": [],
        "eia": [],
        "sources": {7: [Source("https://example.test/a", "Fixture source")]},
        "source_totals": {7: 4},
    }
    data.update(over)
    return Figures(**data)


def test_numbers_print_as_the_database_gave_them() -> None:
    assert render.number(Decimal("200.0")) == "200"
    assert render.number(Decimal("55.50")) == "55.5"
    assert render.number(12) == "12"
    assert render.signed(Decimal("-1.1")) == "-1.1"
    assert render.signed(Decimal("1.1")) == "+1.1"


def test_text_has_every_section_and_says_none_when_empty() -> None:
    body = render.text(render.build(figures(), None))
    assert "Since the last note at 06:00 Sun 29 Nov." in body
    assert render.FALLBACK in body
    assert "Samplebay Refinery, Singapore. HCU, unplanned, 55.5 kb/d (stated)." in body
    assert "Restart not given." in body
    assert "[1] Fixture source  (+3 sources)" in body
    assert body.count(render.NONE_LINE) == 2
    assert "All times Asia/Dubai. Stored in UTC." in body


def test_html_escapes_reference_text_and_links_only_http() -> None:
    hostile = outage(refinery="<script>x</script>")
    sources = {7: [Source("javascript:alert(1)", "Bad"), Source('https://e.test/"q', "Ok")]}
    page = render.html_body(render.build(figures(new=[hostile], sources=sources), None))
    assert "<script>" not in page
    assert "&lt;script&gt;" in page
    assert 'href="javascript' not in page
    assert 'href="https://e.test/&quot;q"' in page


def summary(one: str, two: str) -> SummaryOutput:
    return SummaryOutput(sentence_one=one, sentence_two=two)


def test_the_summary_may_use_only_numbers_it_was_given() -> None:
    data = facts(figures())
    ok = summary("Refineries have 255.5 kb/d offline across 2 outages.", "One is new.")
    assert check(ok, data) == ok.sentence_one + " " + ok.sentence_two


@pytest.mark.parametrize(
    ("one", "two"),
    [
        ("About 256 kb/d is offline across 2 outages.", "One is new."),
        ("Refineries have 255.5 kb/d offline across 2 outages.", "No full stop"),
        ("See https://example.test for 255.5 kb/d offline.", "One is new."),
        ("Refineries have 255.5 kb/d offline <b>now</b>.", "One is new."),
        ("Refineries have 255.5 kb/d offline since 29 Nov.", "One is new."),
    ],
)
def test_a_summary_that_breaks_a_rule_is_refused(one: str, two: str) -> None:
    assert check(summary(one, two), facts(figures())) is None


def test_the_summary_facts_hold_no_article_text() -> None:
    data = facts(figures(new=[outage(cause="fire said the spokesman")]))
    assert "spokesman" not in str(data)
