import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest

from refinery_watch.db.events import NewEventRow, Review, Written
from refinery_watch.extract import golden as golden_module
from refinery_watch.extract.golden import (
    FieldScore,
    GoldArticle,
    GoldenSet,
    GoldEvent,
    MaxUsdRefused,
    PredictedEvent,
    RunFacts,
    SetScore,
    load_golden,
    pair_fields,
    parse_max_usd,
    render_json,
    render_markdown,
    score,
)
from refinery_watch.extract.resolve import Corroborated, KeptRefused, Resolution
from refinery_watch.extract.schema import ExtractedEvent
from refinery_watch.llm.client import CallOutcome

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "extract" / "golden_invented.json"
UNIT_IDS = {"CDU": 11, "VDU": 12, "FCC": 13}
WRITTEN = Written(1, 1, None)
LONG = "x" * 300
FIELDS = ["unit_code", "event_type", "capacity_affected_kbd", "start_date"]


def pred(
    unit: str | None = "CDU",
    event_type: str = "unplanned",
    kbd: float | None = None,
    stated: bool = True,
    start: date | None = None,
    restart: date | None = None,
    *,
    refinery: str = "R9001",
    resolution: Resolution | None = WRITTEN,
    rejected: bool = False,
    confidence: str = "medium",
    basis: str | None = None,
    row_kbd: Decimal | None = None,
) -> PredictedEvent:
    event = ExtractedEvent(
        refinery_id=refinery,
        unit_code=unit,  # type: ignore[arg-type]
        unit_label=None,
        event_type=event_type,  # type: ignore[arg-type]
        capacity_affected_kbd=kbd,
        capacity_stated_in_text=stated,
        start_date=start,
        expected_restart_date=restart,
        cause=LONG[:200],
        evidence=LONG,
        source_kind="company_statement",
    )
    if rejected:
        return PredictedEvent(event, None, None)
    stated_kbd = Decimal(str(kbd)) if stated and kbd is not None else None
    row = NewEventRow(
        event_type=event_type,  # type: ignore[arg-type]
        refinery_id=refinery,
        refinery_unit_id=UNIT_IDS.get(unit or ""),
        whole_plant=unit == "UTIL",
        start_date=start or date(2026, 9, 25),
        confidence=confidence,  # type: ignore[arg-type]
        capacity_basis=(basis or ("stated" if stated_kbd is not None else "not_stated")),  # type: ignore[arg-type]
        match_score=100,
        capacity_affected_kbd=row_kbd if row_kbd is not None else stated_kbd,
        start_unknown=start is None,
        expected_restart_date=restart,
    )
    return PredictedEvent(event, row, resolution)


def gold(
    unit: str = "CDU",
    event_type: str = "unplanned",
    kbd: str | None = None,
    start: date | None = None,
    restart: date | None = None,
    rule: int = 1,
    refinery: str = "R9001",
) -> GoldEvent:
    return GoldEvent(
        refinery, unit, event_type, Decimal(kbd) if kbd else None, rule, start, restart, "medium"
    )


def golden() -> GoldenSet:
    return load_golden(FIXTURE)


def hand_predictions() -> dict[str, list[PredictedEvent]]:
    return {
        "g901": [
            pred("CDU", kbd=210, start=date(2026, 9, 2), confidence="high"),
            pred(
                "CDU",
                kbd=5.5,
                start=date(2026, 9, 21),
                restart=date(2026, 10, 1),
                resolution=KeptRefused(1, Review("supersedes_not_current", "moved")),
            ),
            pred("VDU", "planned", stated=False, rejected=True),
        ],
        "g903": [
            pred(
                "UTIL",
                stated=False,
                start=date(2026, 9, 26),
                refinery="R9003",
                resolution=Corroborated(5, 6),
                confidence="low",
                basis="plant_nameplate",
                row_kbd=Decimal(300),
            )
        ],
    }


def by_field(scores: tuple[FieldScore, ...]) -> dict[str, FieldScore]:
    return {s.field: s for s in scores}


