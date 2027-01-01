from collections.abc import Callable
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Path, Response, status

from secret_santa_backend.entities.game import GameUpdate
from secret_santa_backend.services import draw, games
from secret_santa_backend.web.entities.games import (
    DrawNotCompletedResponse,
    DrawResultResponse,
    GameConflictResponse,
    GameCreateRequest,
    GameNotFoundResponse,
    GameParticipantResponse,
    GameResponse,
    GameUpdateRequest,
    ParticipationCardResponse,
)

OrganizerId = Annotated[int, Path(gt=0, le=2**63 - 1)]
ParticipantId = Annotated[int, Path(gt=0, le=2**63 - 1)]


def create_game_router(*, draw_randbelow: Callable[[int], int]) -> APIRouter:
    router = APIRouter(
        prefix="/api/v1/users/{organizer_user_id}/games",
        responses={status.HTTP_404_NOT_FOUND: {"model": GameNotFoundResponse}},
    )
    conflict_response = {
        "model": GameConflictResponse,
        "description": "Состояние игры не допускает операцию",
    }

    @router.post("", operation_id="create_game", status_code=status.HTTP_201_CREATED, response_model=GameResponse)
    async def create_game(*, organizer_user_id: OrganizerId, payload: GameCreateRequest) -> GameResponse:
        """Создать игру зарегистрированного организатора.

        Пробелы по краям имени удаляются. Неизвестный организатор получает 404.
        Сроки необязательны. Если заданы оба, окончание должно быть позже начала.
        Контекст организатора задаёт доверенный клиент внутреннего API.
        """
        game = await games.create_game(
            organizer_user_id=organizer_user_id,
            name=payload.name,
            description=payload.description,
            starts_at=payload.starts_at,
            ends_at=payload.ends_at,
        )
        return GameResponse.model_validate(game)

    @router.get("", operation_id="list_games", response_model=list[GameResponse])
    async def list_games(*, organizer_user_id: OrganizerId) -> list[GameResponse]:
        """Получить игры организатора в порядке даты создания и UUID.

        Неизвестный организатор получает 404.
        """
        return [GameResponse.model_validate(game) for game in await games.list_games(organizer_user_id)]

    @router.get("/{game_id}", operation_id="get_game", response_model=GameResponse)
    async def get_game(*, organizer_user_id: OrganizerId, game_id: UUID) -> GameResponse:
        """Получить игру в контексте её организатора.

        Отсутствующая и чужая игра возвращают одинаковый ответ 404.
        """
        game = await games.get_game(organizer_user_id=organizer_user_id, game_id=game_id)
        return GameResponse.model_validate(game)

    @router.patch("/{game_id}", operation_id="update_game", response_model=GameResponse)
    async def update_game(*, organizer_user_id: OrganizerId, game_id: UUID, payload: GameUpdateRequest) -> GameResponse:
        """Изменить переданные имя, описание или сроки игры.

        null очищает описание или соответствующий срок. Пустое тело, неизвестные поля
        и итоговое окончание в момент начала или ранее дают 422.
        Повтор тех же значений сохраняет updated_at. Владелец игры неизменяем.
        Отсутствующая и чужая игра возвращают одинаковый ответ 404.
        """
        changes = GameUpdate(
            name=payload.name,
            description=payload.description,
            starts_at=payload.starts_at,
            ends_at=payload.ends_at,
            provided_fields=frozenset(payload.model_fields_set),
        )
        game = await games.update_game(organizer_user_id=organizer_user_id, game_id=game_id, changes=changes)
        return GameResponse.model_validate(game)

    @router.post(
        "/{game_id}/registration/close",
        operation_id="close_game_registration",
        response_model=GameResponse,
        responses={status.HTTP_409_CONFLICT: conflict_response},
    )
    async def close_registration(*, organizer_user_id: OrganizerId, game_id: UUID) -> GameResponse:
        """Закрыть регистрацию игры и зафиксировать состав.

        Повторное закрытие сохраняет updated_at. После жеребьёвки операция возвращает 409.
        """
        game = await games.set_registration_open(
            organizer_user_id=organizer_user_id, game_id=game_id, registration_open=False
        )
        return GameResponse.model_validate(game)

    @router.post(
        "/{game_id}/registration/reopen",
        operation_id="reopen_game_registration",
        response_model=GameResponse,
        responses={status.HTTP_409_CONFLICT: conflict_response},
    )
    async def reopen_registration(*, organizer_user_id: OrganizerId, game_id: UUID) -> GameResponse:
        """Повторно открыть регистрацию игры до жеребьёвки.

        Если регистрация уже открыта, updated_at сохраняется. После жеребьёвки операция возвращает 409.
        """
        game = await games.set_registration_open(
            organizer_user_id=organizer_user_id, game_id=game_id, registration_open=True
        )
        return GameResponse.model_validate(game)

    @router.post(
        "/{game_id}/draw",
        operation_id="draw_game",
        response_model=GameResponse,
        responses={
            status.HTTP_409_CONFLICT: {
                "model": GameConflictResponse,
                "description": "Набор открыт или в игре меньше двух участников",
            },
            status.HTTP_500_INTERNAL_SERVER_ERROR: {"description": "Не удалось провести жеребьёвку"},
        },
    )
    async def draw_game(*, organizer_user_id: OrganizerId, game_id: UUID) -> GameResponse:
        """Провести жеребьёвку в своей игре с закрытым набором и минимум двумя участниками.

        Возвращает игру в состоянии drawn. Повторный запуск возвращает текущее состояние игры.
        """
        game = await draw.draw_game(organizer_user_id=organizer_user_id, game_id=game_id, randbelow=draw_randbelow)
        return GameResponse.model_validate(game)

    @router.delete(
        "/{game_id}",
        operation_id="delete_game",
        status_code=status.HTTP_204_NO_CONTENT,
        responses={status.HTTP_409_CONFLICT: conflict_response},
    )
    async def delete_game(*, organizer_user_id: OrganizerId, game_id: UUID) -> Response:
        """Удалить игру организатора и вернуть 204 без тела ответа.

        Игра удаляется вместе с составом.
        Чужая, отсутствующая или уже удалённая игра возвращает 404.
        После жеребьёвки операция возвращает 409.
        """
        await games.delete_game(organizer_user_id=organizer_user_id, game_id=game_id)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.get(
        "/{game_id}/participants", operation_id="list_game_participants", response_model=list[GameParticipantResponse]
    )
    async def list_participants(*, organizer_user_id: OrganizerId, game_id: UUID) -> list[GameParticipantResponse]:
        """Получить состав игры по возрастанию внутреннего ID пользователя."""
        user_ids = await games.list_participants(organizer_user_id=organizer_user_id, game_id=game_id)
        return [GameParticipantResponse(user_id=user_id) for user_id in user_ids]

    @router.put(
        "/{game_id}/participants/{user_id}",
        operation_id="add_game_participant",
        status_code=status.HTTP_204_NO_CONTENT,
        responses={status.HTTP_409_CONFLICT: conflict_response},
    )
    async def add_participant(*, organizer_user_id: OrganizerId, game_id: UUID, user_id: ParticipantId) -> Response:
        """Добавить зарегистрированного пользователя в состав игры при открытом наборе.

        Повторное добавление возвращает 204. Неизвестный пользователь получает 404.
        Когда регистрация закрыта, операция возвращает 409.
        """
        await games.add_participant(organizer_user_id=organizer_user_id, game_id=game_id, user_id=user_id)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.delete(
        "/{game_id}/participants/{user_id}",
        operation_id="remove_game_participant",
        status_code=status.HTTP_204_NO_CONTENT,
        responses={status.HTTP_409_CONFLICT: conflict_response},
    )
    async def remove_participant(*, organizer_user_id: OrganizerId, game_id: UUID, user_id: ParticipantId) -> Response:
        """Исключить пользователя из состава игры при открытом наборе.

        Если участник уже отсутствует, вернуть 204. Когда регистрация закрыта, вернуть 409.
        """
        await games.remove_participant(organizer_user_id=organizer_user_id, game_id=game_id, user_id=user_id)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    return router


