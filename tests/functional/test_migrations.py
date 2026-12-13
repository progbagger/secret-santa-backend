import asyncio
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest
from hamcrest import assert_that, equal_to, has_entries, has_items

from tests.functional.conftest import BackendEnvironment


async def test_alembic_upgrade_creates_users_schema(running_backend: BackendEnvironment) -> None:
    connection = await asyncpg.connect(running_backend.asyncpg_url)
    try:
        revision = await connection.fetchval("SELECT version_num FROM alembic_version")
        columns = await connection.fetch(
            """
            SELECT column_name, data_type, is_nullable, is_identity
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = 'users'
            ORDER BY ordinal_position
            """
        )
        constraints = await connection.fetch(
            """
            SELECT constraint_name
            FROM information_schema.table_constraints
            WHERE table_schema = 'public' AND table_name = 'users'
            """
        )
    finally:
        await connection.close()

    assert_that(revision, equal_to("0007"))
    assert_that(
        [dict(column) for column in columns],
        equal_to(
            [
                {"column_name": "id", "data_type": "bigint", "is_nullable": "NO", "is_identity": "YES"},
                {
                    "column_name": "login",
                    "data_type": "character varying",
                    "is_nullable": "NO",
                    "is_identity": "NO",
                },
                {
                    "column_name": "created_at",
                    "data_type": "timestamp with time zone",
                    "is_nullable": "NO",
                    "is_identity": "NO",
                },
                {
                    "column_name": "updated_at",
                    "data_type": "timestamp with time zone",
                    "is_nullable": "NO",
                    "is_identity": "NO",
                },
                {"column_name": "display_name", "data_type": "text", "is_nullable": "YES", "is_identity": "NO"},
            ]
        ),
    )
    assert_that(
        [row["constraint_name"] for row in constraints],
        has_items(
            "pk_users",
            "uq_users_login",
            "ck_users_login_valid",
            "ck_users_display_name_length",
        ),
    )


async def test_users_timestamps_have_database_defaults(running_backend: BackendEnvironment) -> None:
    connection = await asyncpg.connect(running_backend.asyncpg_url)
    try:
        defaults = await connection.fetchrow(
            """
            SELECT
                column_default AS created_at_default,
                (
                    SELECT column_default
                    FROM information_schema.columns
                    WHERE table_schema = 'public' AND table_name = 'users' AND column_name = 'updated_at'
                ) AS updated_at_default
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = 'users' AND column_name = 'created_at'
            """
        )
    finally:
        await connection.close()

    assert_that(dict(defaults), has_entries(created_at_default="now()", updated_at_default="now()"))


@pytest.fixture
def legacy_database(tmp_path: Path) -> Iterator[BackendEnvironment]:
    environment = BackendEnvironment(tmp_path)
    try:
        environment.start_postgres()
        environment.migrate("0001")
        yield environment
    finally:
        environment.close()


async def test_group_migration_preserves_existing_user_and_creates_constrained_schema(
    legacy_database: BackendEnvironment,
) -> None:
    connection = await asyncpg.connect(legacy_database.asyncpg_url)
    try:
        original = await connection.fetchrow("INSERT INTO users (login) VALUES ('before-group-migration') RETURNING *")

        await asyncio.to_thread(legacy_database.migrate, "0002")

        current = await connection.fetchrow("SELECT * FROM users WHERE id = $1", original["id"])
        assert_that(dict(current), equal_to(dict(original)))
        assert await connection.fetchval("SELECT version_num FROM alembic_version") == "0002"
        columns = await connection.fetch(
            """
            SELECT column_name, data_type, is_nullable, character_maximum_length, column_default
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = 'santa_groups'
            ORDER BY ordinal_position
            """
        )
        assert_that(
            [(row["column_name"], row["data_type"], row["is_nullable"]) for row in columns],
            equal_to(
                [
                    ("id", "uuid", "NO"),
                    ("organizer_user_id", "bigint", "NO"),
                    ("name", "character varying", "NO"),
                    ("description", "text", "YES"),
                    ("created_at", "timestamp with time zone", "NO"),
                    ("updated_at", "timestamp with time zone", "NO"),
                ]
            ),
        )
        assert columns[2]["character_maximum_length"] == 120
        assert columns[4]["column_default"] == columns[5]["column_default"] == "now()"
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM pg_indexes WHERE tablename = 'santa_groups' AND indexname = $1",
                "ix_santa_groups_organizer_user_id",
            )
            == 1
        )

        group_id = uuid4()
        await connection.execute(
            "INSERT INTO santa_groups (id, organizer_user_id, name) VALUES ($1, $2, 'Семья')",
            group_id,
            original["id"],
        )
        with pytest.raises(asyncpg.RestrictViolationError):
            await connection.execute("DELETE FROM users WHERE id = $1", original["id"])
        assert await connection.fetchval("SELECT count(*) FROM users WHERE id = $1", original["id"]) == 1
        assert await connection.fetchval("SELECT count(*) FROM santa_groups WHERE id = $1", group_id) == 1
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await connection.execute(
                "INSERT INTO santa_groups (id, organizer_user_id, name) VALUES ($1, $2, 'Нет владельца')",
                uuid4(),
                9223372036854775807,
            )
    finally:
        await connection.close()


