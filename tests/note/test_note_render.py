from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest

from refinery_watch.note import render
from refinery_watch.note.queries import Figures, Source, Window
from refinery_watch.note.summary import SummaryOutput, check, facts, refusal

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
    ok = summary(
        "Refineries have 255.5 kb/d offline across 2 outages.",
        "The largest new outage is Samplebay Refinery HCU at 55.5 kb/d.",
    )
    assert check(ok, data) == ok.sentence_one + " " + ok.sentence_two


@pytest.mark.parametrize(
    ("one", "two"),
    [
        ("About 256 kb/d is offline across 2 outages.", "Nothing else changed."),
        ("Refineries have 255.5 kb/d offline across 2 outages.", "No full stop"),
        ("See https://example.test for 255.5 kb/d offline.", "Nothing else changed."),
        ("Refineries have 255.5 kb/d offline <b>now</b>.", "Nothing else changed."),
        ("Refineries have 255.5 kb/d offline since 29 Nov.", "Nothing else changed."),
    ],
)
def test_a_summary_that_breaks_a_rule_is_refused(one: str, two: str) -> None:
    assert check(summary(one, two), facts(figures())) is None


def test_largest_open_takes_restarting_chains_by_kbd() -> None:
    ongoing = [outage(chain_id=1, unit="CDU", kbd=Decimal("40")), outage(chain_id=2, kbd=None)]
    restarting = [
        outage(chain_id=3, unit="FCC", kbd=Decimal("90")),
        outage(chain_id=4, unit="VDU", kbd=Decimal("20")),
    ]
    data = facts(figures(ongoing=ongoing, restarting=restarting))
    assert [(r["unit"], r["kbd"]) for r in data["largest_open"]] == [
        ("FCC", "90"),
        ("CDU", "40"),
        ("VDU", "20"),
    ]


def test_largest_open_puts_capacity_not_stated_last() -> None:
    ongoing = [outage(chain_id=1, unit="CDU", kbd=None)]
    restarting = [outage(chain_id=3, unit="FCC", kbd=Decimal("5"))]
    data = facts(figures(ongoing=ongoing, restarting=restarting))
    assert [r["unit"] for r in data["largest_open"]] == ["FCC", "CDU"]


def test_the_summary_facts_hold_no_article_text() -> None:
    data = facts(figures(new=[outage(cause="fire said the spokesman")]))
    assert "spokesman" not in str(data)


def eia_figures(direction: str, change: str) -> Figures:
    row = {
        "series": "eia.us_refinery_utilisation_pct",
        "observed_on": date(2026, 11, 20),
        "value": Decimal("91.2"),
        "unit": "percent",
        "previous_observed_on": date(2026, 11, 13),
        "previous_value": Decimal("90.1"),
        "change": Decimal(change),
        "direction": direction,
        "is_new": True,
    }
    return figures(eia=[row])


def test_a_summary_must_follow_the_direction_of_change() -> None:
    down = facts(eia_figures("down", "-1.1"))
    assert down["us_refinery_utilisation_change"] == "1.1"
    one = "Refineries have 255.5 kb/d offline across 2 outages."
    fell = summary(one, "US utilisation was down 1.1 points at 91.2 percent.")
    rose = summary(one, "US utilisation rose 1.1 points.")
    climbed = summary(one, "US utilisation climbed 1.1 points to 91.2 percent.")
    was_up = summary(one, "US utilisation was up 1.1 points.")
    assert check(fell, down) is not None
    assert refusal(rose, down) == "direction"
    assert refusal(climbed, down) == "move"
    assert refusal(was_up, down) == "move"
    no_number = summary(one, "US refinery utilisation climbed to 91.2 percent.")
    went_up = summary(one, "US utilisation went up to 91.2 percent.")
    assert refusal(no_number, down) == "move"
    assert refusal(went_up, down) == "move"
    assert check(was_up, facts(eia_figures("up", "1.1"))) is not None


@pytest.mark.parametrize(
    "two",
    [
        "Two new outages were reported.",
        "Half of it is planned.",
        "One unit is down. Another is back.",
    ],
)
def test_number_words_and_extra_sentences_are_refused(two: str) -> None:
    one = "Refineries have 255.5 kb/d offline across 2 outages."
    assert check(summary(one, two), facts(figures())) is None


