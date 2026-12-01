# Flare signal: method and limits

No FIRMS history has been loaded. The method is built and tested on synthetic data only. No hit
rate, false alarm rate or lead time is reported here.

Status: method built, no history loaded. The results file,
`docs/research/flare-lead-time-results.md`, does not exist yet. When history is loaded, the
`research` command writes it from SQL. Numbers live there and nowhere else. The event study
below has not been run either.

Detections are from NASA FIRMS (VIIRS active fire). Plant outlines are from OpenStreetMap
contributors, under the ODbL.

## What this is

An in-house signal built from free public data. It scores daily satellite fire detections inside
each refinery's footprint against that plant's own 90-day normal. A flagged day is used in three
ways:

- as corroboration for an outage that a news or company source already reported (record 040);
- as an email alert when a plant runs far above normal (record 041);
- as the input to the measurements below.

It does not create events and it is never capacity. It does not replace a commercial flaring or
outage service.

## Limits

- **Cloud cover.** VIIRS sees through thin cloud at best. A cloudy day reads as zero detections.
  FIRMS area files carry no cloud mask, so "dark" and "not seen" look the same. This pulls
  baselines down in wet seasons and hides flaring under cloud.
- **Overpass times.** Two satellites, at roughly 01:30 and 13:30 local solar time each. A flare
  that lasts two hours between passes is missed. Detections arrive about 3 hours after the pass.
- **Small flares.** A 375 m pixel needs enough heat to trigger. Routine small flares and enclosed
  ground flares are often not seen at all.
- **False positives.** Fires near the fence line, adjacent petrochemical plants inside the 375 m
  buffer, gas flares at nearby terminals, and planned flaring during a turnaround all score.
  Approximate footprints make this worse. They are flagged in every output.
- **Not designed for flares.** The FIRMS active-fire product finds fires. Products built for gas
  flares exist elsewhere. This uses FIRMS because it is free, documented and has an API.
- **Quiet days are not truly quiet.** An outage we never saw counts as a false alarm, so the false
  alarm rate is an upper bound. Planned flaring counts the same way.
- **Thin history.** Outage events exist only from go-live. The Wilson interval shows how little a
  handful of events says.
- **Backfilled lead times rest on an assumption.** `available_at` adds 3 hours to the last pass of
  the day. Real latency varies. The results file reports the backfilled share.
- **Baseline drift.** A satellite outage, a footprint change or a new satellite changes the
  detection rate. A footprint change starts a new row but not a new baseline.

## Data

Two VIIRS satellites per day, through the FIRMS area API (record 038): Suomi NPP and NOAA-20 up to
1 Nov 2026, NOAA-20 and NOAA-21 from 2 Nov 2026, when S-NPP NRT ended. For each plant, day and
satellite the standard product (SP) is used if it was fetched, otherwise the near-real-time
product (NRT). A day is scored only when both satellites of its pair were fetched for it. A
baseline that spans 2 Nov 2026 mixes the two pairs.

A plant's footprint is an OpenStreetMap polygon that contains the operator's point, or a circle
round the point when none does (record 037). A detection counts if it is inside the footprint or
within 375 m of its edge, which is one pixel. Every footprint that is not an exact polygon is
flagged approximate.

## Score

For a plant and a UTC day, `x = ln(1 + FRP sum in MW)`. The baseline is the median and the MAD of
`x` over the scored days from 90 days before to the day before (record 039). Days with no row are
missing, never zero. A day needs 60 scored days in its window or it gets no score.

```
z = (x - median) / greatest(1.4826 * MAD, 0.5)
```

The floor means a plant that is usually dark needs about 11 MW in a day to reach z = 5. The score
and baseline are stored on the row as known when it was written. A later revision of an old day
does not rescore later days. All of this is SQL: `flare_day_write` in migration r0009.

Thresholds are rows in `flare_threshold`. Until calibrated, signal is z of 3.5 with at least 1
detection and alert is z of 6.0 with at least 2. Calibration picks the lowest z on a 0.25 grid from
3.0 to 10.0 whose false alarm rate is at or under a target: 1.0 per plant-month for signal, 0.2 for
alert. It refuses with fewer than 1,000 quiet scored plant-days.

## Definitions

All as of a time T. A row counts only if it was known by T.

- **Scored plant-day:** a current `flare_day` with a score.
- **Flagged:** a scored plant-day with `z >= z_min` and `n_detections >= min_detections`, for the
  threshold in force at T.
- **Event set:** current `unplanned` outage rows, at a plant with a footprint, whose start date is a
  scored plant-day. `planned` rows are counted but left out of the hit rate, because they are
  announced ahead.
- **First report:** the earliest publication time, or fetch time when there is none, of any source
  of any row in the event's chain.
