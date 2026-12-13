import asyncio
from datetime import datetime
from uuid import uuid4

import aiohttp
import asyncpg
import pytest
from hamcrest import assert_that, equal_to

from tests.functional.conftest import wait_for_lock_waiters

_USERS = "/api/v1/users"


@pytest.fixture
async def registered_user(client: aiohttp.ClientSession) -> dict[str, int | str | None]:
    async with client.post(_USERS, json={"login": uuid4().hex}) as response:
        assert response.status == 201
        user = await response.json()

    assert user["display_name"] is None
    return user


async def test_profile_update_persists_name_without_changing_identity(
    *,
    client: aiohttp.ClientSession,
    connection: asyncpg.Connection,
    registered_user: dict[str, int | str | None],
) -> None:
    # arrange
    user_id = registered_user["id"]
    display_name = "А" * 100

    # act
    response = await client.patch(f"{_USERS}/{user_id}", json={"display_name": f" \t{display_name}\n "})
    payload = await response.json()
    registration = await client.post(_USERS, json={"login": registered_user["login"]})
    row = await connection.fetchrow("SELECT * FROM users WHERE id = $1", user_id)

    # assert
    assert response.status == 200
    assert registration.status == 200
    assert_that(await registration.json(), equal_to(payload))
    assert_that(
        payload,
        equal_to(dict(registered_user, display_name=display_name, updated_at=payload["updated_at"])),
    )
    updated_at = datetime.fromisoformat(payload["updated_at"])
    assert updated_at > datetime.fromisoformat(payload["created_at"])
    assert_that(
        dict(row),
        equal_to(dict(payload, created_at=datetime.fromisoformat(payload["created_at"]), updated_at=updated_at)),
    )


async def test_explicit_null_clears_display_name(
    *,
    client: aiohttp.ClientSession,
    connection: asyncpg.Connection,
    registered_user: dict[str, int | str | None],
) -> None:
    # arrange
    user_id = registered_user["id"]
    path = f"{_USERS}/{user_id}"
    initial = await client.patch(path, json={"display_name": "Данил"})
    assert initial.status == 200
    assert (await initial.json())["display_name"] == "Данил"

    # act
    response = await client.patch(path, json={"display_name": None})

    # assert
    assert response.status == 200
    assert (await response.json())["display_name"] is None
    assert await connection.fetchval("SELECT display_name FROM users WHERE id = $1", user_id) is None


async def test_concurrent_and_repeated_profile_updates_keep_one_timestamp(
    *,
    client: aiohttp.ClientSession,
    connection: asyncpg.Connection,
    registered_user: dict[str, int | str | None],
) -> None:
    # arrange
    user_id = registered_user["id"]
    path = f"{_USERS}/{user_id}"
    request = {"display_name": "Данил"}

    # act
    async with asyncio.TaskGroup() as tasks, connection.transaction():
        await connection.fetchval("SELECT id FROM users WHERE id = $1 FOR NO KEY UPDATE", user_id)
        first = tasks.create_task(client.patch(path, json=request))
        second = tasks.create_task(client.patch(path, json=request))
        await wait_for_lock_waiters(connection, 2)

    first_response, second_response = first.result(), second.result()
    retry = await client.patch(path, json={"display_name": " Данил "})

    # assert
    assert first_response.status == second_response.status == retry.status == 200
    payload = await first_response.json()
    assert payload["display_name"] == "Данил"
    assert_that(await second_response.json(), equal_to(payload))
    assert_that(await retry.json(), equal_to(payload))
    assert await connection.fetchval("SELECT updated_at FROM users WHERE id = $1", user_id) == datetime.fromisoformat(
        payload["updated_at"]
    )


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"display_name": "Данил", "id": 123},
        {"display_name": "Данил", "login": "another-login"},
        {"display_name": "Данил", "created_at": "2026-10-13T00:00:00Z"},
        {"display_name": "Данил", "telegram_username": "external"},
        {"display_name": 123},
        {"display_name": ""},
        {"display_name": " \t\n "},
        {"display_name": "Имя\x00"},
        {"display_name": "А" * 101},
    ],
)
async def test_invalid_profile_patch_leaves_user_unchanged(
    *,
    client: aiohttp.ClientSession,
    registered_user: dict[str, int | str | None],
    payload: dict[str, object],
) -> None:
    # arrange
    path = f"{_USERS}/{registered_user['id']}"

    # act
    response = await client.patch(path, json=payload)
    registration = await client.post(_USERS, json={"login": registered_user["login"]})

    # assert
    assert response.status == 422
    assert_that(await registration.json(), equal_to(registered_user))


async def test_profile_update_returns_404_for_unknown_user(client: aiohttp.ClientSession) -> None:
    # arrange
    path = f"{_USERS}/{2**63 - 1}"

    # act
    response = await client.patch(path, json={"display_name": "Данил"})

    # assert
    assert response.status == 404


@pytest.mark.parametrize("user_id", ["0", "-1", str(2**63), "invalid"])
async def test_profile_update_rejects_invalid_user_id(client: aiohttp.ClientSession, user_id: str) -> None:
    # arrange
    path = f"{_USERS}/{user_id}"

    # act
    response = await client.patch(path, json={"display_name": "Данил"})

    # assert
    assert response.status == 422


async def test_profile_update_openapi_describes_shared_user_response_and_service_auth(
    client: aiohttp.ClientSession,
) -> None:
    # arrange
    path = "/openapi.json"

    # act
    async with client.get(path) as response:
        assert response.status == 200
        schema = await response.json()

    # assert
    registration = schema["paths"][_USERS]["post"]
    profile_update = schema["paths"][f"{_USERS}/{{user_id}}"]["patch"]
    assert profile_update["operationId"] == "update_user_profile"
    assert_that(profile_update["security"], equal_to([{"ServiceBearer": []}]))
    assert_that(
        profile_update["responses"]["200"]["content"]["application/json"]["schema"],
        equal_to(registration["responses"]["201"]["content"]["application/json"]["schema"]),
    )
