"""Event study, end to end on invented golden events and generated FIRMS CSVs. No network."""

import json
import math
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

import httpx
import pytest
from tests.sources.helpers import Clock, make_fetcher

from refinery_watch.db.migrations.versions.r0009_flare_signal import THRESHOLD_SEED
from refinery_watch.extract.golden import load_golden
from refinery_watch.flare import study
from refinery_watch.flare.__main__ import main as flare_main
from refinery_watch.flare.fetch import FetchPlan
from refinery_watch.flare.firms import (
    BASE,
    Detection,
    FirmsResponseError,
    QueryBox,
    area_path,
    parse_availability,
)
from refinery_watch.flare.footprints import read_locations
from refinery_watch.flare.geometry import BBox
from refinery_watch.flare.study import Progress
from refinery_watch.sources.http import FetchError, HostBlocked

KEY = "Kq7" * 10
NOW = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
PLANTS = {"R9001": (29.745, -95.012), "R9002": (51.9, 4.3), "R9003": (1.27, 103.7)}
HEADER = (
    "latitude,longitude,bright_ti4,scan,track,acq_date,acq_time,satellite,instrument,"
    "confidence,version,bright_ti5,frp,daynight\n"
)
AVAILABILITY = (
    "data_id,min_date,max_date\n"
    "VIIRS_NOAA20_NRT,2018-01-01,2026-11-30\n"
    "VIIRS_NOAA20_SP,2018-01-01,2026-08-31\n"
    "VIIRS_NOAA21_NRT,2024-01-17,2026-11-30\n"
    "VIIRS_SNPP_NRT,2012-01-19,2026-11-01\n"
    "VIIRS_SNPP_SP,2012-01-19,2026-08-31\n"
)
# Fires per plant: (UTC day, hhmm, FRP in MW), all seen by NOAA-20.
FIRES: Mapping[str, Sequence[tuple[date, str, str]]] = {
    "R9001": [(date(2026, 6, 10), "0742", "50.0"), (date(2026, 5, 1), "0700", "40.0")],
    "R9002": [(date(2026, 7, 2), "1330", "80.0"), (date(2026, 5, 22), "0700", "60.0")],
    "R9003": [],
}


def _event(rid: str, kind: str, start: str | None, unit: str = "CDU") -> dict[str, object]:
    return {"refinery_id": rid, "unit_code": unit, "event_type": kind, "start_date": start}


def _article(aid: str, published: str, *events: dict[str, object]) -> dict[str, object]:
    return {
        "id": aid,
        "source_id": "hp_news",
        "headline": "h",
        "published": published,
        "expected_events": list(events),
    }


def golden_file(tmp_path: Path) -> Path:
    articles = [
        # Flags two days before the news.
        _article("t001", "2026-06-12", _event("R9001", "unplanned", "2026-06-10")),
        # Flags a day after the news.
        _article("t002", "2026-07-01", _event("R9002", "unplanned", "2026-07-01")),
        # Never flags.
        _article("t003", "2026-05-03", _event("R9003", "unplanned", "2026-05-01")),
        # A restart near a fire, so that day is not quiet. An unplanned row with no start date.
        _article(
            "t004",
            "2026-05-21",
            _event("R9002", "restart", "2026-05-20"),
            _event("R9003", "unplanned", None, "FCC"),
        ),
        # A second article on the first event: the earliest stays first news.
        _article("t005", "2026-06-15", _event("R9001", "unplanned", "2026-06-10")),
    ]
    path = tmp_path / "golden.json"
    path.write_text(json.dumps({"articles": articles}), encoding="utf-8")
    return path


def locations_file(tmp_path: Path) -> Path:
    path = tmp_path / "locations.csv"
    rows = ["refinery_id,lat,lon,radius_m,osm_ref,source_url,verified"]
    rows += [f"{rid},{lat},{lon},2500,,,no" for rid, (lat, lon) in PLANTS.items()]
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return path