def test_the_model_line_shows_only_with_a_summary() -> None:
    plain = render.text(render.build(figures(), None))
    assert render.MODEL_LINE not in plain
    assert plain.count(render.FALLBACK) == 1
    told = render.text(render.build(figures(), "Some text."))
    assert render.MODEL_LINE in told


def test_an_unknown_start_is_flagged_on_every_section() -> None:
    row = outage(start_unknown=True, overdue=False)
    restarted = {**row, "back_on": date(2026, 11, 30), "days_down": 3}
    body = render.text(render.build(figures(new=[], ongoing=[row], restarted=[restarted]), None))
    assert "Since 29 Nov (start date not reported)." in body
    assert "start date not reported." in body
    assert "down 3 days" not in body


def test_a_restarting_line_shows_event_type_and_start() -> None:
    row = outage(
        unit="VDU",
        event_type="planned",
        start_date=date(2026, 11, 20),
        expected_restart_date=date(2026, 12, 3),
    )
    body = render.text(render.build(figures(new=[], restarting=[row]), None))
    assert (
        "Samplebay Refinery, Singapore. VDU, planned, 55.5 kb/d (stated)."
        " Since 20 Nov. Expected back by 3 Dec. Confidence medium."
    ) in body
    unknown = outage(start_unknown=True, expected_restart_date=date(2026, 12, 3))
    body = render.text(render.build(figures(new=[], restarting=[unknown]), None))
    assert "Since 29 Nov (start date not reported). Expected back by 3 Dec." in body


def flare_row(refinery: str | None, approximate: bool | None, count: int) -> dict[str, Any]:
    return {
        "flare_day": date(2026, 11, 29),
        "refinery": refinery,
        "approximate": approximate,
        "flagged_count": count,
    }


FLARED = [
    flare_row("Old Harbour Refinery", True, 2),
    flare_row("Testville Refinery", False, 2),
]


def test_flagged_plants_get_one_signal_line_after_the_outage_lists() -> None:
    note = render.build(figures(flare=FLARED), None)
    body = render.text(note)
    assert (
        "Flare signal (not an outage), UTC day 29 Nov: 2 plants above their own normal:"
        " Old Harbour Refinery (approximate footprint), Testville Refinery."
    ) in body
    titles = [s.title for s in note.sections]
    assert titles[-1] == "FLARE SIGNAL"
    outage_lines = [line.text for s in note.sections[:-1] for line in s.lines]
    assert not any("Old Harbour" in text for text in outage_lines)
    assert "Old Harbour Refinery (approximate footprint)" in render.html_body(note)


def test_one_flagged_plant_reads_singular() -> None:
    body = render.text(
        render.build(figures(flare=[flare_row("Old Harbour Refinery", True, 1)]), None)
    )
    assert "1 plant above its own normal: Old Harbour Refinery (approximate footprint)." in body


def test_a_scored_day_with_no_flag_says_so() -> None:
    body = render.text(render.build(figures(flare=[flare_row(None, None, 0)]), None))
    assert "Flare signal (not an outage), UTC day 29 Nov: no plants above their own normal." in body


def test_no_scored_day_means_no_flare_section() -> None:
    note = render.build(figures(), None)
    assert "FLARE SIGNAL" not in [s.title for s in note.sections]
    assert "Flare" not in render.text(note)


def test_the_flare_signal_changes_no_total_and_no_summary_fact() -> None:
    plain = render.build(figures(), None)
    flared = render.build(figures(flare=FLARED), None)
    assert flared.header == plain.header
    assert [f for f in flared.footer if f != render.FLARE_CREDIT] == list(plain.footer)
    assert flared.subject == plain.subject
    assert facts(figures(flare=FLARED)) == facts(figures())
    assert "Old Harbour" not in str(facts(figures(flare=FLARED)))


def test_the_firms_credit_shows_only_with_the_flare_section() -> None:
    flared = render.build(figures(flare=FLARED), None)
    assert render.FLARE_CREDIT in flared.footer
    assert "Flare detections: NASA FIRMS VIIRS." in render.html_body(flared)
    assert render.FLARE_CREDIT not in render.build(figures(), None).footer
