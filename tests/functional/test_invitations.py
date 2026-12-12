import asyncio
from dataclasses import dataclass
from uuid import UUID, uuid4

import aiohttp
import asyncpg
import pytest
from hamcrest import assert_that, empty, equal_to, has_entries

from tests.functional.conftest import BackendEnvironment, wait_for_lock_waiters


@dataclass(frozen=True, slots=True)
class Game:
    id: UUID
    owner: int
    name: str

    @property
    def path(self) -> str:
        return f"/api/v1/users/{self.owner}/games/{self.id}"

    def card(self, invitation_id: UUID) -> dict[str, str]:
        return {"id": str(invitation_id), "game_id": str(self.id), "game_name": self.name}


@dataclass(frozen=True, slots=True)
class PendingInvitation:
    id: UUID
    recipient: int
    login: str

    @property
    def collection(self) -> str:
        return f"/api/v1/users/{self.recipient}/invitations"

    @property
    def path(self) -> str:
        return f"{self.collection}/{self.id}"

    def action_path(self, game: Game, *, action: str) -> str:
        if action == "revoke":
            return f"{game.path}/invitations/{self.id}/revoke"
        return f"{self.path}/{action}"

    def result(self, game: Game, *, state: str) -> dict[str, str]:
        return {"id": str(self.id), "game_id": str(game.id), "state": state}


async def register_user(client: aiohttp.ClientSession, *, login: str) -> int:
    response = await client.post("/api/v1/users", json={"login": login})
    assert response.status == 201
    return int((await response.json())["id"])


async def create_game(client: aiohttp.ClientSession, *, owner: int, name: str) -> Game:
    response = await client.post(f"/api/v1/users/{owner}/games", json={"name": name})
    assert response.status == 201
    return Game(id=UUID((await response.json())["id"]), owner=owner, name=name)


async def invite(client: aiohttp.ClientSession, *, game: Game, login: str) -> UUID:
    response = await client.post(f"{game.path}/invitations", json={"login": login})
    assert response.status == 201
    return UUID((await response.json())["id"])


@pytest.fixture
async def game(client: aiohttp.ClientSession) -> Game:
    return await create_game(client, owner=await register_user(client, login=uuid4().hex), name="Семья")


@pytest.fixture
async def invitation(client: aiohttp.ClientSession, game: Game) -> PendingInvitation:
    login = uuid4().hex
    recipient = await register_user(client, login=login)
    invitation_id = await invite(client, game=game, login=login)
    return PendingInvitation(id=invitation_id, recipient=recipient, login=login)


async def assert_saved_result(
    connection: asyncpg.Connection, *, game: Game, invitation: PendingInvitation, state: str
) -> None:
    assert await connection.fetchval("SELECT state FROM santa_game_invitations WHERE id = $1", invitation.id) == state
    members = await connection.fetch("SELECT user_id FROM santa_game_participants WHERE game_id = $1", game.id)
    assert_that([row["user_id"] for row in members], equal_to([invitation.recipient] if state == "accepted" else []))


async def test_invitation_can_be_created_before_the_recipient_registers(
    *, client: aiohttp.ClientSession, connection: asyncpg.Connection, game: Game
) -> None:
    # arrange
    login = uuid4().hex

    # act
    response = await client.post(f"{game.path}/invitations", json={"login": login})

    # assert
    assert response.status == 201
    invitation_id = UUID((await response.json())["id"])
    assert await connection.fetchval("SELECT id FROM users WHERE login = $1", login) is None
    row = await connection.fetchrow(
        "SELECT game_id, login, state FROM santa_game_invitations WHERE id = $1", invitation_id
    )
    assert_that(dict(row), equal_to({"game_id": game.id, "login": login, "state": "pending"}))
    assert_that(await (await client.get(f"{game.path}/participants")).json(), empty())


async def test_recipient_finds_an_invitation_created_before_registration(
    *, client: aiohttp.ClientSession, game: Game
) -> None:
    # arrange
    login = uuid4().hex
    invitation_id = await invite(client, game=game, login=login)
    recipient = await register_user(client, login=login)

    # act
    response = await client.get(f"/api/v1/users/{recipient}/invitations")

    # assert
    assert response.status == 200
    assert_that(await response.json(), equal_to([game.card(invitation_id)]))


async def test_deleting_owned_game_also_deletes_its_invitations(
    *, client: aiohttp.ClientSession, connection: asyncpg.Connection, game: Game, invitation: PendingInvitation
) -> None:
    # act
    response = await client.delete(game.path)

    # assert
    assert response.status == 204
    assert await connection.fetchval("SELECT id FROM santa_game_invitations WHERE id = $1", invitation.id) is None