class FakeFirms:
    """Builds each reply from FIRES. `block_after` R9002 replies, FIRMS blocks the host."""

    def __init__(self, block_after: int | None = None, key: str = KEY) -> None:
        self.calls: list[str] = []
        self.block_after = block_after
        self.r9002 = 0
        self.key = key

    def availability(self) -> bytes:
        self.calls.append("availability")
        return AVAILABILITY.encode()

    def area(self, plan: FetchPlan) -> bytes:
        if plan.box.bbox.contains(*PLANTS["R9002"]):
            self.r9002 += 1
        if self.block_after is not None and self.r9002 > self.block_after:
            path = area_path(self.key, plan.satellite, plan.product, plan.box.bbox, 1, plan.start)
            raise HostBlocked("http_403", BASE + path, 403)
        self.calls.append(study.cache_name(plan))
        rows = [HEADER]
        if plan.satellite != "NOAA20":
            return "".join(rows).encode()
        for rid, (lat, lon) in PLANTS.items():
            if not plan.box.bbox.contains(lat, lon):
                continue
            for day, clock, frp in FIRES[rid]:
                if day in plan.days():
                    rows.append(
                        f"{lat},{lon},330.5,0.39,0.36,{day},{clock},N20,VIIRS,n,2.0,295.1,{frp},N\n"
                    )
        return "".join(rows).encode()


def run(
    tmp_path: Path, client: FakeFirms, out: Path | None = None
) -> tuple[list[study.EventResult], study.QuietTally, study.RunTally, int]:
    golden = load_golden(golden_file(tmp_path))
    locations = read_locations(locations_file(tmp_path))
    cfg = study.StudyConfig(
        tmp_path / "state",
        out or tmp_path / "results.md",
        Decimal("3.50"),
        1,
        "signal",
        NOW.date(),
        NOW,
    )
    clock = Clock()
    limiter = study.RateLimiter(monotonic=clock.monotonic, sleep=clock.sleep)
    results, quiet, tally, _progress = study.run_study(
        study.sample(golden), locations, client, limiter, cfg, KEY
    )
    return results, quiet, tally, limiter.calls


def by_plant(results: Sequence[study.EventResult]) -> dict[str, study.EventResult]:
    return {r.event.refinery_id: r for r in results}


def test_sample_counts_unplanned_rows_with_a_start(tmp_path: Path) -> None:
    s = study.sample(load_golden(golden_file(tmp_path)))
    assert s.unplanned_rows == 5
    assert s.no_start == 1
    assert [e.event_id for e in s.events] == ["t003#1", "t001#1", "t002#1"]
    first = s.events[1]
    assert first.articles == ("t001", "t005")
    assert first.first_news == datetime(2026, 6, 12, 12, 0, tzinfo=UTC)
    assert s.starts["R9002"] == {date(2026, 7, 1), date(2026, 5, 20)}


def test_one_flags_before_the_news_one_after_and_one_never(tmp_path: Path) -> None:
    results, _quiet, tally, _calls = run(tmp_path, FakeFirms())
    found = by_plant(results)
    early, late, never = found["R9001"], found["R9002"], found["R9003"]
    assert all(r.status == "done" for r in results)
    assert all(r.scored_days == study.BEFORE_DAYS + study.AFTER_DAYS + 1 for r in results)

    assert early.flagged and early.flagged_near_start
    assert early.first_flag is not None
    assert early.first_flag.day == date(2026, 6, 10)
    assert early.first_flag.available_at == datetime(2026, 6, 10, 10, 42, tzinfo=UTC)
    assert early.first_flag.z == pytest.approx(math.log(51) / 0.5)
    assert early.lead_hours == pytest.approx(-49.3)

    assert late.flagged
    assert late.first_flag is not None
    assert late.first_flag.available_at == datetime(2026, 7, 2, 16, 30, tzinfo=UTC)
    assert late.lead_hours == pytest.approx(28.5)

    assert not never.flagged
    assert never.first_flag is None
    assert never.lead_hours is None
    assert tally.failures == 0


def test_a_flag_on_a_quiet_day_is_a_false_alarm(tmp_path: Path) -> None:
    _results, quiet, _tally, _calls = run(tmp_path, FakeFirms())
    # Each plant has 60 days with a full baseline before its event window. R9002 loses the
    # 15 within a week of its golden restart.
    assert quiet.plants == 3
    assert quiet.quiet_plant_days == 60 + 45 + 60
    # R9001 on 1 May. R9002 on 22 May is within a week of a golden restart, so not quiet.
    assert quiet.false_alarms == 1


