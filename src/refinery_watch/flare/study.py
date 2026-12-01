"""Event study: FIRMS history round each golden unplanned outage, scored by the flare method.

Runs on the laptop with no database. The score is the one in flare_day_figures, flare_baseline
and flare_day_write (migrations r0009 and r0012), repeated here in Python so it can run on cached
FIRMS replies. A parity test runs the same days through the SQL functions and compares.
"""

import argparse
import hashlib
import json
import logging
import os
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Final, Literal, Protocol

import httpx

from refinery_watch.config import (
    ConfigError,
    contact_email,
    fetch_ipv6,
    firms_map_key,
    refinery_locations_csv_path,
)
from refinery_watch.extract.golden import PUBLISHED_HOUR, GoldenSet, load_golden
from refinery_watch.flare.fetch import REDACTED_BYTES, FetchPlan
from refinery_watch.flare.firms import (
    BACKFILL_RANGE_DAYS,
    BASE,
    SATELLITES,
    Detection,
    FirmsResponseError,
    Product,
    QueryBox,
    Satellite,
    area_path,
    assign,
    availability_path,
    parse_area_csv,
    parse_availability,
    query_boxes,
    redacted,
    safe_note,
    satellites_for,
    source_name,
)
from refinery_watch.flare.footprints import (
    Footprint,
    Location,
    LocationsError,
    circle,
    read_locations,
)
from refinery_watch.flare.research import QUIET_DAYS, WINDOW_DAYS
from refinery_watch.sources.http import (
    BudgetExceeded,
    Fetcher,
    FetchError,
    HostBlocked,
    Resolver,
    utc_now,
)

BEFORE_DAYS: Final = 30
AFTER_DAYS: Final = 3
BASELINE_DAYS: Final = 90  # flare_baseline: p_day - 90 to p_day - 1
MIN_BASELINE_DAYS: Final = 60  # flare_day_write: no z under 60 scored days
MAD_SCALE: Final = 1.4826
SCALE_FLOOR: Final = 0.5
BACKFILL_LATENCY: Final = timedelta(hours=3)
# The seeded default rows in flare_threshold (migration r0009). A test checks they agree.
THRESHOLDS: Final[Mapping[str, tuple[Decimal, int]]] = {
    "signal": (Decimal("3.50"), 1),
    "alert": (Decimal("6.00"), 2),
}
RATE_WINDOW_S: Final = 600.0
RATE_MAX: Final = 500  # a tenth of the FIRMS limit of 5000 transactions per 10 minutes
MIN_GAP_S: Final = 1.0  # FIRMS crawl delay, data/sources.csv
GRID_EPOCH: Final = date(2012, 1, 1)
QUIET_SPAN_DAYS: Final = 60  # days before each window fetched for the false alarm count
FRESH_DAYS: Final = 2  # the last days FIRMS may still be filling; never fetched or cached
MAX_FRP_MW: Final = Decimal("10000000")  # flare_detection.frp_mw is numeric(9,2)
FRP_STEP: Final = Decimal("0.01")
COORD_STEP: Final = Decimal("0.00001")  # latitude and longitude are numeric(8,5)
# The SQL score this file repeats: r0009 and r0012. Bump it with any change to the score, so
# saved progress is scored again. Decision record 059.
SCORE_VERSION: Final = "r0012-1"
# sha256 of the source of flare_day_figures, flare_baseline and flare_day_write, as a db test
# reads it from pg_proc. A change to the SQL score fails that test until this is updated.
SCORE_SQL_SHA256: Final = "e0191b73affc11ec95ed3bd75fd93a94f92fe310a84ef5ab2cd0dd45c516e2ba"
PROGRESS_VERSION: Final = 2
DEFAULT_OUT: Final = Path("docs/research/flare-event-study-results.md")
GUARDED_NAMES: Final = frozenset({"flare-lead-time.md", "flare-lead-time-results.md"})
OK, FAILED, USAGE = 0, 1, 2
log = logging.getLogger("refinery_watch.flare")

Status = Literal["done", "no location", "incomplete"]


def default_state_dir() -> Path:
    return Path.home() / ".refinery-watch" / "flare-study"


# Events from the golden set


@dataclass(frozen=True, slots=True)
class StudyEvent:
    event_id: str
    refinery_id: str
    unit_code: str
    start_date: date
    first_news: datetime
    articles: tuple[str, ...]

    @property
    def window(self) -> tuple[date, date]:
        return (
            self.start_date - timedelta(days=BEFORE_DAYS),
            self.start_date + timedelta(days=AFTER_DAYS),
        )


