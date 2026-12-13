import logging
from collections.abc import Callable, Mapping, Sequence
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError

from secret_santa_backend.entities.draw import DrawRecipient, UndrawnGameState
from secret_santa_backend.entities.game import Game, GameState
from secret_santa_backend.repositories.postgres import assignments, games, transaction
from secret_santa_backend.services.games import GameStateConflictError, lock_owned_game

logger = logging.getLogger(__name__)


class NotEnoughParticipantsError(Exception):
    """A draw requires at least two participants."""


class InvalidAssignmentsError(Exception):
    """The proposed assignments do not cover the roster exactly once in both roles."""


class DrawFailedError(Exception):
    """The draw could not be completed."""


class DrawResultNotFoundError(Exception):
    """The game is outside the acting user's roster."""


class DrawNotCompletedError(Exception):
    def __init__(self, state: UndrawnGameState) -> None:
        super().__init__(state)
        self.state = state


class DrawResultReadError(Exception):
    """The stored draw result could not be read."""


def build_assignments(*, participants: Sequence[int], randbelow: Callable[[int], int]) -> dict[int, int]:
    if len(participants) < 2:
        raise NotEnoughParticipantsError

    recipients = list(participants)
    # Sattolo's algorithm uses an earlier index to produce a single cycle.
    for index in range(len(recipients) - 1, 0, -1):
        earlier = randbelow(index)
        recipients[index], recipients[earlier] = recipients[earlier], recipients[index]

    return dict(zip(participants, recipients, strict=True))


def validate_assignments(*, participants: Sequence[int], proposed: Mapping[int, int]) -> None:
    roster = set(participants)
    if (
        len(roster) != len(participants)
        or proposed.keys() != roster
        or set(proposed.values()) != roster
        or any(giver == recipient for giver, recipient in proposed.items())
    ):
        raise InvalidAssignmentsError


async def draw_game(*, organizer_user_id: int, game_id: UUID, randbelow: Callable[[int], int]) -> Game:
    try:
        async with transaction():
            game = await lock_owned_game(organizer_user_id=organizer_user_id, game_id=game_id)
            if game.state == GameState.DRAWN:
                return game
            if game.state != GameState.REGISTRATION_CLOSED:
                raise GameStateConflictError

            participants = await games.list_participants(game.id)
            proposed = build_assignments(participants=participants, randbelow=randbelow)
            validate_assignments(participants=participants, proposed=proposed)

            await assignments.insert_assignments(game_id=game.id, assignments=proposed)
            return await games.update_game_state(game_id=game.id, state=GameState.DRAWN)
    except (SQLAlchemyError, InvalidAssignmentsError) as error:
        logger.error("Draw failed for game %s (%s)", game_id, type(error).__name__)
        raise DrawFailedError from None


async def get_draw_result(*, game_id: UUID, user_id: int) -> DrawRecipient:
    try:
        async with transaction():
            result = await assignments.get_participant_draw(game_id=game_id, user_id=user_id)
    except SQLAlchemyError as error:
        logger.error("Could not read draw result for game %s (%s)", game_id, type(error).__name__)
        raise DrawResultReadError from None

    if result is None:
        raise DrawResultNotFoundError
    if result.state != GameState.DRAWN:
        raise DrawNotCompletedError(result.state)
    if result.recipient is None:
        logger.error("Missing assignment for participant in drawn game %s", game_id)
        raise DrawResultReadError

    return result.recipient