def test_results_table_states_the_sample(tmp_path: Path) -> None:
    out = tmp_path / "out" / "results.md"
    results, quiet, tally, _calls = run(tmp_path, FakeFirms(), out)
    golden = study.sample(load_golden(golden_file(tmp_path)))
    progress = Progress.load(tmp_path / "state" / "progress.json")
    cfg = study.StudyConfig(tmp_path, out, Decimal("3.50"), 1, "signal", NOW.date(), NOW)
    text = study.render(results, quiet, tally, progress, golden, cfg)
    assert "Sample: 3 golden unplanned events with a known start date (of 5" in text
    assert (
        "| t001#1 | R9001 | CDU | 2026-06-10 | done | 34 | 34/0/0 | yes | 2026-06-10 10:42 |"
        " 7.86 | -49.3 | 2026-06-10 10:42 | -49.3 | 2026-06-12 12:00 |"
    ) in text
    assert "| 28.5 | 2026-07-02 16:30 | 28.5 |" in text
    assert "| no | - | - | - | - | - |" in text
    assert "First flag, day -3 to +3 (UTC)" in text
    assert "Lead or lag (h), day -30 to +3" in text
    assert "near-real-time (NRT) is used where it has not" in text
    assert "Retries the fetcher makes after a 429 or 5xx reply are not counted" in text
    assert "Flagged quiet plant-days (false alarms): 1." in text


def test_an_interrupted_run_resumes_without_asking_again(tmp_path: Path) -> None:
    first = FakeFirms(block_after=5)
    results, _quiet, tally, _calls = run(tmp_path, first)
    status = {r.event.refinery_id: r.status for r in results}
    assert status == {"R9001": "done", "R9002": "incomplete", "R9003": "incomplete"}
    assert any("rerun to resume" in n for n in tally.notes)
    assert KEY not in " ".join(tally.notes)

    second = FakeFirms()
    results, _quiet, tally, _calls = run(tmp_path, second)
    assert all(r.status == "done" for r in results)
    assert not set(first.calls) & set(second.calls)
    assert tally.cached == 1 + 5  # availability and the five R9002 replies; R9001 is skipped

    third = FakeFirms()
    again, _quiet, tally, _calls = run(tmp_path, third)
    assert third.calls == []
    assert tally.transactions == 0
    assert again == results


def test_transactions_are_counted_through_the_limiter(tmp_path: Path) -> None:
    client = FakeFirms()
    _results, _quiet, tally, calls = run(tmp_path, client)
    assert tally.transactions == len(client.calls) == calls
    progress = Progress.load(tmp_path / "state" / "progress.json")
    assert progress.transactions == len(client.calls)


def test_rate_limiter_spaces_and_caps_calls() -> None:
    clock = Clock()
    limiter = study.RateLimiter(
        max_calls=3, window_s=10.0, min_gap_s=1.0, monotonic=clock.monotonic, sleep=clock.sleep
    )
    starts = []
    for _ in range(5):
        limiter.wait()
        starts.append(clock.t)
    assert starts[1] - starts[0] == pytest.approx(1.0)
    assert starts[2] - starts[1] == pytest.approx(1.0)
    assert starts[3] - starts[0] == pytest.approx(10.0)
    assert limiter.calls == 5
    in_any_window = max(sum(1 for t in starts if s <= t < s + 10.0) for s in starts)
    assert in_any_window <= 3


def test_default_rate_is_well_under_the_firms_limit() -> None:
    assert study.RATE_MAX * (600.0 / study.RATE_WINDOW_S) <= 5000 / 5
    assert study.MIN_GAP_S >= 1.0


