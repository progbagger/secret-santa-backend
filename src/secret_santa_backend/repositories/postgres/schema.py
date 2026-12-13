from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    MetaData,
    PrimaryKeyConstraint,
    String,
    Table,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)

from secret_santa_backend.entities.game import GameState
from secret_santa_backend.entities.invitation import InvitationState

metadata = MetaData()

users = Table(
    "users",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column("login", String(255), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("display_name", Text, nullable=True),
    CheckConstraint(
        "char_length(login) BETWEEN 1 AND 255 AND login = btrim(login)",
        name="ck_users_login_valid",
    ),
    CheckConstraint("char_length(display_name) BETWEEN 1 AND 100", name="ck_users_display_name_length"),
    UniqueConstraint("login", name="uq_users_login"),
)

santa_games = Table(
    "santa_games",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column(
        "organizer_user_id",
        BigInteger,
        ForeignKey("users.id", name="fk_santa_games_organizer", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    ),
    Column("name", String(120), nullable=False),
    Column("description", Text, nullable=True),
    Column("state", String(19), nullable=False, server_default=GameState.REGISTRATION_OPEN.value),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("starts_at", DateTime(timezone=True)),
    Column("ends_at", DateTime(timezone=True)),
    CheckConstraint(
        "char_length(name) BETWEEN 1 AND 120 AND name !~ '^[[:space:]]|[[:space:]]$'",
        name="ck_santa_games_name_valid",
    ),
    CheckConstraint("char_length(description) <= 2000", name="ck_santa_games_description_length"),
    CheckConstraint("ends_at > starts_at", name="ck_santa_games_schedule"),
    CheckConstraint("state IN ('registration_open', 'registration_closed', 'drawn')", name="ck_santa_games_state"),
)

santa_game_participants = Table(
    "santa_game_participants",
    metadata,
    Column(
        "game_id",
        Uuid,
        ForeignKey("santa_games.id", name="fk_santa_game_participants_game", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column(
        "user_id",
        BigInteger,
        ForeignKey("users.id", name="fk_santa_game_participants_user", ondelete="RESTRICT"),
        primary_key=True,
        index=True,
    ),
)

santa_game_invitations = Table(
    "santa_game_invitations",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column(
        "game_id",
        Uuid,
        ForeignKey("santa_games.id", name="fk_santa_game_invitations_game", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("login", String(255), nullable=False),
    Column("state", String(8), nullable=False, server_default=InvitationState.PENDING.value),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.clock_timestamp()),
    CheckConstraint(
        "char_length(login) BETWEEN 1 AND 255 AND login = btrim(login)", name="ck_santa_game_invitations_login"
    ),
    CheckConstraint("state IN ('pending', 'accepted', 'declined', 'revoked')", name="ck_santa_game_invitations_state"),
)

Index(
    "uq_santa_game_invitations_pending",
    santa_game_invitations.c.login,
    santa_game_invitations.c.game_id,
    unique=True,
    postgresql_where=santa_game_invitations.c.state == InvitationState.PENDING.value,
)

santa_game_assignments = Table(
    "santa_game_assignments",
    metadata,
    Column("game_id", Uuid, nullable=False),
    Column("giver_user_id", BigInteger, nullable=False),
    Column("recipient_user_id", BigInteger, nullable=False),
    PrimaryKeyConstraint("game_id", "giver_user_id", name="pk_santa_game_assignments"),
    UniqueConstraint("game_id", "recipient_user_id", name="uq_santa_game_assignments_recipient"),
    ForeignKeyConstraint(
        ["game_id", "giver_user_id"],
        ["santa_game_participants.game_id", "santa_game_participants.user_id"],
        name="fk_santa_game_assignments_giver",
        ondelete="RESTRICT",
    ),
    ForeignKeyConstraint(
        ["game_id", "recipient_user_id"],
        ["santa_game_participants.game_id", "santa_game_participants.user_id"],
        name="fk_santa_game_assignments_recipient",
        ondelete="RESTRICT",
    ),
    CheckConstraint("giver_user_id <> recipient_user_id", name="ck_santa_game_assignments_distinct_users"),
)
