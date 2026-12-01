"""Store the note's subject, so a retry can send the stored note again, and a send detail."""

from alembic import op

from refinery_watch.db.migrations.params import grant_update_columns

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None

STATEMENTS = [
    "ALTER TABLE note ADD COLUMN subject text CHECK (subject <> '')",
    "ALTER TABLE note ADD COLUMN send_detail text",
    """
    ALTER TABLE note ADD CONSTRAINT note_send_detail_check
      CHECK (send_detail IS NULL OR (send_detail = 'idempotent_conflict' AND status = 'sent'))
    """,
]


def upgrade() -> None:
    for statement in STATEMENTS:
        op.execute(statement)
    op.execute(grant_update_columns("note", "send_detail"))


def downgrade() -> None:
    raise NotImplementedError("forward-only")