- **Hit:** a flagged day at that plant from 3 days before to 3 days after the start date.
- **Lead time:** first report minus the earliest `available_at` among the hit's flagged days, in
  hours. Negative means the news came first. The median is `percentile_cont(0.5)`.
- **Quiet plant-day:** a scored plant-day with no outage row start and no regulator item at the
  plant within 7 days either side.
- **False alarm rate:** flagged quiet plant-days divided by quiet plant-days over 30.4375.
- **Hit rate interval:** Wilson 95 percent, computed in SQL.

## SQL

The figures come from `src/refinery_watch/flare/research.py`. The core of it is below.

Flagged days and the earliest availability for each event:

```sql
SELECT min(f.available_at)
FROM days f
WHERE f.is_flagged AND f.refinery_id = e.refinery_id
  AND f.day BETWEEN e.start_date - 3 AND e.start_date + 3
```

Quiet days and the false alarm rate:

```sql
WITH quiet AS (
  SELECT d.z, d.n_detections
  FROM flare_day_current_as_of(:as_of) d
  WHERE d.z IS NOT NULL
    AND NOT EXISTS (SELECT 1 FROM outage_current_as_of(:as_of) o
                    WHERE o.refinery_id = d.refinery_id
                      AND o.start_date BETWEEN d.day - 7 AND d.day + 7)
    AND NOT EXISTS (SELECT 1 FROM tceq_event t
                    WHERE t.refinery_id = d.refinery_id AND t.known_at <= :as_of
                      AND (coalesce(t.started_at, t.known_at) AT TIME ZONE 'UTC')::date
                          BETWEEN d.day - 7 AND d.day + 7)
)
SELECT count(*) FILTER (WHERE z >= :z_min AND n_detections >= :min_detections)
         * 30.4375 / nullif(count(*), 0) AS false_alarms_per_plant_month
FROM quiet;
```

Wilson 95 percent bounds for `h` hits in `n` events, with `p = h / n` and `k = 1.96`:

```
low  = (p + k^2 / (2n) - k * sqrt(p * (1 - p) / n + k^2 / (4n^2))) / (1 + k^2 / n)
high = (p + k^2 / (2n) + k * sqrt(p * (1 - p) / n + k^2 / (4n^2))) / (1 + k^2 / n)
```

Both are undefined when `n` is 0. The SQL uses `nullif(n, 0)`, so they come out empty.

## Running it

```
python -m refinery_watch.flare research --out docs/research/flare-lead-time-results.md
python -m refinery_watch.flare calibrate --kind signal
python -m refinery_watch.flare calibrate --kind alert
```

`research` writes the results file only. It never edits this document. `calibrate` prints the
curve and writes a threshold row only with `--write`. See the runbook for the order of the steps.

## Event study

No event study results exist yet. No claim is made here about hit rate, lead time or false
alarms. The table below is a placeholder until the run is done.

The `study` command checks the flare score against the golden set, on FIRMS history alone. It
needs no database and writes nothing to one.

### Method

1. Events. Every `unplanned` row in the golden set with a start date. Rows that repeat the same
   plant, unit and start date in two articles are one event. The start is 00:00 UTC on the start
   date, because the golden set gives a date only and flare days are UTC days.
2. Footprint. A circle round the plant's point in the locations file
   (`REFINERY_LOCATIONS_CSV_PATH`), as `footprints --circles` writes it. Every one is
   approximate. OSM outlines live only in the database, and the Overpass source is not cleared,
   so none is used. A plant with no point is listed as `no location`.
3. Data. FIRMS area requests for each plant from 180 days before the start to 3 days after:
   the event window of 30 days before to 3 days after, 60 days before that for the false alarm
   count, and the 90 days the earliest of those is scored against. Nothing from the last 2 days
   before the run is fetched or cached, as FIRMS may still be adding to them. S-NPP and NOAA-20
   standard products (`VIIRS_SNPP_SP`, `VIIRS_NOAA20_SP`) where FIRMS has published them, and
   near-real-time (NRT) where it has not, which is usually the last few months. NOAA-21 only from
   2 Nov 2026, as in record 038. The results show for each event how many scored days used SP,
   NRT or a mix. A reply with an FRP that rounds to 10,000,000 MW or more, which the database
   column could not hold, is treated as invalid and not cached. Requests reuse
   `firms.area_path`, `firms.parse_area_csv` and `firms.assign`. Each covers at most 5 days, the
   limit in `firms.MAX_RANGE_DAYS`, on a fixed 5-day grid so that two events at one plant share
   requests.