@pytest.mark.parametrize(
    ("name", "description", "error"),
    [
        ("", None, asyncpg.CheckViolationError),
        ("   ", None, asyncpg.CheckViolationError),
        ("\t\n", None, asyncpg.CheckViolationError),
        (" имя ", None, asyncpg.CheckViolationError),
        ("\tимя\n", None, asyncpg.CheckViolationError),
        ("я" * 121, None, asyncpg.StringDataRightTruncationError),
        ("Имя", "я" * 2001, asyncpg.CheckViolationError),
        (None, None, asyncpg.NotNullViolationError),
    ],
)
async def test_game_database_rejects_invalid_values(
    *, running_backend: BackendEnvironment, name: str | None, description: str | None, error: type[Exception]
) -> None:
    connection = await asyncpg.connect(running_backend.asyncpg_url)
    try:
        owner_id = await connection.fetchval("INSERT INTO users (login) VALUES ($1) RETURNING id", uuid4().hex)
        with pytest.raises(error):
            await connection.execute(
                "INSERT INTO santa_games (id, organizer_user_id, name, description) VALUES ($1, $2, $3, $4)",
                uuid4(),
                owner_id,
                name,
                description,
            )
        assert await connection.fetchval("SELECT count(*) FROM santa_games WHERE organizer_user_id = $1", owner_id) == 0
    finally:
        await connection.close()


async def test_game_migration_preserves_groups_and_users_through_upgrade_and_downgrade(
    legacy_database: BackendEnvironment,
) -> None:
    # arrange
    await asyncio.to_thread(legacy_database.migrate, "0002")
    connection = await asyncpg.connect(legacy_database.asyncpg_url)
    try:
        users = await connection.fetch("INSERT INTO users (login) VALUES ('first'), ('second') RETURNING *")
        groups = [
            await connection.fetchrow(
                """
                INSERT INTO santa_groups (id, organizer_user_id, name, description, created_at, updated_at)
                VALUES ($1, $2, $3, $4, '2025-11-01T00:00:00+07:00', '2025-11-15T00:00:00+07:00')
                RETURNING *
                """,
                uuid4(),
                organizer,
                name,
                description,
            )
            for organizer, name, description in (
                (users[0]["id"], "Семья", "Подарки"),
                (users[0]["id"], "Друзья", None),
                (users[1]["id"], "Семья", ""),
            )
        ]
        expected_groups = {row["id"]: dict(row) for row in groups}
        expected_users = {row["id"]: dict(row) for row in users}

        # act
        await asyncio.to_thread(legacy_database.migrate, "0003")

        # assert
        assert await connection.fetchval("SELECT version_num FROM alembic_version") == "0003"
        assert await connection.fetchval("SELECT to_regclass('santa_groups')") is None
        assert_that(
            {row["id"]: dict(row) for row in await connection.fetch("SELECT * FROM santa_games")},
            equal_to({key: dict(row, starts_at=None, ends_at=None) for key, row in expected_groups.items()}),
        )
        assert_that(
            {row["id"]: dict(row) for row in await connection.fetch("SELECT * FROM users")}, equal_to(expected_users)
        )
        assert await connection.fetchval("SELECT count(*) FROM santa_game_participants") == 0
        assert await connection.fetchval("SELECT to_regclass('ix_santa_games_organizer_user_id')") is not None

        # arrange
        game_id = groups[0]["id"]
        await connection.execute("UPDATE santa_games SET starts_at = now() WHERE id = $1", game_id)
        await connection.execute(
            "INSERT INTO santa_game_participants (game_id, user_id) VALUES ($1, $2)", game_id, users[1]["id"]
        )

        # act
        await asyncio.to_thread(legacy_database.migrate, "0002", direction="downgrade")

        # assert
        assert await connection.fetchval("SELECT version_num FROM alembic_version") == "0002"
        assert await connection.fetchval("SELECT to_regclass('santa_games')") is None
        assert await connection.fetchval("SELECT to_regclass('santa_game_participants')") is None
        assert_that(
            {row["id"]: dict(row) for row in await connection.fetch("SELECT * FROM santa_groups")},
            equal_to(expected_groups),
        )
        assert_that(
            {row["id"]: dict(row) for row in await connection.fetch("SELECT * FROM users")}, equal_to(expected_users)
        )
    finally:
        await connection.close()


