"""several values per spec, each with its condition

Adds ``conditional_values`` (JSONB) to ``variant_specs`` and ``variant_spec_history``:
every value a brochure prints for one spec under different conditions (petrol / CNG
tank, boot space with seats up / folded, torque per gearbox). ``value_num`` keeps the
first value, so filters, rankings and older code are unaffected. Additive and nullable;
downgrade drops the columns, and with them only the extra values, which
``tools.renormalize_specs`` and a re-extraction derive again.

Revision ID: v2_0005
Revises: v2_0004
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "v2_0005"
down_revision: str | Sequence[str] | None = "v2_0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("variant_specs", "variant_spec_history")


def upgrade() -> None:
    for table in TABLES:
        op.add_column(table, sa.Column("conditional_values", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    for table in TABLES:
        op.drop_column(table, "conditional_values")
