import asyncio
from collections.abc import Iterator
from dataclasses import dataclass
from uuid import UUID, uuid4

import aiohttp
import asyncpg
import pytest
from hamcrest import assert_that, contains_string, empty, equal_to, has_entries, not_

from tests.functional.conftest import BackendEnvironment, wait_for_lock_waiters

INSERT_ASSIGNMENT = "INSERT INTO santa_game_assignments (game_id, giver_user_id, recipient_user_id) VALUES ($1, $2, $3)"


@dataclass(frozen=True, slots=True)
class Game:
    id: UUID
    organizer_id: int

    @property
    def path(self) -> str:
        return f"/api/v1/users/{self.organizer_id}/games/{self.id}"


@pytest.fixture(scope="module")
def running_backend(tmp_path_factory: pytest.TempPathFactory) -> Iterator[BackendEnvironment]:
    environment = BackendEnvironment(tmp_path_factory.mktemp("draw-backend"))
    try:
        environment.start_local_stack(backend_module="tests.functional.run_draw_backend")
        yield environment
    finally:
        environment.close()


async def _register_user(client: aiohttp.ClientSession) -> int:
    response = await client.post("/api/v1/users", json={"login": uuid4().hex})
    assert response.status == 201
    return int((await response.json())["id"])


@pytest.fixture
async def game(client: aiohttp.ClientSession) -> Game:
    organizer_id = await _register_user(client)
    response = await client.post(f"/api/v1/users/{organizer_id}/games", json={"name": "Семья"})
    assert response.status == 201
    return Game(id=UUID((await response.json())["id"]), organizer_id=organizer_id)


async def _add_members(*, client: aiohttp.ClientSession, game: Game, count: int) -> list[int]:
    members = []
    for _ in range(count):
        member = await _register_user(client)
        response = await client.put(f"{game.path}/participants/{member}")
        assert response.status == 204
        members.append(member)

    return members


@pytest.fixture
async def closed_roster(*, client: aiohttp.ClientSession, game: Game) -> list[int]:
    members = await _add_members(client=client, game=game, count=4)
    response = await client.post(f"{game.path}/registration/close")
    assert response.status == 200
    return members


async def _assignments(*, connection: asyncpg.Connection, game: Game) -> dict[int, int]:
    rows = await connection.fetch(
        "SELECT giver_user_id, recipient_user_id FROM santa_game_assignments WHERE game_id = $1", game.id
    )
    return {row["giver_user_id"]: row["recipient_user_id"] for row in rows}


def _assert_valid_assignments(assignments: dict[int, int], members: list[int]) -> None:
    assert_that(set(assignments), equal_to(set(members)))
    assert_that(set(assignments.values()), equal_to(set(members)))
    assert all(giver != recipient for giver, recipient in assignments.items())


async def test_draw_saves_all_assignments_and_returns_the_safe_game_model(
    *, client: aiohttp.ClientSession, connection: asyncpg.Connection, game: Game, closed_roster: list[int]
) -> None:
    # arrange
    closed = await client.get(game.path)
    before = await closed.json()

    # act
    response = await client.post(f"{game.path}/draw")

    # assert
    assert response.status == 200
    drawn = await response.json()
    assert_that(drawn, equal_to(dict(before, state="drawn", updated_at=drawn["updated_at"])))
    assert drawn["updated_at"] != before["updated_at"]
    assert_that(await (await client.get(game.path)).json(), equal_to(drawn))
    assert_that(
        await (await client.get(f"{game.path}/participants")).json(),
        equal_to([{"user_id": member} for member in closed_roster]),
    )
    _assert_valid_assignments(await _assignments(connection=connection, game=game), closed_roster)


async def test_draw_rejects_open_registration_with_an_eligible_roster(
    *, client: aiohttp.ClientSession, connection: asyncpg.Connection, game: Game
) -> None:
    # arrange
    await _add_members(client=client, game=game, count=2)

    # act
    response = await client.post(f"{game.path}/draw")

    # assert
    assert response.status == 409
    assert_that(await response.json(), equal_to({"detail": "Game state does not allow this operation"}))
    assert_that(await _assignments(connection=connection, game=game), empty())
    assert_that(await (await client.get(game.path)).json(), has_entries(state="registration_open"))


@pytest.mark.parametrize("size", [0, 1], ids=["empty", "one-member"])
async def test_draw_rejects_closed_registration_with_too_few_participants(
    *, client: aiohttp.ClientSession, connection: asyncpg.Connection, game: Game, size: int
) -> None:
    # arrange
    await _add_members(client=client, game=game, count=size)
    closed = await client.post(f"{game.path}/registration/close")
    assert closed.status == 200

    # act
    response = await client.post(f"{game.path}/draw")

    # assert
    assert response.status == 409
    assert_that(await response.json(), equal_to({"detail": "At least two participants are required"}))
    assert_that(await _assignments(connection=connection, game=game), empty())
    assert_that(await (await client.get(game.path)).json(), equal_to(await closed.json()))


