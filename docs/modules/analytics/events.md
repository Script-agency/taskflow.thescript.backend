# События аналитики и контракт Redis

PHP записывает сырое действие в `analytics_action_log` и вызывает `RedisEventPublisher`. Он публикует в stream `analytics:events` поле `data` с JSON-строкой. Python-воркер читает stream группой `analytics-workers`, извлекает `data`, нормализует поля и запускает калькуляторы. Источник маршрутизации — `EVENT_CALCULATOR_ROUTES` в `services/analytics/app/orchestration/event_processor.py`.

## JSON-контракт сообщения

```json
{
  "event_id": "84d341a3-37d9-4ad3-b466-26773faf4d07",
  "action_log_id": 581,
  "event_type": "TaskCreated",
  "entity_type": "task",
  "entity_id": 4201,
  "user_id": 17,
  "project_id": 42,
  "board_id": 77,
  "company_id": 5,
  "payload": {"assignedTo": 23, "columnId": 8},
  "occurred_at": "2026-12-15 12:00:00"
}
```

Все десять полей кроме `event_id` требуются публикатором как ключи. `action_log_id`, `event_type`, `entity_type`, `entity_id`, `user_id` и `occurred_at` не могут быть `null`; `project_id`, `board_id`, `company_id` и `payload` допускают `null`, если ключ присутствует. Публикатор сам добавляет `event_id` и принимает алиасы `action_type → event_type`, `created_at → occurred_at`, `metadata → payload`. Пример `payload` показывает возможные данные: обязательность отдельных полей зависит от вида события.

Сообщение Redis Stream выглядит как `{"data":"<JSON выше>"}`. Содержимое `payload` может приходить объектом или JSON-строкой; нормализатор переносит его поля в контекст обработчика. Для задачи `entity_id` используется как `task_id`, если отдельный `task_id` не указан. Наличие события в маршрутизаторе означает поддержку обработки, но само по себе не означает, что каждая PHP-операция уже публикует этот тип.

## 21 тип события, принимаемый маршрутизатором

| Событие | Калькуляторы |
| --- | --- |
| `TaskCreated` | dwell_time, task_load, summary |
| `TaskMovedToColumn` | dwell_time, task_load, ktu, summary |
| `TaskAssigned` | task_load, ktu, summary |
| `TaskUpdated` | task_load, summary |
| `TaskSoftDeleted` | task_load, ktu, summary |
| `TaskRestored` | task_load, ktu, summary |
| `StickerAttachedToTask` | ktu, summary |
| `ProjectCreated` | task_load, summary |
| `ProjectMemberAdded` | task_load, ktu, summary |
| `ProjectMemberRemoved` | task_load, ktu, summary |
| `InvitationAccepted` | task_load, ktu, summary |
| `BoardCreated` | task_load, summary |
| `CompanyCreated` | task_load, summary |
| `CompanyMemberAdded` | task_load, summary |
| `CompanyMemberRemoved` | task_load, summary |
| `CommentAdded` | summary |
| `CommentUpdated` | summary |
| `TimerStarted` | summary |
| `TimerStopped` | summary |
| `IntervalLogged` | summary |
| `CompanyInvitationAccepted` | summary |

После успешной обработки воркер делает `XACK`. При ошибке событие остаётся доступным для повтора; повторные доставки и восстановление зависших сообщений — нормальная часть at-least-once обработки. Для восстановления производных таблиц из журнала используйте [rebuild](../../../services/analytics/README.md).
