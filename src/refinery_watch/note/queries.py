"""The note's SQL. Every number the note shows is a column one of these queries returns."""

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Final

from refinery_watch.db.connect import Conn

EIA_SERIES: Final = ("eia.us_refinery_utilisation_pct",)
SOURCES_PER_LINE: Final = 3

# Chains with at least one non-regulator source known by as_of, and when the first one became
# known. Regulator-only chains are signals and are not counted as offline. A chain is new in the
# window in which it was first kept, so one that gains a company source later shows as new then.
KEPT: Final = """
  SELECT e.chain_id, min(s.known_at) AS first_kept
  FROM event_source s
  JOIN outage_event e ON e.id = s.outage_event_id
  WHERE s.known_at <= %(as_of)s AND e.known_at <= %(as_of)s AND s.source_kind <> 'regulator'
  GROUP BY e.chain_id
"""

# An open outage expected back within 7 days of the note date. Each chain shows in one list:
# new in this window goes under new, else restarting soon goes under restarting, else ongoing.
# An overdue one stays ongoing.
RESTARTING_SOON: Final = (
    "coalesce(o.expected_restart_date BETWEEN %(note_date)s AND %(note_date)s + 7, false)"
)

UNIT: Final = """
  CASE WHEN {t}.whole_plant THEN 'whole plant'
       WHEN u.id IS NULL THEN 'unit not named'
       ELSE u.unit_code || CASE WHEN u.unit_tag <> '' THEN ' ' || u.unit_tag ELSE '' END
  END AS unit
"""


def _sql(template: str) -> str:
    """Fills the shared fragments into a query. Only module constants go in."""
    out = template.replace("@KEPT@", KEPT).replace("@RESTARTING_SOON@", RESTARTING_SOON)
    for table in ("c", "o"):
        out = out.replace(f"@UNIT_{table}@", UNIT.format(t=table))
    return out


CUTOFF_SQL: Final = "SELECT outage_cutoff() AS as_of"

WINDOW_SQL: Final = """
WITH prev AS (
  SELECT max(as_of) AS as_of FROM note WHERE status = 'sent' AND as_of < %(as_of)s
), w AS (
  SELECT coalesce(prev.as_of, %(as_of)s - interval '24 hours') AS prev_as_of,
         prev.as_of IS NULL AS first_note
  FROM prev
)
SELECT w.prev_as_of, w.first_note,
       (%(as_of)s AT TIME ZONE 'Asia/Dubai')::date AS note_date,
       to_char(%(as_of)s AT TIME ZONE 'Asia/Dubai', 'HH24:MI') AS as_of_time_local,
       to_char(w.prev_as_of AT TIME ZONE 'Asia/Dubai', 'HH24:MI Dy DD Mon') AS prev_local
FROM w
"""

NEW_SQL: Final = _sql(
    """
WITH kept AS (@KEPT@)
SELECT c.chain_id, r.name AS refinery, r.country, @UNIT_c@,
       c.event_type, c.capacity_affected_kbd AS kbd, c.capacity_basis,
       c.start_date, c.start_unknown, c.expected_restart_date, c.confidence,
       to_char(k.first_kept AT TIME ZONE 'Asia/Dubai', 'HH24:MI Dy DD Mon') AS reported_local,
       NOT EXISTS (SELECT 1 FROM outage_as_of(%(as_of)s) o WHERE o.id = c.id) AS closed
FROM outage_current_as_of(%(as_of)s) c
JOIN kept k ON k.chain_id = c.chain_id
JOIN refinery r ON r.id = c.refinery_id
LEFT JOIN refinery_unit u ON u.id = c.refinery_unit_id
WHERE c.event_type IN ('unplanned', 'planned') AND k.first_kept > %(prev_as_of)s
ORDER BY c.capacity_affected_kbd DESC NULLS LAST, k.first_kept, c.chain_id
"""
)