def counts(s: FieldScore) -> tuple[int, int, int, int, int, int, int]:
    return (s.predicted, s.expected, s.correct, s.exact, s.pairs, s.pair_agree, s.null_null)


def test_the_invented_golden_file_loads() -> None:
    g = golden()
    assert [a.id for a in g.articles] == ["g901", "g902", "g903"]
    assert g.expected_rows == 5


def test_event_and_set_scores_by_hand() -> None:
    report = score(golden(), hand_predictions())
    assert report.events_extracted == SetScore(4, 4, 5)
    assert report.events_written == SetScore(3, 3, 5)
    assert (report.events_written.precision, report.events_written.recall) == (1.0, 0.6)
    assert report.refinery == SetScore(2, 2, 2)
    assert report.unit == SetScore(2, 2, 4)
    assert report.confidence_agreement == (2, 3)
    assert report.negatives_held == (1, 1)


def test_stage_two_fields_by_hand() -> None:
    fields = by_field(score(golden(), hand_predictions()).fields_written)
    assert list(fields) == FIELDS
    assert counts(fields["unit_code"]) == (3, 5, 3, 3, 3, 3, 0)
    assert counts(fields["event_type"]) == (3, 5, 3, 3, 3, 3, 0)
    assert counts(fields["capacity_affected_kbd"]) == (3, 3, 3, 1, 3, 3, 0)
    assert counts(fields["start_date"]) == (3, 4, 3, 1, 3, 3, 0)
    assert fields["start_date"].recall == 0.75


def test_stage_one_fields_by_hand() -> None:
    fields = by_field(score(golden(), hand_predictions()).fields_extracted)
    assert list(fields) == FIELDS
    assert counts(fields["capacity_affected_kbd"]) == (2, 3, 2, 0, 4, 3, 1)
    assert counts(fields["start_date"]) == (3, 4, 3, 1, 4, 4, 1)


def test_planned_against_unplanned_pairs_as_an_event_type_miss() -> None:
    g = [GoldEvent("R9001", "CDU", "planned", Decimal(200), 1, date(2026, 9, 1), None, "high")]
    p = [pred("CDU", "unplanned", kbd=200, start=date(2026, 9, 1))]
    assert pair_fields(g, p) == [(0, 0)]
    report = score(_set(g), {"a": p})
    assert report.events_extracted == SetScore(0, 1, 1)
    fields = by_field(report.fields_extracted)
    assert fields["event_type"].correct == 0
    assert fields["unit_code"].correct == 1
    assert fields["capacity_affected_kbd"].correct == 1
    assert fields["start_date"].correct == 1
    assert [(m.stage, m.field) for m in report.field_misses] == [
        ("extracted", "event_type"),
        ("written", "event_type"),
    ]


def test_an_outage_and_a_restart_never_pair() -> None:
    assert pair_fields([gold()], [pred("CDU", "restart", stated=False)]) == []


def test_the_closer_start_date_wins_between_two_gold_rows() -> None:
    g = [gold(start=date(2026, 9, 1)), gold(start=date(2026, 9, 20))]
    assert pair_fields(g, [pred(start=date(2026, 9, 19))]) == [(1, 0)]


def test_same_unit_beats_a_closer_date() -> None:
    g = [gold("VDU", start=date(2026, 9, 10)), gold("CDU", start=date(2026, 9, 1))]
    assert pair_fields(g, [pred("CDU", start=date(2026, 9, 10))]) == [(1, 0)]


def test_ties_fall_to_the_lower_gold_index() -> None:
    g = [gold(start=date(2026, 9, 1)), gold(start=date(2026, 9, 1))]
    assert pair_fields(g, [pred(start=date(2026, 9, 1))]) == [(0, 0)]


def _set(events: list[GoldEvent]) -> GoldenSet:
    return GoldenSet((GoldArticle("a", "hp_news", date(2026, 9, 25), "", tuple(events)),))


def _one_field(g: GoldEvent, p: PredictedEvent, name: str) -> FieldScore:
    return by_field(score(_set([g]), {"a": [p]}).fields_extracted)[name]