def test_plans_use_a_fixed_grid_and_switch_from_sp_to_nrt() -> None:
    box = QueryBox(BBox(-95.1, 29.7, -94.9, 29.8), ("R9001",))
    availability = parse_availability(AVAILABILITY.encode())
    days = [date(2026, 8, 28) + timedelta(days=i) for i in range(8)]
    plans = study.plans_for(box, days, availability)
    for plan in plans:
        cell = {(d - study.GRID_EPOCH).days // 5 for d in plan.days()}
        assert len(cell) == 1
        assert plan.range_days <= 5
    covered = {(p.satellite, d): p.product for p in plans for d in p.days()}
    assert covered[("NOAA20", date(2026, 8, 31))] == "SP"
    assert covered[("NOAA20", date(2026, 9, 1))] == "NRT"
    assert {s for s, _d in covered} == {"SNPP", "NOAA20"}


def test_noaa21_is_asked_for_only_from_2_november() -> None:
    box = QueryBox(BBox(-95.1, 29.7, -94.9, 29.8), ("R9001",))
    availability = parse_availability(AVAILABILITY.encode())
    days = [date(2026, 10, 30) + timedelta(days=i) for i in range(6)]
    covered = {(p.satellite, d) for p in study.plans_for(box, days, availability) for d in p.days()}
    assert ("SNPP", date(2026, 11, 1)) in covered
    assert ("SNPP", date(2026, 11, 2)) not in covered
    assert ("NOAA21", date(2026, 11, 2)) in covered
    assert ("NOAA21", date(2026, 11, 1)) not in covered


def test_default_thresholds_match_the_seeded_rows() -> None:
    for kind, (z_min, min_detections) in study.THRESHOLDS.items():
        assert f"('{kind}', {z_min}, {min_detections}," in THRESHOLD_SEED


def test_median_is_percentile_cont() -> None:
    assert study._median([3.0, 1.0, 2.0]) == 2.0
    assert study._median([4.0, 1.0, 2.0, 3.0]) == 2.5


def test_a_day_needs_both_satellites_and_prefers_sp() -> None:
    box = QueryBox(BBox(-95.1, 29.7, -94.9, 29.8), ("R9001",))
    day = date(2026, 3, 1)
    data = study.PlantData()
    data.add(FetchPlan("SNPP", "NRT", box, day, 1), [])
    assert study.day_figures(data, [day]) == {}
    when = datetime(2026, 3, 1, 7, 0, tzinfo=UTC)
    nrt = Detection(29.75, -95.0, when, Decimal("9"), "n", "N")
    sp = Detection(29.75, -95.0, when, Decimal("4"), "n", "N")
    data.add(FetchPlan("NOAA20", "NRT", box, day, 1), [nrt])
    data.add(FetchPlan("NOAA20", "SP", box, day, 1), [sp])
    figures = study.day_figures(data, [day])
    assert figures[day] == study.DayFigures(1, Decimal("4.00"), when, ("NOAA20:SP", "SNPP:NRT"))


def test_replies_are_written_atomically_and_named_without_the_key(tmp_path: Path) -> None:
    run(tmp_path, FakeFirms())
    names = [p.name for p in (tmp_path / "state" / "firms").iterdir()]
    assert names
    assert not [n for n in names if n.endswith(".tmp")]
    assert all(KEY not in n for n in names)
    assert any(n.startswith("VIIRS_SNPP_SP_") for n in names)


def test_http_client_removes_the_key_from_the_reply() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=f"{HEADER}error for {KEY}\n".encode())

    fetcher, net, _clock = make_fetcher(handler)
    client = study.HttpFirmsClient(fetcher, KEY)
    box = QueryBox(BBox(-95.1, 29.7, -94.9, 29.8), ("R9001",))
    body = client.area(FetchPlan("NOAA20", "SP", box, date(2026, 3, 1), 5))
    assert KEY.encode() not in body
    assert "/VIIRS_NOAA20_SP/" in net.urls()[0]


def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: str | None = KEY) -> None:
    if key is None:
        monkeypatch.delenv("FIRMS_MAP_KEY", raising=False)
    else:
        monkeypatch.setenv("FIRMS_MAP_KEY", key)
    monkeypatch.setenv("CONTACT_EMAIL", "contact@example.com")
    monkeypatch.setenv("GOLDEN_PATH", str(golden_file(tmp_path)))
    monkeypatch.setenv("REFINERY_LOCATIONS_CSV_PATH", str(locations_file(tmp_path)))
    monkeypatch.delenv("FETCH_IPV6", raising=False)


class LeakyFirms(FakeFirms):
    """Fails one plant with an error whose URL holds the key."""

    def area(self, plan: FetchPlan) -> bytes:
        if plan.box.bbox.contains(*PLANTS["R9002"]):
            path = area_path(self.key, plan.satellite, plan.product, plan.box.bbox, 1, plan.start)
            raise FetchError("http_500", BASE + path, 500)
        return super().area(plan)


