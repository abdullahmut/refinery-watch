"""Tag eval spend apart from the production cap, log golden runs, and store the fetch charset."""

from alembic import op

from refinery_watch.db.migrations.params import app_role, pin_search_path, revoke

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None

STATEMENTS = [
    """
    ALTER TABLE extraction ADD COLUMN run_kind text NOT NULL DEFAULT 'production'
      CHECK (run_kind IN ('production','eval'))
    """,
    """
    CREATE TABLE golden_run (
      id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
      run_name        text NOT NULL UNIQUE CHECK (run_name ~ '^[0-9A-Za-z._:-]{1,64}$'),
      run_at          timestamptz NOT NULL DEFAULT clock_timestamp(),
      mode            text NOT NULL CHECK (mode IN ('live','replay')),
      model           text NOT NULL,
      prompt_version  text NOT NULL CHECK (prompt_version ~ '^extract_v[0-9]+$'),
      calls           integer NOT NULL CHECK (calls >= 0),
      tokens_in       integer NOT NULL CHECK (tokens_in >= 0),
      tokens_out      integer NOT NULL CHECK (tokens_out >= 0),
      cost_usd        numeric(10,6) NOT NULL CHECK (cost_usd >= 0 AND cost_usd < 'Infinity'),
      max_usd         numeric(10,6) NOT NULL CHECK (max_usd > 0 AND max_usd < 'Infinity'),
      stopped_by_cap  boolean NOT NULL
    )
    """,
    """
    CREATE TRIGGER golden_run_append_only BEFORE UPDATE OR DELETE ON golden_run
      FOR EACH ROW EXECUTE FUNCTION outage_append_only()
    """,
    """
    CREATE TRIGGER golden_run_no_truncate BEFORE TRUNCATE ON golden_run
      FOR EACH STATEMENT EXECUTE FUNCTION outage_append_only()
    """,
    "REVOKE ALL ON golden_run FROM PUBLIC",
    """
    CREATE OR REPLACE VIEW llm_spend AS
      SELECT 'extraction'::text AS purpose, id AS ref_id, model, called_at, tokens_in,
             tokens_out, cost_usd, run_kind
      FROM extraction
      UNION ALL
      SELECT 'note_summary', id, summary_model, summary_called_at, summary_tokens_in,
             summary_tokens_out, summary_cost_usd, 'production'
      FROM note WHERE summary_model IS NOT NULL
      UNION ALL
      SELECT 'golden_eval', id, model, run_at, tokens_in, tokens_out, cost_usd, 'eval'
      FROM golden_run
    """,
    """
    CREATE OR REPLACE FUNCTION llm_spend_usd(from_ts timestamptz, to_ts timestamptz)
    RETURNS numeric LANGUAGE sql STABLE AS $$
      SELECT coalesce(sum(cost_usd), 0) FROM llm_spend
      WHERE run_kind = 'production' AND called_at >= from_ts AND called_at < to_ts
    $$
    """,
    """
    ALTER TABLE raw_document ADD COLUMN charset text
      CHECK (charset IS NULL OR charset ~ '^[a-z0-9_-]{1,40}$')
    """,
]

PINNED = ("llm_spend_usd(timestamptz, timestamptz)",)
# Every extraction column but run_kind: only the owner, which runs the golden set, tags eval.
APP_INSERT_COLUMNS = (
    "id, raw_document_id, job_run_id, model, prompt_version, called_at, tokens_in, tokens_out,"
    " cost_usd, status, raw_output, output, error"
)


def upgrade() -> None:
    for statement in STATEMENTS:
        op.execute(statement)
    # CREATE OR REPLACE resets the function's SET clause, so the path is pinned again.
    for statement in pin_search_path(*PINNED):
        op.execute(statement)
    op.execute(revoke("INSERT", "extraction"))
    op.execute(f'GRANT INSERT ({APP_INSERT_COLUMNS}) ON extraction TO "{app_role()}"')


def downgrade() -> None:
    raise NotImplementedError("forward-only")
