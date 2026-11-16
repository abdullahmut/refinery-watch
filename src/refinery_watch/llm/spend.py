"""Model spend read under the spend lock: today's production spend, or one eval run's.

The caller owns the transaction.
"""

from decimal import Decimal
from typing import Final

from refinery_watch.db.connect import Conn
from refinery_watch.db.events import require_row

SPEND_LOCK_KEY: Final = 7746002

SPENT_TODAY_SQL: Final = (
    "SELECT llm_spend_usd(d AT TIME ZONE %(tz)s, (d + interval '1 day') AT TIME ZONE %(tz)s)"
    " AS spent"
    " FROM (SELECT date_trunc('day', clock_timestamp() AT TIME ZONE %(tz)s) AS d) s"
)


SPENT_IN_RUN_SQL: Final = (
    "SELECT coalesce(sum(cost_usd), 0) AS spent FROM extraction"
    " WHERE run_kind = 'eval' AND job_run_id = %s"
)


def lock_spend(conn: Conn) -> None:
    """Takes the spend lock on the caller's transaction. It is held until commit or rollback."""
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (SPEND_LOCK_KEY,))


def spent_today_usd(conn: Conn, cap_tz: str) -> Decimal:
    """Spend since midnight in cap_tz, by the database clock, so the day matches called_at."""
    row = require_row(conn.execute(SPENT_TODAY_SQL, {"tz": cap_tz}).fetchone())
    return Decimal(row["spent"])


def spent_in_run_usd(conn: Conn, job_run_id: int) -> Decimal:
    """Eval spend recorded for one job run, whatever the day."""
    row = require_row(conn.execute(SPENT_IN_RUN_SQL, (job_run_id,)).fetchone())
    return Decimal(row["spent"])


def cap_allows(spent: Decimal, estimate: Decimal, cap: Decimal) -> bool:
    return spent + estimate <= cap
