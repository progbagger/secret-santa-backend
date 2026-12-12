from uuid import UUID, uuid4

from sqlalchemy import RowMapping, and_, insert, select, update

from secret_santa_backend.entities.game import GameState
from secret_santa_backend.entities.invitation import Invitation, InvitationCard, InvitationState
from secret_santa_backend.repositories.postgres.database import get
from secret_santa_backend.repositories.postgres.schema import santa_game_invitations, santa_games, users


async def find_pending_invitation(*, game_id: UUID, login: str) -> Invitation | None:
    statement = select(santa_game_invitations).where(
        santa_game_invitations.c.game_id == game_id,
        santa_game_invitations.c.login == login,
        santa_game_invitations.c.state == InvitationState.PENDING.value,
    )
    row = (await get().execute(statement)).mappings().one_or_none()
    return _to_invitation(row) if row is not None else None


async def create_invitation(*, game_id: UUID, login: str) -> Invitation:
    statement = (
        insert(santa_game_invitations)
        .values(id=uuid4(), game_id=game_id, login=login)
        .returning(*santa_game_invitations.c)
    )
    row = (await get().execute(statement)).mappings().one()
    return _to_invitation(row)


async def list_pending_invitations(user_id: int) -> list[InvitationCard] | None:
    open_games = santa_game_invitations.join(
        santa_games,
        and_(
            santa_games.c.id == santa_game_invitations.c.game_id,
            santa_games.c.state == GameState.REGISTRATION_OPEN.value,
        ),
    )
    statement = (
        select(santa_game_invitations.c.id, santa_game_invitations.c.game_id, santa_games.c.name)
        .select_from(
            users.outerjoin(
                open_games,
                and_(
                    santa_game_invitations.c.login == users.c.login,
                    santa_game_invitations.c.state == InvitationState.PENDING.value,
                ),
            )
        )
        .where(users.c.id == user_id)
        .order_by(santa_game_invitations.c.created_at, santa_game_invitations.c.id)
    )
    rows = (await get().execute(statement)).mappings().all()
    if not rows:
        return None

    return [
        InvitationCard(id=row["id"], game_id=row["game_id"], game_name=row["name"])
        for row in rows
        if row["id"] is not None
    ]


async def lock_recipient_game(*, user_id: int, invitation_id: UUID) -> tuple[UUID, GameState] | None:
    statement = (
        select(santa_games.c.id, santa_games.c.state)
        .select_from(
            santa_games.join(santa_game_invitations).join(users, users.c.login == santa_game_invitations.c.login)
        )
        .where(santa_game_invitations.c.id == invitation_id, users.c.id == user_id)
        .with_for_update(of=santa_games)
    )
    row = (await get().execute(statement)).one_or_none()
    return (row.id, GameState(row.state)) if row is not None else None


async def get_invitation(*, game_id: UUID, invitation_id: UUID) -> Invitation | None:
    statement = select(santa_game_invitations).where(
        santa_game_invitations.c.game_id == game_id, santa_game_invitations.c.id == invitation_id
    )
    row = (await get().execute(statement)).mappings().one_or_none()
    return _to_invitation(row) if row is not None else None


async def update_invitation_state(*, invitation_id: UUID, state: InvitationState) -> Invitation:
    statement = (
        update(santa_game_invitations)
        .where(santa_game_invitations.c.id == invitation_id)
        .values(state=state.value)
        .returning(*santa_game_invitations.c)
    )
    row = (await get().execute(statement)).mappings().one()
    return _to_invitation(row)


def _to_invitation(row: RowMapping) -> Invitation:
    return Invitation(id=row["id"], game_id=row["game_id"], state=InvitationState(row["state"]))
