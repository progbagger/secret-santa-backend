from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import and_, insert, select

from secret_santa_backend.entities.draw import DrawRecipient
from secret_santa_backend.entities.game import GameState
from secret_santa_backend.repositories.postgres.database import get
from secret_santa_backend.repositories.postgres.schema import (
    santa_game_assignments,
    santa_game_participants,
    santa_games,
    users,
)


@dataclass(frozen=True, slots=True, kw_only=True)
class ParticipantDraw:
    state: GameState
    recipient: DrawRecipient | None


async def insert_assignments(*, game_id: UUID, assignments: Mapping[int, int]) -> None:
    await get().execute(
        insert(santa_game_assignments),
        [
            {"game_id": game_id, "giver_user_id": giver, "recipient_user_id": recipient}
            for giver, recipient in assignments.items()
        ],
    )


async def get_participant_draw(*, game_id: UUID, user_id: int) -> ParticipantDraw | None:
    participants = santa_game_participants
    assignments = santa_game_assignments
    statement = (
        select(santa_games.c.state, users.c.id, users.c.login)
        .select_from(
            participants.join(santa_games, santa_games.c.id == participants.c.game_id)
            .outerjoin(
                assignments,
                and_(
                    assignments.c.game_id == participants.c.game_id,
                    assignments.c.giver_user_id == participants.c.user_id,
                ),
            )
            .outerjoin(users, users.c.id == assignments.c.recipient_user_id)
        )
        .where(participants.c.game_id == game_id, participants.c.user_id == user_id)
    )
    row = (await get().execute(statement)).mappings().one_or_none()
    if row is None:
        return None

    recipient = None
    if row["id"] is not None:
        recipient = DrawRecipient(recipient_user_id=row["id"], recipient_login=row["login"])

    return ParticipantDraw(state=GameState(row["state"]), recipient=recipient)