@pytest.mark.parametrize(
    ("gold_kbd", "pred_kbd", "correct", "exact"),
    [
        ("200", 220.0, 1, 0),
        ("200", 220.1, 0, 0),
        ("200", 180.0, 1, 0),
        ("5", 5.5, 1, 0),
        ("5", 5.6, 0, 0),
        ("200", 200.0, 1, 1),
    ],
)
def test_capacity_tolerance(gold_kbd: str, pred_kbd: float, correct: int, exact: int) -> None:
    s = _one_field(gold(kbd=gold_kbd), pred(kbd=pred_kbd), "capacity_affected_kbd")
    assert (s.correct, s.exact) == (correct, exact)


@pytest.mark.parametrize(("pred_day", "correct", "exact"), [(2, 1, 0), (3, 0, 0), (1, 1, 1)])
def test_date_tolerance(pred_day: int, correct: int, exact: int) -> None:
    s = _one_field(gold(start=date(2026, 9, 1)), pred(start=date(2026, 9, pred_day)), "start_date")
    assert (s.correct, s.exact) == (correct, exact)


def test_start_unknown_against_a_gold_null_is_a_null_null_pair() -> None:
    report = score(_set([gold(start=None)]), {"a": [pred(start=None)]})
    s = by_field(report.fields_written)["start_date"]
    assert (s.predicted, s.correct, s.pair_agree, s.null_null) == (0, 0, 1, 1)


def test_an_unpaired_prediction_counts_against_precision_only() -> None:
    report = score(_set([]), {"a": [pred(kbd=100)]})
    s = by_field(report.fields_extracted)["capacity_affected_kbd"]
    assert (s.predicted, s.expected, s.correct) == (1, 0, 0)
    assert s.recall is None


def test_an_unpaired_gold_row_counts_against_recall_of_every_set_field() -> None:
    report = score(_set([gold(kbd="100", start=date(2026, 9, 1))]), {})
    fields = by_field(report.fields_extracted)
    for name in ("unit_code", "event_type", "capacity_affected_kbd", "start_date"):
        assert fields[name].expected == 1
    assert fields["unit_code"].precision is None
    assert "| unit_code | exact | 0 | 1 | 0 | 0 | n/a | 0.000 |" in render_markdown(report)


def test_stage_one_drops_a_figure_not_stated_in_text() -> None:
    s = _one_field(gold(kbd="100"), pred(kbd=100, stated=False), "capacity_affected_kbd")
    assert (s.predicted, s.correct) == (0, 0)


def test_stage_two_leaves_out_rejected_rows_and_scores_corroborations() -> None:
    rejected = pred(kbd=100, start=date(2026, 9, 1), rejected=True)
    corroborated = pred(kbd=100, start=date(2026, 9, 1), resolution=Corroborated(1, 1))
    g = [gold(kbd="100", start=date(2026, 9, 1))]
    assert score(_set(g), {"a": [rejected]}).events_written == SetScore(0, 0, 1)
    report = score(_set(g), {"a": [corroborated]})
    assert report.events_written == SetScore(1, 1, 1)
    assert by_field(report.fields_written)["capacity_affected_kbd"].correct == 1


def test_reports_list_fields_in_order_and_hold_no_text(tmp_path: Path) -> None:
    facts = RunFacts(run_at=datetime(2026, 11, 15, tzinfo=UTC), cost_usd=Decimal("0.004"))
    report = score(golden(), hand_predictions(), facts=facts)
    markdown = render_markdown(report)
    data = json.loads(render_json(report))
    assert [f["field"] for f in data["fields_written"]] == FIELDS
    assert [f["field"] for f in data["fields_extracted"]] == FIELDS
    for gone in ("capacity_basis", "expected_restart_date"):
        assert f"| {gone} |" not in markdown
    assert "within 10%" in markdown
    stage_two = markdown.split("## Fields, stage 2 (written)")[1].split("## Fields, stage 1")[0]
    order = [stage_two.index(f"| {f['field']} |") for f in data["fields_written"]]
    assert order == sorted(order)
    for miss in report.field_misses:
        for value in (miss.gold, miss.predicted):
            assert value is None or len(value) <= 32
    for text in (markdown, render_json(report)):
        assert "x" * 33 not in text
        assert "Invented headline" not in text
    assert data["max_usd"] == "2.00"
    assert data["events_written"]["recall"] == 0.6
    assert "cap_usd: 2.00" in markdown