@pytest.mark.parametrize("foreign_game", [True, False], ids=["foreign-game", "missing-game"])
async def test_draw_hides_games_outside_the_organizers_context(
    *,
    client: aiohttp.ClientSession,
    connection: asyncpg.Connection,
    game: Game,
    closed_roster: list[int],
    foreign_game: bool,
) -> None:
    # arrange
    organizer_id = await _register_user(client) if foreign_game else game.organizer_id
    game_id = game.id if foreign_game else uuid4()

    # act
    response = await client.post(f"/api/v1/users/{organizer_id}/games/{game_id}/draw")

    # assert
    assert response.status == 404
    assert_that(await response.json(), equal_to({"detail": "Game or organizer not found"}))
    assert_that(await _assignments(connection=connection, game=game), empty())
    assert_that(await (await client.get(game.path)).json(), has_entries(state="registration_closed"))


async def test_draw_requires_service_bearer(*, running_backend: BackendEnvironment, game: Game) -> None:
    # act
    async with aiohttp.ClientSession(base_url=running_backend.api_url) as anonymous:
        response = await anonymous.post(f"{game.path}/draw")

    # assert
    assert response.status == 401


async def test_repeat_draw_preserves_assignments_and_update_timestamp(
    *, client: aiohttp.ClientSession, connection: asyncpg.Connection, game: Game, closed_roster: list[int]
) -> None:
    # arrange
    first = await client.post(f"{game.path}/draw")
    assert first.status == 200
    before = await _assignments(connection=connection, game=game)

    # act
    response = await client.post(f"{game.path}/draw")

    # assert
    assert response.status == 200
    assert_that(await response.json(), equal_to(await first.json()))
    assert_that(await _assignments(connection=connection, game=game), equal_to(before))


async def test_concurrent_draws_return_same_game_and_persist_one_result(
    *, client: aiohttp.ClientSession, connection: asyncpg.Connection, game: Game, closed_roster: list[int]
) -> None:
    # act
    async with asyncio.TaskGroup() as requests, connection.transaction():
        await connection.fetchval("SELECT id FROM santa_games WHERE id = $1 FOR NO KEY UPDATE", game.id)
        first = requests.create_task(client.post(f"{game.path}/draw"))
        await wait_for_lock_waiters(connection, 1)
        second = requests.create_task(client.post(f"{game.path}/draw"))
        await wait_for_lock_waiters(connection, 2)

    # assert
    assert first.result().status == second.result().status == 200
    assert_that(await first.result().json(), equal_to(await second.result().json()))
    _assert_valid_assignments(await _assignments(connection=connection, game=game), closed_roster)


@pytest.mark.parametrize("draw_first", [True, False], ids=["draw-first", "reopen-first"])
async def test_draw_serializes_with_reopening_registration(
    *,
    client: aiohttp.ClientSession,
    connection: asyncpg.Connection,
    game: Game,
    closed_roster: list[int],
    draw_first: bool,
) -> None:
    # arrange
    draw_path = f"{game.path}/draw"
    reopen_path = f"{game.path}/registration/reopen"
    first_path, second_path = (draw_path, reopen_path) if draw_first else (reopen_path, draw_path)

    # act
    async with asyncio.TaskGroup() as requests, connection.transaction():
        await connection.fetchval("SELECT id FROM santa_games WHERE id = $1 FOR NO KEY UPDATE", game.id)
        first = requests.create_task(client.post(first_path))
        await wait_for_lock_waiters(connection, 1)
        second = requests.create_task(client.post(second_path))
        await wait_for_lock_waiters(connection, 2)

    # assert
    assert first.result().status == 200
    assert second.result().status == 409
    saved = await _assignments(connection=connection, game=game)
    if draw_first:
        assert_that(await first.result().json(), has_entries(state="drawn"))
        _assert_valid_assignments(saved, closed_roster)
    else:
        assert_that(await first.result().json(), has_entries(state="registration_open"))
        assert_that(saved, empty())
    assert_that(await (await client.get(game.path)).json(), equal_to(await first.result().json()))


