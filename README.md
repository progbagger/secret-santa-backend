# secret-santa-backend

Backend для сервиса «Тайный Санта». Он хранит пользователей, игры и результаты жеребьёвок, выполняет бизнес-сценарии и предоставляет версионированный HTTP API.

## Ответственность backend

Backend должен:

- идемпотентно регистрировать пользователей по уникальному логину и хранить изменяемые данные профиля отдельно от идентичности;
- управлять играми, приглашениями, участниками, правилами и сроками;
- явно проверять допустимость переходов состояния игры;
- перед жеребьёвкой проверять существование полного допустимого назначения;
- атомарно сохранять результаты жеребьёвки в PostgreSQL;
- возвращать клиенту только те данные, которые нужны для конкретного публичного или приватного сценария;
- предоставлять стабильный версионированный HTTP-контракт и OpenAPI-схему.

Логин — непрозрачная для backend строка: клиент сам определяет её источник и формат. Доступ к HTTP API требует сервисной аутентификации. Пользовательская аутентификация — отдельная задача.

## Архитектура и технологии

Целевой стек backend:

- Python 3.14 и полностью асинхронный I/O;
- FastAPI для HTTP API;
- PostgreSQL, SQLAlchemy asyncio и asyncpg для долговременного состояния;
- Alembic для последовательных миграций схемы;
- Redis только для короткоживущих блокировок, дедупликации или координации, если конкретный сценарий этого потребует;
- `uv` для зависимостей и запуска команд;
- Ruff, mypy, pytest и pre-commit для локальных проверок и CI.

Код добавляется по мере появления функциональности, без пустых архитектурных слоёв. Целевая структура:

- `src/secret_santa_backend/web/` — FastAPI app и маршруты;
- `src/secret_santa_backend/web/entities/` — модели HTTP-запросов и ответов;
- `src/secret_santa_backend/services/` — бизнес-правила, orchestration и границы транзакций;
- `src/secret_santa_backend/repositories/postgres/` — атомарные операции с PostgreSQL и преобразование строк во внутренние модели;
- `src/secret_santa_backend/entities/` — внутренние модели и value objects;
- `alembic/` — миграции PostgreSQL;
- `tests/functional/` — проверка запущенного приложения и реальной PostgreSQL через внешние протоколы;
- `tests/units/` — простая детерминированная логика без тяжёлых моков.

Репозитории не делают скрытых `commit` или `rollback`. Сервисный слой задаёт транзакцию вокруг полного изменения бизнес-состояния. PostgreSQL остаётся источником истины для пользователей, игр, участников, правил и результатов жеребьёвки.

Lifespan приложения создаёт единственный экземпляр БД и закрывает его при завершении. Общая async-зависимость FastAPI привязывает БД к контексту запроса; сервисы используют `transaction()` из PostgreSQL-репозитория без передачи соединения через аргументы. Контекст сбрасывается после запроса, в том числе при ошибке или отмене.

## HTTP API

HTTP-контракт backend размещается под префиксом `/api/v1`. HTTP-модели не выдают наружу SQLAlchemy entities, а операции получают стабильные `operationId` в OpenAPI.

### Сервисная аутентификация

Все маршруты `/api/v1` требуют заголовок `Authorization: Bearer <access_token>`. Токен подтверждает доступ клиентского сервиса. Клиент определяет, какой пользователь запросил действие. Бэкенд проверяет принадлежность ресурсов указанному организатору.

Отдельный сервис `token-issuer` выдаёт короткоживущие токены:

1. Клиент отправляет `POST /token` с HTTP Basic (пользователь `bot`, пароль из `TOKEN_BOT_CLIENT_SECRET`) и телом `grant_type=client_credentials` в формате `application/x-www-form-urlencoded`.
2. Успешный ответ содержит `access_token`, `token_type: Bearer` и `expires_in` в секундах. Сохраните токен в памяти клиента и передавайте его только в заголовке `Authorization` запросов к бэкенду. В Swagger UI можно ввести токен через **Authorize**.
3. До истечения срока клиент повторяет запрос на `/token` с теми же реквизитами. При одновременных запросах используйте одно обновление на процесс клиента. Старый токен действует до своего срока, поэтому запросы с ним могут завершиться во время обновления.
4. Если бэкенд вернул `401` с `WWW-Authenticate: Bearer`, получите новый токен и повторите исходный запрос один раз. Middleware отклоняет такой запрос до вызова обработчика. При `503` сервис проверки недоступен. Запрос также завершается до обработчика.

