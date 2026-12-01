"""FIRMS robots.txt allows /api/ with a crawl delay of 1 s. Requests to it must be spaced."""

from datetime import date
from itertools import pairwise

import httpx
from tests.sources.helpers import Clock, make_fetcher

from refinery_watch.flare.firms import BASE, area_path
from refinery_watch.flare.geometry import BBox

KEY = "k" * 32
ROBOTS = "User-agent: *\nAllow: /api/\nCrawl-delay: 1\n"


def test_firms_requests_start_at_least_one_second_apart() -> None:
    clock = Clock()
    starts: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        starts.append(clock.monotonic())
        return httpx.Response(200, content=b"latitude\n")

    fetcher, _, _ = make_fetcher(
        handler, clock=clock, robots=lambda r: httpx.Response(200, text=ROBOTS)
    )
    box = BBox(-95.3, 29.5, -94.8, 29.9)
    for satellite in ("NOAA20", "NOAA21", "NOAA20"):
        path = area_path(KEY, satellite, "NRT", box, 2, date(2026, 11, 30))
        fetcher.get(BASE + path, accept="text/csv", same_host=True)
    assert len(starts) == 3
    assert all(b - a >= 1.0 for a, b in pairwise(starts))