def factory(made: list[str]) -> Callable[[str, str], study.FirmsClient]:
    def make(key: str, email: str) -> study.FirmsClient:
        made.append(key)
        return LeakyFirms(key=key)

    return make


def test_the_key_is_never_printed_or_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env(monkeypatch, tmp_path)
    clock = Clock()
    made: list[str] = []
    out = tmp_path / "results.md"
    code = study.main(
        ["--state-dir", str(tmp_path / "state"), "--out", str(out)],
        client_factory=factory(made),
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        now=lambda: NOW,
    )
    assert made == [KEY]
    assert code == study.FAILED
    printed = capsys.readouterr()
    assert KEY not in printed.out + printed.err
    text = out.read_text(encoding="utf-8")
    assert "http_500" in text
    assert KEY not in text
    for path in (tmp_path / "state").rglob("*"):
        if path.is_file():
            assert KEY.encode() not in path.read_bytes()


def test_the_key_is_not_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    env(monkeypatch, tmp_path)
    clock = Clock()
    with caplog.at_level("INFO", logger="refinery_watch.flare"):
        study.main(
            ["--state-dir", str(tmp_path / "state"), "--out", str(tmp_path / "r.md")],
            client_factory=factory([]),
            monotonic=clock.monotonic,
            sleep=clock.sleep,
            now=lambda: NOW,
        )
    assert "study note=" in caplog.text
    assert KEY not in caplog.text


def test_an_unset_key_exits_with_a_clear_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env(monkeypatch, tmp_path, key=None)
    code = flare_main(["study", "--state-dir", str(tmp_path / "s"), "--out", str(tmp_path / "r")])
    assert code == study.USAGE
    assert "FIRMS_MAP_KEY is not set" in capsys.readouterr().err
    assert not (tmp_path / "r").exists()


def test_it_refuses_to_overwrite_the_method_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env(monkeypatch, tmp_path)
    for name in (
        "flare-lead-time.md",
        "flare-lead-time-results.md",
        "FLARE-LEAD-TIME.MD",
        "Flare-Lead-Time-Results.md",
    ):
        assert study.main(["--out", str(tmp_path / name)]) == study.USAGE
    (tmp_path / "sub").mkdir()
    sneaky = tmp_path / "sub" / ".." / "flare-lead-time.md"
    assert study.main(["--out", str(sneaky)]) == study.USAGE


def test_default_paths_are_the_ignored_results_file_and_a_home_folder() -> None:
    assert Path("docs/research/flare-event-study-results.md") == study.DEFAULT_OUT
    assert study.default_state_dir().parts[-2:] == (".refinery-watch", "flare-study")


def scored(day: date, z: float | None, n: int = 1, **over: object) -> study.ScoredDay:
    fields: dict[str, object] = {
        "day": day,
        "n_detections": n,
        "frp_sum_mw": Decimal("5"),
        "x": 1.0,
        "baseline_median": 0.0,
        "baseline_mad": 0.0,
        "baseline_days": 90,
        "z": z,
        "available_at": datetime(day.year, day.month, day.day, 10, 0, tzinfo=UTC),
        "products": ("NOAA20:SP", "SNPP:SP"),
    }
    fields.update(over)
    return study.ScoredDay(**fields)  # type: ignore[arg-type]


START = date(2026, 6, 10)
EVENT = study.StudyEvent(
    "e#1", "R9001", "CDU", START, datetime(2026, 6, 12, 12, 0, tzinfo=UTC), ("e",)
)


def test_both_first_flags_are_reported() -> None:
    days = [
        scored(START - timedelta(days=20), 6.0),
        scored(START, 6.0, products=("NOAA20:NRT", "SNPP:SP")),
        scored(START + timedelta(days=1), 0.1, products=("NOAA20:NRT", "SNPP:NRT")),
    ]
    r = study.event_result(EVENT, days, Decimal("3.50"), 1)
    assert r.first_flag is not None and r.first_flag.day == START - timedelta(days=20)
    assert r.first_flag_near is not None and r.first_flag_near.day == START
    assert r.lead_hours == pytest.approx(-20 * 24 - 50)
    assert r.lead_near_hours == pytest.approx(-50)
    assert (r.sp_days, r.nrt_days, r.mixed_days) == (1, 1, 1)


