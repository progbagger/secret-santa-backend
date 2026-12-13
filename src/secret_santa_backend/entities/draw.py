from dataclasses import dataclass
from typing import Literal

from secret_santa_backend.entities.game import GameState

type UndrawnGameState = Literal[GameState.REGISTRATION_OPEN, GameState.REGISTRATION_CLOSED]


@dataclass(frozen=True, slots=True, kw_only=True)
class DrawRecipient:
    recipient_user_id: int
    recipient_login: str