async def test_database_rejects_duplicate_pending_invitation(
    *, connection: asyncpg.Connection, game: Game, invitation: PendingInvitation
) -> None:
    # act & assert
    with pytest.raises(asyncpg.UniqueViolationError, match="uq_santa_game_invitations_pending"):
        await connection.execute(
            "INSERT INTO santa_game_invitations (id, game_id, login) VALUES ($1, $2, $3)",
            uuid4(),
            game.id,
            invitation.login,
        )


async def test_database_rejects_invalid_invitation_state(
    *, connection: asyncpg.Connection, invitation: PendingInvitation
) -> None:
    # act & assert
    with pytest.raises(asyncpg.CheckViolationError, match="ck_santa_game_invitations_state"):
        await connection.execute("UPDATE santa_game_invitations SET state = 'invalid' WHERE id = $1", invitation.id)


async def test_invitation_list_orders_open_games_by_invitation_creation(
    *, client: aiohttp.ClientSession, game: Game, invitation: PendingInvitation
) -> None:
    # arrange
    other_game = await create_game(client, owner=game.owner, name="Друзья")
    second = await invite(client, game=other_game, login=invitation.login)

    # act
    response = await client.get(invitation.collection)

    # assert
    assert response.status == 200
    assert_that(await response.json(), equal_to([game.card(invitation.id), other_game.card(second)]))


@pytest.mark.parametrize("reopen", [False, True], ids=["closed", "reopened"])
async def test_invitation_visibility_follows_registration(
    *, client: aiohttp.ClientSession, game: Game, invitation: PendingInvitation, reopen: bool
) -> None:
    # arrange
    assert (await client.post(f"{game.path}/registration/close")).status == 200
    if reopen:
        assert (await client.post(f"{game.path}/registration/reopen")).status == 200

    # act
    response = await client.get(invitation.collection)

    # assert
    assert response.status == 200
    assert_that(await response.json(), equal_to([game.card(invitation.id)] if reopen else []))


@pytest.mark.parametrize(("repeat", "expected_status"), [(False, 409), (True, 200)], ids=["new", "repeat"])
async def test_closed_registration_allows_only_creation_retries(
    *, client: aiohttp.ClientSession, game: Game, invitation: PendingInvitation, repeat: bool, expected_status: int
) -> None:
    # arrange
    assert (await client.post(f"{game.path}/registration/close")).status == 200
    login = invitation.login if repeat else uuid4().hex

    # act
    response = await client.post(f"{game.path}/invitations", json={"login": login})

    # assert
    assert response.status == expected_status
    if repeat:
        assert_that(await response.json(), equal_to(invitation.result(game, state="pending")))


@pytest.mark.parametrize("already_member", [False, True])
async def test_accept_adds_exactly_one_member(
    *,
    client: aiohttp.ClientSession,
    connection: asyncpg.Connection,
    game: Game,
    invitation: PendingInvitation,
    already_member: bool,
) -> None:
    # arrange
    if already_member:
        assert (await client.put(f"{game.path}/participants/{invitation.recipient}")).status == 204

    # act
    response = await client.post(f"{invitation.path}/accept")

    # assert
    assert response.status == 200
    assert_that(await response.json(), equal_to(invitation.result(game, state="accepted")))
    await assert_saved_result(connection, game=game, invitation=invitation, state="accepted")


@pytest.mark.parametrize("game_state", ["registration_closed", "drawn"])
async def test_first_accept_requires_open_registration(
    *,
    client: aiohttp.ClientSession,
    connection: asyncpg.Connection,
    game: Game,
    invitation: PendingInvitation,
    game_state: str,
) -> None:
    # arrange
    await connection.execute("UPDATE santa_games SET state = $1 WHERE id = $2", game_state, game.id)

    # act
    response = await client.post(f"{invitation.path}/accept")

    # assert
    assert response.status == 409
    await assert_saved_result(connection, game=game, invitation=invitation, state="pending")


async def test_accept_retry_after_removal_does_not_restore_membership(
    *, client: aiohttp.ClientSession, game: Game, invitation: PendingInvitation
) -> None:
    # arrange
    assert (await client.post(f"{invitation.path}/accept")).status == 200
    assert (await client.delete(f"{game.path}/participants/{invitation.recipient}")).status == 204
    assert (await client.post(f"{game.path}/registration/close")).status == 200

    # act
    response = await client.post(f"{invitation.path}/accept")

    # assert
    assert response.status == 200
    assert_that(await response.json(), equal_to(invitation.result(game, state="accepted")))
    assert_that(await (await client.get(f"{game.path}/participants")).json(), empty())