Бэкенд проверяет токены через `POST /introspect` с отдельными реквизитами `backend` и `TOKEN_BACKEND_CLIENT_SECRET`. Сервис выдачи хранит хеши токенов в памяти одного процесса. После его перезапуска прежние токены отклоняются, а клиент может запросить новый. Держите сервисные секреты в конфигурации развёртывания. При передаче между хостами используйте HTTPS с проверкой сертификата.

### Регистрация пользователя

`POST /api/v1/users` принимает уникальный непустой логин длиной до 255 символов:

```json
{
  "login": "123456789"
}
```

При первой регистрации backend возвращает `201 Created`. Повторный или конкурентный запрос с тем же логином возвращает `200 OK` и того же пользователя, поэтому retry не создаёт дубликат. Некорректное тело запроса возвращает `422 Unprocessable Entity`.

Пример ответа:

```json
{
  "id": 1,
  "login": "123456789",
  "created_at": "2026-10-15T12:00:00Z",
  "updated_at": "2026-10-15T12:00:00Z",
  "display_name": null
}
```

PostgreSQL назначает целочисленный `id`. Поле `login` участвует в уникальности без знания о внешней платформе.

### Редактирование профиля

`PATCH /api/v1/users/{user_id}` с `operationId` `update_user_profile` принимает внутренний `id` пользователя в пути и обязательное поле `display_name` в теле.

```json
{
  "display_name": "Данил"
}
```

Бэкенд обрезает пробельные символы по краям имени. После обрезки имя должно содержать от 1 до 100 символов. Чтобы очистить имя, передайте `{"display_name": null}`.

При успехе бэкенд возвращает `200 OK` и актуальное представление пользователя в том же формате, что и при регистрации. Повтор запроса с тем же нормализованным именем сохраняет `updated_at`. Для неизвестного пользователя ответом будет `404 Not Found`. Если поле отсутствует, значение некорректно или в теле есть другие поля, бэкенд возвращает `422 Unprocessable Entity`.

### Игры организатора

Организатор может создать несколько игр с любыми названиями и независимыми составами. Его внутренний ID передаётся в пути как `organizer_user_id`.

| Метод | Путь | Успешный ответ | operationId |
| --- | --- | --- | --- |
| POST | `/api/v1/users/{organizer_user_id}/games` | `201 Created` | `create_game` |
| GET | `/api/v1/users/{organizer_user_id}/games` | `200 OK` | `list_games` |
| GET | `/api/v1/users/{organizer_user_id}/games/{game_id}` | `200 OK` | `get_game` |
| PATCH | `/api/v1/users/{organizer_user_id}/games/{game_id}` | `200 OK` | `update_game` |
| DELETE | `/api/v1/users/{organizer_user_id}/games/{game_id}` | `204 No Content` | `delete_game` |
| POST | `/api/v1/users/{organizer_user_id}/games/{game_id}/registration/close` | `200 OK` | `close_game_registration` |
| POST | `/api/v1/users/{organizer_user_id}/games/{game_id}/registration/reopen` | `200 OK` | `reopen_game_registration` |
| POST | `/api/v1/users/{organizer_user_id}/games/{game_id}/draw` | `200 OK` | `draw_game` |
| GET | `/api/v1/users/{organizer_user_id}/games/{game_id}/participants` | `200 OK` | `list_game_participants` |
| PUT | `/api/v1/users/{organizer_user_id}/games/{game_id}/participants/{user_id}` | `204 No Content` | `add_game_participant` |
| DELETE | `/api/v1/users/{organizer_user_id}/games/{game_id}/participants/{user_id}` | `204 No Content` | `remove_game_participant` |

Пример тела запроса на создание игры.

```json
{
  "name": "Новый год 2026",
  "description": "Семья и друзья",
  "starts_at": "2026-12-20T12:00:00+07:00",
  "ends_at": "2026-12-31T18:00:00+07:00"
}
```

