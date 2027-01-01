from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from random import SystemRandom
from typing import Annotated, Any, TypedDict

import aiohttp
from fastapi import Depends, FastAPI, Path, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError

from secret_santa_backend.config import Settings
from secret_santa_backend.repositories.postgres import PostgresDatabase, get_database, use_database
from secret_santa_backend.services import register_user as register_user_service
from secret_santa_backend.services.draw import (
    DrawFailedError,
    DrawNotCompletedError,
    DrawResultNotFoundError,
    DrawResultReadError,
    NotEnoughParticipantsError,
)
from secret_santa_backend.services.games import (
    GameNotFoundError,
    GameParticipationNotFoundError,
    GameStateConflictError,
    InvalidGameScheduleError,
    ParticipantUserNotFoundError,
)
from secret_santa_backend.services.invitations import InvitationNotFoundError, InvitationStateConflictError
from secret_santa_backend.services.users import UserNotFoundError, update_user_profile
from secret_santa_backend.web.auth import BearerMiddleware, is_api_path
from secret_santa_backend.web.entities import HealthResponse, UserRegistrationRequest, UserResponse
from secret_santa_backend.web.entities.users import UserProfileUpdateRequest
from secret_santa_backend.web.games import create_draw_result_router, create_game_router, create_participation_router
from secret_santa_backend.web.invitations import create_invitation_router


class AppState(TypedDict):
    database: PostgresDatabase
    token_client: aiohttp.ClientSession


class BackendAPI(FastAPI):
    def openapi(self) -> dict[str, Any]:
        if self.openapi_schema is not None:
            return self.openapi_schema

        schema = super().openapi()
        schemes = schema.setdefault("components", {}).setdefault("securitySchemes", {})
        schemes["ServiceBearer"] = {"type": "http", "scheme": "bearer"}
        for path, path_item in schema["paths"].items():
            if not is_api_path(path):
                continue
            for operation in path_item.values():
                if isinstance(operation, dict) and "responses" in operation:
                    operation["security"] = [{"ServiceBearer": []}]
                    operation["responses"]["401"] = {"description": "Invalid or missing bearer token"}
                    operation["responses"]["503"] = {"description": "Token verification unavailable"}

        return schema


