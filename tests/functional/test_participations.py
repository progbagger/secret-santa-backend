from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import aiohttp
import asyncpg
import pytest
from hamcrest import assert_that, empty, equal_to

from tests.functional.conftest import BackendEnvironment


@dataclass(frozen=True, slots=True)
class Game:
    id: UUID
    organizer_id: int
    name: str

    @property
    def path(self) -> str:
        return f"/api/v1/users/{self.organizer_id}/games/{self.id}"


def _participations_path(user_id: int) -> str:
    return f"/api/v1/users/{user_id}/participations"


async def _register_user(client: aiohttp.ClientSession, *, login: str | None = None) -> int:
    response = await client.post("/api/v1/users", json={"login": login or uuid4().hex})
    assert response.status == 201
    return int((await response.json())["id"])


async def _create_game(client: aiohttp.ClientSession, *, organizer_id: int, name: str) -> Game:
    response = await client.post(f"/api/v1/users/{organizer_id}/games", json={"name": name})
    assert response.status == 201
    return Game(id=UUID((await response.json())["id"]), organizer_id=organizer_id, name=name)


async def _add_participant(client: aiohttp.ClientSession, *, game: Game, user_id: int) -> None:
    response = await client.put(f"{game.path}/participants/{user_id}")
    assert response.status == 204


@pytest.fixture
async def game(client: aiohttp.ClientSession) -> Game:
    return await _create_game(client, organizer_id=await _register_user(client), name="Семья")


@pytest.fixture
async def invitation(client: aiohttp.ClientSession, game: Game) -> tuple[int, str]:
    login = uuid4().hex
    user_id = await _register_user(client, login=login)
    response = await client.post(f"{game.path}/invitations", json={"login": login})
    assert response.status == 201
    return user_id, (await response.json())["id"]


async def test_participations_are_scoped_to_the_requested_participant(
    client: aiohttp.ClientSession, game: Game
) -> None:
    # arrange
    first_user = await _register_user(client)
    second_user = await _register_user(client)
    other_game = await _create_game(client, organizer_id=game.organizer_id, name="Друзья")
    await _add_participant(client, game=game, user_id=first_user)
    await _add_participant(client, game=other_game, user_id=second_user)

    # act
    first = await client.get(_participations_path(first_user))
    second = await client.get(_participations_path(second_user))

    # assert
    assert first.status == second.status == 200
    assert_that(
        await first.json(),
        equal_to([{"game_id": str(game.id), "game_name": game.name, "state": "registration_open"}]),
    )
    assert_that(
        await second.json(),
        equal_to([{"game_id": str(other_game.id), "game_name": other_game.name, "state": "registration_open"}]),
    )


async def test_game_owner_without_membership_gets_an_empty_list(client: aiohttp.ClientSession, game: Game) -> None:
    # act
    response = await client.get(_participations_path(game.organizer_id))

    # assert
    assert response.status == 200
    assert_that(await response.json(), empty())


async def test_owner_who_joins_the_game_sees_it_in_their_participations(
    client: aiohttp.ClientSession, game: Game
) -> None:
    # arrange
    await _add_participant(client, game=game, user_id=game.organizer_id)

    # act
    response = await client.get(_participations_path(game.organizer_id))

    # assert
    assert response.status == 200
    assert_that(
        await response.json(),
        equal_to([{"game_id": str(game.id), "game_name": game.name, "state": "registration_open"}]),
    )


async def test_unknown_user_gets_not_found(client: aiohttp.ClientSession) -> None:
    # arrange
    unknown_user_id = 2**63 - 1

    # act
    response = await client.get(_participations_path(unknown_user_id))

    # assert
    assert response.status == 404
    assert_that(await response.json(), equal_to({"detail": "User not found"}))


@pytest.mark.parametrize(
    ("transitions", "expected_state"),
    [
        ((), "registration_open"),
        (("registration/close",), "registration_closed"),
        (("registration/close", "draw"), "drawn"),
    ],
)
async def test_participations_show_the_current_state_in_every_phase(
    client: aiohttp.ClientSession, game: Game, transitions: tuple[str, ...], expected_state: str
) -> None:
    # arrange
    user_id = await _register_user(client)
    await _add_participant(client, game=game, user_id=user_id)
    await _add_participant(client, game=game, user_id=game.organizer_id)
    for transition in transitions:
        result = await client.post(f"{game.path}/{transition}")
        assert result.status == 200

    # act
    response = await client.get(_participations_path(user_id))

    # assert
    assert response.status == 200
    assert_that(
        await response.json(),
        equal_to([{"game_id": str(game.id), "game_name": game.name, "state": expected_state}]),
    )


