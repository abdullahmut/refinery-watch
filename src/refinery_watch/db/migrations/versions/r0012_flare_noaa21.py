"""Flare: allow NOAA-21 and score each day on the satellite pair in use that day."""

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
]

PINNED = (
    "flare_satellites(date)",
    "flare_day_figures(text, date, timestamptz)",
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