def create_app(*, draw_randbelow: Callable[[int], int] | None = None) -> FastAPI:
    settings = Settings.from_environment()
    if draw_randbelow is None:
        draw_randbelow = SystemRandom().randrange

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[AppState]:
        database = PostgresDatabase(settings.database_url)
        try:
            async with aiohttp.ClientSession(
                base_url=settings.issuer_url,
                headers={"Authorization": aiohttp.encode_basic_auth("backend", settings.backend_secret)},
                timeout=aiohttp.ClientTimeout(total=2),
            ) as token_client:
                yield {"database": database, "token_client": token_client}
        finally:
            await database.close()

    async def bind_database(request: Request) -> AsyncIterator[None]:
        # Lifespan state is copied to requests; its ContextVars are not inherited by HTTP tasks.
        database: PostgresDatabase = request.state.database
        with use_database(database):
            yield

    app = BackendAPI(
        title="Secret Santa Backend",
        version="0.1.0",
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
        lifespan=lifespan,
        dependencies=[Depends(bind_database)],
    )
    app.add_middleware(BearerMiddleware)
    app.include_router(create_game_router(draw_randbelow=draw_randbelow))
    app.include_router(create_participation_router())
    app.include_router(create_draw_result_router())
    app.include_router(create_invitation_router())

    @app.exception_handler(GameNotFoundError)
    async def game_not_found(_: Request, __: GameNotFoundError) -> JSONResponse:
        return JSONResponse(status_code=status.HTTP_404_NOT_FOUND, content={"detail": "Game or organizer not found"})

    @app.exception_handler(GameStateConflictError)
    async def game_state_conflict(_: Request, __: GameStateConflictError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"detail": "Game state does not allow this operation"},
        )

    @app.exception_handler(NotEnoughParticipantsError)
    async def not_enough_participants(_: Request, __: NotEnoughParticipantsError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT, content={"detail": "At least two participants are required"}
        )

    @app.exception_handler(DrawFailedError)
    async def draw_failed(_: Request, __: DrawFailedError) -> JSONResponse:
        return JSONResponse(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, content={"detail": "Game draw failed"})

    @app.exception_handler(DrawResultNotFoundError)
    @app.exception_handler(GameParticipationNotFoundError)
    async def game_or_participant_not_found(
        _: Request, __: DrawResultNotFoundError | GameParticipationNotFoundError
    ) -> JSONResponse:
        return JSONResponse(status_code=status.HTTP_404_NOT_FOUND, content={"detail": "Game or participant not found"})

    @app.exception_handler(DrawNotCompletedError)
    async def draw_not_completed(_: Request, error: DrawNotCompletedError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"detail": "Game draw has not been completed", "state": error.state},
        )

    @app.exception_handler(DrawResultReadError)
    async def draw_result_read_failed(_: Request, __: DrawResultReadError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, content={"detail": "Game draw result could not be read"}
        )

    @app.exception_handler(InvitationNotFoundError)
    async def invitation_not_found(_: Request, __: InvitationNotFoundError) -> JSONResponse:
        return JSONResponse(status_code=status.HTTP_404_NOT_FOUND, content={"detail": "Invitation or user not found"})

    @app.exception_handler(InvitationStateConflictError)
    async def invitation_state_conflict(_: Request, __: InvitationStateConflictError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"detail": "Invitation state does not allow this operation"},
        )

    @app.exception_handler(UserNotFoundError)
    @app.exception_handler(ParticipantUserNotFoundError)
    async def user_not_found(_: Request, __: UserNotFoundError | ParticipantUserNotFoundError) -> JSONResponse:
        return JSONResponse(status_code=status.HTTP_404_NOT_FOUND, content={"detail": "User not found"})

    @app.exception_handler(InvalidGameScheduleError)
    async def invalid_game_schedule(_: Request, __: InvalidGameScheduleError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={
                "detail": [{"type": "value_error", "loc": ["body"], "msg": "ends_at must be later than starts_at"}],
            },
        )

    @app.get("/health/live", operation_id="get_liveness", response_model=HealthResponse)
    async def get_liveness() -> HealthResponse:
        """Проверить, что процесс backend запущен, без запроса к PostgreSQL."""
        return HealthResponse(status="ok")

    @app.get(
        "/health/ready",
        operation_id="get_readiness",
        response_model=HealthResponse,
        responses={status.HTTP_503_SERVICE_UNAVAILABLE: {"model": HealthResponse}},
    )
    async def get_readiness(request: Request) -> HealthResponse | JSONResponse:
        """Проверить доступность PostgreSQL и сервиса выдачи токенов."""
        try:
            ready = await get_database().is_ready()
            if ready:
                token_client: aiohttp.ClientSession = request.state.token_client
                async with token_client.get("/health/ready", allow_redirects=False) as response:
                    ready = response.status == status.HTTP_200_OK
        except SQLAlchemyError, aiohttp.ClientError, TimeoutError:
            ready = False

        if not ready:
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content=HealthResponse(status="unavailable").model_dump(),
            )

        return HealthResponse(status="ok")

    @app.post(
        "/api/v1/users",
        operation_id="register_user",
        response_model=UserResponse,
        status_code=status.HTTP_201_CREATED,
        responses={status.HTTP_200_OK: {"model": UserResponse}},
    )
    async def register_user(*, payload: UserRegistrationRequest, response: Response) -> UserResponse:
        """Зарегистрировать пользователя по логину: 201 при создании, 200 при повторном запросе."""
        result = await register_user_service(payload.login)
        if not result.created:
            response.status_code = status.HTTP_200_OK

        return UserResponse.model_validate(result.user)

    @app.patch(
        "/api/v1/users/{user_id}",
        operation_id="update_user_profile",
        response_model=UserResponse,
        responses={status.HTTP_404_NOT_FOUND: {"description": "User not found"}},
    )
    async def patch_user_profile(
        user_id: Annotated[int, Path(gt=0, le=2**63 - 1)],
        payload: UserProfileUpdateRequest,
    ) -> UserResponse:
        """Изменить или очистить отображаемое имя пользователя."""
        user = await update_user_profile(user_id=user_id, display_name=payload.display_name)
        return UserResponse.model_validate(user)

    return app
