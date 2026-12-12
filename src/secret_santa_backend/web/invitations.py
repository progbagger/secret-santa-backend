from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Path, Response, status

from secret_santa_backend.entities.invitation import InvitationState
from secret_santa_backend.services import invitations
from secret_santa_backend.web.entities.games import GameConflictResponse, GameNotFoundResponse
from secret_santa_backend.web.entities.invitations import (
    InvitationCardResponse,
    InvitationCreateRequest,
    InvitationResponse,
)

UserId = Annotated[int, Path(gt=0, le=2**63 - 1)]


def create_invitation_router() -> APIRouter:
    router = APIRouter(
        prefix="/api/v1/users",
        responses={status.HTTP_404_NOT_FOUND: {"model": GameNotFoundResponse}},
    )
    organizer_path = "/{organizer_user_id}/games/{game_id}/invitations"
    recipient_path = "/{user_id}/invitations"
    conflict = {"model": GameConflictResponse, "description": "Состояние игры или приглашения не допускает операцию"}

    @router.post(
        organizer_path,
        operation_id="create_game_invitation",
        status_code=status.HTTP_201_CREATED,
        response_model=InvitationResponse,
        responses={
            status.HTTP_200_OK: {"model": InvitationResponse, "description": "Приглашение уже ожидает ответа"},
            status.HTTP_409_CONFLICT: conflict,
        },
    )
    async def create_invitation(
        *, organizer_user_id: UserId, game_id: UUID, payload: InvitationCreateRequest, response: Response
    ) -> InvitationResponse:
        """Пригласить получателя по логину, в том числе до его регистрации.

        Если такое приглашение уже ожидает ответа, вернуть его с кодом 200.
        Для нового приглашения требуется открытая регистрация игры.
        """
        invitation, created = await invitations.create_invitation(
            organizer_user_id=organizer_user_id, game_id=game_id, login=payload.login
        )
        if not created:
            response.status_code = status.HTTP_200_OK

        return InvitationResponse.model_validate(invitation)

    @router.post(
        organizer_path + "/{invitation_id}/revoke",
        operation_id="revoke_game_invitation",
        response_model=InvitationResponse,
        responses={status.HTTP_409_CONFLICT: conflict},
    )
    async def revoke_invitation(*, organizer_user_id: UserId, game_id: UUID, invitation_id: UUID) -> InvitationResponse:
        """Отозвать ожидающее приглашение своей игры и вернуть сохранённое состояние при повторе."""
        invitation = await invitations.revoke_invitation(
            organizer_user_id=organizer_user_id, game_id=game_id, invitation_id=invitation_id
        )
        return InvitationResponse.model_validate(invitation)

    @router.get(
        recipient_path,
        operation_id="list_user_invitations",
        response_model=list[InvitationCardResponse],
    )
    async def list_invitations(*, user_id: UserId) -> list[InvitationCardResponse]:
        """Показать ожидающие приглашения действующего пользователя в игры с открытым набором."""
        cards = await invitations.list_invitations(user_id)
        return [InvitationCardResponse.model_validate(card) for card in cards]

    @router.post(
        recipient_path + "/{invitation_id}/accept",
        operation_id="accept_game_invitation",
        response_model=InvitationResponse,
        responses={status.HTTP_409_CONFLICT: conflict},
    )
    async def accept_invitation(*, user_id: UserId, invitation_id: UUID) -> InvitationResponse:
        """Принять адресованное пользователю приглашение и вступить в игру с открытым набором.

        Повтор принятия возвращает сохранённый результат.
        """
        invitation = await invitations.respond_to_invitation(
            user_id=user_id, invitation_id=invitation_id, target=InvitationState.ACCEPTED
        )
        return InvitationResponse.model_validate(invitation)

    @router.post(
        recipient_path + "/{invitation_id}/decline",
        operation_id="decline_game_invitation",
        response_model=InvitationResponse,
        responses={status.HTTP_409_CONFLICT: conflict},
    )
    async def decline_invitation(*, user_id: UserId, invitation_id: UUID) -> InvitationResponse:
        """Отклонить адресованное пользователю приглашение и вернуть сохранённый ответ при повторе."""
        invitation = await invitations.respond_to_invitation(
            user_id=user_id, invitation_id=invitation_id, target=InvitationState.DECLINED
        )
        return InvitationResponse.model_validate(invitation)

    return router