Игра содержит `id` в формате UUID, `organizer_user_id`, `name`, `description`, `state`, `starts_at`, `ends_at`, `created_at` и `updated_at`. GET коллекции возвращает только игры указанного организатора, отсортированные по дате создания и UUID. У зарегистрированного организатора без игр список пуст.

Имя обрезается по краям и должно содержать от 1 до 120 символов после нормализации. Описание необязательно. Оно допускает `null` и строки длиной до 2000 символов, включая пустую. Пробелы в описании сохраняются.

Каждый срок можно указать строкой даты и времени с часовым поясом, передать как `null` или опустить. API возвращает заданные сроки в UTC. Если заданы оба, `ends_at` должен быть позже `starts_at`. Сроки задают расписание игры. Регистрацией управляет организатор вручную.

PATCH принимает только `name`, `description`, `starts_at` и `ends_at`. Пропущенные поля сохраняют прежние значения. `null` очищает описание или соответствующий срок. Пустое тело, неизвестные поля, `name: null` и невалидные значения дают `422`. При частичном обновлении проверяется итоговая пара сроков. Если она недопустима, все поля сохраняют прежние значения. Повтор тех же значений сохраняет `updated_at`.

Неизвестный организатор, чужая и отсутствующая игра возвращают одинаковый `404` с `{"detail":"Game or organizer not found"}`. Это относится и к операциям со статусом регистрации и составом. DELETE игры удаляет её состав и приглашения. Участники остаются зарегистрированными пользователями, а составы других игр сохраняются.

#### Регистрация и состав

- `registration_open` — начальное состояние. Организатор может добавлять и удалять участников.
- `registration_closed` — состав зафиксирован. Организатор может снова открыть регистрацию.
- `drawn` — состояние игры после жеребьёвки. Операции регистрации и удаление игры возвращают `409 Conflict`.

Операции `registration/close` и `registration/reopen` вызываются без тела запроса и возвращают актуальную игру. Переход обновляет `updated_at`. Повтор команды для уже достигнутого состояния возвращает игру с прежним `updated_at`.

GET состава доступен во всех состояниях и возвращает объекты вида `{"user_id": 1}` по возрастанию внутреннего ID. При открытой регистрации PUT добавляет зарегистрированного пользователя по его внутреннему `user_id`. Организатор может добавить себя. Добавление неизвестного пользователя возвращает `404` с `{"detail":"User not found"}`. Повторный PUT оставляет одну запись. DELETE участника возвращает `204`, в том числе если пользователь уже отсутствует. При закрытом наборе и после жеребьёвки оба запроса изменения состава возвращают `409 Conflict` с `{"detail":"Game state does not allow this operation"}`.

#### Адресные приглашения

| Метод | Путь | Успешный ответ | operationId |
| --- | --- | --- | --- |
| POST | `/api/v1/users/{organizer_user_id}/games/{game_id}/invitations` | `201 Created` или `200 OK` при повторе | `create_game_invitation` |
| POST | `/api/v1/users/{organizer_user_id}/games/{game_id}/invitations/{invitation_id}/revoke` | `200 OK` | `revoke_game_invitation` |
| GET | `/api/v1/users/{user_id}/invitations` | `200 OK` | `list_user_invitations` |
| POST | `/api/v1/users/{user_id}/invitations/{invitation_id}/accept` | `200 OK` | `accept_game_invitation` |
| POST | `/api/v1/users/{user_id}/invitations/{invitation_id}/decline` | `200 OK` | `decline_game_invitation` |

Организатор создаёт приглашение в своей игре с телом `{"login":"platform:123456"}`. У логина тот же формат, что при регистрации пользователя. Сопоставление учитывает регистр. Приглашение можно выдать до регистрации получателя. Оно сразу сохраняется в PostgreSQL, а доставку выполняет клиент. Создание оставляет состав игры без изменений.

Новое приглашение можно создать при открытом наборе. Для каждой пары «игра и логин» хранится не более одного ожидающего приглашения. Повторный запрос возвращает его и код `200`, даже при закрытом наборе. После завершения приглашения организатор может выдать новое при открытой регистрации.

Доверенный клиент определяет действующего пользователя по событию своей платформы и передаёт его внутренний `user_id`. Backend проверяет логин этого пользователя. Список возвращает карточки с полями `id`, `game_id` и `game_name` в порядке создания приглашений. Получатель видит только свои ожидающие приглашения в играх с открытым набором. Закрытие набора скрывает карточки, а повторное открытие снова показывает ожидающие. Приглашения в обычных ответах игры и списка участников скрыты.