@dataclass(frozen=True, slots=True)
class Sample:
    events: tuple[StudyEvent, ...]
    unplanned_rows: int
    no_start: int
    starts: Mapping[str, frozenset[date]]  # every golden start date per plant, any type


def news_time(published: date) -> datetime:
    """The golden set has a publication date only. The golden runner uses 12:00 UTC."""
    return datetime.combine(published, dtime(PUBLISHED_HOUR), tzinfo=UTC)


def sample(golden: GoldenSet) -> Sample:
    """Unplanned rows with a start date, one event per plant, unit and start date."""
    found: dict[tuple[str, str, date], StudyEvent] = {}
    starts: dict[str, set[date]] = {}
    unplanned = no_start = 0
    for article in sorted(golden.articles, key=lambda a: (a.published, a.id)):
        for index, gold in enumerate(article.expected_events, start=1):
            if gold.start_date is not None:
                starts.setdefault(gold.refinery_id, set()).add(gold.start_date)
            if gold.event_type != "unplanned":
                continue
            unplanned += 1
            if gold.start_date is None:
                no_start += 1
                continue
            key = (gold.refinery_id, gold.unit_code, gold.start_date)
            news = news_time(article.published)
            old = found.get(key)
            if old is None:
                found[key] = StudyEvent(
                    f"{article.id}#{index}",
                    gold.refinery_id,
                    gold.unit_code,
                    gold.start_date,
                    news,
                    (article.id,),
                )
            else:
                found[key] = StudyEvent(
                    old.event_id,
                    old.refinery_id,
                    old.unit_code,
                    old.start_date,
                    min(old.first_news, news),
                    (*old.articles, article.id),
                )
    events = sorted(found.values(), key=lambda e: (e.start_date, e.refinery_id, e.unit_code))
    return Sample(
        tuple(events),
        unplanned,
        no_start,
        {k: frozenset(v) for k, v in starts.items()},
    )


def circle_footprint(location: Location) -> Footprint:
    """The point and radius footprint, as `footprints --circles` writes it. Approximate."""
    return Footprint(
        id=0,
        refinery_id=location.refinery_id,
        kind="point_radius",
        rings=(),
        center_lat=location.lat,
        center_lon=location.lon,
        radius_m=location.radius_m,
        bbox=circle(location).bbox,
        region=location.refinery_id,
    )


# Requests


def plant_days(events: Iterable[StudyEvent], today: date) -> list[date]:
    """Each event's window, QUIET_SPAN_DAYS before it, and 90 baseline days before those.

    Stops FRESH_DAYS before today, as FIRMS may still add detections to those days.
    """
    days: set[date] = set()
    for event in events:
        first, last = event.window
        day = first - timedelta(days=QUIET_SPAN_DAYS + BASELINE_DAYS)
        while day <= min(last, today - timedelta(days=FRESH_DAYS)):
            days.add(day)
            day += timedelta(days=1)
    return sorted(days)


def _product(
    satellite: Satellite, day: date, availability: Mapping[str, tuple[date, date]]
) -> Product | None:
    """SP where FIRMS has it, else NRT where FIRMS has it."""
    for product in ("SP", "NRT"):
        span = availability.get(source_name(satellite, product))
        if span is not None and span[0] <= day <= span[1]:
            return product
    return None


