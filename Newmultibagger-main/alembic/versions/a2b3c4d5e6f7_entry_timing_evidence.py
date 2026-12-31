"""Store measured moving-average, breakout and pullback evidence."""

import sqlalchemy as sa
from alembic import op

revision = "a2b3c4d5e6f7"
down_revision = "f1e2a3b4c5d6"
branch_labels = None
depends_on = None

_FIELDS = ("sma_20", "sma_50", "sma_200", "sma_50_change_20d", "prior_high_20d",
           "prior_low_5d", "volume_ratio_20d", "previous_close")


def upgrade():
    inspector = sa.inspect(op.get_bind())
    for table in ("multibaggers", "fundamentals_pit"):
        existing = {column["name"] for column in inspector.get_columns(table)}
        for field in _FIELDS:
            if field not in existing:
                op.add_column(table, sa.Column(field, sa.Float()))


def downgrade():
    for table in ("fundamentals_pit", "multibaggers"):
        with op.batch_alter_table(table) as batch:
            for field in _FIELDS:
                batch.drop_column(field)
