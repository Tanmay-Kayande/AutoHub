"""re-seed the spec taxonomy: system_power (hybrid total system output)

Runs the same idempotent upsert as v2_0002, so the new definition reaches existing
databases. No schema change, no data change for existing rows.

Revision ID: v2_0006
Revises: v2_0005
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from autohub.specs.seed import seed_taxonomy

revision: str = "v2_0006"
down_revision: str | Sequence[str] | None = "v2_0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    seed_taxonomy(op.get_bind())


def downgrade() -> None:
    # The definition row is left in place: deleting it would cascade to any stored
    # system_power values, and an unused definition is harmless to the previous code.
    pass
