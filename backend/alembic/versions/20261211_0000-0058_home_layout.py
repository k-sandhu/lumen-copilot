"""Add a nullable per-account Home layout override (#995).

Revision ID: 0058_home_layout
Revises: 0057_message_history_index
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0058_home_layout"
down_revision: str | None = "0057_message_history_index"
branch_labels: str | None = None
depends_on: str | None = None

_CHECK = "ck_user_preferences_home_layout"


def upgrade() -> None:
    op.add_column("user_preferences", sa.Column("home_layout", sa.String(20), nullable=True))
    op.create_check_constraint(
        _CHECK,
        "user_preferences",
        "home_layout IN ('ask_resume', 'start_task', 'team_workspace')",
    )


def downgrade() -> None:
    op.drop_constraint(_CHECK, "user_preferences", type_="check")
    op.drop_column("user_preferences", "home_layout")
