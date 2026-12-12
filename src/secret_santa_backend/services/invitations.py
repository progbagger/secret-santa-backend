from typing import Literal
from uuid import UUID

from secret_santa_backend.entities.game import GameState
from secret_santa_backend.entities.invitation import Invitation, InvitationCard, InvitationState
from secret_santa_backend.repositories.postgres import games, invitations, transaction
from secret_santa_backend.services.games import GameStateConflictError, lock_owned_game


class InvitationNotFoundError(Exception):
    """The invitation or recipient is unavailable in the supplied context."""


class InvitationStateConflictError(Exception):
    """The invitation already has a different terminal state."""


async def create_invitation(*, organizer_user_id: int, game_id: UUID, login: str) -> tuple[Invitation, bool]:
    async with transaction():
        game = await lock_owned_game(organizer_user_id=organizer_user_id, game_id=game_id)
        existing = await invitations.find_pending_invitation(game_id=game.id, login=login)
        if existing is not None:
            return existing, False
        if game.state != GameState.REGISTRATION_OPEN:
            raise GameStateConflictError

        return await invitations.create_invitation(game_id=game.id, login=login), True


async def list_invitations(user_id: int) -> list[InvitationCard]:
    async with transaction():
        cards = await invitations.list_pending_invitations(user_id)
        if cards is None:
            raise InvitationNotFoundError

        return cards


async def revoke_invitation(*, organizer_user_id: int, game_id: UUID, invitation_id: UUID) -> Invitation:
    async with transaction():
        await lock_owned_game(organizer_user_id=organizer_user_id, game_id=game_id)
        invitation = await _require_invitation(game_id=game_id, invitation_id=invitation_id)
        if not _needs_transition(invitation=invitation, target=InvitationState.REVOKED):
            return invitation

        return await invitations.update_invitation_state(invitation_id=invitation.id, state=InvitationState.REVOKED)


async def respond_to_invitation(
    *,
    user_id: int,
    invitation_id: UUID,
    target: Literal[InvitationState.ACCEPTED, InvitationState.DECLINED],
) -> Invitation:
    async with transaction():
        game = await invitations.lock_recipient_game(user_id=user_id, invitation_id=invitation_id)
        if game is None:
            raise InvitationNotFoundError

        game_id, game_state = game
        # A concurrent action may have changed the invitation while this transaction waited for the game row.
        invitation = await _require_invitation(game_id=game_id, invitation_id=invitation_id)
        if not _needs_transition(invitation=invitation, target=target):
            return invitation

        if target == InvitationState.ACCEPTED:
            if game_state != GameState.REGISTRATION_OPEN:
                raise GameStateConflictError
            await games.add_participant(game_id=game_id, user_id=user_id)

        return await invitations.update_invitation_state(invitation_id=invitation.id, state=target)


async def _require_invitation(*, game_id: UUID, invitation_id: UUID) -> Invitation:
    invitation = await invitations.get_invitation(game_id=game_id, invitation_id=invitation_id)
    if invitation is None:
        raise InvitationNotFoundError

    return invitation


def _needs_transition(*, invitation: Invitation, target: InvitationState) -> bool:
    if invitation.state == target:
        return False
    if invitation.state != InvitationState.PENDING:
        raise InvitationStateConflictError

    return True