async def test_pending_invitation_does_not_count_as_participation(
    client: aiohttp.ClientSession, invitation: tuple[int, str]
) -> None:
    # arrange
    user_id, _ = invitation

    # act
    response = await client.get(_participations_path(user_id))

    # assert
    assert response.status == 200
    assert_that(await response.json(), empty())


async def test_accepting_an_invitation_adds_the_game_to_participations(
    client: aiohttp.ClientSession, game: Game, invitation: tuple[int, str]
) -> None:
    # arrange
    user_id, invitation_id = invitation
    accepted = await client.post(f"/api/v1/users/{user_id}/invitations/{invitation_id}/accept")
    assert accepted.status == 200

    # act
    response = await client.get(_participations_path(user_id))

    # assert
    assert response.status == 200
    assert_that(
        await response.json(),
        equal_to([{"game_id": str(game.id), "game_name": game.name, "state": "registration_open"}]),
    )


async def test_removed_participant_no_longer_sees_the_game_despite_accepted_invitation(
    client: aiohttp.ClientSession, game: Game, invitation: tuple[int, str]
) -> None:
    # arrange
    user_id, invitation_id = invitation
    accepted = await client.post(f"/api/v1/users/{user_id}/invitations/{invitation_id}/accept")
    assert accepted.status == 200
    removed = await client.delete(f"{game.path}/participants/{user_id}")
    assert removed.status == 204

    # act
    response = await client.get(_participations_path(user_id))

    # assert
    assert response.status == 200
    assert_that(await response.json(), empty())


async def test_participations_sort_by_game_creation_time_then_uuid(
    client: aiohttp.ClientSession, connection: asyncpg.Connection
) -> None:
    # arrange
    user_id = await _register_user(client)
    oldest = await _create_game(client, organizer_id=user_id, name="Первая")
    tied = sorted(
        [
            await _create_game(client, organizer_id=user_id, name="Вторая"),
            await _create_game(client, organizer_id=user_id, name="Третья"),
        ],
        key=lambda game: game.id,
    )
    created_at = datetime(2026, 12, 1, tzinfo=UTC)
    tied_created_at = created_at + timedelta(days=1)
    await connection.executemany(
        "UPDATE santa_games SET created_at = $1 WHERE id = $2",
        [(created_at, oldest.id), (tied_created_at, tied[0].id), (tied_created_at, tied[1].id)],
    )
    for game in [oldest, *reversed(tied)]:
        await _add_participant(client, game=game, user_id=user_id)

    # act
    response = await client.get(_participations_path(user_id))

    # assert
    assert response.status == 200
    assert_that(
        [card["game_id"] for card in await response.json()],
        equal_to([str(game.id) for game in [*tied, oldest]]),
    )


@pytest.mark.parametrize("headers", [{}, {"Authorization": f"Bearer {'x' * 43}"}], ids=["missing", "invalid"])
async def test_participations_require_a_valid_service_token(
    running_backend: BackendEnvironment, headers: dict[str, str]
) -> None:
    # act
    async with aiohttp.ClientSession(base_url=running_backend.api_url) as anonymous:
        response = await anonymous.get(_participations_path(1), headers=headers)
        payload = await response.json()

    # assert
    assert response.status == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert_that(payload, equal_to({"detail": "Invalid or missing bearer token"}))


async def test_openapi_documents_participation_cards_and_service_auth(client: aiohttp.ClientSession) -> None:
    # act
    response = await client.get("/openapi.json")

    # assert
    assert response.status == 200
    schema = await response.json()
    operation = schema["paths"]["/api/v1/users/{user_id}/participations"]["get"]
    assert operation["operationId"] == "list_user_participations"
    assert_that(operation["security"], equal_to([{"ServiceBearer": []}]))
    assert {"200", "401", "404", "422", "503"} <= operation["responses"].keys()

    response_schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
    assert response_schema["type"] == "array"
    assert response_schema["items"]["$ref"] == "#/components/schemas/ParticipationCardResponse"
    card_schema = schema["components"]["schemas"]["ParticipationCardResponse"]
    assert_that(set(card_schema["required"]), equal_to({"game_id", "game_name", "state"}))
    assert_that(set(card_schema["properties"]), equal_to({"game_id", "game_name", "state"}))
