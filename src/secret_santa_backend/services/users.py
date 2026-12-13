from secret_santa_backend.entities import RegistrationResult, User
from secret_santa_backend.repositories.postgres import transaction
from secret_santa_backend.repositories.postgres.users import get_user_for_update, update_display_name
from secret_santa_backend.repositories.postgres.users import register_user as persist_user


class UserNotFoundError(LookupError):
    pass


async def register_user(login: str) -> RegistrationResult:
    async with transaction():
        return await persist_user(login)


async def update_user_profile(*, user_id: int, display_name: str | None) -> User:
    async with transaction():
        user = await get_user_for_update(user_id)
        if user is None:
            raise UserNotFoundError
        if user.display_name == display_name:
            return user

        return await update_display_name(user_id=user_id, display_name=display_name)