ONGOING_SQL: Final = _sql(
    """
WITH kept AS (@KEPT@)
SELECT o.chain_id, r.name AS refinery, r.country, @UNIT_o@,
       o.event_type, o.capacity_affected_kbd AS kbd, o.capacity_basis,
       o.start_date, o.start_unknown, o.expected_restart_date, o.confidence,
       coalesce(o.expected_restart_date < %(note_date)s, false) AS overdue
FROM outage_as_of(%(as_of)s) o
JOIN kept k ON k.chain_id = o.chain_id
JOIN refinery r ON r.id = o.refinery_id
LEFT JOIN refinery_unit u ON u.id = o.refinery_unit_id
WHERE o.start_date <= %(note_date)s AND k.first_kept <= %(prev_as_of)s
  AND NOT @RESTARTING_SOON@
ORDER BY o.capacity_affected_kbd DESC NULLS LAST, o.start_date, o.chain_id
"""
)

RESTARTED_SQL: Final = _sql(
    """
WITH kept AS (@KEPT@)
SELECT rs.chain_id, r.name AS refinery, r.country, @UNIT_o@,
       o.capacity_affected_kbd AS kbd, o.capacity_basis,
       rs.start_date AS back_on, rs.start_date - o.start_date AS days_down, o.start_unknown,
       rs.confidence
FROM outage_current_as_of(%(as_of)s) rs
JOIN kept k ON k.chain_id = rs.chain_id
JOIN outage_event ended ON ended.id = rs.ends_event_id
JOIN outage_current_as_of(%(as_of)s) o ON o.chain_id = ended.chain_id
JOIN refinery r ON r.id = o.refinery_id
LEFT JOIN refinery_unit u ON u.id = o.refinery_unit_id
WHERE rs.event_type = 'restart' AND k.first_kept > %(prev_as_of)s
ORDER BY o.capacity_affected_kbd DESC NULLS LAST, rs.start_date, rs.chain_id
"""
)

RESTARTING_SQL: Final = _sql(
    """
WITH kept AS (@KEPT@)
SELECT o.chain_id, r.name AS refinery, r.country, @UNIT_o@,
       o.event_type, o.capacity_affected_kbd AS kbd, o.capacity_basis,
       o.start_date, o.start_unknown, o.expected_restart_date, o.confidence
FROM outage_as_of(%(as_of)s) o
JOIN kept k ON k.chain_id = o.chain_id
JOIN refinery r ON r.id = o.refinery_id
LEFT JOIN refinery_unit u ON u.id = o.refinery_unit_id
WHERE @RESTARTING_SOON@
  AND o.start_date <= %(note_date)s
  AND k.first_kept <= %(prev_as_of)s
ORDER BY o.expected_restart_date, o.capacity_affected_kbd DESC NULLS LAST, o.chain_id
"""
)

TOTALS_SQL: Final = _sql(
    """
WITH kept AS (@KEPT@),
open_now AS (
  SELECT o.* FROM outage_as_of(%(as_of)s) o
  WHERE o.start_date <= %(note_date)s AND o.chain_id IN (SELECT chain_id FROM kept)
),
new_chains AS (
  SELECT c.* FROM outage_current_as_of(%(as_of)s) c
  JOIN kept k ON k.chain_id = c.chain_id
  WHERE c.event_type IN ('unplanned', 'planned') AND k.first_kept > %(prev_as_of)s
),
restarts AS (
  SELECT rs.chain_id FROM outage_current_as_of(%(as_of)s) rs
  JOIN kept k ON k.chain_id = rs.chain_id
  WHERE rs.event_type = 'restart' AND k.first_kept > %(prev_as_of)s
)
SELECT (SELECT coalesce(sum(capacity_affected_kbd), 0) FROM open_now) AS offline_kbd,
       (SELECT count(*) FROM open_now) AS open_count,
       (SELECT count(*) FROM open_now WHERE capacity_affected_kbd IS NULL) AS open_not_stated,
       (SELECT count(*) FROM new_chains) AS new_count,
       (SELECT coalesce(sum(capacity_affected_kbd), 0) FROM new_chains) AS new_kbd,
       (SELECT count(*) FROM restarts) AS restarted_count,
       (SELECT count(DISTINCT o.chain_id) FROM outage_as_of(%(as_of)s) o
         WHERE o.start_date <= %(note_date)s
           AND o.chain_id NOT IN (SELECT chain_id FROM kept)) AS regulator_only_count
"""
)

