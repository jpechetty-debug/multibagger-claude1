"""Persist price-history evidence for the current momentum-growth screen."""

import sqlalchemy as sa
from alembic import op

revision = "d9c0e1f2a3b4"
down_revision = "c8b9d0e1f2a3"
branch_labels = None
depends_on = None


def upgrade():
    existing = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("multibaggers")}
    for column in (
        sa.Column("avg_volume_10d", sa.Float()),
        sa.Column("last_price_date", sa.Date()),
        sa.Column("history_bars_1y", sa.Integer()),
    ):
        if column.name not in existing:
            op.add_column("multibaggers", column)


def downgrade():
    with op.batch_alter_table("multibaggers") as batch:
        batch.drop_column("history_bars_1y")
        batch.drop_column("last_price_date")
        batch.drop_column("avg_volume_10d")