def test_parse_max_usd_defaults_and_accepts() -> None:
    assert parse_max_usd(None) == Decimal("2.00")
    assert parse_max_usd("2.00") == Decimal("2.00")
    assert parse_max_usd("0.10") == Decimal("0.10")
    assert parse_max_usd("0.000001") == Decimal("0.000001")


@pytest.mark.parametrize(
    "text", ["2.01", "2.000001", "0", "-1", "abc", "NaN", "Infinity", "0.0000001", "1.0000000"]
)
def test_parse_max_usd_refuses(text: str) -> None:
    with pytest.raises(MaxUsdRefused, match=r"2[.]00"):
        parse_max_usd(text)


class Recorder:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def hook(self, name: str) -> Any:
        def record(*args: object, **kwargs: object) -> Any:
            self.calls.append(name)
            raise AssertionError(f"{name} was called")

        return record


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> Recorder:
    rec = Recorder()
    for name in ("_setting", "load_golden", "run_golden", "_admin", "_open", "anthropic_api"):
        monkeypatch.setattr(golden_module, name, rec.hook(name))
    return rec


@pytest.mark.parametrize("mode", [["--replay", "somewhere"], ["--live", "--yes"]])
def test_a_max_usd_over_the_ceiling_exits_two_before_anything(
    recorder: Recorder, mode: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert golden_module.main([*mode, "--max-usd", "2.01"]) == 2
    assert recorder.calls == []
    assert "2.00" in capsys.readouterr().err


def test_live_without_yes_is_refused(recorder: Recorder) -> None:
    assert golden_module.main(["--live"]) == 2
    assert recorder.calls == []


def test_a_non_loopback_database_is_refused_before_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = {
        "GOLDEN_PATH": "golden.json",
        "GOLDEN_FIXTURES_DIR": "pages",
        "GOLDEN_DATABASE_URL": "postgresql://u:p@db.example.com/x",
    }
    ran: list[str] = []
    monkeypatch.setattr(golden_module, "_setting", lambda name: settings.get(name, ""))
    monkeypatch.setattr(golden_module, "run_golden", lambda *a, **k: ran.append("run"))
    assert golden_module.main(["--replay", "somewhere"]) == 2
    assert ran == []


def test_an_unset_database_url_is_refused_by_name(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = {"GOLDEN_PATH": "golden.json", "GOLDEN_FIXTURES_DIR": "pages"}
    ran: list[str] = []
    monkeypatch.setattr(golden_module, "_setting", lambda name: settings.get(name, ""))
    monkeypatch.setattr(golden_module, "run_golden", lambda *a, **k: ran.append("run"))
    assert golden_module.main(["--replay", "somewhere"]) == 2
    assert ran == []
    assert "GOLDEN_DATABASE_URL is not set" in capsys.readouterr().err


def test_the_runner_holds_no_database_url() -> None:
    # Deliberate guard: a default URL with a credential must not come back into the source.
    source = Path(golden_module.__file__).read_text(encoding="utf-8")
    assert "postgresql://" not in source
    assert not hasattr(golden_module, "DEFAULT_DATABASE_URL")


def test_a_failed_outcome_save_is_logged_not_raised(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    blocked = tmp_path / "a-file"
    blocked.write_text("x", encoding="utf-8")
    client = golden_module.GoldenClient(
        cast(Any, object()), cap_usd=Decimal("2.00"), eval_run_id=1, prices={}, save_dir=blocked
    )
    client.article = "g901"
    outcome = CallOutcome("ok", "m", 1, 1, Decimal(0), False, None, None, None, None)
    client._save(outcome)
    assert "could not save the outcome for g901" in caplog.text


GOOD_URL = "postgresql://owner:pw@127.0.0.1:5432/refinery_watch_test"


@pytest.mark.parametrize(
    "url",
    [
        GOOD_URL,
        "postgresql://owner:pw@localhost/db?sslmode=disable&connect_timeout=5",
        "postgresql://owner:pw@[::1]:5432/db?application_name=golden",
        "postgresql://owner:pw@127.0.0.1/db?hostaddr=127.0.0.1",
    ],
)
def test_loopback_urls_are_accepted(url: str) -> None:
    golden_module.require_loopback(url)


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://owner:pw@db.example.com/db",
        "postgresql://owner:pw@127.0.0.1,db.example.com/db",
        "postgresql://owner:pw@127.0.0.1/db?host=db.example.com",
        "postgresql://owner:pw@127.0.0.1/db?hostaddr=10.0.0.5",
        "postgresql://owner:pw@127.0.0.1/db?service=prod",
        "postgresql://owner:pw@127.0.0.1/db?options=-csearch_path%3Dx",
        "postgresql:///db",
        "not a url at all = =",
    ],
)
def test_other_urls_are_refused(url: str) -> None:
    with pytest.raises(golden_module.GoldenRefused) as info:
        golden_module.require_loopback(url)
    assert info.value.exit_code == 2


@pytest.mark.parametrize("name", ["PGHOSTADDR", "PGHOST", "PGSERVICE", "PGSERVICEFILE"])
def test_redirecting_environment_is_refused(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setenv(name, "10.10.0.5")
    with pytest.raises(golden_module.GoldenRefused, match=name):
        golden_module.require_loopback(GOOD_URL)


class PeerStub:
    def __init__(self, hostaddr: str) -> None:
        self.info = type("Info", (), {"hostaddr": hostaddr})()
        self.closed = False

    def close(self) -> None:
        self.closed = True


def test_a_connection_that_landed_off_loopback_is_closed_and_refused() -> None:
    far = PeerStub("10.0.0.5")
    with pytest.raises(golden_module.GoldenRefused):
        golden_module.require_loopback_peer(cast(Any, far))
    assert far.closed
    near = PeerStub("::1")
    assert golden_module.require_loopback_peer(cast(Any, near)) is near
    assert not near.closed


def test_the_default_out_dir_sits_beside_the_golden_file(tmp_path: Path) -> None:
    golden_file = tmp_path / "research" / "golden" / "golden_v0.json"
    assert golden_module.default_out_dir(golden_file) == golden_file.resolve().parent / "runs"


def test_main_passes_golden_out_dir_to_the_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = {
        "GOLDEN_PATH": str(tmp_path / "golden.json"),
        "GOLDEN_FIXTURES_DIR": str(tmp_path / "pages"),
        "GOLDEN_OUT_DIR": str(tmp_path / "elsewhere"),
        "GOLDEN_DATABASE_URL": GOOD_URL,
    }
    seen: dict[str, Any] = {}

    def fake_run(*args: object, **kwargs: Any) -> Any:
        seen.update(kwargs)
        raise golden_module.GoldenRefused("stop here", 1)

    monkeypatch.setattr(golden_module, "_setting", lambda name: settings.get(name, ""))
    monkeypatch.setattr(golden_module, "run_golden", fake_run)
    assert golden_module.main(["--replay", str(tmp_path)]) == 1
    assert seen["out_dir"] == tmp_path / "elsewhere"
    del settings["GOLDEN_OUT_DIR"]
    golden_module.main(["--replay", str(tmp_path)])
    assert seen["out_dir"] == tmp_path.resolve() / "runs"


def test_the_repository_root_and_its_children_are_refused() -> None:
    for inside in (golden_module.REPO_ROOT, golden_module.REPO_ROOT / "docs" / "specs"):
        with pytest.raises(golden_module.GoldenRefused):
            golden_module.require_outside_repo(inside)
