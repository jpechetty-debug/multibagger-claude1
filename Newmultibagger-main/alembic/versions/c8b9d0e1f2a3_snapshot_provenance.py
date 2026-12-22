"""Add snapshot provenance and a durable PIT synchronization queue."""

import sqlalchemy as sa
from alembic import op

revision = "c8b9d0e1f2a3"
down_revision = "bd6baa11e5ff"
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    existing = {column["name"] for column in inspector.get_columns("fundamentals_pit")}
    for column in (
        sa.Column("source_as_of_date", sa.Date()),
        sa.Column("report_date", sa.Date()),
        sa.Column("batch_id", sa.String()),
    ):
        if column.name not in existing:
            op.add_column("fundamentals_pit", column)
    if not inspector.has_table("pit_sync_outbox"):
        op.create_table(
            "pit_sync_outbox",
            sa.Column("batch_id", sa.String(), primary_key=True),
            sa.Column("payload", sa.Text(), nullable=False),
        )


def downgrade():
    op.drop_table("pit_sync_outbox")
    with op.batch_alter_table("fundamentals_pit") as batch:
        batch.drop_column("batch_id")
        batch.drop_column("report_date")
        batch.drop_column("source_as_of_date")