@pytest.mark.parametrize(("action", "state"), [("decline", "declined"), ("revoke", "revoked")])
async def test_decline_and_revoke_leave_roster_alone_when_registration_is_closed(
    *,
    client: aiohttp.ClientSession,
    connection: asyncpg.Connection,
    game: Game,
    invitation: PendingInvitation,
    action: str,
    state: str,
) -> None:
    # arrange
    assert (await client.post(f"{game.path}/registration/close")).status == 200

    # act
    response = await client.post(invitation.action_path(game, action=action))

    # assert
    assert response.status == 200
    assert_that(await response.json(), equal_to(invitation.result(game, state=state)))
    await assert_saved_result(connection, game=game, invitation=invitation, state=state)


@pytest.mark.parametrize(("action", "state"), [("decline", "declined"), ("revoke", "revoked")])
async def test_repeated_decline_or_revoke_returns_the_saved_state(
    *, client: aiohttp.ClientSession, game: Game, invitation: PendingInvitation, action: str, state: str
) -> None:
    # arrange
    path = invitation.action_path(game, action=action)
    first = await client.post(path)
    assert first.status == 200

    # act
    response = await client.post(path)

    # assert
    assert response.status == 200
    assert_that(await response.json(), equal_to(invitation.result(game, state=state)))


@pytest.mark.parametrize(
    ("first_action", "state", "second_action"),
    [
        ("accept", "accepted", "decline"),
        ("accept", "accepted", "revoke"),
        ("decline", "declined", "accept"),
        ("revoke", "revoked", "accept"),
    ],
)
async def test_answer_with_different_terminal_state_conflicts(
    *,
    client: aiohttp.ClientSession,
    connection: asyncpg.Connection,
    game: Game,
    invitation: PendingInvitation,
    first_action: str,
    second_action: str,
    state: str,
) -> None:
    # arrange
    assert (await client.post(invitation.action_path(game, action=first_action))).status == 200

    # act
    response = await client.post(invitation.action_path(game, action=second_action))

    # assert
    assert response.status == 409
    await assert_saved_result(connection, game=game, invitation=invitation, state=state)


@pytest.mark.parametrize("action", ["accept", "decline", "revoke"])
async def test_terminal_invitation_is_hidden_from_recipient_list(
    *, client: aiohttp.ClientSession, game: Game, invitation: PendingInvitation, action: str
) -> None:
    # arrange
    assert (await client.post(invitation.action_path(game, action=action))).status == 200

    # act
    response = await client.get(invitation.collection)

    # assert
    assert response.status == 200
    assert_that(await response.json(), empty())


@pytest.mark.parametrize("action", ["decline", "revoke"])
async def test_organizer_can_invite_same_recipient_after_the_previous_invitation_ends(
    *, client: aiohttp.ClientSession, game: Game, invitation: PendingInvitation, action: str
) -> None:
    # arrange
    assert (await client.post(invitation.action_path(game, action=action))).status == 200

    # act
    response = await client.post(f"{game.path}/invitations", json={"login": invitation.login})

    # assert
    assert response.status == 201
    new_id = UUID((await response.json())["id"])
    assert new_id != invitation.id
    assert_that(await (await client.get(invitation.collection)).json(), equal_to([game.card(new_id)]))


@pytest.mark.parametrize("same_login_with_different_case", [False, True])
async def test_recipient_list_requires_an_exact_login_match(
    *, client: aiohttp.ClientSession, game: Game, same_login_with_different_case: bool
) -> None:
    # arrange
    login = f"Platform:{uuid4().hex}"
    await invite(client, game=game, login=login)
    other_login = login.lower() if same_login_with_different_case else uuid4().hex
    other = await register_user(client, login=other_login)

    # act
    response = await client.get(f"/api/v1/users/{other}/invitations")

    # assert
    assert response.status == 200
    assert_that(await response.json(), empty())


async def test_unknown_user_cannot_list_invitations(client: aiohttp.ClientSession) -> None:
    # arrange
    unknown = 2**63 - 1

    # act
    response = await client.get(f"/api/v1/users/{unknown}/invitations")

    # assert
    assert response.status == 404


