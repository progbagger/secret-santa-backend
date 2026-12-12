from collections.abc import Mapping
from uuid import UUID

from sqlalchemy import insert

from secret_santa_backend.repositories.postgres.database import get
from secret_santa_backend.repositories.postgres.schema import santa_game_assignments


async def insert_assignments(*, game_id: UUID, assignments: Mapping[int, int]) -> None:
    await get().execute(
        insert(santa_game_assignments),
        [
            {"game_id": game_id, "giver_user_id": giver, "recipient_user_id": recipient}
            for giver, recipient in assignments.items()
        ],
    )