async def test_game_schema_enforces_schedule_and_participant_integrity(running_backend: BackendEnvironment) -> None:
    connection = await asyncpg.connect(running_backend.asyncpg_url)
    try:
        # arrange
        organizer = await connection.fetchval("INSERT INTO users (login) VALUES ($1) RETURNING id", uuid4().hex)
        participant = await connection.fetchval("INSERT INTO users (login) VALUES ($1) RETURNING id", uuid4().hex)
        game_id = uuid4()
        start = datetime.fromisoformat("2026-12-20T12:00:00+07:00")
        same_instant = datetime.fromisoformat("2026-12-20T05:00:00Z")
        add_participant = "INSERT INTO santa_game_participants (game_id, user_id) VALUES ($1, $2)"
        await connection.execute(
            "INSERT INTO santa_games (id, organizer_user_id, name, starts_at) VALUES ($1, $2, 'Семья', $3)",
            game_id,
            organizer,
            start,
        )
        await connection.execute(add_participant, game_id, participant)

        # act / assert
        with pytest.raises(asyncpg.CheckViolationError, match="ck_santa_games_schedule"):
            await connection.execute("UPDATE santa_games SET ends_at = $1 WHERE id = $2", same_instant, game_id)
        with pytest.raises(asyncpg.UniqueViolationError, match="pk_santa_game_participants"):
            await connection.execute(add_participant, game_id, participant)
        with pytest.raises(asyncpg.ForeignKeyViolationError, match="fk_santa_game_participants_game"):
            await connection.execute(add_participant, uuid4(), participant)
        with pytest.raises(asyncpg.ForeignKeyViolationError, match="fk_santa_game_participants_user"):
            await connection.execute(add_participant, game_id, 9223372036854775807)
        with pytest.raises(asyncpg.RestrictViolationError, match="fk_santa_game_participants_user"):
            await connection.execute("DELETE FROM users WHERE id = $1", participant)
        with pytest.raises(asyncpg.RestrictViolationError, match="fk_santa_games_organizer"):
            await connection.execute("DELETE FROM users WHERE id = $1", organizer)
    finally:
        await connection.close()


@dataclass(frozen=True, slots=True)
class GameStateMigrationData:
    connection: asyncpg.Connection
    game: asyncpg.Record
    roster: list[asyncpg.Record]
    users: list[asyncpg.Record]