@pytest.mark.parametrize("action", ["accept", "decline"])
@pytest.mark.parametrize("scenario", ["foreign-recipient", "unknown-user", "unknown-invitation"])
async def test_reply_hides_invitations_outside_the_recipients_context(
    *,
    client: aiohttp.ClientSession,
    connection: asyncpg.Connection,
    game: Game,
    invitation: PendingInvitation,
    action: str,
    scenario: str,
) -> None:
    # arrange
    user_id = invitation.recipient
    invitation_id = invitation.id
    if scenario == "foreign-recipient":
        user_id = await register_user(client, login=uuid4().hex)
    elif scenario == "unknown-user":
        user_id = 2**63 - 1
    else:
        invitation_id = uuid4()

    # act
    response = await client.post(f"/api/v1/users/{user_id}/invitations/{invitation_id}/{action}")

    # assert
    assert response.status == 404
    assert_that(await response.json(), equal_to({"detail": "Invitation or user not found"}))
    await assert_saved_result(connection, game=game, invitation=invitation, state="pending")


@pytest.mark.parametrize("scenario", ["foreign-game", "unknown-game"])
@pytest.mark.parametrize("action", ["create", "revoke"])
async def test_organizer_can_manage_invitations_only_in_owned_games(
    *, client: aiohttp.ClientSession, game: Game, invitation: PendingInvitation, scenario: str, action: str
) -> None:
    # arrange
    if scenario == "foreign-game":
        owner = await register_user(client, login=uuid4().hex)
        game_id = game.id
    else:
        owner = game.owner
        game_id = uuid4()
    path = f"/api/v1/users/{owner}/games/{game_id}/invitations"

    # act
    if action == "create":
        response = await client.post(path, json={"login": uuid4().hex})
    else:
        response = await client.post(f"{path}/{invitation.id}/revoke")

    # assert
    assert response.status == 404
    assert_that(await response.json(), equal_to({"detail": "Game or organizer not found"}))


async def test_organizer_cannot_revoke_invitation_via_a_different_owned_game(
    *, client: aiohttp.ClientSession, connection: asyncpg.Connection, game: Game, invitation: PendingInvitation
) -> None:
    # arrange
    other_game = await create_game(client, owner=game.owner, name="Другая игра")

    # act
    response = await client.post(invitation.action_path(other_game, action="revoke"))

    # assert
    assert response.status == 404
    assert_that(await response.json(), equal_to({"detail": "Invitation or user not found"}))
    await assert_saved_result(connection, game=game, invitation=invitation, state="pending")


@pytest.mark.parametrize("login", ["", " leading", "trailing\t", "a" * 256, 123, None])
async def test_invitation_and_registration_share_login_validation(
    *, client: aiohttp.ClientSession, game: Game, login: object
) -> None:
    # arrange
    payload = {"login": login}

    # act
    invitation = await client.post(f"{game.path}/invitations", json=payload)
    registration = await client.post("/api/v1/users", json=payload)

    # assert
    assert invitation.status == registration.status == 422
    assert_that(await invitation.json(), equal_to(await registration.json()))


async def test_concurrent_invitation_creation_returns_one_pending_invitation(
    *, client: aiohttp.ClientSession, connection: asyncpg.Connection, game: Game
) -> None:
    # arrange
    login = uuid4().hex

    # act
    responses = await asyncio.gather(
        *(client.post(f"{game.path}/invitations", json={"login": login}) for _ in range(4))
    )
    # assert
    assert_that(sorted(response.status for response in responses), equal_to([200, 200, 200, 201]))
    results = [await response.json() for response in responses]
    assert_that(results, equal_to([results[0]] * 4))
    rows = await connection.fetch(
        "SELECT id, state FROM santa_game_invitations WHERE game_id = $1 AND login = $2", game.id, login
    )
    assert_that([dict(row) for row in rows], equal_to([{"id": UUID(results[0]["id"]), "state": "pending"}]))


