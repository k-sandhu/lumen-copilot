"""Add runs.delivery_snapshot and run_deliveries uniqueness constraint (#583).

1. Adds nullable JSONB ``runs.delivery_snapshot`` so each dispatched run freezes
   its schedule's delivery configuration at enqueue time; editing or deleting
   the schedule before run completion cannot alter how the run delivers.
2. Deduplicates any pre-existing duplicate ``(tenant_id, run_id, kind)`` rows in
   ``run_deliveries`` (keeping the earliest created row) and adds the
   ``uq_run_deliveries_tenant_run_kind`` unique constraint so retries and
   concurrent completions cannot create duplicate deliveries.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0072_run_delivery_idempotency"
down_revision = "0071_saml_idp_columns"
branch_labels = None
depends_on = None

_JSON = postgresql.JSONB().with_variant(sa.JSON(), "sqlite")


def upgrade() -> None:
    op.add_column(
        "runs",
        sa.Column("delivery_snapshot", _JSON, nullable=True),
    )
    if op.get_context().dialect.name == "postgresql":
        # Migration owners must see all tenants under FORCE RLS (same transactional
        # pattern as migration 0051; rollback restores FORCE automatically).
        op.execute("ALTER TABLE run_deliveries NO FORCE ROW LEVEL SECURITY")
        op.execute(
            "DELETE FROM run_deliveries "
            "WHERE id IN ("
            "    SELECT id FROM ("
            "        SELECT id, ROW_NUMBER() OVER ("
            "            PARTITION BY tenant_id, run_id, kind "
            "            ORDER BY created_at ASC, id ASC"
            "        ) AS rn "
            "        FROM run_deliveries"
            "    ) ranked "
            "    WHERE rn > 1"
            ")"
        )
        op.execute("ALTER TABLE run_deliveries FORCE ROW LEVEL SECURITY")

    op.create_unique_constraint(
        "uq_run_deliveries_tenant_run_kind",
        "run_deliveries",
        ["tenant_id", "run_id", "kind"],
    )


def downgrade() -> None:
    op.drop_constraint(
        "uq_run_deliveries_tenant_run_kind",
        "run_deliveries",
        type_="unique",
    )
    op.drop_column("runs", "delivery_snapshot")
