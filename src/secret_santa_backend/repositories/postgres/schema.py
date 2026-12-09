from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Identity,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)

from secret_santa_backend.entities.game import GameState

metadata = MetaData()

users = Table(
    "users",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column("login", String(255), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint(
        "char_length(login) BETWEEN 1 AND 255 AND login = btrim(login)",
        name="ck_users_login_valid",
    ),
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