SOURCES_SQL: Final = """
SELECT chain_id, url, source_name, total FROM (
  SELECT e.chain_id, d.url, src.name AS source_name,
         bool_or(s.role = 'primary') AS is_primary, min(s.known_at) AS first_known,
         s.raw_document_id,
         count(*) OVER (PARTITION BY e.chain_id) AS total
  FROM event_source s
  JOIN outage_event e ON e.id = s.outage_event_id
  JOIN raw_document d ON d.id = s.raw_document_id
  JOIN source src ON src.id = d.source_id
  WHERE e.chain_id = ANY(%(chain_ids)s)
    AND e.known_at <= %(as_of)s AND s.known_at <= %(as_of)s
  GROUP BY e.chain_id, s.raw_document_id, d.url, src.name
) x
ORDER BY chain_id, is_primary DESC, first_known, raw_document_id
"""

EIA_SQL: Final = """
WITH v AS (
  SELECT DISTINCT ON (series, observed_on) series, observed_on, value, unit, known_at
  FROM price
  WHERE series = ANY(%(series)s) AND known_at <= %(as_of)s
  ORDER BY series, observed_on, known_at DESC
), r AS (
  SELECT v.*, row_number() OVER (PARTITION BY series ORDER BY observed_on DESC) AS rn FROM v
)
SELECT c.series, c.observed_on, c.value, c.unit,
       p.observed_on AS previous_observed_on, p.value AS previous_value,
       c.value - p.value AS change,
       CASE sign(c.value - p.value) WHEN 1 THEN 'up' WHEN -1 THEN 'down' WHEN 0 THEN 'unchanged'
       END AS direction,
       c.known_at > %(prev_as_of)s AS is_new
FROM r c LEFT JOIN r p ON p.series = c.series AND p.rn = 2
WHERE c.rn = 1
ORDER BY c.series
"""

# Flare signal on the latest settled scored UTC day: plants whose z clears the signal threshold.
# A signal, not an outage. It feeds no total and no summary fact. A day is settled when it has
# ended and 3 hours of NRT latency have passed at the cut-off, and every plant row for it was
# scored (known_at) after those 3 hours. A day with any row scored sooner is skipped for the one
# before. No row when no settled day has a score or no signal threshold exists; one row with a
# NULL refinery when the day has no plant above its normal.
FLARE_SQL: Final = """
WITH t AS (
  SELECT * FROM flare_threshold_as_of('signal', %(as_of)s) WHERE id IS NOT NULL
), rows_in AS (
  SELECT d.* FROM flare_day_current_as_of(%(as_of)s) d
  WHERE d.day <= ((%(as_of)s - interval '3 hours') AT TIME ZONE 'UTC')::date - 1
), settled AS (
  SELECT day FROM rows_in
  GROUP BY day
  HAVING bool_and(known_at >= ((day + 1)::timestamp AT TIME ZONE 'UTC') + interval '3 hours')
     AND bool_or(z IS NOT NULL)
), latest AS (
  SELECT max(day) AS day FROM settled WHERE EXISTS (SELECT 1 FROM t)
), flagged AS (
  SELECT s.refinery_id, s.footprint_id, s.z
  FROM rows_in s
  JOIN latest l ON l.day = s.day
  JOIN t ON true
  WHERE s.z IS NOT NULL AND s.z >= t.z_min AND s.n_detections >= t.min_detections
)
SELECT l.day AS flare_day, r.name AS refinery, f.approximate,
       count(g.refinery_id) OVER () AS flagged_count
FROM latest l
LEFT JOIN flagged g ON true
LEFT JOIN refinery r ON r.id = g.refinery_id
LEFT JOIN plant_footprint f ON f.id = g.footprint_id
WHERE l.day IS NOT NULL
ORDER BY g.z DESC NULLS LAST, r.name
"""