@pytest.mark.parametrize("competing_action", ["decline", "revoke", "close"])
@pytest.mark.parametrize("accept_first", [True, False], ids=["accept-first", "other-first"])
async def test_invitation_acceptance_serializes_with_other_actions_on_the_game(
    *,
    client: aiohttp.ClientSession,
    connection: asyncpg.Connection,
    game: Game,
    invitation: PendingInvitation,
    competing_action: str,
    accept_first: bool,
) -> None:
    # arrange
    accept_path = f"{invitation.path}/accept"
    if competing_action == "close":
        other_path = f"{game.path}/registration/close"
    else:
        other_path = invitation.action_path(game, action=competing_action)
    first_path, second_path = (accept_path, other_path) if accept_first else (other_path, accept_path)

    # act
    async with asyncio.TaskGroup() as requests, connection.transaction():
        await connection.fetchval("SELECT id FROM santa_games WHERE id = $1 FOR NO KEY UPDATE", game.id)
        first = requests.create_task(client.post(first_path))
        await wait_for_lock_waiters(connection, 1)
        second = requests.create_task(client.post(second_path))
        await wait_for_lock_waiters(connection, 2)

    # assert
    accepted, other = (first.result(), second.result()) if accept_first else (second.result(), first.result())
    assert accepted.status == (200 if accept_first else 409)
    assert other.status == (200 if competing_action == "close" or not accept_first else 409)
    alternative_states = {"decline": "declined", "revoke": "revoked", "close": "pending"}
    state = "accepted" if accept_first else alternative_states[competing_action]
    await assert_saved_result(connection, game=game, invitation=invitation, state=state)
    if competing_action == "close":
        assert_that(await other.json(), has_entries(state="registration_closed"))


@pytest.mark.parametrize("failing_table", ["santa_game_participants", "santa_game_invitations"])
async def test_accept_rolls_back_both_changes_when_a_write_fails(
    *,
    client: aiohttp.ClientSession,
    connection: asyncpg.Connection,
    game: Game,
    invitation: PendingInvitation,
    failing_table: str,
) -> None:
    # arrange
    condition = {
        "santa_game_participants": f"game_id <> '{game.id}'",
        "santa_game_invitations": f"id <> '{invitation.id}' OR state <> 'accepted'",
    }[failing_table]
    await connection.execute(f"ALTER TABLE {failing_table} ADD CONSTRAINT reject_accept CHECK ({condition})")

    # act
    try:
        async with client.post(f"{invitation.path}/accept", headers={"Connection": "close"}) as failed:
            response_status = failed.status
            await failed.read()
    finally:
        await connection.execute(f"ALTER TABLE {failing_table} DROP CONSTRAINT reject_accept")

    # assert
    assert response_status == 500
    await assert_saved_result(connection, game=game, invitation=invitation, state="pending")


async def test_invitation_routes_require_bearer(
    *, running_backend: BackendEnvironment, game: Game, invitation: PendingInvitation
) -> None:
    # act
    async with aiohttp.ClientSession(base_url=running_backend.api_url) as anonymous:
        responses = [
            await anonymous.post(f"{game.path}/invitations", json={"login": uuid4().hex}),
            await anonymous.post(f"{game.path}/invitations/{invitation.id}/revoke"),
            await anonymous.get(f"/api/v1/users/{invitation.recipient}/invitations"),
            await anonymous.post(f"{invitation.path}/accept"),
            await anonymous.post(f"{invitation.path}/decline"),
        ]

    # assert
    assert_that([response.status for response in responses], equal_to([401] * len(responses)))


async def test_invitation_openapi_describes_operations_states_and_responses(client: aiohttp.ClientSession) -> None:
    # act
    response = await client.get("/openapi.json")

    # assert
    assert response.status == 200
    schema = await response.json()
    organizer = "/api/v1/users/{organizer_user_id}/games/{game_id}/invitations"
    recipient = "/api/v1/users/{user_id}/invitations"
    for method, path, operation_id, statuses in [
        ("post", organizer, "create_game_invitation", {"200", "201", "409"}),
        ("post", organizer + "/{invitation_id}/revoke", "revoke_game_invitation", {"200", "409"}),
        ("get", recipient, "list_user_invitations", {"200"}),
        ("post", recipient + "/{invitation_id}/accept", "accept_game_invitation", {"200", "409"}),
        ("post", recipient + "/{invitation_id}/decline", "decline_game_invitation", {"200", "409"}),
    ]:
        operation = schema["paths"][path][method]
        assert operation["operationId"] == operation_id
        assert_that(operation["security"], equal_to([{"ServiceBearer": []}]))
        assert statuses | {"401", "404", "422", "503"} <= operation["responses"].keys()

    models = schema["components"]["schemas"]
    assert_that(models["InvitationState"]["enum"], equal_to(["pending", "accepted", "declined", "revoked"]))
    assert_that(models["InvitationResponse"]["required"], equal_to(["id", "game_id", "state"]))
    assert_that(models["InvitationCardResponse"]["required"], equal_to(["id", "game_id", "game_name"]))