@pytest.fixture
async def game_before_state_migration(legacy_database: BackendEnvironment) -> AsyncIterator[GameStateMigrationData]:
    await asyncio.to_thread(legacy_database.migrate, "0003")
    connection = await asyncpg.connect(legacy_database.asyncpg_url)
    try:
        users = await connection.fetch("INSERT INTO users (login) VALUES ('owner'), ('member') RETURNING *")
        owner, member = users
        game_id = uuid4()
        game = await connection.fetchrow(
            """
            INSERT INTO santa_games
                (id, organizer_user_id, name, description, starts_at, ends_at, created_at, updated_at)
            VALUES ($1, $2, 'Семья', 'Подарки', '2026-12-20T12:00:00+07:00', '2026-12-31T12:00:00+07:00',
                    '2026-11-15T12:00:00+07:00', '2026-11-30T12:00:00+07:00')
            RETURNING *
            """,
            game_id,
            owner["id"],
        )
        await connection.execute(
            "INSERT INTO santa_game_participants (game_id, user_id) VALUES ($1, $2)", game_id, member["id"]
        )
        roster = await connection.fetch("SELECT * FROM santa_game_participants")

        yield GameStateMigrationData(connection=connection, game=game, roster=roster, users=users)
    finally:
        await connection.close()


async def test_game_state_upgrade_opens_registration_and_preserves_existing_data(
    *, legacy_database: BackendEnvironment, game_before_state_migration: GameStateMigrationData
) -> None:
    # arrange
    data = game_before_state_migration
    connection = data.connection

    # act
    await asyncio.to_thread(legacy_database.migrate, "0004")

    # assert
    assert await connection.fetchval("SELECT version_num FROM alembic_version") == "0004"
    upgraded = await connection.fetchrow("SELECT * FROM santa_games WHERE id = $1", data.game["id"])
    assert_that(dict(upgraded), equal_to(dict(data.game, state="registration_open")))
    assert_that(await connection.fetch("SELECT * FROM santa_game_participants"), equal_to(data.roster))
    assert_that(await connection.fetch("SELECT * FROM users ORDER BY id"), equal_to(data.users))


async def test_game_state_downgrade_preserves_game_and_roster(
    *, legacy_database: BackendEnvironment, game_before_state_migration: GameStateMigrationData
) -> None:
    # arrange
    data = game_before_state_migration
    connection = data.connection
    game_id = data.game["id"]
    await asyncio.to_thread(legacy_database.migrate, "0004")
    await connection.execute("UPDATE santa_games SET state = 'registration_closed' WHERE id = $1", game_id)

    # act
    await asyncio.to_thread(legacy_database.migrate, "0003", direction="downgrade")

    # assert
    assert await connection.fetchval("SELECT version_num FROM alembic_version") == "0003"
    downgraded = await connection.fetchrow("SELECT * FROM santa_games WHERE id = $1", game_id)
    assert_that(dict(downgraded), equal_to(dict(data.game)))
    assert_that(await connection.fetch("SELECT * FROM santa_game_participants"), equal_to(data.roster))


@pytest.mark.parametrize(
    ("invalid_state", "error"),
    [("invalid", asyncpg.CheckViolationError), (None, asyncpg.NotNullViolationError)],
)
async def test_game_schema_rejects_invalid_state(
    *, running_backend: BackendEnvironment, invalid_state: str | None, error: type[Exception]
) -> None:
    connection = await asyncpg.connect(running_backend.asyncpg_url)
    try:
        # arrange
        owner = await connection.fetchval("INSERT INTO users (login) VALUES ($1) RETURNING id", uuid4().hex)

        # act & assert
        with pytest.raises(error):
            await connection.execute(
                "INSERT INTO santa_games (id, organizer_user_id, name, state) VALUES ($1, $2, 'Семья', $3)",
                uuid4(),
                owner,
                invalid_state,
            )
    finally:
        await connection.close()


@pytest.fixture
async def game_before_invitation_migration(
    *, legacy_database: BackendEnvironment, game_before_state_migration: GameStateMigrationData
) -> GameStateMigrationData:
    data = game_before_state_migration
    await asyncio.to_thread(legacy_database.migrate, "0004")
    game = await data.connection.fetchrow(
        "UPDATE santa_games SET state = 'registration_closed' WHERE id = $1 RETURNING *", data.game["id"]
    )
    return GameStateMigrationData(connection=data.connection, game=game, roster=data.roster, users=data.users)