SENT_TODAY_SQL: Final = "SELECT id FROM note WHERE note_date = %(note_date)s AND status = 'sent'"


@dataclass(frozen=True, slots=True)
class Window:
    as_of: datetime
    prev_as_of: datetime
    first_note: bool
    note_date: date
    as_of_time_local: str
    prev_local: str

    def params(self) -> dict[str, Any]:
        return {"as_of": self.as_of, "prev_as_of": self.prev_as_of, "note_date": self.note_date}


@dataclass(frozen=True, slots=True)
class Source:
    url: str
    name: str


@dataclass(frozen=True, slots=True)
class Figures:
    """Everything the note shows, as the queries returned it."""

    window: Window
    totals: dict[str, Any]
    new: list[dict[str, Any]]
    ongoing: list[dict[str, Any]]
    restarted: list[dict[str, Any]]
    restarting: list[dict[str, Any]]
    eia: list[dict[str, Any]]
    sources: dict[int, list[Source]]
    source_totals: dict[int, int]
    flare: list[dict[str, Any]] = field(default_factory=list)


def cutoff(conn: Conn) -> datetime:
    """outage_cutoff() in its own short transaction, committed at once."""
    row = conn.execute(CUTOFF_SQL).fetchone()
    conn.commit()
    if row is None:
        raise RuntimeError("outage_cutoff() returned no row")
    value: datetime = row["as_of"]
    return value


def window(conn: Conn, as_of: datetime) -> Window:
    row = conn.execute(WINDOW_SQL, {"as_of": as_of}).fetchone()
    if row is None:
        raise RuntimeError("window query returned no row")
    return Window(
        as_of=as_of,
        prev_as_of=row["prev_as_of"],
        first_note=bool(row["first_note"]),
        note_date=row["note_date"],
        as_of_time_local=row["as_of_time_local"],
        prev_local=row["prev_local"],
    )


def sent_today(conn: Conn, note_date: date) -> bool:
    return conn.execute(SENT_TODAY_SQL, {"note_date": note_date}).fetchone() is not None


def _rows(conn: Conn, query: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(query, params).fetchall()]


def load_figures(conn: Conn, win: Window) -> Figures:
    """Runs every query at one cut-off, in one read-only snapshot."""
    params = win.params()
    conn.commit()
    conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
    totals = _rows(conn, TOTALS_SQL, params)[0]
    new = _rows(conn, NEW_SQL, params)
    ongoing = _rows(conn, ONGOING_SQL, params)
    restarted = _rows(conn, RESTARTED_SQL, params)
    restarting = _rows(conn, RESTARTING_SQL, params)
    eia = _rows(conn, EIA_SQL, {**params, "series": list(EIA_SERIES)})
    flare = _rows(conn, FLARE_SQL, params)
    chain_ids = sorted(
        {int(r["chain_id"]) for group in (new, ongoing, restarted, restarting) for r in group}
    )
    sources: dict[int, list[Source]] = {}
    source_totals: dict[int, int] = {}
    for row in _rows(conn, SOURCES_SQL, {**params, "chain_ids": chain_ids}):
        chain = int(row["chain_id"])
        source_totals[chain] = int(row["total"])
        kept = sources.setdefault(chain, [])
        if len(kept) < SOURCES_PER_LINE:
            kept.append(Source(row["url"], row["source_name"]))
    conn.commit()
    return Figures(
        window=win,
        totals=totals,
        new=new,
        ongoing=ongoing,
        restarted=restarted,
        restarting=restarting,
        eia=eia,
        sources=sources,
        source_totals=source_totals,
        flare=flare,
    )
