"""Persist reported quarterly growth and operating-margin evidence."""

import sqlalchemy as sa
from alembic import op

revision = "f1e2a3b4c5d6"
down_revision = "e0d1f2a3b4c5"
branch_labels = None
depends_on = None

_FIELDS = {
    "quarterly_as_of_date": sa.Date, "quarterly_source": sa.String, "quarterly_date_estimated": sa.Integer,
    "quarterly_sales_yoy": sa.Float, "quarterly_sales_yoy_prev": sa.Float, "quarterly_pat_yoy_prev": sa.Float,
    "quarterly_pat_cr": sa.Float, "quarterly_pat_year_ago_cr": sa.Float, "quarterly_net_margin": sa.Float,
    "quarterly_net_margin_year_ago": sa.Float, "quarterly_operating_margin": sa.Float,
    "quarterly_operating_margin_year_ago": sa.Float, "margin_expansion_slope": sa.Float,
}


def upgrade():
    inspector = sa.inspect(op.get_bind())
    for table in ("multibaggers", "fundamentals_pit"):
        fields = {**_FIELDS, "quarter_end": sa.Date} if table == "multibaggers" else _FIELDS
        existing = {column["name"] for column in inspector.get_columns(table)}
        for field, kind in fields.items():
            if field not in existing:
                op.add_column(table, sa.Column(field, kind()))


def downgrade():
    for table in ("fundamentals_pit", "multibaggers"):
        with op.batch_alter_table(table) as batch:
            for field in _FIELDS:
                batch.drop_column(field)
            if table == "multibaggers":
                batch.drop_column("quarter_end")