4. Score. The method above, unchanged: `x = ln(1 + FRP sum)`, median and MAD over the scored days
   90 to 1 days before, at least 60 of them, the 0.5 floor, both satellites of the day's pair
   needed, SP over NRT, FRP rounded to two places and coordinates to five as the database
   stores them. The event study repeats it in Python (record 059).
   A parity test scores one synthetic scenario both ways and compares, for each day, the
   detection count, FRP sum, products, x, baseline median, MAD, baseline day count, z and
   `available_at`. The scenario has gaps, several detections a day, duplicate rows, FRP that
   needs rounding, SP over NRT and the switch to NOAA-21. It does not cover footprint matching,
   which both paths take from `firms.assign`. A second test pins the source of the three SQL
   functions to `study.SCORE_VERSION`, so a change to the SQL score fails until both are
   updated.
5. Flag. The seeded `signal` threshold: z of 3.5 or more with at least 1 detection. `--threshold
   alert` uses z of 6.0 with at least 2.

### Definitions

- **Flagged:** a flagged day from 30 days before the start to 3 days after.
- **First flag time:** the earliest `available_at` among the flagged days in a window. For
  backfilled days that is the last detection that day plus 3 hours, as in `flare_day_write`. The
  table gives it twice: for day -30 to +3, and for day -3 to +3, the window `research` uses for a
  hit.
- **First news time:** the `published` date of the earliest golden article that lists the event,
  at 12:00 UTC. The golden set has no time of day and no `known_at`; 12:00 UTC is the time the
  golden runner gives each article. A lead is therefore good to about half a day either way.
  A stricter study would leave out events whose first report is known only to the day; this
  one keeps them, so its leads are rough.
- **Lead or lag:** first flag time minus first news time, in hours, for each of the two
  windows. Negative means the flag came first.
- **Quiet plant-day:** a scored day at a study plant whose 90 baseline days were all scored,
  that lies outside every event window (day -30 to +3) at the plant, and that has no golden
  start date (any event type) at the plant within 7 days either side (`research.QUIET_DAYS`).
  Regulator items are not used, as there is no database. A flag on a quiet plant-day is a false
  alarm. The results give both counts. As in the main research, an outage nobody reported counts
  as a false alarm.

### Sample

From `golden_v0.json` as it stands: 14 unplanned rows, 10 with a start date, 4 without. The 10
events are at 7 plants. That is about 605 FIRMS requests. The run is far too small to give a rate;
it shows only whether the method behaves on known cases. Several golden articles appeared weeks
or months after the start, so for those events the article is not the first report, and the lag
says little about the signal.

### Results

| Event | Plant | Unit | Start | Status | Scored days | Days SP/NRT/mixed | Flagged, day -30 to +3 | First flag, day -30 to +3 (UTC) | z | Lead or lag (h), day -30 to +3 | First flag, day -3 to +3 (UTC) | Lead or lag (h), day -3 to +3 | First news (UTC) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| run pending | | | | | | | | | | | | | |

Sample size, quiet plant-days and false alarms: run pending.

### Running the study

FIRMS allows 5,000 transactions per 10 minutes per key. The study makes at most 500 in any 10
minutes, at least 1 s apart, the crawl delay in `data/sources.csv`. The shared fetcher also
waits 5 s between requests, so the whole run takes about 50 minutes. Each request counts as one
transaction, and the results file gives the count. Retries the fetcher makes after a 429 or 5xx
reply are not in that count.

The locations file is the one the flare footprints use (record 037, and "Flare signal" in
`docs/runbook.md`). No such file exists yet in the repo or the research data; the owner compiles
it by hand, one point per plant. Its header is
`refinery_id,lat,lon,radius_m,osm_ref,source_url,verified`, with `refinery_id` from
`refineries.csv`, `radius_m` from 500 to 10000 (blank means 2500), `osm_ref` blank or `way/123`
or `relation/456`, and `verified` `yes` or `no`. The study needs rows only for the 7 golden
plants. A plant with no row is reported as `no location` and not fetched.

With `FIRMS_MAP_KEY`, `CONTACT_EMAIL` and `REFINERY_LOCATIONS_CSV_PATH` in `.env`, run this
from the repo root:

```
uv run --locked --env-file .env python -m refinery_watch.flare study \
  --golden ../refinery-watch-research/golden/golden_v0.json \
  --state-dir "$HOME/.refinery-watch/flare-study"
```

To resume after a stop or a failure, run the same command again. Each FIRMS reply is saved as raw
CSV under the state folder, named by product, box and date range, and a plant whose requests all
succeeded is recorded in `progress.json` with the score version. A rerun skips both, and
scores saved plants again from the cache if the score version has changed. A malformed
`progress.json` is logged and ignored, and the run starts from the cache. Files are written to a
temporary name and then renamed, so a stop never leaves half a file.

The results go to `docs/research/flare-event-study-results.md`, or the path given with `--out`.
That file is in `.gitignore`: results from real data are not committed. The command never writes
this document. It never prints the key; a failed request is reported by reason, host and status
only. If the key is unset it stops with `FIRMS_MAP_KEY is not set`.
