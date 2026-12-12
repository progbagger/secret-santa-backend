"""Add game state.

Revision ID: 0004
Revises: 0003

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0004"
down_revision: str | Sequence[str] | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("santa_games", sa.Column("state", sa.String(19), nullable=False, server_default="registration_open"))
    op.create_check_constraint(
        "ck_santa_games_state", "santa_games", "state IN ('registration_open', 'registration_closed', 'drawn')"
    )


def downgrade() -> None:
    op.drop_constraint("ck_santa_games_state", "santa_games", type_="check")
    op.drop_column("santa_games", "state")