def create_participation_router() -> APIRouter:
    router = APIRouter(prefix="/api/v1/users/{user_id}")

    @router.get(
        "/participations",
        operation_id="list_user_participations",
        response_model=list[ParticipationCardResponse],
        responses={
            status.HTTP_404_NOT_FOUND: {"model": GameNotFoundResponse, "description": "Пользователь не найден"},
        },
    )
    async def list_user_participations(*, user_id: ParticipantId) -> list[ParticipationCardResponse]:
        """Показать игры, в которых действующий пользователь состоит сейчас.

        Доверенный клиент определяет внутренний ID пользователя. Карточки идут
        от новых игр к старым, при равных датах создания — по возрастанию UUID.
        """
        cards = await games.list_user_participations(user_id)
        return [ParticipationCardResponse.model_validate(card) for card in cards]

    @router.delete(
        "/participations/{game_id}",
        operation_id="leave_game_participation",
        status_code=status.HTTP_204_NO_CONTENT,
        responses={
            status.HTTP_404_NOT_FOUND: {
                "model": GameNotFoundResponse,
                "description": "Игра отсутствует или пользователь не состоит в ней",
            },
            status.HTTP_409_CONFLICT: {
                "model": GameConflictResponse,
                "description": "Жеребьёвка уже проведена",
            },
        },
    )
    async def leave_game_participation(*, user_id: ParticipantId, game_id: UUID) -> Response:
        """Выйти из состава игры до жеребьёвки при открытом или закрытом наборе.

        Доверенный клиент определяет user_id по аутентифицированному событию своей платформы.
        Выход меняет только членство; игра, роль организатора и история приглашений сохраняются.
        """
        await games.leave_participation(user_id=user_id, game_id=game_id)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    return router


def create_draw_result_router() -> APIRouter:
    router = APIRouter(prefix="/api/v1/users/{user_id}/games/{game_id}")

    @router.get(
        "/draw-result",
        operation_id="get_game_draw_result",
        response_model=DrawResultResponse,
        responses={
            status.HTTP_200_OK: {
                "headers": {"Cache-Control": {"schema": {"type": "string", "const": "no-store"}}},
            },
            status.HTTP_404_NOT_FOUND: {
                "model": GameNotFoundResponse,
                "description": "Игра отсутствует или пользователь не состоит в ней",
            },
            status.HTTP_409_CONFLICT: {
                "model": DrawNotCompletedResponse,
                "description": "Жеребьёвка ещё не проведена. Ответ содержит текущее состояние игры.",
            },
            status.HTTP_500_INTERNAL_SERVER_ERROR: {
                "model": GameConflictResponse,
                "description": "Не удалось прочитать результат жеребьёвки",
            },
        },
    )
    async def get_draw_result(*, user_id: ParticipantId, game_id: UUID, response: Response) -> DrawResultResponse:
        """Получить получателя подарка действующего участника для показа в личном канале.

        Доверенный клиент определяет user_id по аутентифицированному событию своей платформы.
        Членство обязательно для всех пользователей, включая организатора.
        """
        recipient = await draw.get_draw_result(game_id=game_id, user_id=user_id)
        response.headers["Cache-Control"] = "no-store"
        return DrawResultResponse.model_validate(recipient)

    return router
