from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID


class InvitationState(StrEnum):
    PENDING = "pending"
    ACCEPTED = "accepted"
    DECLINED = "declined"
    REVOKED = "revoked"


@dataclass(frozen=True, slots=True)
class Invitation:
    id: UUID
    game_id: UUID
    state: InvitationState


@dataclass(frozen=True, slots=True)
class InvitationCard:
    id: UUID
    game_id: UUID
    game_name: str