Создание, принятие, отказ и отзыв возвращают `id`, `game_id` и `state`. ID приглашения и игры имеют формат UUID. Новое приглашение имеет состояние `pending`. Принятие переводит его в `accepted` и добавляет получателя в состав одной транзакцией. Отказ переводит его в `declined`, отзыв в `revoked`. Отказ и отзыв ожидающего приглашения доступны при закрытом наборе и сохраняют состав. Повтор той же операции возвращает сохранённое состояние.

Попытка сменить итоговый ответ возвращает `409 Conflict`. При закрытом наборе и после жеребьёвки тот же код возвращают первое принятие и создание нового приглашения. Отсутствующие и чужие игры дают одинаковый `404`. Такой же код используется для неизвестного пользователя при чтении списка и для приглашения вне контекста организатора или получателя.

#### Жеребьёвка

Организатор вызывает `POST .../draw` без тела запроса после закрытия набора. Для первого запуска нужны хотя бы два участника. Назначения образуют один цикл, в котором каждый дарит и получает один подарок, а каждый другой участник равновероятен как получатель для конкретного дарителя.

Backend сохраняет все назначения и переводит игру в `drawn` одной транзакцией. Ответ содержит обычное представление игры. Повторный запуск возвращает состояние `drawn` с сохранённым `updated_at` и прежними назначениями. При одновременном запуске и открытии набора операция, получившая блокировку игры первой, определяет её итоговое состояние.

Открытый набор возвращает `409 Conflict` с `{"detail":"Game state does not allow this operation"}`. Если при закрытом наборе участников меньше двух, ответ содержит `{"detail":"At least two participants are required"}` с тем же кодом. Чужая и отсутствующая игра возвращают общий `404`. Сбой сохранения откатывает изменения текущего запуска и возвращает `500` с `{"detail":"Game draw failed"}`.

#### Личный результат жеребьёвки

| Метод | Путь | Успешный ответ | OpenAPI operationId |
|---|---|---|---|
| GET | `/api/v1/users/{user_id}/games/{game_id}/draw-result` | `200 OK` | `get_game_draw_result` |

Доверенный клиент передаёт сервисный Bearer-токен и определяет внутренний `user_id` действующего пользователя по аутентифицированному событию своей платформы. `game_id` — UUID игры. Членство обязательно для всех пользователей, включая организатора.

Ответ содержит только ID и логин получателя подарка действующего участника. Клиент использует непрозрачный логин для сопоставления с внешней идентичностью и показывает результат участнику в личном канале.

```json
{"recipient_user_id":42,"recipient_login":"platform:123456"}
```

Успешный ответ содержит `Cache-Control: no-store`. Повторное чтение возвращает сохранённое назначение. Обычные ответы игры и списка участников содержат только публичные сведения о состоянии и составе.

- `401 Unauthorized` возвращается при отсутствующем или недействительном сервисном токене.
- `404 Not Found` с `{"detail":"Game or participant not found"}` возвращается для неизвестной игры или пользователя вне её состава, включая незарегистрированного пользователя.
- `409 Conflict` с `{"detail":"Game draw has not been completed","state":"registration_open"}` возвращается участнику до жеребьёвки. Поле `state` содержит `registration_open` или `registration_closed`.
- `500 Internal Server Error` с `{"detail":"Game draw result could not be read"}` возвращается при сбое чтения результата.

#### Миграции игр

Миграция `0003` переименовывает таблицу `santa_groups` в `santa_games`. UUID, владельцы, названия, описания, timestamps и зарегистрированные пользователи сохраняются. У перенесённых игр сроки равны `null`, а составы пусты. Клиенты переходят с `/groups` на `/games` и продолжают обращаться к перенесённым записям по тем же UUID. При откате до `0002` восстанавливается прежняя схема групп, а сохранённые сроки и составы удаляются.

Миграция `0004` добавляет состояние и переводит существующие игры в `registration_open`, сохраняя их данные, сроки и составы. Откат до `0003` удаляет сохранённые состояния.

Миграция `0005` добавляет `santa_game_invitations`, сохраняя существующие игры, пользователей и составы. Откат до `0004` удаляет таблицу вместе с приглашениями.

