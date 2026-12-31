"""Retain live screening inputs for forward validation. Legacy rows stay unversioned."""

import sqlalchemy as sa
from alembic import op

revision = "b3c4d5e6f708"
down_revision = "a2b3c4d5e6f7"
branch_labels = None
depends_on = None

_FIELDS = {
    "rating": sa.String, "sales_growth": sa.Float, "roe": sa.Float, "peg_ratio": sa.Float,
    "data_confidence": sa.Float, "data_quality_flags": sa.Text, "technical_signal": sa.String,
    "atr": sa.Float, "rsi": sa.Float, "screen_version": sa.Integer,
}


def upgrade():
    if not sa.inspect(op.get_bind()).has_table("shortlist_universe"):
        op.create_table("shortlist_universe", sa.Column("capture_day", sa.Date, primary_key=True),
                        sa.Column("sectors_json", sa.Text, nullable=False))
    existing = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("fundamentals_pit")}
    for name, kind in _FIELDS.items():
        if name not in existing:
            op.add_column("fundamentals_pit", sa.Column(name, kind()))


def downgrade():
    op.drop_table("shortlist_universe")
    with op.batch_alter_table("fundamentals_pit") as batch:
        for name in _FIELDS:
            batch.drop_column(name)
