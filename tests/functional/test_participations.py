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


@pytest.mark.parametrize("registration_closed", [False, True], ids=["open", "closed"])
async def test_invited_participant_can_leave_without_restoring_the_invitation(
    *, client: aiohttp.ClientSession, game: Game, invitation: tuple[int, str], registration_closed: bool
) -> None:
    # arrange
    user_id, invitation_id = invitation
    accept_path = f"/api/v1/users/{user_id}/invitations/{invitation_id}/accept"
    accepted = await client.post(accept_path)
    assert accepted.status == 200
    await _add_participant(client, game=game, user_id=game.organizer_id)
    if registration_closed:
        assert (await client.post(f"{game.path}/registration/close")).status == 200

    # act
    leave_path = f"{_participations_path(user_id)}/{game.id}"
    left = await client.delete(leave_path)
    retried = await client.delete(leave_path)
    accepted_again = await client.post(accept_path)

    # assert
    assert left.status == 204
    assert retried.status == 404
    assert_that(await retried.json(), equal_to({"detail": "Game or participant not found"}))
    assert accepted_again.status == 200
    assert_that(await accepted_again.json(), equal_to(await accepted.json()))
    participations = await client.get(_participations_path(user_id))
    assert participations.status == 200
    assert_that(await participations.json(), empty())
    roster = await client.get(f"{game.path}/participants")
    assert roster.status == 200
    assert_that(await roster.json(), equal_to([{"user_id": game.organizer_id}]))
    assert (await client.get(f"/api/v1/users/{user_id}/games/{game.id}/draw-result")).status == 404


@pytest.mark.parametrize("registration_closed", [False, True], ids=["open", "closed"])
async def test_organizer_who_leaves_can_still_manage_the_game(
    *, client: aiohttp.ClientSession, game: Game, registration_closed: bool
) -> None:
    # arrange
    await _add_participant(client, game=game, user_id=game.organizer_id)
    if registration_closed:
        assert (await client.post(f"{game.path}/registration/close")).status == 200

    # act
    left = await client.delete(f"{_participations_path(game.organizer_id)}/{game.id}")
    next_action = "reopen" if registration_closed else "close"
    updated = await client.post(f"{game.path}/registration/{next_action}")

    # assert
    assert left.status == 204
    assert updated.status == 200
    assert (await updated.json())["id"] == str(game.id)
    roster = await client.get(f"{game.path}/participants")
    assert roster.status == 200
    assert_that(await roster.json(), empty())
    participations = await client.get(_participations_path(game.organizer_id))
    assert participations.status == 200
    assert_that(await participations.json(), empty())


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


@pytest.mark.parametrize("method", ["GET", "DELETE"])
@pytest.mark.parametrize("headers", [{}, {"Authorization": f"Bearer {'x' * 43}"}], ids=["missing", "invalid"])
async def test_participations_require_a_valid_service_token(
    running_backend: BackendEnvironment, headers: dict[str, str], method: str
) -> None:
    # arrange
    path = _participations_path(1)
    if method == "DELETE":
        path = f"{path}/{uuid4()}"

    # act
    async with aiohttp.ClientSession(base_url=running_backend.api_url) as anonymous:
        response = await anonymous.request(method, path, headers=headers)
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


async def test_openapi_documents_leaving_participation(client: aiohttp.ClientSession) -> None:
    # act
    response = await client.get("/openapi.json")

    # assert
    assert response.status == 200
    schema = await response.json()
    operation = schema["paths"]["/api/v1/users/{user_id}/participations/{game_id}"]["delete"]
    assert operation["operationId"] == "leave_game_participation"
    assert_that(operation["security"], equal_to([{"ServiceBearer": []}]))
    assert {"204", "401", "404", "409", "422", "503"} <= operation["responses"].keys()