async def test_invitation_upgrade_preserves_existing_games_users_and_rosters(
    *, legacy_database: BackendEnvironment, game_before_invitation_migration: GameStateMigrationData
) -> None:
    # arrange
    data = game_before_invitation_migration
    connection = data.connection

    # act
    await asyncio.to_thread(legacy_database.migrate, "0005")

    # assert
    assert await connection.fetchval("SELECT version_num FROM alembic_version") == "0005"
    assert await connection.fetchval("SELECT count(*) FROM santa_game_invitations") == 0
    assert_that(
        await connection.fetchrow("SELECT * FROM santa_games WHERE id = $1", data.game["id"]), equal_to(data.game)
    )
    assert_that(await connection.fetch("SELECT * FROM santa_game_participants"), equal_to(data.roster))
    assert_that(await connection.fetch("SELECT * FROM users ORDER BY id"), equal_to(data.users))


async def test_invitation_downgrade_removes_invitation_table_and_preserves_game_data(
    *, legacy_database: BackendEnvironment, game_before_invitation_migration: GameStateMigrationData
) -> None:
    # arrange
    data = game_before_invitation_migration
    connection = data.connection
    await asyncio.to_thread(legacy_database.migrate, "0005")
    await connection.execute(
        "INSERT INTO santa_game_invitations (id, game_id, login) VALUES ($1, $2, 'before-registration')",
        uuid4(),
        data.game["id"],
    )

    # act
    await asyncio.to_thread(legacy_database.migrate, "0004", direction="downgrade")

    # assert
    assert await connection.fetchval("SELECT version_num FROM alembic_version") == "0004"
    assert await connection.fetchval("SELECT to_regclass('santa_game_invitations')") is None
    assert_that(
        await connection.fetchrow("SELECT * FROM santa_games WHERE id = $1", data.game["id"]), equal_to(data.game)
    )
    assert_that(await connection.fetch("SELECT * FROM santa_game_participants"), equal_to(data.roster))
    assert_that(await connection.fetch("SELECT * FROM users ORDER BY id"), equal_to(data.users))


@pytest.fixture
async def game_before_draw_migration(
    *, legacy_database: BackendEnvironment, game_before_invitation_migration: GameStateMigrationData
) -> GameStateMigrationData:
    await asyncio.to_thread(legacy_database.migrate, "0005")
    return game_before_invitation_migration


async def test_draw_upgrade_preserves_existing_game_state_roster_and_invitations(
    *, legacy_database: BackendEnvironment, game_before_draw_migration: GameStateMigrationData
) -> None:
    # arrange
    data = game_before_draw_migration
    connection = data.connection
    invitation = await connection.fetchrow(
        "INSERT INTO santa_game_invitations (id, game_id, login) VALUES ($1, $2, 'before-draw') RETURNING *",
        uuid4(),
        data.game["id"],
    )

    # act
    await asyncio.to_thread(legacy_database.migrate, "0006")

    # assert
    assert await connection.fetchval("SELECT version_num FROM alembic_version") == "0006"
    assert await connection.fetchval("SELECT count(*) FROM santa_game_assignments") == 0
    assert_that(
        await connection.fetchrow("SELECT * FROM santa_games WHERE id = $1", data.game["id"]), equal_to(data.game)
    )
    assert_that(await connection.fetch("SELECT * FROM santa_game_participants"), equal_to(data.roster))
    assert_that(await connection.fetch("SELECT * FROM users ORDER BY id"), equal_to(data.users))
    assert_that(await connection.fetch("SELECT * FROM santa_game_invitations"), equal_to([invitation]))


async def test_draw_downgrade_drops_empty_assignment_table(
    *, legacy_database: BackendEnvironment, game_before_draw_migration: GameStateMigrationData
) -> None:
    # arrange
    data = game_before_draw_migration
    connection = data.connection
    await asyncio.to_thread(legacy_database.migrate, "0006")

    # act
    await asyncio.to_thread(legacy_database.migrate, "0005", direction="downgrade")

    # assert
    assert await connection.fetchval("SELECT version_num FROM alembic_version") == "0005"
    assert await connection.fetchval("SELECT to_regclass('santa_game_assignments')") is None
    assert_that(
        await connection.fetchrow("SELECT * FROM santa_games WHERE id = $1", data.game["id"]), equal_to(data.game)
    )
    assert_that(await connection.fetch("SELECT * FROM santa_game_participants"), equal_to(data.roster))


