from datetime import datetime
from typing import Annotated

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field


def _reject_surrounding_whitespace(login: str) -> str:
    if login != login.strip():
        raise ValueError("login must not contain surrounding whitespace")

    return login


def _strip_display_name(value: object) -> object:
    return value.strip() if isinstance(value, str) else value


UserLogin = Annotated[
    str, Field(strict=True, min_length=1, max_length=255), AfterValidator(_reject_surrounding_whitespace)
]
DisplayName = Annotated[
    str, BeforeValidator(_strip_display_name), Field(strict=True, min_length=1, max_length=100, pattern=r"^[^\x00]*$")
]


class UserRegistrationRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    login: UserLogin


class UserProfileUpdateRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    display_name: DisplayName | None


class UserResponse(BaseModel):
    model_config = ConfigDict(frozen=True, from_attributes=True)

    id: int
    login: str
    created_at: datetime
    updated_at: datetime
    display_name: str | None