def test_a_flag_far_from_the_start_is_not_a_near_flag() -> None:
    r = study.event_result(EVENT, [scored(START - timedelta(days=10), 9.0)], Decimal("3.5"), 1)
    assert r.flagged
    assert r.first_flag_near is None
    assert r.lead_near_hours is None


def test_quiet_days_need_a_full_baseline_and_lie_outside_every_window() -> None:
    days = [
        scored(START - timedelta(days=50), 9.0),  # quiet, flagged
        scored(START - timedelta(days=49), 9.0, baseline_days=89),  # a gap in its baseline
        scored(START - timedelta(days=48), 0.0),  # quiet, not flagged
        scored(START - timedelta(days=20), 9.0),  # inside the window, more than 7 days out
        scored(START + timedelta(days=3), 9.0),  # last window day
    ]
    tally = study.quiet_tally(
        {"R9001": days}, [EVENT], {"R9001": frozenset({START})}, Decimal(3), 1
    )
    assert (tally.quiet_plant_days, tally.false_alarms) == (2, 1)


def test_the_last_two_days_are_never_fetched() -> None:
    today = START + timedelta(days=2)
    days = study.plant_days([EVENT], today)
    assert days[-1] == today - timedelta(days=study.FRESH_DAYS)
    assert days[0] == START - timedelta(days=30 + study.QUIET_SPAN_DAYS + study.BASELINE_DAYS)


class HugeFirms(FakeFirms):
    """Gives R9003 a detection whose FRP the database could not hold."""

    def area(self, plan: FetchPlan) -> bytes:
        body = super().area(plan)
        lat, lon = PLANTS["R9003"]
        if plan.box.bbox.contains(lat, lon) and plan.satellite == "NOAA20":
            day = plan.start
            row = f"{lat},{lon},330.5,0.39,0.36,{day},0100,N20,VIIRS,n,2.0,295.1,10000000.00,N\n"
            return body + row.encode()
        return body


def test_frp_too_large_for_the_database_fails_the_request_uncached(tmp_path: Path) -> None:
    client = HugeFirms()
    results, _quiet, tally, _calls = run(tmp_path, client)
    assert by_plant(results)["R9003"].status == "incomplete"
    assert by_plant(results)["R9001"].status == "done"
    assert any("FRP of 10000000 MW or more" in n for n in tally.notes)
    cached = {p.name for p in (tmp_path / "state" / "firms").iterdir()}
    noaa20_r9003 = [c for c in client.calls if c.startswith("VIIRS_NOAA20") and "_103." in c]
    assert noaa20_r9003
    assert not set(noaa20_r9003) & cached


def test_an_arithmetic_error_is_a_failed_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(value: Decimal) -> Decimal:
        raise InvalidOperation

    monkeypatch.setattr(study, "quantize_frp", broken)
    results, _quiet, tally, _calls = run(tmp_path, FakeFirms())
    found = by_plant(results)
    assert found["R9001"].status == "incomplete"  # its fires hit the broken rounding
    assert found["R9003"].status == "done"  # no fires, so nothing to round
    assert any("InvalidOperation" in n for n in tally.notes)


def test_a_new_score_version_scores_saved_plants_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    first = FakeFirms()
    run(tmp_path, first)
    monkeypatch.setattr(study, "SCORE_VERSION", "next")
    second = FakeFirms()
    with caplog.at_level("INFO", logger="refinery_watch.flare"):
        _results, _quiet, tally, _calls = run(tmp_path, second)
    assert second.calls == []
    assert tally.cached == len(first.calls)
    assert "finished in an earlier run" not in caplog.text


def test_frp_and_coordinates_are_rounded_as_the_database_rounds_them() -> None:
    box = QueryBox(BBox(-95.1, 29.7, -94.9, 29.8), ("R9001",))
    day = date(2026, 3, 1)
    when = datetime(2026, 3, 1, 7, 0, tzinfo=UTC)
    data = study.PlantData()
    data.add(FetchPlan("SNPP", "NRT", box, day, 1), [])
    data.add(
        FetchPlan("NOAA20", "NRT", box, day, 1),
        [
            Detection(29.700004, -95.0, when, Decimal("4.125"), "n", "N"),
            Detection(29.700001, -95.0, when, Decimal("9.99"), "n", "N"),  # same row once rounded
        ],
    )
    figures = study.day_figures(data, [day])
    assert figures[day].n_detections == 1
    assert figures[day].frp_sum_mw == Decimal("4.13")
    assert figures[day].products == ("NOAA20:NRT", "SNPP:NRT")