def plans_for(
    box: QueryBox, days: Sequence[date], availability: Mapping[str, tuple[date, date]]
) -> list[FetchPlan]:
    """Runs of days on a fixed 5-day grid, so overlapping windows ask for the same ranges."""
    plans: list[FetchPlan] = []
    for satellite in SATELLITES:
        run: list[date] = []
        run_key: tuple[Product, int] | None = None
        for day in [*sorted(days), None]:
            key: tuple[Product, int] | None = None
            if day is not None and satellite in satellites_for(day):
                product = _product(satellite, day, availability)
                if product is not None:
                    key = (product, (day - GRID_EPOCH).days // BACKFILL_RANGE_DAYS)
            joins = (
                key is not None
                and key == run_key
                and day is not None
                and run[-1] == day - timedelta(days=1)
            )
            if joins and day is not None:
                run.append(day)
                continue
            if run and run_key is not None:
                plans.append(FetchPlan(satellite, run_key[0], box, run[0], len(run)))
            run = [day] if key is not None and day is not None else []
            run_key = key
    return sorted(plans, key=lambda p: (p.start, p.satellite))


def cache_name(plan: FetchPlan) -> str:
    """Product, box and date range. Holds no key."""
    b = plan.box.bbox
    name = source_name(plan.satellite, plan.product)
    corners = f"{b.west:.4f}_{b.south:.4f}_{b.east:.4f}_{b.north:.4f}"
    return f"{name}_{corners}_{plan.start:%Y-%m-%d}_{plan.range_days}.csv"


# Rate limit, cache and progress


class RateLimiter:
    """At most `max_calls` in any `window_s`, and at least `min_gap_s` between calls."""

    def __init__(
        self,
        max_calls: int = RATE_MAX,
        window_s: float = RATE_WINDOW_S,
        min_gap_s: float = MIN_GAP_S,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.max_calls = max_calls
        self.window_s = window_s
        self.min_gap_s = min_gap_s
        self._monotonic = monotonic
        self._sleep = sleep
        self._starts: list[float] = []
        self.calls = 0

    def wait(self) -> None:
        now = self._monotonic()
        self._starts = [t for t in self._starts if now - t < self.window_s]
        if len(self._starts) >= self.max_calls:
            self._sleep(self._starts[0] + self.window_s - now)
            now = self._monotonic()
            self._starts = [t for t in self._starts if now - t < self.window_s]
        if self._starts and now - self._starts[-1] < self.min_gap_s:
            self._sleep(self.min_gap_s - (now - self._starts[-1]))
            now = self._monotonic()
        self._starts.append(now)
        self.calls += 1


def write_atomic(path: Path, data: bytes) -> None:
    """Temp file in the same folder, then rename over the target."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        Path(tmp).replace(path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


class ReplyCache:
    """One raw CSV per FIRMS request under <state dir>/firms."""

    def __init__(self, state_dir: Path) -> None:
        self.root = state_dir / "firms"

    def get(self, name: str) -> bytes | None:
        path = self.root / name
        return path.read_bytes() if path.is_file() else None

    def put(self, name: str, body: bytes) -> None:
        write_atomic(self.root / name, body)


@dataclass(frozen=True, slots=True)
class ScoredDay:
    day: date
    n_detections: int
    frp_sum_mw: Decimal
    x: float
    baseline_median: float | None
    baseline_mad: float | None
    baseline_days: int
    z: float | None
    available_at: datetime
    products: tuple[str, ...]  # as flare_day.products, e.g. ("NOAA20:SP", "SNPP:SP")

    def to_json(self) -> list[Any]:
        return [
            self.day.isoformat(),
            self.n_detections,
            str(self.frp_sum_mw),
            self.x,
            self.baseline_median,
            self.baseline_mad,
            self.baseline_days,
            self.z,
            self.available_at.isoformat(),
            list(self.products),
        ]

    @staticmethod
    def from_json(raw: Sequence[Any]) -> "ScoredDay":
        return ScoredDay(
            date.fromisoformat(raw[0]),
            int(raw[1]),
            Decimal(raw[2]),
            float(raw[3]),
            None if raw[4] is None else float(raw[4]),
            None if raw[5] is None else float(raw[5]),
            int(raw[6]),
            None if raw[7] is None else float(raw[7]),
            datetime.fromisoformat(raw[8]),
            tuple(str(p) for p in raw[9]),
        )


@dataclass(slots=True)
class Progress:
    """Finished plants with their scored days, and the transaction count over all runs."""

    path: Path
    transactions: int = 0
    plants: dict[str, tuple[str, list[ScoredDay]]] = field(default_factory=dict)

    @staticmethod
    def load(path: Path) -> "Progress":
        if not path.is_file():
            return Progress(path)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if raw.get("version") != PROGRESS_VERSION:
                return Progress(path)
            plants = {
                rid: (str(p["fingerprint"]), [ScoredDay.from_json(d) for d in p["days"]])
                for rid, p in raw.get("plants", {}).items()
            }
            return Progress(path, int(raw.get("transactions", 0)), plants)
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            log.warning("study progress file unreadable (%s); starting fresh", type(exc).__name__)
            return Progress(path)

    def save(self) -> None:
        raw = {
            "version": PROGRESS_VERSION,
            "transactions": self.transactions,
            "plants": {
                rid: {"fingerprint": fp, "days": [d.to_json() for d in days]}
                for rid, (fp, days) in sorted(self.plants.items())
            },
        }
        text = json.dumps(raw, indent=1, sort_keys=True) + "\n"
        write_atomic(self.path, text.encode("utf-8"))


# The score, as in flare_day_figures, flare_baseline and flare_day_write


@dataclass(frozen=True, slots=True)
class DayFigures:
    n_detections: int
    frp_sum_mw: Decimal
    last_acquired_at: datetime | None
    products: tuple[str, ...] = ()


DetectionKey = tuple[Satellite, Product, datetime, Decimal, Decimal]


def quantize_frp(value: Decimal) -> Decimal:
    """Rounded as numeric(9,2) rounds it: half away from zero."""
    return value.quantize(FRP_STEP, rounding=ROUND_HALF_UP)


def quantize_coord(value: float) -> Decimal:
    """Rounded as numeric(8,5) rounds it."""
    return Decimal(repr(value)).quantize(COORD_STEP, rounding=ROUND_HALF_UP)


@dataclass(slots=True)
class PlantData:
    """Coverage and detections for one plant, as flare_coverage and flare_detection hold them."""

    coverage: dict[tuple[date, Satellite], set[Product]] = field(default_factory=dict)
    detections: dict[DetectionKey, Detection] = field(default_factory=dict)

    def add(self, plan: FetchPlan, hits: Iterable[Detection]) -> None:
        for day in plan.days():
            self.coverage.setdefault((day, plan.satellite), set()).add(plan.product)
        for d in hits:
            lat, lon = quantize_coord(d.lat), quantize_coord(d.lon)
            key = (plan.satellite, plan.product, d.acquired_at, lat, lon)
            stored = replace(d, frp_mw=quantize_frp(d.frp_mw))
            self.detections.setdefault(key, stored)  # ON CONFLICT DO NOTHING keeps the first


def day_figures(data: PlantData, days: Iterable[date]) -> dict[date, DayFigures]:
    """Figures for each day covered by both satellites of its pair. SP is used over NRT."""
    by_day: dict[tuple[date, Satellite, Product], list[Detection]] = {}
    for (satellite, product, acquired, _lat, _lon), d in data.detections.items():
        by_day.setdefault((acquired.astimezone(UTC).date(), satellite, product), []).append(d)
    out: dict[date, DayFigures] = {}
    for day in days:
        chosen: list[tuple[Satellite, Product]] = []
        for satellite in satellites_for(day):
            products = data.coverage.get((day, satellite))
            if products:
                chosen.append((satellite, "SP" if "SP" in products else "NRT"))
        if len(chosen) != len(satellites_for(day)):
            continue
        found = [d for s, p in chosen for d in by_day.get((day, s, p), ())]
        out[day] = DayFigures(
            len(found),
            sum((d.frp_mw for d in found), Decimal(0)),
            max((d.acquired_at for d in found), default=None),
            tuple(f"{s}:{p}" for s, p in sorted(chosen)),
        )
    return out


def _median(values: Sequence[float]) -> float:
    """percentile_cont(0.5): the middle value, or the two middle values interpolated."""
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    low, high = ordered[middle - 1], ordered[middle]
    return low + (high - low) * 0.5


def score_days(figures: Mapping[date, DayFigures], now: datetime) -> list[ScoredDay]:
    """Scores days oldest first against the scored days 90 to 1 days before. Backfilled rows."""
    xs: dict[date, float] = {}
    out: list[ScoredDay] = []
    for day in sorted(figures):
        f = figures[day]
        x = float((1 + f.frp_sum_mw).ln())
        window = [v for d, v in xs.items() if day - timedelta(days=BASELINE_DAYS) <= d < day]
        median = mad = z = None
        if window:
            median = _median(window)
            mad = _median([abs(v - median) for v in window])
        if len(window) >= MIN_BASELINE_DAYS and median is not None and mad is not None:
            z = (x - median) / max(MAD_SCALE * mad, SCALE_FLOOR)
        end_of_day = datetime.combine(day + timedelta(days=1), dtime(0), tzinfo=UTC)
        available = min(now, (f.last_acquired_at or end_of_day) + BACKFILL_LATENCY)
        out.append(
            ScoredDay(
                day,
                f.n_detections,
                f.frp_sum_mw,
                x,
                median,
                mad,
                len(window),
                z,
                available,
                f.products,
            )
        )
        xs[day] = x
    return out


def is_flagged(day: ScoredDay, z_min: Decimal, min_detections: int) -> bool:
    return day.z is not None and day.z >= float(z_min) and day.n_detections >= min_detections


# Results


def _hours(flag: ScoredDay | None, news: datetime) -> float | None:
    """Flag time minus news time. Negative means the flag came first."""
    return None if flag is None else (flag.available_at - news).total_seconds() / 3600.0


@dataclass(frozen=True, slots=True)
class EventResult:
    event: StudyEvent
    status: Status
    scored_days: int = 0
    flagged: bool = False
    first_flag: ScoredDay | None = None  # earliest flag from day -30 to day +3
    first_flag_near: ScoredDay | None = None  # earliest flag from day -3 to day +3
    sp_days: int = 0
    nrt_days: int = 0
    mixed_days: int = 0

    @property
    def flagged_near_start(self) -> bool:
        return self.first_flag_near is not None

    @property
    def lead_hours(self) -> float | None:
        return _hours(self.first_flag, self.event.first_news)

    @property
    def lead_near_hours(self) -> float | None:
        return _hours(self.first_flag_near, self.event.first_news)


@dataclass(frozen=True, slots=True)
class QuietTally:
    plants: int
    quiet_plant_days: int
    false_alarms: int


def _earliest(days: Sequence[ScoredDay]) -> ScoredDay | None:
    return min(days, key=lambda d: (d.available_at, d.day)) if days else None


def event_result(
    event: StudyEvent, days: Sequence[ScoredDay], z_min: Decimal, min_detections: int
) -> EventResult:
    first, last = event.window
    scored = [d for d in days if first <= d.day <= last and d.z is not None]
    flagged = [d for d in scored if is_flagged(d, z_min, min_detections)]
    near = timedelta(days=WINDOW_DAYS)
    kinds = [{p.split(":")[1] for p in d.products} for d in scored]
    return EventResult(
        event,
        "done",
        len(scored),
        bool(flagged),
        _earliest(flagged),
        _earliest([d for d in flagged if abs(d.day - event.start_date) <= near]),
        sum(1 for k in kinds if k == {"SP"}),
        sum(1 for k in kinds if k == {"NRT"}),
        sum(1 for k in kinds if len(k) > 1),
    )


def quiet_tally(
    plants: Mapping[str, Sequence[ScoredDay]],
    events: Sequence[StudyEvent],
    starts: Mapping[str, frozenset[date]],
    z_min: Decimal,
    min_detections: int,
) -> QuietTally:
    """Scored plant-days that count for the false alarm figure.

    A day counts when its full 90-day baseline was fetched with no gap, it is outside every
    event window at the plant, and no golden start at the plant is within QUIET_DAYS of it.
    """
    quiet = alarms = 0
    gap = timedelta(days=QUIET_DAYS)
    for rid, days in plants.items():
        near = starts.get(rid, frozenset())
        windows = [e.window for e in events if e.refinery_id == rid]
        for d in days:
            if d.z is None or d.baseline_days < BASELINE_DAYS:
                continue
            if any(first <= d.day <= last for first, last in windows):
                continue
            if any(abs(d.day - s) <= gap for s in near):
                continue
            quiet += 1
            alarms += is_flagged(d, z_min, min_detections)
    return QuietTally(len(plants), quiet, alarms)


# FIRMS access


class FirmsClient(Protocol):
    def availability(self) -> bytes: ...

    def area(self, plan: FetchPlan) -> bytes: ...


class HttpFirmsClient:
    """Area and availability requests through the shared fetcher. Replies have the key removed."""

    def __init__(self, fetcher: Fetcher, key: str) -> None:
        self._fetcher = fetcher
        self._key = key

    def _get(self, path: str) -> bytes:
        reply = self._fetcher.get(BASE + path, accept="text/csv", same_host=True)
        return reply.body.replace(self._key.encode(), REDACTED_BYTES)

    def availability(self) -> bytes:
        return self._get(availability_path(self._key))

    def area(self, plan: FetchPlan) -> bytes:
        box = plan.box.bbox
        return self._get(
            area_path(self._key, plan.satellite, plan.product, box, plan.range_days, plan.start)
        )


class StopRunError(RuntimeError):
    """FIRMS refused or the host is blocked. Progress is saved; rerun to resume."""


@dataclass(slots=True)
class RunTally:
    transactions: int = 0
    cached: int = 0
    failures: int = 0
    notes: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class StudyConfig:
    state_dir: Path
    out: Path
    z_min: Decimal
    min_detections: int
    threshold: str
    today: date
    now: datetime


@dataclass(slots=True)
class Session:
    """What every request goes through: the cache, then the limiter, then the client."""

    client: FirmsClient
    cache: ReplyCache
    limiter: RateLimiter
    tally: RunTally
    progress: Progress

    def get(self, name: str, ask: Callable[[], bytes], check: Callable[[bytes], object]) -> bytes:
        """The cached reply, or a new one that passes `check` and is then cached."""
        body = self.cache.get(name)
        if body is not None:
            self.tally.cached += 1
            return body
        self.limiter.wait()
        self.tally.transactions += 1
        self.progress.transactions += 1
        body = ask()
        check(body)
        self.cache.put(name, body)
        return body


def valid_rows(body: bytes) -> list[Detection]:
    """Parsed rows. FRP the database could not store makes the whole reply invalid."""
    rows = list(parse_area_csv(body))
    if any(quantize_frp(d.frp_mw) >= MAX_FRP_MW for d in rows):
        raise FirmsResponseError(f"a detection row has an FRP of {MAX_FRP_MW} MW or more")
    return rows


def _rows(session: Session, plan: FetchPlan) -> list[Detection]:
    body = session.get(cache_name(plan), lambda: session.client.area(plan), valid_rows)
    return valid_rows(body)


def _fingerprint(footprint: Footprint, plans: Sequence[FetchPlan]) -> str:
    text = json.dumps(
        {
            "score": SCORE_VERSION,
            "plant": [footprint.refinery_id, footprint.center_lat, footprint.center_lon],
            "radius_m": footprint.radius_m,
            "requests": [cache_name(p) for p in plans],
        },
        sort_keys=True,
    )
    return hashlib.sha256(text.encode()).hexdigest()


def _run_plant(
    session: Session,
    footprint: Footprint,
    days: Sequence[date],
    plans: Sequence[FetchPlan],
    key: str,
    now: datetime,
) -> list[ScoredDay] | None:
    """Fetches or reads every request for one plant. None when any request failed."""
    tally = session.tally
    data = PlantData()
    complete = True
    for plan in plans:
        try:
            rows = _rows(session, plan)
            data.add(plan, (d for _rid, d in assign(rows, [footprint], plan.box)))
        except (HostBlocked, BudgetExceeded) as exc:
            tally.failures += 1
            raise StopRunError(safe_note(exc, key)) from None
        except FetchError as exc:
            tally.failures += 1
            tally.notes.append(f"{footprint.refinery_id}: {safe_note(exc, key)}")
            complete = False
            continue
        except (FirmsResponseError, ArithmeticError) as exc:
            tally.failures += 1
            text = redacted(f"{type(exc).__name__}: {exc}", key)
            tally.notes.append(f"{footprint.refinery_id}: {text}")
            complete = False
    if not complete:
        return None
    return score_days(day_figures(data, days), now)


def _availability(session: Session, today: date) -> dict[str, tuple[date, date]]:
    name = f"data_availability_{today:%Y-%m-%d}.csv"
    return parse_availability(session.get(name, session.client.availability, parse_availability))


def run_study(
    sample_set: Sample,
    locations: Sequence[Location],
    client: FirmsClient,
    limiter: RateLimiter,
    cfg: StudyConfig,
    key: str = "",
) -> tuple[list[EventResult], QuietTally, RunTally, Progress]:
    """Fetches what is not cached, scores each plant, and saves progress after each plant."""
    progress = Progress.load(cfg.state_dir / "progress.json")
    tally = RunTally()
    session = Session(client, ReplyCache(cfg.state_dir), limiter, tally, progress)
    where = {loc.refinery_id: loc for loc in locations}
    by_plant: dict[str, list[StudyEvent]] = {}
    for event in sample_set.events:
        by_plant.setdefault(event.refinery_id, []).append(event)
    statuses: dict[str, Status] = {}
    finished: dict[str, list[ScoredDay]] = {}
    availability: dict[str, tuple[date, date]] | None = None
    stopped: str | None = None
    for rid in sorted(by_plant):
        if rid not in where:
            statuses[rid] = "no location"
            continue
        if stopped is not None:
            statuses[rid] = "incomplete"
            continue
        footprint = circle_footprint(where[rid])
        days = plant_days(by_plant[rid], cfg.today)
        try:
            if availability is None:
                availability = _availability(session, cfg.today)
            plans = [
                p for box in query_boxes([footprint]) for p in plans_for(box, days, availability)
            ]
            fingerprint = _fingerprint(footprint, plans)
            saved = progress.plants.get(rid)
            if saved is not None and saved[0] == fingerprint:
                finished[rid] = saved[1]
                statuses[rid] = "done"
                log.info("study plant=%s finished in an earlier run; skipped", rid)
                continue
            scored = _run_plant(session, footprint, days, plans, key, cfg.now)
        except StopRunError as exc:
            stopped = str(exc)
        except FetchError as exc:  # the availability request
            tally.failures += 1
            stopped = safe_note(exc, key)
        except FirmsResponseError as exc:
            tally.failures += 1
            stopped = redacted(f"{type(exc).__name__}: {exc}", key)
        finally:
            progress.save()
        if stopped is not None:
            statuses[rid] = "incomplete"
            continue
        if scored is None:
            statuses[rid] = "incomplete"
        else:
            statuses[rid] = "done"
            finished[rid] = scored
            progress.plants[rid] = (fingerprint, scored)
            progress.save()
        log.info(
            "study plant=%s status=%s requests=%d transactions=%d cached=%d",
            rid,
            statuses[rid],
            len(plans),
            tally.transactions,
            tally.cached,
        )
    if stopped is not None:
        tally.notes.append(f"stopped: {stopped}; rerun to resume")
    results = [
        event_result(e, finished[e.refinery_id], cfg.z_min, cfg.min_detections)
        if statuses.get(e.refinery_id) == "done"
        else EventResult(e, statuses.get(e.refinery_id, "incomplete"))
        for e in sample_set.events
    ]
    quiet = quiet_tally(
        finished, sample_set.events, sample_set.starts, cfg.z_min, cfg.min_detections
    )
    return results, quiet, tally, progress


# Output


def _when(value: datetime | None) -> str:
    return "-" if value is None else value.astimezone(UTC).strftime("%Y-%m-%d %H:%M")


def _lead(hours: float | None) -> str:
    return "-" if hours is None else f"{hours:.1f}"


def _row(r: EventResult) -> str:
    e, f, near = r.event, r.first_flag, r.first_flag_near
    z = "-" if f is None or f.z is None else f"{f.z:.2f}"
    return (
        f"| {e.event_id} | {e.refinery_id} | {e.unit_code} | {e.start_date} | {r.status} |"
        f" {r.scored_days} | {r.sp_days}/{r.nrt_days}/{r.mixed_days} |"
        f" {'yes' if r.flagged else 'no'} | {_when(None if f is None else f.available_at)} |"
        f" {z} | {_lead(r.lead_hours)} | {_when(None if near is None else near.available_at)} |"
        f" {_lead(r.lead_near_hours)} | {_when(e.first_news)} |"
    )


def render(
    results: Sequence[EventResult],
    quiet: QuietTally,
    tally: RunTally,
    progress: Progress,
    sample_set: Sample,
    cfg: StudyConfig,
) -> str:
    """Formats the results. Every figure comes from the run above."""
    done = [r for r in results if r.status == "done"]
    flagged = [r for r in done if r.flagged]
    lines = [
        "# Flare event study results",
        "",
        f"Generated {_when(cfg.now)} UTC. Detections: NASA FIRMS VIIRS. The standard product (SP)"
        " is used where FIRMS has published it; near-real-time (NRT) is used where it has not."
        " Footprints: circles round the point in the locations file, all approximate.",
        "",
        f"Sample: {len(sample_set.events)} golden unplanned events with a known start date"
        f" (of {sample_set.unplanned_rows} unplanned rows; {sample_set.no_start} have no start"
        f" date). {len(done)} have complete FIRMS data and are scored. {len(flagged)} flagged"
        f" between {BEFORE_DAYS} days before and {AFTER_DAYS} days after the start.",
        "",
        f"Threshold: {cfg.threshold} default, z >= {cfg.z_min} with at least"
        f" {cfg.min_detections} detection(s).",
        "Start: 00:00 UTC on the start date. First news: the earliest golden article's"
        f" published date at {PUBLISHED_HOUR:02d}:00 UTC; the golden set has no time of day."
        " First flag: `available_at` of the earliest flagged day in the stated window, the last"
        " detection that day plus 3 hours. Lead or lag: that first flag minus first news, in"
        " hours; negative means the flag came first. Days SP/NRT/mixed: scored days in the"
        f" window of day -{BEFORE_DAYS} to +{AFTER_DAYS} on each product.",
        "",
        f"| Event | Plant | Unit | Start | Status | Scored days | Days SP/NRT/mixed |"
        f" Flagged, day -{BEFORE_DAYS} to +{AFTER_DAYS} |"
        f" First flag, day -{BEFORE_DAYS} to +{AFTER_DAYS} (UTC) | z |"
        f" Lead or lag (h), day -{BEFORE_DAYS} to +{AFTER_DAYS} |"
        f" First flag, day -{WINDOW_DAYS} to +{WINDOW_DAYS} (UTC) |"
        f" Lead or lag (h), day -{WINDOW_DAYS} to +{WINDOW_DAYS} | First news (UTC) |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        *(_row(r) for r in results),
        "",
        "## False alarms",
        "",
        f"Quiet plant-days: {quiet.quiet_plant_days} at {quiet.plants} plants. A quiet plant-day"
        f" is a scored day with all 90 baseline days fetched, outside every event window"
        f" (day -{BEFORE_DAYS} to +{AFTER_DAYS}) at the plant, and with no golden start date of"
        f" any type at the plant within {QUIET_DAYS} days either side. Regulator items are not"
        " used here.",
        f"Flagged quiet plant-days (false alarms): {quiet.false_alarms}.",
        "",
        "## Run",
        "",
        f"FIRMS requests: {tally.transactions} this run, {progress.transactions} over all runs."
        " Each counts as one transaction. Retries the fetcher makes after a 429 or 5xx reply are"
        f" not counted. Cached replies read: {tally.cached}. Failed requests: {tally.failures}.",
    ]
    lines += [f"- {note}" for note in tally.notes]
    return "\n".join(lines) + "\n"


# Command line


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m refinery_watch.flare study")
    parser.add_argument("--golden", type=Path, help="golden_v0.json; default GOLDEN_PATH")
    parser.add_argument("--locations", type=Path, help="default REFINERY_LOCATIONS_CSV_PATH")
    parser.add_argument(
        "--state-dir", type=Path, help="cache and progress; default ~/.refinery-watch/flare-study"
    )
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--threshold", choices=sorted(THRESHOLDS), default="signal")
    return parser


@dataclass(frozen=True, slots=True)
class Inputs:
    key: str
    email: str
    golden: Path
    locations: Path


def _inputs(args: argparse.Namespace, environ: Mapping[str, str]) -> Inputs:
    key = firms_map_key()
    email = contact_email()
    golden = args.golden or (Path(environ["GOLDEN_PATH"]) if environ.get("GOLDEN_PATH") else None)
    if golden is None:
        raise ConfigError("give --golden or set GOLDEN_PATH")
    locations = args.locations or refinery_locations_csv_path()
    return Inputs(key, email, golden, locations)


ClientFactory = Callable[[str, str], FirmsClient]


def main(
    argv: Sequence[str] | None = None,
    *,
    client_factory: ClientFactory | None = None,
    transport: httpx.BaseTransport | None = None,
    resolve: Resolver | None = None,
    monotonic: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
    now: Callable[[], datetime] = utc_now,
) -> int:
    monotonic = monotonic or time.monotonic
    sleep = sleep or time.sleep
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else USAGE
    if args.out.resolve().name.lower() in GUARDED_NAMES:
        sys.stderr.write(f"study does not write {args.out.name}; give another --out\n")
        return USAGE
    try:
        inputs = _inputs(args, os.environ)
        golden = load_golden(inputs.golden)
        locations = read_locations(inputs.locations)
    except (ConfigError, LocationsError) as exc:
        sys.stderr.write(f"{exc}\n")
        return USAGE
    except (OSError, ValueError, KeyError) as exc:
        sys.stderr.write(f"the golden file cannot be read: {type(exc).__name__}\n")
        return USAGE
    at = now()
    z_min, min_detections = THRESHOLDS[args.threshold]
    cfg = StudyConfig(
        args.state_dir or default_state_dir(),
        args.out,
        z_min,
        min_detections,
        args.threshold,
        at.astimezone(UTC).date(),
        at,
    )
    limiter = RateLimiter(monotonic=monotonic, sleep=sleep)
    sample_set = sample(golden)
    if client_factory is not None:
        client = client_factory(inputs.key, inputs.email)
        outcome = run_study(sample_set, locations, client, limiter, cfg, inputs.key)
    else:
        with Fetcher(
            inputs.email,
            transport=transport,
            resolve=resolve,
            ipv6=fetch_ipv6(),
            monotonic=monotonic,
            sleep=sleep,
            now=now,
        ) as fetcher:
            http_client = HttpFirmsClient(fetcher, inputs.key)
            outcome = run_study(sample_set, locations, http_client, limiter, cfg, inputs.key)
    results, quiet, tally, progress = outcome
    text = render(results, quiet, tally, progress, sample_set, cfg)
    write_atomic(cfg.out, redacted(text, inputs.key).encode("utf-8"))
    done = sum(1 for r in results if r.status == "done")
    log.info(
        "study events=%d done=%d transactions=%d cached=%d out=%s",
        len(results),
        done,
        tally.transactions,
        tally.cached,
        cfg.out,
    )
    for note in tally.notes:
        log.info("study note=%s", redacted(note, inputs.key))
    return FAILED if any(r.status == "incomplete" for r in results) else OK
