"""Create game invitations.

Revision ID: 0005
Revises: 0004

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0005"
down_revision: str | Sequence[str] | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "santa_game_invitations",
        sa.Column("id", sa.Uuid, primary_key=True),
        sa.Column("game_id", sa.Uuid, nullable=False),
        sa.Column("login", sa.String(255), nullable=False),
        sa.Column("state", sa.String(8), nullable=False, server_default="pending"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.clock_timestamp()),
        sa.ForeignKeyConstraint(
            ["game_id"], ["santa_games.id"], name="fk_santa_game_invitations_game", ondelete="CASCADE"
        ),
        sa.CheckConstraint(
            "char_length(login) BETWEEN 1 AND 255 AND login = btrim(login)", name="ck_santa_game_invitations_login"
        ),
        sa.CheckConstraint(
            "state IN ('pending', 'accepted', 'declined', 'revoked')", name="ck_santa_game_invitations_state"
        ),
    )
    op.create_index("ix_santa_game_invitations_game_id", "santa_game_invitations", ["game_id"])
    op.create_index(
        "uq_santa_game_invitations_pending",
        "santa_game_invitations",
        ["login", "game_id"],
        unique=True,
        postgresql_where=sa.text("state = 'pending'"),
    )


def downgrade() -> None:
    op.drop_table("santa_game_invitations")