def test_help_lists_the_study_command(capsys: pytest.CaptureFixture[str]) -> None:
    assert flare_main(["--help"]) == 0
    assert "study" in capsys.readouterr().out


class FakeTime:
    """Stands in for the time module inside flare.study, so no test waits."""

    def __init__(self) -> None:
        self.clock = Clock()

    def monotonic(self) -> float:
        return self.clock.monotonic()

    def sleep(self, seconds: float) -> None:
        self.clock.sleep(seconds)


def firms_transport(seen: list[str]) -> httpx.MockTransport:
    """Answers robots, availability and area paths the way FIRMS lays them out."""
    fake = FakeFirms()

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        seen.append(path)
        if path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /api/\nCrawl-delay: 1\n")
        parts = path.split("/")
        if parts[2] == "data_availability":
            assert parts[4] == KEY
            return httpx.Response(200, content=fake.availability())
        _, _api, _area, _csv, key, source, corners, days, start = parts
        assert key == KEY
        _viirs, satellite, product = source.split("_")
        west, south, east, north = (float(c) for c in corners.split(","))
        plan = FetchPlan(
            satellite,  # type: ignore[arg-type]
            product,  # type: ignore[arg-type]
            QueryBox(BBox(west, south, east, north), ()),
            date.fromisoformat(start),
            int(days),
        )
        return httpx.Response(200, content=fake.area(plan))

    return httpx.MockTransport(handler)


def test_the_cli_runs_end_to_end_through_the_fetcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env(monkeypatch, tmp_path)
    monkeypatch.setattr(study, "time", FakeTime())
    seen: list[str] = []
    out = tmp_path / "results.md"
    code = flare_main(
        ["study", "--state-dir", str(tmp_path / "state"), "--out", str(out)],
        transport=firms_transport(seen),
        resolve=lambda host: ["93.184.216.34"],
        now=lambda: NOW,
    )
    assert code == study.OK
    text = out.read_text(encoding="utf-8")
    assert "| t001#1 | R9001 | CDU | 2026-06-10 | done |" in text
    assert "| -49.3 |" in text
    assert "Flagged quiet plant-days (false alarms): 1." in text
    assert any(p.startswith("/api/area/csv/") for p in seen)
    printed = capsys.readouterr()
    assert KEY not in printed.out + printed.err + text


def _one_row(frp: str) -> bytes:
    row = f"29.7,-95.0,330.5,0.39,0.36,2026-03-01,0100,N20,VIIRS,n,2.0,295.1,{frp},N\n"
    return (HEADER + row).encode()


def test_frp_is_checked_after_rounding() -> None:
    with pytest.raises(FirmsResponseError):
        study.valid_rows(_one_row("9999999.995"))
    assert len(study.valid_rows(_one_row("9999999.994"))) == 1


@pytest.mark.parametrize(
    "text",
    [
        "{not json",
        '{"version": 2, "plants": {"R9001": {"days": []}}}',
        '{"version": 2, "plants": {"R9001": {"fingerprint": "f", "days": [["2026-01-01"]]}}}',
        '{"version": 2, "plants": {"R9001": {"fingerprint": "f", "days": [[1, 2, 3]]}}}',
        '{"version": 2, "transactions": "many"}',
        "[1, 2]",
    ],
)
def test_a_malformed_progress_file_starts_fresh(
    tmp_path: Path, text: str, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "progress.json"
    path.write_text(text, encoding="utf-8")
    with caplog.at_level("WARNING", logger="refinery_watch.flare"):
        progress = Progress.load(path)
    assert progress.plants == {}
    assert progress.transactions == 0
    assert "starting fresh" in caplog.text


def test_a_run_over_a_malformed_progress_file_completes(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    (state / "progress.json").write_text("{broken", encoding="utf-8")
    results, _quiet, _tally, _calls = run(tmp_path, FakeFirms())
    assert all(r.status == "done" for r in results)
    assert Progress.load(state / "progress.json").plants
