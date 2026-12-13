from sqlalchemy import RowMapping, func, select, update
from sqlalchemy.dialects.postgresql import insert

from secret_santa_backend.entities import RegistrationResult, User
from secret_santa_backend.repositories.postgres.database import get
from secret_santa_backend.repositories.postgres.schema import users


async def lock_user(user_id: int) -> bool:
    statement = select(users.c.id).where(users.c.id == user_id).with_for_update(read=True, key_share=True)
    return (await get().execute(statement)).scalar_one_or_none() is not None


async def register_user(login: str) -> RegistrationResult:
    session = get()
    statement = (
        insert(users).values(login=login).on_conflict_do_nothing(index_elements=[users.c.login]).returning(*users.c)
    )
    row = (await session.execute(statement)).mappings().one_or_none()
    created = row is not None

    if row is None:
        row = (await session.execute(select(users).where(users.c.login == login))).mappings().one()

    return RegistrationResult(user=_to_user(row), created=created)


async def get_user_for_update(user_id: int) -> User | None:
    statement = select(users).where(users.c.id == user_id).with_for_update(key_share=True)
    row = (await get().execute(statement)).mappings().one_or_none()
    return _to_user(row) if row is not None else None


async def update_display_name(*, user_id: int, display_name: str | None) -> User:
    statement = (
        update(users)
        .where(users.c.id == user_id)
        .values(display_name=display_name, updated_at=func.clock_timestamp())
        .returning(*users.c)
    )
    row = (await get().execute(statement)).mappings().one()
    return _to_user(row)


def _to_user(row: RowMapping) -> User:
    return User(
        id=row["id"],
        login=row["login"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        display_name=row["display_name"],
    )