async def test_draw_downgrade_preserves_saved_assignments_by_refusing_to_run(
    *, legacy_database: BackendEnvironment, game_before_draw_migration: GameStateMigrationData
) -> None:
    # arrange
    data = game_before_draw_migration
    connection = data.connection
    await asyncio.to_thread(legacy_database.migrate, "0006")
    game_id = data.game["id"]
    organizer = data.game["organizer_user_id"]
    member = data.roster[0]["user_id"]
    await connection.execute(
        "INSERT INTO santa_game_participants (game_id, user_id) VALUES ($1, $2)", game_id, organizer
    )
    await connection.executemany(
        "INSERT INTO santa_game_assignments (game_id, giver_user_id, recipient_user_id) VALUES ($1, $2, $3)",
        [(game_id, organizer, member), (game_id, member, organizer)],
    )
    await connection.execute("UPDATE santa_games SET state = 'drawn' WHERE id = $1", game_id)

    # act & assert
    with pytest.raises(RuntimeError, match="Cannot downgrade revision 0006 while game assignments exist"):
        await asyncio.to_thread(legacy_database.migrate, "0005", direction="downgrade")

    assert await connection.fetchval("SELECT version_num FROM alembic_version") == "0006"
    assert await connection.fetchval("SELECT state FROM santa_games WHERE id = $1", game_id) == "drawn"
    rows = await connection.fetch(
        "SELECT giver_user_id, recipient_user_id FROM santa_game_assignments WHERE game_id = $1", game_id
    )
    assert_that(
        {row["giver_user_id"]: row["recipient_user_id"] for row in rows},
        equal_to({organizer: member, member: organizer}),
    )


async def test_profile_upgrade_preserves_registered_user(legacy_database: BackendEnvironment) -> None:
    # arrange
    await asyncio.to_thread(legacy_database.migrate, "0006")
    connection = await asyncpg.connect(legacy_database.asyncpg_url)
    try:
        original = await connection.fetchrow(
            "INSERT INTO users (login) VALUES ('before-profile-migration') RETURNING *"
        )
        user_id = original["id"]

        # act
        await asyncio.to_thread(legacy_database.migrate, "0007")

        # assert
        assert await connection.fetchval("SELECT version_num FROM alembic_version") == "0007"
        row = await connection.fetchrow("SELECT * FROM users WHERE id = $1", user_id)
        assert_that(dict(row), equal_to(dict(original, display_name=None)))
    finally:
        await connection.close()


@pytest.mark.parametrize("display_name", ["", "А" * 101])
async def test_user_database_rejects_out_of_range_display_name(
    connection: asyncpg.Connection, display_name: str
) -> None:
    # arrange
    user_id = await connection.fetchval("INSERT INTO users (login) VALUES ($1) RETURNING id", uuid4().hex)

    # act & assert
    with pytest.raises(asyncpg.CheckViolationError, match="ck_users_display_name_length"):
        await connection.execute("UPDATE users SET display_name = $1 WHERE id = $2", display_name, user_id)


async def test_profile_downgrade_preserves_registered_user(legacy_database: BackendEnvironment) -> None:
    # arrange
    await asyncio.to_thread(legacy_database.migrate, "0007")
    connection = await asyncpg.connect(legacy_database.asyncpg_url)
    try:
        original = await connection.fetchrow(
            """
            INSERT INTO users (login, display_name)
            VALUES ('before-profile-downgrade', 'Данил')
            RETURNING id, login, created_at, updated_at
            """
        )
        user_id = original["id"]

        # act
        await asyncio.to_thread(legacy_database.migrate, "0006", direction="downgrade")

        # assert
        assert await connection.fetchval("SELECT version_num FROM alembic_version") == "0006"
        restored = await connection.fetchrow("SELECT * FROM users WHERE id = $1", user_id)
        assert_that(dict(restored), equal_to(dict(original)))
    finally:
        await connection.close()
