"""Store provenance for promoter encumbrance and price history."""

import sqlalchemy as sa
from alembic import op

revision = "e0d1f2a3b4c5"
down_revision = "d9c0e1f2a3b4"
branch_labels = None
depends_on = None


def upgrade():
    existing = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("multibaggers")}
    for column in (
        sa.Column("pledge_report_date", sa.Date()),
        sa.Column("pledge_published_date", sa.Date()),
        sa.Column("pledge_source", sa.String()),
        sa.Column("price_history_source", sa.String()),
    ):
        if column.name not in existing:
            op.add_column("multibaggers", column)
    existing_pit = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("fundamentals_pit")}
    for column in (
        sa.Column("pledge_pct", sa.Float()), sa.Column("pledge_report_date", sa.Date()),
        sa.Column("pledge_published_date", sa.Date()), sa.Column("pledge_source", sa.String()),
        sa.Column("last_price_date", sa.Date()), sa.Column("price_history_source", sa.String()),
        sa.Column("avg_volume_10d", sa.Float()), sa.Column("history_bars_1y", sa.Integer()),
        sa.Column("rs_rating", sa.Float()),
    ):
        if column.name not in existing_pit:
            op.add_column("fundamentals_pit", column)


def downgrade():
    with op.batch_alter_table("fundamentals_pit") as batch:
        for column in ("pledge_pct", "pledge_report_date", "pledge_published_date", "pledge_source",
                       "last_price_date", "price_history_source", "avg_volume_10d", "history_bars_1y", "rs_rating"):
            batch.drop_column(column)
    with op.batch_alter_table("multibaggers") as batch:
        for column in ("pledge_report_date", "pledge_published_date", "pledge_source", "price_history_source"):
            batch.drop_column(column)
