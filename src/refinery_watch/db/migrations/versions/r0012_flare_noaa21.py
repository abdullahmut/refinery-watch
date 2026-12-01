"""Flare: allow NOAA-21, score each day on its satellite pair, re-score days scored early."""

from alembic import op

from refinery_watch.db.migrations.params import grant, pin_search_path

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None

SATELLITE_CHECK = "satellite IN ('SNPP','NOAA20','NOAA21')"

STATEMENTS = [
    "ALTER TABLE flare_detection DROP CONSTRAINT flare_detection_satellite_check",
    f"ALTER TABLE flare_detection ADD CONSTRAINT flare_detection_satellite_check"
    f" CHECK ({SATELLITE_CHECK})",
    "ALTER TABLE flare_coverage DROP CONSTRAINT flare_coverage_satellite_check",
    f"ALTER TABLE flare_coverage ADD CONSTRAINT flare_coverage_satellite_check"
    f" CHECK ({SATELLITE_CHECK})",
    # S-NPP NRT ended on 2 Nov 2026. flare.firms.NOAA21_FROM holds the same date.
    """
    CREATE FUNCTION flare_satellites(p_day date)
    RETURNS text[] LANGUAGE sql IMMUTABLE AS $$
      SELECT CASE WHEN p_day >= DATE '2026-11-02' THEN ARRAY['NOAA20','NOAA21']
                  ELSE ARRAY['NOAA20','SNPP'] END
    $$
    """,
    """
    CREATE OR REPLACE FUNCTION flare_day_figures(p_refinery_id text, p_day date,
                                                 as_of timestamptz)
    RETURNS TABLE (n_detections int, frp_sum_mw numeric, products text[],
                   last_acquired_at timestamptz)
    LANGUAGE sql STABLE AS $$
      WITH cov AS (
        SELECT c.satellite, bool_or(c.product = 'SP') AS has_sp
        FROM flare_coverage c
        WHERE c.refinery_id = p_refinery_id AND c.day = p_day AND c.known_at <= as_of
          AND c.satellite = ANY(flare_satellites(p_day))
        GROUP BY c.satellite
      ), chosen AS (
        SELECT satellite, CASE WHEN has_sp THEN 'SP' ELSE 'NRT' END AS product FROM cov
      ), det AS (
        SELECT d.frp_mw, d.acquired_at
        FROM chosen c
        JOIN flare_detection d
          ON d.refinery_id = p_refinery_id AND d.satellite = c.satellite
         AND d.product = c.product AND d.known_at <= as_of
         AND (d.acquired_at AT TIME ZONE 'UTC')::date = p_day
      )
      SELECT (SELECT count(*) FROM det)::int,
             (SELECT coalesce(sum(frp_mw), 0) FROM det),
             (SELECT array_agg(satellite || ':' || product ORDER BY satellite) FROM chosen),
             (SELECT max(acquired_at) FROM det)
      WHERE (SELECT count(*) FROM chosen) = 2
    $$
    """,
    # As in r0009, except that a live row scored within 3 hours of its day's end is written
    # again by a live call after that, even with the same figures, so the note can tell a
    # complete day by available_at.
    """
    CREATE OR REPLACE FUNCTION flare_day_write(p_refinery_id text, p_day date,
                                               p_backfilled boolean, p_job_run_id bigint)
    RETURNS bigint LANGUAGE plpgsql AS $$
    DECLARE
      f        record;
      b        record;
      cur      flare_day%ROWTYPE;
      fp       bigint;
      xv       double precision;
      zv       double precision;
      avail    timestamptz;
      new_id   bigint;
      settled  timestamptz := ((p_day + 1)::timestamp AT TIME ZONE 'UTC') + interval '3 hours';
    BEGIN
      PERFORM pg_advisory_xact_lock(7746022);
      SELECT * INTO f FROM flare_day_figures(p_refinery_id, p_day, clock_timestamp());
      IF NOT FOUND THEN
        RETURN NULL;
      END IF;
      SELECT * INTO cur FROM flare_day_current_as_of(clock_timestamp())
        WHERE refinery_id = p_refinery_id AND day = p_day;
      IF FOUND AND cur.n_detections = f.n_detections AND cur.frp_sum_mw = f.frp_sum_mw
         AND cur.products = f.products
         AND (p_backfilled OR cur.backfilled OR cur.available_at >= settled
              OR clock_timestamp() < settled) THEN
        RETURN NULL;
      END IF;
      SELECT id INTO fp FROM footprint_current_as_of(clock_timestamp())
        WHERE refinery_id = p_refinery_id;
      IF fp IS NULL THEN
        RETURN NULL;
      END IF;
      SELECT * INTO b FROM flare_baseline(p_refinery_id, p_day, clock_timestamp());
      xv := ln(1 + f.frp_sum_mw);
      IF b.n_days >= 60 THEN
        zv := (xv - b.median_x) / greatest(1.4826 * b.mad_x, 0.5);
      END IF;
      IF p_backfilled THEN
        avail := least(clock_timestamp(),
                       coalesce(f.last_acquired_at,
                                (p_day + 1)::timestamp AT TIME ZONE 'UTC') + interval '3 hours');
      END IF;
      INSERT INTO flare_day (refinery_id, footprint_id, day, supersedes, n_detections,
                             frp_sum_mw, products, x, baseline_median, baseline_mad,
                             baseline_days, z, backfilled, available_at, job_run_id)
      VALUES (p_refinery_id, fp, p_day, cur.id, f.n_detections, f.frp_sum_mw, f.products, xv,
              b.median_x, b.mad_x, b.n_days, zv, p_backfilled, avail, p_job_run_id)
      RETURNING id INTO new_id;
      RETURN new_id;
    END
    $$
    """,
]

PINNED = (
    "flare_satellites(date)",
    "flare_day_figures(text, date, timestamptz)",
    "flare_day_write(text, date, boolean, bigint)",
)


def upgrade() -> None:
    for statement in STATEMENTS:
        op.execute(statement)
    # CREATE OR REPLACE resets the function's SET clause, so the path is pinned again.
    for statement in pin_search_path(*PINNED):
        op.execute(statement)
    op.execute("REVOKE EXECUTE ON FUNCTION flare_satellites(date) FROM PUBLIC")
    op.execute(grant("EXECUTE", "FUNCTION flare_satellites(date)"))


def downgrade() -> None:
    raise NotImplementedError("forward-only")
