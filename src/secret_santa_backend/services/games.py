from dataclasses import replace
from datetime import datetime
from uuid import UUID

from secret_santa_backend.entities.game import Game, GameState, GameUpdate, ParticipationCard
from secret_santa_backend.repositories.postgres import games, transaction, users
from secret_santa_backend.services.users import UserNotFoundError


class GameNotFoundError(Exception):
    """The game or its organizer is unavailable in the supplied context."""


class ParticipantUserNotFoundError(Exception):
    """The requested participant is not a registered user."""


class GameParticipationNotFoundError(Exception):
    """The game is outside the acting user's roster."""


class InvalidGameScheduleError(Exception):
    """The game ends at or before it starts."""


class GameStateConflictError(Exception):
    """The game state does not allow the requested operation."""


async def create_game(
    *,
    organizer_user_id: int,
    name: str,
    description: str | None,
    starts_at: datetime | None,
    ends_at: datetime | None,
) -> Game:
    async with transaction():
        if not await users.lock_user(organizer_user_id):
            raise GameNotFoundError

        _validate_schedule(starts_at=starts_at, ends_at=ends_at)
        return await games.create_game(
            organizer_user_id=organizer_user_id,
            name=name.strip(),
            description=description,
            starts_at=starts_at,
            ends_at=ends_at,
        )


async def list_games(organizer_user_id: int) -> list[Game]:
    async with transaction():
        if not await users.lock_user(organizer_user_id):
            raise GameNotFoundError

        return await games.list_games(organizer_user_id)


async def list_user_participations(user_id: int) -> list[ParticipationCard]:
    async with transaction():
        cards = await games.list_user_participations(user_id)
        if cards is None:
            raise UserNotFoundError

        return cards


async def get_game(*, organizer_user_id: int, game_id: UUID) -> Game:
    async with transaction():
        game = await games.get_game(organizer_user_id=organizer_user_id, game_id=game_id)
        if game is None:
            raise GameNotFoundError

        return game


async def update_game(*, organizer_user_id: int, game_id: UUID, changes: GameUpdate) -> Game:
    async with transaction():
        game = await lock_owned_game(organizer_user_id=organizer_user_id, game_id=game_id)

        updated = replace(
            game,
            name=game.name if changes.name is None else changes.name,
            description=changes.description if "description" in changes.provided_fields else game.description,
            starts_at=changes.starts_at if "starts_at" in changes.provided_fields else game.starts_at,
            ends_at=changes.ends_at if "ends_at" in changes.provided_fields else game.ends_at,
        )
        _validate_schedule(starts_at=updated.starts_at, ends_at=updated.ends_at)
        if updated == game:
            return game

        return await games.update_game(updated)


async def set_registration_open(*, organizer_user_id: int, game_id: UUID, registration_open: bool) -> Game:
    target = GameState.REGISTRATION_OPEN if registration_open else GameState.REGISTRATION_CLOSED

    async with transaction():
        game = await lock_owned_game(organizer_user_id=organizer_user_id, game_id=game_id)
        if game.state == GameState.DRAWN:
            raise GameStateConflictError
        if game.state == target:
            return game

        return await games.update_game_state(game_id=game.id, state=target)


async def delete_game(*, organizer_user_id: int, game_id: UUID) -> None:
    async with transaction():
        game = await lock_owned_game(organizer_user_id=organizer_user_id, game_id=game_id)
        if game.state == GameState.DRAWN:
            raise GameStateConflictError

        await games.delete_game(organizer_user_id=organizer_user_id, game_id=game_id)


async def list_participants(*, organizer_user_id: int, game_id: UUID) -> list[int]:
    async with transaction():
        if not await games.lock_game_key(organizer_user_id=organizer_user_id, game_id=game_id):
            raise GameNotFoundError

        return await games.list_participants(game_id)


async def add_participant(*, organizer_user_id: int, game_id: UUID, user_id: int) -> None:
    async with transaction():
        await _require_open_registration(organizer_user_id=organizer_user_id, game_id=game_id)
        if not await users.lock_user(user_id):
            raise ParticipantUserNotFoundError

        await games.add_participant(game_id=game_id, user_id=user_id)


async def remove_participant(*, organizer_user_id: int, game_id: UUID, user_id: int) -> None:
    async with transaction():
        await _require_open_registration(organizer_user_id=organizer_user_id, game_id=game_id)

        await games.remove_participant(game_id=game_id, user_id=user_id)


async def leave_participation(*, user_id: int, game_id: UUID) -> None:
    async with transaction():
        state = await games.lock_game_state(game_id)
        # Read membership after acquiring the lock: it may have changed while waiting.
        if state is None or not await games.has_participant(game_id=game_id, user_id=user_id):
            raise GameParticipationNotFoundError
        if state == GameState.DRAWN:
            raise GameStateConflictError

        await games.remove_participant(game_id=game_id, user_id=user_id)


async def lock_owned_game(*, organizer_user_id: int, game_id: UUID) -> Game:
    game = await games.get_game(organizer_user_id=organizer_user_id, game_id=game_id, for_update=True)
    if game is None:
        raise GameNotFoundError

    return game


async def _require_open_registration(*, organizer_user_id: int, game_id: UUID) -> None:
    game = await lock_owned_game(organizer_user_id=organizer_user_id, game_id=game_id)
    if game.state != GameState.REGISTRATION_OPEN:
        raise GameStateConflictError


def _validate_schedule(*, starts_at: datetime | None, ends_at: datetime | None) -> None:
    if starts_at is not None and ends_at is not None and ends_at <= starts_at:
        raise InvalidGameScheduleError
