from uuid import UUID

from pydantic import BaseModel, ConfigDict

from secret_santa_backend.entities.invitation import InvitationState
from secret_santa_backend.web.entities.users import UserLogin


class InvitationCreateRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    login: UserLogin


class InvitationResponse(BaseModel):
    model_config = ConfigDict(frozen=True, from_attributes=True)

    id: UUID
    game_id: UUID
    state: InvitationState


class InvitationCardResponse(BaseModel):
    model_config = ConfigDict(frozen=True, from_attributes=True)

    id: UUID
    game_id: UUID
    game_name: str
