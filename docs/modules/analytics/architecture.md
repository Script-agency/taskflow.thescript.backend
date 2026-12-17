# Архитектура аналитики

Источник истины для сырых действий — PHP/Yii и `analytics_action_log`. PHP-публикатор отправляет ID записи и контекст в Redis Stream `analytics:events`. Python-воркер читает stream группой `analytics-workers`, нормализует сообщение и обновляет таблицы `analytics_task_dwell_time`, `analytics_user_task_load`, `analytics_ktu_records`, `analytics_summary`. FastAPI читает эти данные, обращается к PHP API за актуальными сущностями и выдаёт REST-ответы. Полный или фильтрованный rebuild заново строит производные таблицы по журналу.

```plantuml
@startuml
actor Client
component "PHP/Yii\ncollector" as PHP
database "MySQL\nanalytics_action_log\n+ derived tables" as DB
queue "Redis Stream\nanalytics:events" as Redis
component "Python\nAnalyticsWorker" as Worker
component "Python\nFastAPI" as API
Client --> PHP : actions / JWT
PHP --> DB : raw action
PHP --> Redis : event notification
Redis --> Worker : consumer group
Worker --> DB : read action / write metrics
Worker --> PHP : current entity DTO
Client --> API : analytics + JWT
API --> DB : read metrics
API --> PHP : access / entity DTO
API --> Redis : cache
@enduml
```

```plantuml
@startuml
actor User
participant "PHP/Yii" as PHP
database MySQL
queue Redis
participant "AnalyticsWorker" as Worker
User -> PHP : change task
PHP -> MySQL : INSERT analytics_action_log
PHP -> Redis : XADD analytics:events
Worker -> Redis : XREADGROUP / reclaim stale
Redis --> Worker : message {data: JSON}
Worker -> MySQL : load event and update projections
Worker -> Redis : XACK after successful processing
@enduml
```

Очередь работает по принципу at-least-once: сообщение подтверждается после обработки; воркер повторно забирает зависшие сообщения. Расчёты и операции записи должны быть идемпотентны. Redis также используется для кэша; при его недоступности API может отвечать из MySQL, а `/api/analytics/health` показывает `degraded`. Недоступность MySQL даёт `503`.

API: `services/analytics/app/main.py` и `app/api/routers/`. Воркер: `app/worker.py` и `app/orchestration/event_processor.py`. Пересчёт: `app/orchestration/rebuild_service.py`. Модели: `app/infrastructure/db.py`. Конфигурация контейнеров: корневой `docker-compose.yml`.

См. [события](events.md), [формулы](calculations.md), [воркер](worker.md) и [ТЗ](analytics-tech-spec.md).