@pytest.mark.parametrize("failed_step", ["assignments", "state"])
async def test_draw_rolls_back_after_database_failure(
    *,
    client: aiohttp.ClientSession,
    connection: asyncpg.Connection,
    game: Game,
    closed_roster: list[int],
    running_backend: BackendEnvironment,
    failed_step: str,
) -> None:
    # arrange
    before = await (await client.get(game.path)).json()
    table, condition = {
        "assignments": ("santa_game_assignments", f"game_id <> '{game.id}' OR giver_user_id <> {closed_roster[-1]}"),
        "state": ("santa_games", f"id <> '{game.id}' OR state <> 'drawn'"),
    }[failed_step]
    constraint = "test_draw_private_detail"
    await connection.execute(f"ALTER TABLE {table} ADD CONSTRAINT {constraint} CHECK ({condition})")

    # act
    try:
        response = await client.post(f"{game.path}/draw")
    finally:
        await connection.execute(f"ALTER TABLE {table} DROP CONSTRAINT {constraint}")

    # assert
    assert response.status == 500
    assert_that(await response.json(), equal_to({"detail": "Game draw failed"}))
    assert_that(await (await client.get(game.path)).json(), equal_to(before))
    assert_that(await _assignments(connection=connection, game=game), empty())
    log = await asyncio.to_thread(running_backend.read_backend_log)
    assert_that(log, contains_string(f"Draw failed for game {game.id} (IntegrityError)"))
    assert_that(log, not_(contains_string(constraint)))
    assert_that(log, not_(contains_string("giver_user_id")))


@pytest.mark.parametrize(
    ("duplicate_giver", "constraint"),
    [(True, "pk_santa_game_assignments"), (False, "uq_santa_game_assignments_recipient")],
)
async def test_assignment_roles_are_unique_per_game(
    *, connection: asyncpg.Connection, game: Game, closed_roster: list[int], duplicate_giver: bool, constraint: str
) -> None:
    # arrange
    giver, recipient, other, _ = closed_roster
    await connection.execute(INSERT_ASSIGNMENT, game.id, giver, recipient)
    duplicate = (giver, other) if duplicate_giver else (other, recipient)

    # act & assert
    with pytest.raises(asyncpg.UniqueViolationError, match=constraint):
        await connection.execute(INSERT_ASSIGNMENT, game.id, *duplicate)


@pytest.mark.parametrize(
    ("foreign_giver", "constraint"),
    [(True, "fk_santa_game_assignments_giver"), (False, "fk_santa_game_assignments_recipient")],
)
async def test_assignment_requires_both_roles_to_belong_to_the_same_roster(
    *,
    client: aiohttp.ClientSession,
    connection: asyncpg.Connection,
    game: Game,
    closed_roster: list[int],
    foreign_giver: bool,
    constraint: str,
) -> None:
    # arrange
    foreign_member = await _register_user(client)
    second_game = uuid4()
    await connection.execute(
        "INSERT INTO santa_games (id, organizer_user_id, name) VALUES ($1, $2, 'Другая игра')",
        second_game,
        game.organizer_id,
    )
    await connection.execute(
        "INSERT INTO santa_game_participants (game_id, user_id) VALUES ($1, $2)", second_game, foreign_member
    )
    member = closed_roster[0]
    pair = (foreign_member, member) if foreign_giver else (member, foreign_member)

    # act & assert
    with pytest.raises(asyncpg.ForeignKeyViolationError, match=constraint):
        await connection.execute(INSERT_ASSIGNMENT, game.id, *pair)


async def test_assignment_rejects_self_assignments(
    *, connection: asyncpg.Connection, game: Game, closed_roster: list[int]
) -> None:
    # arrange
    member = closed_roster[0]

    # act & assert
    with pytest.raises(asyncpg.CheckViolationError, match="ck_santa_game_assignments_distinct_users"):
        await connection.execute(INSERT_ASSIGNMENT, game.id, member, member)


async def test_openapi_documents_draw_contract(client: aiohttp.ClientSession) -> None:
    # act
    api = await client.get("/openapi.json")

    # assert
    assert api.status == 200
    schema = await api.json()
    operation = schema["paths"]["/api/v1/users/{organizer_user_id}/games/{game_id}/draw"]["post"]
    assert operation["operationId"] == "draw_game"
    assert "requestBody" not in operation
    assert_that(operation["security"], equal_to([{"ServiceBearer": []}]))
    assert {"200", "401", "404", "409", "422", "500", "503"} <= operation["responses"].keys()
    assert_that(
        operation["responses"]["200"]["content"]["application/json"]["schema"],
        equal_to({"$ref": "#/components/schemas/GameResponse"}),
    )
    assert_that(
        operation["responses"]["409"]["content"]["application/json"]["schema"],
        equal_to({"$ref": "#/components/schemas/GameConflictResponse"}),
    )
