"""Store draw assignments.

Revision ID: 0006
Revises: 0005

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0006"
down_revision: str | Sequence[str] | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "santa_game_assignments",
        sa.Column("game_id", sa.Uuid, nullable=False),
        sa.Column("giver_user_id", sa.BigInteger, nullable=False),
        sa.Column("recipient_user_id", sa.BigInteger, nullable=False),
        sa.PrimaryKeyConstraint("game_id", "giver_user_id", name="pk_santa_game_assignments"),
        sa.UniqueConstraint("game_id", "recipient_user_id", name="uq_santa_game_assignments_recipient"),
        sa.ForeignKeyConstraint(
            ["game_id", "giver_user_id"],
            ["santa_game_participants.game_id", "santa_game_participants.user_id"],
            name="fk_santa_game_assignments_giver",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["game_id", "recipient_user_id"],
            ["santa_game_participants.game_id", "santa_game_participants.user_id"],
            name="fk_santa_game_assignments_recipient",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint("giver_user_id <> recipient_user_id", name="ck_santa_game_assignments_distinct_users"),
    )


def downgrade() -> None:
    op.execute("LOCK TABLE santa_game_assignments IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM santa_game_assignments) THEN
                RAISE EXCEPTION 'Cannot downgrade revision 0006 while game assignments exist';
            END IF;
        END
        $$
    """)
    op.drop_table("santa_game_assignments")
