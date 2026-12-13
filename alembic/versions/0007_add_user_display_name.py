"""Add an optional display name to users.

Revision ID: 0007
Revises: 0006

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0007"
down_revision: str | Sequence[str] | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("display_name", sa.Text(), nullable=True))
    op.create_check_constraint("ck_users_display_name_length", "users", "char_length(display_name) BETWEEN 1 AND 100")


def downgrade() -> None:
    op.drop_constraint("ck_users_display_name_length", "users", type_="check")
    op.drop_column("users", "display_name")
