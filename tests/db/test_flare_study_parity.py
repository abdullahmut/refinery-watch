"""The event study's score matches flare_day_write on the same days."""

import random
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from tests.db.flare_helpers import add_footprint, seed_days, write_day
from tests.db.flare_helpers import no_network as no_network

from refinery_watch.db.connect import Conn
from refinery_watch.flare.fetch import FetchPlan
from refinery_watch.flare.firms import Detection, QueryBox, satellites_for
from refinery_watch.flare.geometry import BBox
from refinery_watch.flare.study import PlantData, day_figures, score_days

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("no_network")]

FIRST = date(2026, 1, 1)
BOX = QueryBox(BBox(-95.1, 29.6, -94.9, 29.8), ("R9001",))


def series() -> list[float | None]:
    """Mostly dark days, some small fires, a few gaps and a few large fires. Fixed seed."""
    rng = random.Random(20261201)  # noqa: S311
    out: list[float | None] = []
    for i in range(130):
        roll = rng.random()
        if roll < 0.05:
            out.append(None)
        elif roll < 0.6:
            out.append(0.0)
        elif i > 100 and roll > 0.95:
            out.append(round(rng.uniform(40, 200), 2))
        else:
            out.append(round(rng.uniform(0.5, 9.0), 2))
    return out


def test_python_score_matches_sql(app_db: Conn) -> None:
    values = series()
    fp = add_footprint(app_db)
    days = seed_days(app_db, fp, FIRST, values)
    for day in days:
        write_day(app_db, day, backfilled=True)
    rows = {
        r["day"]: r
        for r in app_db.execute(
            "SELECT * FROM flare_day_current_as_of(clock_timestamp()) WHERE refinery_id = 'R9001'"
        ).fetchall()
    }

    data = PlantData()
    for offset, value in enumerate(values):
        day = FIRST + timedelta(days=offset)
        if value is None:
            continue
        hits = []
        if value > 0:
            at = datetime(day.year, day.month, day.day, 7, 0, tzinfo=UTC)
            hits.append(Detection(29.7, -95.0, at, Decimal(str(value)), "n", "N"))
        first, second = satellites_for(day)
        data.add(FetchPlan(first, "NRT", BOX, day, 1), hits)
        data.add(FetchPlan(second, "NRT", BOX, day, 1), [])
    scored = score_days(day_figures(data, days), datetime.now(UTC))

    assert len(scored) == len(rows) == len(days)
    assert sum(1 for s in scored if s.z is not None) > 30
    for s in scored:
        row = rows[s.day]
        assert s.n_detections == row["n_detections"]
        assert s.frp_sum_mw == row["frp_sum_mw"]
        assert s.x == pytest.approx(row["x"], abs=1e-12)
        assert s.baseline_days == row["baseline_days"]
        assert s.available_at == row["available_at"]
        if row["z"] is None:
            assert s.z is None
        else:
            assert s.baseline_median == pytest.approx(row["baseline_median"], abs=1e-12)
            assert s.baseline_mad == pytest.approx(row["baseline_mad"], abs=1e-12)
            assert s.z == pytest.approx(row["z"], abs=1e-9)