Миграция `0006` добавляет `santa_game_assignments`. Откат до `0005` возможен, пока таблица пуста. При наличии назначений Alembic прерывает откат и сохраняет результаты. Миграции применяются командой `alembic upgrade head` при запуске Compose или ручном обновлении.

### Игры участника

`GET /api/v1/users/{user_id}/participations` с `operationId` `list_user_participations` возвращает данные для раздела «Мои игры» действующего участника. Доверенный клиент передаёт сервисный Bearer-токен и определяет внутренний `user_id` по аутентифицированному событию своей платформы.

Ответ `200 OK` содержит массив карточек с полями `game_id` (UUID), `game_name` и `state`. В список входят игры с актуальным членством пользователя в любом из состояний `registration_open`, `registration_closed` и `drawn`. Организатор видит свою игру в списке участника, если входит в её состав. Принятое приглашение добавляет игру через вступление в состав. После удаления участника карточка исчезает.

Карточки отсортированы от новых игр к старым по времени создания, при равном времени — по возрастанию UUID. Известный пользователь без участий получает `200 OK` с пустым массивом. Для неизвестного пользователя ответом будет `404 Not Found` с `{"detail":"User not found"}`. Отсутствующий или недействительный токен даёт `401`, недоступность проверки токена — `503`.

После жеребьёвки клиент может использовать `game_id` из карточки, чтобы запросить [личный результат](#личный-результат-жеребьёвки).

### Служебные endpoints

- `GET /health/live` — процесс backend запущен;
- `GET /health/ready` — PostgreSQL и сервис выдачи токенов доступны;
- `/docs` — Swagger UI;
- `/redoc` — ReDoc;
- `/openapi.json` — OpenAPI-схема.

Эти служебные маршруты доступны без Bearer-токена.

Пользовательские и игровые данные требуют минимального раскрытия. Имена, username и другие изменяемые поля не используются как идентичность или средство авторизации. Пары жеребьёвки, пожелания и приватные сообщения не попадают в общие ответы и диагностические логи.

## Тестирование

Основной уровень проверки бизнес-сценариев — функциональные тесты на pytest. Они запускают настоящее приложение отдельным процессом, поднимают PostgreSQL и при необходимости Redis через Docker Compose на свободных портах, взаимодействуют с backend по HTTP и проверяют сохранённое состояние через SQL.

Функциональные тесты не импортируют бизнес-код из `src`, не подменяют handlers, services или repositories и не используют произвольные `sleep`. Готовность приложения и фоновую работу следует ждать по наблюдаемому состоянию с ограниченным polling. Unit-тесты применяются для чистой валидации, форматирования, переходов состояний и алгоритма жеребьёвки.

## Локальная разработка

Для запуска нужны Docker с Compose и свободные порты `8000`, `8001` и `5432`. Сгенерируйте два разных секрета и экспортируйте их в окружение или сохраните в локальном `.env`:

```bash
export TOKEN_BOT_CLIENT_SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
export TOKEN_BACKEND_CLIENT_SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
docker compose up --build
```

Compose поднимает PostgreSQL и `token-issuer`, применяет `alembic upgrade head` и запускает бэкенд на <http://127.0.0.1:8000>. Сервис выдачи доступен с хоста на <http://127.0.0.1:8001> и по адресу `http://token-issuer:8000` внутри сети Compose. Порты хоста можно изменить через `BACKEND_PORT`, `TOKEN_ISSUER_PORT` и `POSTGRES_PORT`:

```bash
BACKEND_PORT=8080 TOKEN_ISSUER_PORT=8081 POSTGRES_PORT=5433 docker compose up --build
```

Остановить окружение:

```bash
docker compose down
```

Чтобы вместе с контейнерами удалить локальные данные PostgreSQL, добавьте флаг `--volumes`.

Значения `secret_santa` в `compose.yml` предназначены только для локальной разработки. При развёртывании задайте собственные `POSTGRES_DB`, `POSTGRES_USER` и `POSTGRES_PASSWORD`.

Для запуска backend напрямую сначала установите зависимости:

```bash
uv sync --locked --all-groups
```

Затем запустите PostgreSQL и сервис выдачи с двумя экспортированными секретами:

```bash
uv run uvicorn secret_santa_backend.token_issuer:create_app --factory --host 127.0.0.1 --port 8001
```

В другом терминале примените миграции и запустите бэкенд с тем же `TOKEN_BACKEND_CLIENT_SECRET`:

```bash
export DATABASE_URL='postgresql+asyncpg://secret_santa:secret_santa@127.0.0.1:5432/secret_santa'
export TOKEN_ISSUER_URL='http://127.0.0.1:8001'
uv run alembic upgrade head
uv run secret-santa-backend
```

Бэкенду нужны `DATABASE_URL`, `TOKEN_ISSUER_URL` (origin сервиса выдачи) и `TOKEN_BACKEND_CLIENT_SECRET`. В Compose для URL по умолчанию используется адрес контейнера. При переносе сервиса задайте новый HTTPS-origin в конфигурации бэкенда и клиента. Оба секрета должны быть разными URL-safe строками длиной от 32 символов. `TOKEN_TTL_SECONDS` настраивает срок токена у сервиса выдачи. По умолчанию 900 секунд, допустимый диапазон от 1 до 3600.

Адрес и порт приложения настраиваются переменными `BACKEND_HOST` и `BACKEND_PORT`; значения по умолчанию — `0.0.0.0` и `8000`.

Установить Git hooks:

```bash
uv run pre-commit install --hook-type pre-commit --hook-type post-merge
```

Запустить проверки:

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy .
uv run pytest tests/units -q
uv run pytest tests/functional -q
```

Функциональным тестам нужен работающий Docker. Они сами запускают PostgreSQL, бэкенд и сервис выдачи токенов на свободных локальных портах и очищают окружение после выполнения.

## Деплой в production

Workflow **«Деплой в production»** выключен по умолчанию. До его включения действующая ручная выкладка не меняется. После включения успешный CI на `push` в `main` запускает выкладку проверенного SHA, если он получен при мерже PR с изменениями в `src/`, `alembic/`, `Dockerfile`, `.dockerignore`, `compose.yml`, `alembic.ini`, `pyproject.toml` или `uv.lock`. Владелец репозитория может запустить workflow вручную из `main`; используется SHA этого запуска.

Actions отправляет `deploy <полный SHA>` по SSH. Учётка `deploy-secret-santa-backend` передаёт запрос через Unix-сокет root-owned исполнителю systemd. Исполнитель проверяет `origin/main`, собирает образ `secret-santa-backend-app:<SHA>` на Pi, обновляет `token-issuer` и запускает миграции Alembic при старте бэкенда. Он ждёт готовности обоих сервисов, проверяет выдачу токена и защищённый GET через внутреннюю сеть. Один и тот же готовый SHA не переключается, запросы выполняются по одному; устаревшие SHA пропускаются.

### Настройка Raspberry Pi

1. После мержа и успешного CI создайте root-owned checkout вне `/opt/apps`, где общий пользователь `deploy` может менять каталоги. Нужны Git, Docker Compose, systemd и `/usr/bin/python3.14`.

   ```bash
   directory=/srv/secret-santa-backend
   sudo install -d -o root -g root -m 0750 "$directory"
   sudo -H git clone --single-branch --branch main \
     https://github.com/progbagger/secret-santa-backend.git "$directory"
   printf '%s\n' '/compose.override.yaml' | sudo tee -a "$directory/.git/info/exclude" >/dev/null
   ```

   Для существующей установки проверьте и перенесите `.env` и `compose.override.yaml` из старого checkout как обычные файлы под `root` с правами `0600`. Сохраните проект `secret-santa-backend`, том `secret-santa-backend_postgres-data` и внешнюю для Compose сеть `secret-santa-services`; эта сеть уже используется ботом. Оба HTTP-сервиса должны иметь прежние алиасы в данной сети. PostgreSQL остаётся только в сети проекта. В production порты на хосте не публикуются; соответствующая часть override выглядит так:

   ```yaml
   services:
     postgres:
       ports: !reset []
     backend:
       ports: !reset []
       networks:
         default:
         santa-services:
           aliases: [santa-api]
     token-issuer:
       ports: !reset []
       networks:
         default:
         santa-services:
           aliases: [santa-token-issuer]
   networks:
     santa-services:
       name: secret-santa-services
       external: true
   ```

   Исполнитель использует доверенный `compose.yml` из защищённой `main` и root-owned override. Перед переходом сравните эффективную конфигурацию со старой установкой, в том числе секреты, том, алиасы и политику перезапуска. Не копируйте прежний `.git`.

2. Создайте отдельную учётку без `sudo` и группы `docker`. Публичный ключ для этого workflow сохраните в `/etc/ssh/authorized_keys/deploy-secret-santa-backend` одной строкой `restrict <публичный ключ>` с владельцем `root` и правами `0644`.

   ```bash
   sudo groupadd --system deploy-secret-santa-backend
   sudo useradd --system --gid deploy-secret-santa-backend --home-dir /var/lib/deploy-secret-santa-backend \
     --no-create-home --shell /bin/sh --password '*' deploy-secret-santa-backend
   sudo install -d -o root -g root -m 0755 /var/lib/deploy-secret-santa-backend /etc/ssh/authorized_keys
   ```

   Добавьте в `/etc/ssh/sshd_config.d/90-secret-santa-backend-deploy.conf`:

   ```sshconfig
   Match User deploy-secret-santa-backend
       AuthenticationMethods publickey
       AuthorizedKeysFile /etc/ssh/authorized_keys/%u
       ForceCommand /usr/bin/python3.14 -I /usr/local/libexec/secret-santa-backend-deploy.py request
       DisableForwarding yes
       PermitTTY no
       PermitUserRC no
   Match all
   ```

3. Из проверенного checkout установите исполнитель и юниты systemd. Эти файлы обновляет администратор отдельно от выкладки.

   ```bash
   directory=/srv/secret-santa-backend
   sudo install -o root -g root -m 0644 "$directory/scripts/deploy.py" \
     /usr/local/libexec/secret-santa-backend-deploy.py
   sudo install -o root -g root -m 0644 \
     "$directory/scripts/secret-santa-backend-deploy.socket" "$directory/scripts/secret-santa-backend-deploy@.service" \
     /etc/systemd/system/
   sudo systemd-analyze verify /etc/systemd/system/secret-santa-backend-deploy.socket \
     /etc/systemd/system/secret-santa-backend-deploy@.service
   sudo systemctl daemon-reload
   sudo systemctl enable --now secret-santa-backend-deploy.socket
   sudo /usr/sbin/sshd -t && sudo systemctl reload ssh
   ```

### Включение выкладки в GitHub

Создайте Environment `production`, разрешите только ветку `main`. Для автоматической выкладки оставьте **Required reviewers** пустым. Задайте переменные и секреты в этом Environment:

| Имя | Где задать | Значение |
| --- | --- | --- |
| `PRODUCTION_HOST` | Переменные | SSH-адрес Raspberry Pi |
| `PRODUCTION_SSH_PORT` | Переменные | SSH-порт, по умолчанию `22` |
| `PRODUCTION_SSH_USER` | Переменные | `deploy-secret-santa-backend` |
| `PRODUCTION_SSH_KEY` | Секреты | Приватный ключ новой учётки для этого workflow |
| `PRODUCTION_SSH_KNOWN_HOSTS` | Секреты | Строка `known_hosts`, сверенная с ключом Raspberry Pi по доверенному каналу; для нестандартного порта имя имеет вид `[адрес]:порт` |

Когда сервер и Environment готовы, проверьте, что SSH-вход новым ключом без команды отклоняется и у учётки нет доступа к записи в Docker-сокет (`sudo -u deploy-secret-santa-backend test ! -w /var/run/docker.sock`). Для включения обоих режимов задайте `PRODUCTION_DEPLOY_ENABLED=true` **в переменных репозитория**, затем запустите **Actions → Деплой в production → Run workflow → main**. Проверьте SHA, оба статуса `healthy`, сохранение тома PostgreSQL и доступ из сети бота. Если нужно отключить будущие запуски через Actions, удалите флаг или установите `false`.

Если сборка не удалась, прежние сервисы продолжают работать. При ошибке миграции или запуска бэкенд может остаться недоступным до устранения причины и повторной выкладки. Деплой не откатывает схему и не пересоздаёт том. Этап ошибки виден в Actions, сообщения на хосте — в `journalctl -u 'secret-santa-backend-deploy@*.service'`.
