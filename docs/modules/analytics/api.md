# Analytics API

Базовый путь: `/api/analytics`. Интерактивная схема: `/api/analytics/docs`; JSON: `/api/analytics/openapi.json`. Все методы ниже, кроме `health`, требуют `Authorization: Bearer <JWT>`. Доступ к данным проверяется по пользователю и PHP backend; `POST /rebuild` доступен администратору.

| Метод | Путь | Ответ |
| --- | --- | --- |
| GET | `/users/{userId}/summary` | `UserSummaryResponse` |
| GET | `/users/{userId}/actions` | `UserActionsResponse` |
| GET | `/users/{userId}/task-load` | `UserTaskLoadResponse` |
| GET | `/users/{userId}/projects` | `UserProjectsResponse` |
| GET | `/users/{userId}/companies` | `UserCompaniesResponse` |
| GET | `/projects/{projectId}/summary` | `ProjectSummaryResponse` |
| GET | `/projects/{projectId}/dwell-time` | `DwellTimeResponse` |
| GET | `/projects/{projectId}/ktu` | `ProjectKtuResponse` |
| GET | `/boards/{boardId}/summary` | `BoardSummaryResponse` |
| GET | `/boards/{boardId}/dwell-time` | `DwellTimeResponse` |
| GET | `/companies/{companyId}/summary` | `CompanySummaryResponse` |
| GET | `/companies/{companyId}/members` | `CompanyMembersResponse` |
| GET | `/system/summary` | `SystemSummaryResponse` |
| GET | `/system/actions` | `SystemActionsResponse` |
| GET | `/ktu/projects/{projectId}` | `ProjectKtuResponse` |
| GET | `/ktu/users/{userId}` | `UserKtuResponse` |
| POST | `/rebuild` | `202 RebuildAcceptedResponse` |
| GET | `/health` | `HealthResponse`; `200` или `503` |

`userId`, `projectId`, `boardId`, `companyId` — положительные ID. Большинство GET поддерживает `periodStart` и `periodEnd` в формате `YYYY-MM-DD`. Пагинация `/users/{userId}/actions`: `page`/`perPage`; `/system/actions`: `page`/`limit`. Дополнительные фильтры и их ограничения перечислены в Swagger для каждого маршрута. Клиенту следует читать именно схему своей версии сервиса.

Пример запроса и пустой страницы действий:

```http
GET /api/analytics/system/actions?page=1&limit=20&periodStart=2026-12-01&periodEnd=2026-12-15 HTTP/1.1
Authorization: Bearer <JWT>
```

```json
{"items":[],"_meta":{"total":0,"page":1,"limit":20,"pages":0}}
```

Запуск фонового пересчёта (ответ означает постановку задачи, а не завершение):

```http
POST /api/analytics/rebuild HTTP/1.1
Authorization: Bearer <ADMIN_JWT>
Content-Type: application/json

{"projectId":42,"periodStart":"2026-12-01","periodEnd":"2026-12-15","force":false}
```

```json
{"item":{"jobId":"47dcb65d-6d10-48e8-b389-c547c81c2f59","status":"accepted","message":"Analytics rebuild scheduled","projectId":42,"periodStart":"2026-12-01","periodEnd":"2026-12-15","acceptedAt":"2026-12-15T12:00:00Z"}}
```

`userId` как фильтр rebuild не поддерживается и даёт `400`. Результат фоновой работы проверяйте по логам воркера/API и показателям после пересчёта.

Проверка состояния без JWT:

```json
{"status":"ok","mysql":"ok","redis":"ok"}
```

При отказе Redis и доступной MySQL: `200` и `{"status":"degraded","mysql":"ok","redis":"error"}`. При отказе MySQL: `503` и тело того же `HealthResponse` со значением `mysql:"error"`.

Ошибки обычных API-методов представлены `ErrorDto`, например `{"error":{"code":404,"message":"Project 42 not found"}}`. В OpenAPI указаны возможные `400` (в том числе неверный период), `401`, `403`, `404`, `422` (прочая валидация), `500` и `503`. `health` отдельно описывает `200` и `503` с `HealthResponse`. Схемы ответов и параметров генерируются из Pydantic-моделей, а не поддерживаются вручную в этом документе.

См. [формулы](calculations.md) и [документацию запуска](../../../services/analytics/README.md).
