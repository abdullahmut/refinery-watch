"""The event study's score matches flare_day_write on the same days (decision record 059)."""

import hashlib
import random
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from tests.db.flare_helpers import add_coverage, add_footprint, write_day
from tests.db.flare_helpers import no_network as no_network
from tests.db.helpers import add_document

from refinery_watch.db.connect import Conn
from refinery_watch.flare.fetch import FetchPlan
from refinery_watch.flare.firms import (
    NOAA21_FROM,
    Detection,
    Product,
    QueryBox,
    Satellite,
    satellites_for,
)
from refinery_watch.flare.geometry import BBox
from refinery_watch.flare.study import SCORE_SQL_SHA256, PlantData, day_figures, score_days

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("no_network")]

FIRST = date(2026, 7, 15)  # 130 days run past the switch to NOAA-21 on 2 Nov 2026
DAYS = 130
BOX = QueryBox(BBox(-95.1, 29.6, -94.9, 29.8), ("R9001",))


@dataclass(frozen=True, slots=True)
class Coverage:
    day: date
    satellite: Satellite
    product: Product
    hits: tuple[Detection, ...]


def _detection(rng: random.Random, day: date, frp: Decimal) -> Detection:
    at = datetime(day.year, day.month, day.day, rng.randrange(24), rng.randrange(60), tzinfo=UTC)
    return Detection(round(29.7 + rng.random() / 100, 5), -95.0, at, frp, "n", "N")


def _frp(rng: random.Random, i: int) -> Decimal:
    """Three decimals, so the database rounds to two. A few large fires late on."""
    if i > 100 and rng.random() > 0.9:
        return Decimal(rng.randrange(40_000, 200_000)) / 1000
    return Decimal(rng.randrange(1, 9_000)) / 1000 + Decimal("0.005")


def scenario() -> Iterator[Coverage]:
    """Gaps, dark days, several detections a day, duplicates and SP over NRT. Fixed seed."""
    rng = random.Random(20261201)  # noqa: S311
    for i in range(DAYS):
        day = FIRST + timedelta(days=i)
        if rng.random() < 0.05:
            continue
        for satellite in satellites_for(day):
            hits = [_detection(rng, day, _frp(rng, i)) for _ in range(rng.choice((0, 0, 1, 3)))]
            if hits and rng.random() < 0.3:
                d = hits[0]  # equal once latitude is rounded to five places
                hits.append(Detection(d.lat + 0.000002, d.lon, d.acquired_at, Decimal(7), "n", "N"))
            yield Coverage(day, satellite, "NRT", tuple(hits))
            if rng.random() < 0.2:
                sp = [_detection(rng, day, _frp(rng, i)) for _ in range(rng.choice((0, 2)))]
                yield Coverage(day, satellite, "SP", tuple(sp))


def load(conn: Conn, fp: int, items: list[Coverage]) -> None:
    doc = add_document(conn, 8101)
    for c in items:
        add_coverage(conn, c.day, doc, satellites=(c.satellite,), product=c.product)
        for d in c.hits:
            conn.execute(
                "INSERT INTO flare_detection (refinery_id, footprint_id, satellite, product,"
                " acquired_at, latitude, longitude, frp_mw, confidence, daynight,"
                " raw_document_id) VALUES ('R9001', %s, %s, %s, %s, %s, %s, %s, 'n', 'N', %s)"
                " ON CONFLICT DO NOTHING",
                (fp, c.satellite, c.product, d.acquired_at, d.lat, d.lon, d.frp_mw, doc),
            )


def test_python_score_matches_sql(app_db: Conn) -> None:
    items = list(scenario())
    days = sorted({c.day for c in items})
    fp = add_footprint(app_db)
    load(app_db, fp, items)
    for day in days:
        write_day(app_db, day, backfilled=True)
    rows = {
        r["day"]: r
        for r in app_db.execute(
            "SELECT * FROM flare_day_current_as_of(clock_timestamp()) WHERE refinery_id = 'R9001'"
        ).fetchall()
    }

    data = PlantData()
    for c in items:
        data.add(FetchPlan(c.satellite, c.product, BOX, c.day, 1), c.hits)
    scored = score_days(day_figures(data, days), datetime.now(UTC))

    # The scenario has what the comparison is meant to cover.
    assert any(c.product == "SP" and c.hits for c in items)
    assert any(len(c.hits) > 1 for c in items)
    assert any(d.frp_mw.as_tuple().exponent == -3 for c in items for d in c.hits)
    assert min(days) < NOAA21_FROM < max(days)
    assert any(r["products"] == ["NOAA20:NRT", "NOAA21:NRT"] for r in rows.values())
    assert any("SNPP:SP" in r["products"] or "NOAA20:SP" in r["products"] for r in rows.values())
    assert sum(1 for s in scored if s.z is not None) > 30

    assert [s.day for s in scored] == sorted(rows)
    for s in scored:
        row = rows[s.day]
        assert s.n_detections == row["n_detections"]
        assert s.frp_sum_mw == row["frp_sum_mw"]
        assert list(s.products) == row["products"]
        assert s.x == pytest.approx(row["x"], abs=1e-12)
        assert s.baseline_days == row["baseline_days"]
        assert s.available_at == row["available_at"]
        if row["baseline_days"]:
            assert s.baseline_median == pytest.approx(row["baseline_median"], abs=1e-12)
            assert s.baseline_mad == pytest.approx(row["baseline_mad"], abs=1e-12)
        if row["z"] is None:
            assert s.z is None
        else:
            assert s.z == pytest.approx(row["z"], abs=1e-9)


SCORE_FUNCTIONS = ("flare_baseline", "flare_day_figures", "flare_day_write")


def test_the_sql_score_is_the_one_study_py_repeats(app_db: Conn) -> None:
    rows = app_db.execute(
        "SELECT p.proname, p.prosrc FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace"
        " WHERE n.nspname = current_schema() AND p.proname = ANY(%s) ORDER BY p.proname",
        (list(SCORE_FUNCTIONS),),
    ).fetchall()
    assert [r["proname"] for r in rows] == list(SCORE_FUNCTIONS)
    text = "\n".join(f"{r['proname']}\n{r['prosrc']}" for r in rows)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert digest == SCORE_SQL_SHA256, (
        "the SQL score changed: update flare/study.py, SCORE_VERSION, SCORE_SQL_SHA256 and the"
        " parity test together (decision record 059)"
    )
