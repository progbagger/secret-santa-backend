from datetime import datetime
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field


def _reject_surrounding_whitespace(login: str) -> str:
    if login != login.strip():
        raise ValueError("login must not contain surrounding whitespace")

    return login


UserLogin = Annotated[
    str, Field(strict=True, min_length=1, max_length=255), AfterValidator(_reject_surrounding_whitespace)
]


class UserRegistrationRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    login: UserLogin


class UserResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: int
    login: str
    created_at: datetime
    updated_at: datetime
