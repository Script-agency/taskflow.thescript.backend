# Модуль аналитики (Analytics) — Техническое задание

> **Версия:** 1.2  
> **Дата:** 2026-12-02  
> **Статус:** Согласовано
> **Базовый документ:** ТЗ v1.1

---

## История изменений

| Версия  | Дата        | Изменения                                                                                                                                                                                                     |
|---------|-------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 1.0     | 2026-11-30  | Первоначальная редакция                                                                                                                                                                                       |
| 1.1     | 2026-12-01  | Замена ASCII-схем на PlantUML (компонентная, последовательностей, классов, Gantt); уточнена формула КТУ; добавлены разделы «Вне объёма» и «Обработка ошибок»                                                  |
| 1.2     | 2026-12-02  | Разделение архитектуры: PHP отвечает только за миграции и сбор сырых событий в БД/Redis; вся аналитика, воркер, пересчёт (rebuild) и REST API вынесены в Python-сервис (FastAPI) в `./services/analytics/`    |

---

## 1. Преамбула

### 1.1. Назначение документа

Настоящий документ описывает архитектуру, состав и процесс реализации модуля **Analytics** для CRM-системы TASKFLOW. Модуль предназначен для сбора, хранения, расчёта и предоставления аналитических данных о работе системы, активности пользователей, динамике задач и проектов.

### 1.2. Общий контекст

Система TASKFLOW CRM построена на принципах DDD, Clean Architecture и CQRS на базе PHP (Yii2). Чтобы минимизировать сложность разработки аналитической логики на PHP и ускорить работу команды студентов, применяется гибридная архитектура:

- **PHP-модуль (`./modules/analytics/`)** выполняет роль тонкого сборщика (Collector): хранит миграции БД, подписывается на события ядра (`GlobalEventDispatcher`), сохраняет сырые события в таблицу `analytics_action_log` и отправляет уведомления в Redis-очередь.
- **Python-сервис (`./services/analytics/`)** на базе **FastAPI** выполняет всю аналитическую работу: асинхронную обработку очереди (воркер), вычисление метрик (dwell time, КТУ, нагрузка, сводки), полный пересчёт (`rebuild`) и предоставление REST API.

Все вычисления выполняются асинхронно, не блокируя основной пайп обработки HTTP-запросов пользователей.

### 1.3. Сроки

На реализацию модуля отводится **20 календарных дней** с момента утверждения настоящего ТЗ. Этапы и дедлайны — см. раздел 9. Оценка трудозатрат — **≈405 астрономических часов** на команду из 5 человек (≈81 астр. ч на человека). Работа с PHP сведена к 3 дням на начальном этапе.

### 1.4. Целевая аудитория

- Руководители проектов и компаний — для отслеживания эффективности команды
- Исполнители — для самоанализа и тайм-менеджмента
- Администраторы системы — для мониторинга общей активности

---

## 2. О модуле

### 2.1. Назначение

Подсистема `analytics` предназначена для:

1. **Сбора сырых событий (PHP)** — подписка на доменные события системы, запись в `analytics_action_log` и публикация в Redis.
2. **Вычисления метрик (Python Worker)** — расчёт времени задач в колонках, КТУ (коэффициент трудового участия), количества активностей, распределения нагрузки и сводок.
3. **Предоставления аналитики (Python FastAPI)** — REST API для получения агрегированных данных с фильтрацией по пользователю / компании / проекту / доске / системе, а также запуск полного пересчёта (`rebuild`).

### 2.2. Объём аналитики

#### 2.2.1. Действия в системе (Action Log)

| Метрика                          | Разрезы                | Описание                                                                     |
|----------------------------------|------------------------|------------------------------------------------------------------------------|
| Количество действий пользователя | user, company, system  | Создание/изменение/удаление задач, проектов, колонок, комментариев, стикеров |
| Типы действий                    | user, company, project | Распределение действий по типам (create, update, delete, move, assign, etc.) |
| Временной ряд активности         | user, project, board   | Количество действий за период (день/неделя/месяц)                            |

#### 2.2.2. Активность по задачам (Task Activity)

| Метрика                    | Разрезы              | Описание                                                  |
|----------------------------|----------------------|-----------------------------------------------------------|
| Количество задач           | user, project, board | Всего, активных, завершённых, удалённых                   |
| Изменения статусов         | user, project, board | Перемещения между колонками, назначения, смена приоритета |
| Конверсия задач            | project, board       | % задач, доведённых до финальной колонки                  |
| Среднее время жизни задачи | project, board       | От создания до завершения                                 |

#### 2.2.3. Время задачи в каждой колонке (Column Dwell Time)

| Метрика                  | Разрезы               | Описание                                        |
|--------------------------|-----------------------|-------------------------------------------------|
| Время в колонке          | task, column, project | Сколько задача пробыла в конкретной колонке     |
| Среднее время по проекту | project, board        | Среднее время нахождения задач в каждой колонке |
| Среднее время по системе | system                | Глобальное среднее по всем проектам             |

#### 2.2.4. Количество задач у человека (User Task Load)

| Метрика                  | Разрезы                | Описание                                   |
|--------------------------|------------------------|--------------------------------------------|
| Текущее количество задач | user, project          | Назначенные, в работе                      |
| Динамика нагрузки        | user, project, company | Изменение количества задач по дням/неделям |
| Средняя нагрузка         | user, company          | Среднее количество задач за период         |

#### 2.2.5. Количество проектов у человека (User Project Load)

| Метрика                      | Разрезы       | Описание                                      |
|------------------------------|---------------|-----------------------------------------------|
| Количество активных проектов | user, company | Проекты, где пользователь является участником |
| Количество досок             | user, project | Доски, к которым имеет доступ                 |

#### 2.2.6. Количество компаний у человека (User Company Membership)

| Метрика             | Разрезы       | Описание                              |
|---------------------|---------------|---------------------------------------|
| Количество компаний | user, system  | В скольких компаниях состоит участник |
| Роли в компаниях    | user, company | Распределение ролей                   |

#### 2.2.7. КТУ для каждого проекта (Contribution / KTU)

| Метрика         | Разрезы                | Описание                                                                                                                                                              |
|-----------------|------------------------|-----------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| КТУ участника   | user, project          | Коэффициент трудового участия                                                                                                                                         |
| Условие расчёта | —                      | Рассчитывается при наличии у задач стикера `SP` (Story Points) или выставленной сложности (`difficulty`, `complexity`, либо кастомный атрибут с семантикой сложности) |
| Параметры КТУ   | user, project, sticker | Сумма SP / сложности выполненных задач / общая сумма SP / сложности по проекту                                                                                        |

### 2.3. Категории (разрезы) аналитики

1. **Для каждого пользователя** — персональная статистика (dashboard пользователя)
2. **Для компании в целом и её членов** — агрегация по компании, сравнение участников
3. **Для системы в целом** — глобальные метрики (доступны администраторам)
4. **Для каждого проекта** — статистика по проекту (для владельцев и менеджеров)
5. **Для каждой доски каждого проекта** — детализация по канбан-доскам

### 2.4. Принципы работы

- **Разделение ответственности** — PHP только фиксирует факты (сырые события), Python выполняет всю аналитическую обработку и отдаёт API.
- **Асинхронность** — расчёты выполняются в отдельном Python-воркере вне основного потока HTTP-запросов.
- **Материализованные представления** — предвычисленные метрики хранятся в таблицах MySQL (`analytics_*`) и кэшируются в Redis.
- **Отказоустойчивость** — сырые события гарантированно сохраняются в `analytics_action_log`; возможен полный идемпотентный пересчёт (`rebuild`) всех производных таблиц средствами Python.

### 2.5. Вне объёма

Следующие функции **не входят** в объём модуля Analytics v1.2:

- Пользовательский интерфейс (dashboard, графики) — только REST API.
- Прогнозная аналитика (ML, предсказание сроков).
- Экспорт в BI-системы (Tableau, Power BI и т.п.).
- Real-time streaming (WebSocket, SSE).
- Миграция исторических данных из существующих логов — учитываются только события с момента включения модуля.
- Мультитенантная изоляция сверх модели компаний.
- Уведомления и алерты по метрикам.

---

## 3. Архитектура

### 3.1. Контекстная диаграмма (PlantUML)

<p align="center">
  <img src="https://www.plantuml.com/plantuml/png/TLJDZkD44BxtKnGveEoIIRY1ve0sivcVqMOs9dQq7916DNOfQT9kc-xs3XRYmfa3Ry0h80G2YPzdyBmHrUv9Jyo8Kxghlk-hSjNNUMKT6jUKIdpWTbGIr0gb5dOlTOq6IyYhiguqQPUwLX4OoXtghI8XC7ULWL7tK_TFz-V33ztl_FjBz_F3zzrl_Wupw7xiVkt-wlxe_Xu1MjXOCYBgmUZjLkfl63PFhk4I7TrZwt67in0rvdlS4eoIgmJE-4AwW74sJzzSB5Vlu7LbwCK8lXK0Hwe-2ZTLqIYoN-gnGxkt4wXDzHMtpYSFHTqo4MqlCQHVgkeErVbxlYoahT7bEp8zje-TDNQ8BqEb6MfKhPEvhvdjf6PffSYFA5HATdMCYE-4AD3X7Lh-k9is_Nm9dqu_PcPKkNq9d6VXmEunukk66YQigP0MFXaIJictP-4Zo95R3hGUUJp7rkqg3IcPzp8d6DjmEEh--JnZwWHhoHKlq3hUsEDNjVDQ_X_-lZ9xCaoPsrRdF11jcvBCWVckJ_zdUQZoHY7FoCA7tFvT8rNHQxp9DXDOt9DIcInf0iiAYmcaJLcYQG-IdZuKPEUyLfAFB76LPGc4Mzn9kFg5U7V2oSbd1_l1AVI46N_sxAKuH3sYjzXfo0H_XVEJoQRJwJ4ZpEb0YHDYMT5hCIJQYr6BgaIfGyIAc63Km4QCN4hhI9EnOf1WPB0CGwxVfkVh39wSXRcJbRvLrVOPAHY6IUjaarx13BwOBnRGEqk8a6DKt1q3pzR9Al70zVbySRbURH8Him7gTyB0n5GvsSTN949uqEUcjcGSbEHCU4M5N_QjwxUj-ctlNJC1-xZog17RzXe5EWelG8WmzACQZCFYK26c8psa0paaXr-mIZEOcU398q1q4MFcZTl136x8eN_WCAvgFsnKBmPZ6N0koEKxA2CbJVoVb6fA3HfBiaoDw2FtNMj7XfM3I_b5YbUaYwPK_m80" alt="I am file" />
  <br />
</p>

### 3.2. Поток данных (PlantUML)

<p align="center">
  <img src="https://www.plantuml.com/plantuml/png/XPFDJjjC58RtlehpiKe-2HcnH4f5I0ob4EmwZjfAbQB1FafSnZ_rZ8EYgXAmwO95rLMNLUy05fNILeHRiE-ePpmeYI5L5oEFJzxpSvwytXMIPJAFkF6V76E4a78MneQHKZJqmvJ54ZOwIORGS9uxpGrW0jHhNU2Cqqx2EVeooTx6ZIW9Sex2P37ZKr89dRUG606Jx9G9X8tUjF_okFgrksUypp6dc8j1AAfOTQktMjJSF4-oCrJjdAaS9x7kyQeA_Ys5fI7fzvcGRUTG9z35O6eeMfE76Ciggg-6qMf1yRsuBURb1HGpAER5RNbHt5IHg-9NSGFbPHMyfjTP-HbQBQEYjVbikIxiWCV4MI-POE0b5CwZs9fGVTKud329AsWMDof1J2ZtyAHlkHuzF1iMgmnLQX8FUJAgfMXabFMwtUqkvJke-Wbef6pA4nOqZG3ND3SqlbeTrsft3rnxu3ofjXnVfospzU03fzlsB5FFlpAw91Z3u1mv7yemmgTfZ_Ivm4mdgT7_AHTv5B5ikcQNmtZ2U4ZcGtEGgWS87le8FlF7k6xtTkS8gbrNSMcTziPNyi8zEM9UNW9Tx-ZyBcRA2sIEcNA3TfAgIawZcWUM1oRvSFbnc6cMl2F-mlmG1X_D2ioc0hFagqnAPtMspXZziuV96PVGKJVeXK8OeFGBFdthsEeGdz4emn4L2s05FK2zBAazNHGQddVSD30ET6VIw5L8jBsr1VOHD5xqxHFeUdRDJQJMRBuLSu9nLruNFw6uBtwK5tGkoq_bb_8A6YwUvY4FckiOENR_2QHCw-jCrkpvF-oxTc_jXmAssxLSs7i3VeQAn939MWdF7PnqoB9WmY0bqqa8C0idX4ooKuxYyN-mptCnNhRIuDRXseQsxsEgu9iFz1uZsoNIUSJ_0000" alt="I am file" />
  <br />
</p>

### 3.3. События, на которые подписывается PHP-сборщик

**Из модуля tasks:**

| Событие                      | Данные                                    | Назначение               |
|------------------------------|-------------------------------------------|--------------------------|
| `TaskCreatedEvent`           | taskId, createdBy, boardId, columnId      | Фиксация создания задачи |
| `TaskMovedToColumnEvent`     | taskId, oldColumnId, newColumnId, movedBy | Расчёт dwell time        |
| `TaskAssignedEvent`          | taskId, assignedTo                        | Нагрузка пользователя    |
| `TaskUpdatedEvent`           | taskId, fields                            | Обновление метаданных    |
| `TaskSoftDeletedEvent`       | taskId                                    | Учёт удалений            |
| `TaskRestoredEvent`          | taskId                                    | Восстановление           |
| `CommentAddedEvent`          | taskId, commentId, authorId               | Активность               |
| `CommentUpdatedEvent`        | taskId, commentId                         | Активность               |
| `StickerAttachedToTaskEvent` | taskId, stickerId                         | Для расчёта КТУ          |
| `TimerStartedEvent`          | taskId, userId                            | Учёт трудозатрат         |
| `TimerStoppedEvent`          | taskId, userId, duration                  | Учёт трудозатрат         |
| `IntervalLoggedEvent`        | taskId, userId, duration                  | Учёт трудозатрат         |

**Из модуля projects:**

| Событие                     | Данные             | Назначение            |
|-----------------------------|--------------------|-----------------------|
| `ProjectCreatedEvent`       | projectId, ownerId | Учёт проектов         |
| `ProjectMemberAddedEvent`   | projectId, userId  | Участники проекта     |
| `ProjectMemberRemovedEvent` | projectId, userId  | Участники проекта     |
| `BoardCreatedEvent`         | boardId, projectId | Учёт досок            |
| `InvitationAcceptedEvent`   | projectId, userId  | Подтверждение участия |

**Из модуля company:**

| Событие                          | Данные             | Назначение      |
|----------------------------------|--------------------|-----------------|
| `CompanyCreatedEvent`            | companyId, ownerId | Учёт компаний   |
| `CompanyMemberAddedEvent`        | companyId, userId  | Состав компании |
| `CompanyMemberRemovedEvent`      | companyId, userId  | Состав компании |
| `CompanyInvitationAcceptedEvent` | companyId, userId  | Подтверждение   |

### 3.4. Расчёт КТУ (Коэффициента Трудового Участия)

**Формула:**

$$
\text{КТУ}(u, p, t) = \frac{\sum_{\text{task} \in T_u(p,t)} \text{SP}(\text{task})}{\sum_{\text{task} \in T(p,t)} \text{SP}(\text{task})} \times 100\%
$$

где:
- $T_u(p,t)$ — множество задач пользователя $u$ в проекте $p$ за период $t$, находящихся в финальной колонке (завершённых);
- $T(p,t)$ — множество всех задач проекта $p$ за период $t$ (включая незавершённые, у которых указан SP);
- $\text{SP}(\text{task})$ — сумма SP-стикеров задачи либо значение поля `complexity` / `difficulty`.

**Правила:**

1. КТУ считается только если в проекте есть хотя бы одна задача со стикером `SP` или с заполненным полем `complexity` / `difficulty`.
2. Если у задачи нет SP и не указана сложность — задача не участвует в расчёте (ни в числителе, ни в знаменателе).
3. Период по умолчанию — текущий месяц (может быть переопределён через API).
4. В знаменателе — сумма SP **всех** задач проекта, включая незавершённые.
5. Сумма КТУ всех участников проекта за период равна 100% только если все задачи проекта имеют SP/сложность и все завершены; в общем случае сумма $\le 100\%$.

---

## 4. Технологии

### 4.1. Стек PHP-сборщика (`./modules/analytics/`)

| Компонент      | Технология            | Назначение                                   |
|----------------|-----------------------|----------------------------------------------|
| **Язык**       | PHP 8.1+              | Только слушатели событий, AR и миграции      |
| **Фреймворк**  | Yii2 2.0.45+          | DI, ActiveRecord, миграции, EventDispatcher  |
| **Качество**   | PHPStan, PHP-CS-Fixer | Проверка минимального PHP-кода               |

### 4.2. Стек Python-сервиса (`./services/analytics/`)

| Компонент               | Технология                            | Назначение                                  |
|-------------------------|---------------------------------------|---------------------------------------------|
| **Язык**                | Python 3.11+                          | Основной язык аналитики                     |
| **Web-фреймворк**       | FastAPI + Uvicorn                     | REST API, автогенерация OpenAPI/Swagger     |
| **Валидация и конфиг**  | Pydantic v2 + pydantic-settings       | Схемы запросов/ответов, ENV-конфигурация    |
| **Работа с БД**         | SQLAlchemy 2.0 (async) + aiomysql     | Чтение/запись в таблицы `analytics_*`       |
| **Очередь и кэш**       | redis-py (async)                      | Чтение очереди событий, кэш срезов          |
| **HTTP-клиент**         | httpx (async)                         | Взаимодействие с PHP-бэкендом (`PHPClient`) |
| **Тесты**               | pytest + pytest-asyncio + pytest-cov  | Unit- и интеграционные тесты API            |
| **Линтер / типизация**  | ruff + mypy                           | Кодстайл и статическая проверка типов       |

### 4.3. Общая инфраструктура

- **MySQL 8.0** — единая БД (схема таблиц `analytics_*` управляется миграциями Yii2).
- **Redis 7.0** — брокер очереди событий (`analytics:events`) и кэш агрегатов.
- **Docker Compose** — из одного образа `./services/analytics/Dockerfile` запускаются два контейнера: `analytics-api` и `analytics-worker`.

---

## 5. Структура файлов и папок

### 5.1. Общая структура репозитория

```text
.
├── config/
│   ├── modules.php
│   ├── migration_namespaces.php
│   └── web.php
├── core/
├── modules/
│   └── analytics/                      # Тонкий PHP-сборщик + миграции
└── services/
    └── analytics/                      # Python FastAPI микросервис + воркер
```

### 5.2. Структура PHP-модуля (`./modules/analytics/`)

```text
modules/analytics/
├── Module.php                                  # Yii2 Module, bootstrap() с подпиской на события
├── config/
│   └── di.php                                  # DI-регистрация слушателей и Redis-паблишера
└── infrastructure/
    ├── listener/
    │   ├── TaskAnalyticsListener.php           # Слушатель событий задач
    │   ├── ProjectAnalyticsListener.php        # Слушатель событий проектов
    │   └── CompanyAnalyticsListener.php        # Слушатель событий компаний
    ├── queue/
    │   └── RedisEventPublisher.php             # Отправка JSON-событий в Redis
    ├── persistence/
    │   └── ActionLogAR.php                     # ActiveRecord для записи в analytics_action_log
    └── migrations/
        ├── m260717_000001_create_action_log_table.php
        ├── m260717_000002_create_task_dwell_time_table.php
        ├── m260717_000003_create_user_task_load_table.php
        ├── m260717_000004_create_ktu_records_table.php
        └── m260717_000005_create_analytics_summary_table.php
```

### 5.3. Структура Python-сервиса (`./services/analytics/`)

```text
services/analytics/
├── Dockerfile                                  # Сборка Docker-образа (для API и Worker)
├── README.md                                   # Документация сервиса, ENV, запуск
├── requirements.txt                            # Зависимости runtime
├── requirements-dev.txt                        # Зависимости для разработки и тестов
├── app/
│   ├── main.py                                 # Точка входа FastAPI, lifespan, подключение роутеров
│   ├── worker.py                               # Точка входа фонового воркера (Redis consumer)
│   ├── config.py                               # ENV-конфигурация сервиса (Settings)
│   ├── schemas.py                              # Pydantic-схемы (request/response DTO)
│   ├── api/
│   │   ├── dependencies.py                     # DI (сессия БД, Redis, авторизация)
│   │   └── routers/
│   │       ├── users.py                        # /api/analytics/users/*
│   │       ├── projects.py                     # /api/analytics/projects/*
│   │       ├── companies.py                    # /api/analytics/companies/*
│   │       ├── boards.py                       # /api/analytics/boards/*
│   │       ├── system.py                       # /api/analytics/system/*
│   │       ├── ktu.py                          # /api/analytics/ktu/*
│   │       └── admin.py                        # POST /api/analytics/rebuild
│   ├── orchestration/
│   │   ├── event_processor.py                  # EventProcessor — маршрутизация событий по калькуляторам
│   │   └── rebuild_service.py                  # RebuildService — полный идемпотентный пересчёт
│   ├── calculators/
│   │   ├── dwell_time.py                       # DwellTimeCalculator — время в колонках
│   │   ├── ktu.py                              # KtuCalculator — расчёт КТУ
│   │   ├── task_load.py                        # TaskLoadCalculator — нагрузка по задачам
│   │   └── summary.py                          # SummaryCalculator — сводки по 5 разрезам
│   └── infrastructure/
│       ├── db.py                               # Async SQLAlchemy engine, ORM-модели таблиц analytics_*
│       ├── repositories.py                     # Репозитории для чтения/записи метрик в MySQL
│       ├── redis_client.py                     # Клиент очереди и кэша Redis
│       └── php_client.py                       # PHPClient — HTTP-клиент к PHP-бэкенду
├── scripts/
│   ├── rebuild_analytics.py                    # CLI-скрипт полного пересчёта
│   └── calculate_ktu.py                        # CLI-скрипт расчёта КТУ
└── tests/
    ├── conftest.py                             # Фикстуры (тестовая БД, моки Redis/PHPClient)
    ├── test_dwell_time.py                      # Unit-тесты DwellTimeCalculator
    ├── test_ktu.py                             # Unit-тесты KtuCalculator
    ├── test_rebuild.py                         # Тесты RebuildService (идемпотентность)
    └── test_api.py                             # Интеграционные тесты FastAPI-эндпоинтов
```

### 5.4. Таблицы БД

Схема таблиц создаётся миграциями в `./modules/analytics/infrastructure/migrations/` и используется Python-сервисом.

#### `analytics_action_log`

| Колонка                        | Тип                               | Описание                                     |
|--------------------------------|-----------------------------------|----------------------------------------------|
| id                             | BIGINT UNSIGNED AUTO_INCREMENT PK | Первичный ключ                               |
| user_id                        | INT UNSIGNED NOT NULL             | Пользователь                                 |
| action_type                    | VARCHAR(64) NOT NULL              | Тип действия (task.created, task.moved, ...) |
| entity_type                    | VARCHAR(64) NOT NULL              | Тип сущности (task, project, ...)            |
| entity_id                      | INT UNSIGNED NOT NULL             | ID сущности                                  |
| project_id                     | INT UNSIGNED NULL                 | Проект (если применимо)                      |
| board_id                       | INT UNSIGNED NULL                 | Доска (если применимо)                       |
| company_id                     | INT UNSIGNED NULL                 | Компания (если применимо)                    |
| metadata                       | JSON NULL                         | Дополнительные данные (SP, old/new column)   |
| created_at                     | DATETIME NOT NULL                 | Время действия                               |
| INDEX (user_id, created_at)    |                                   |                                              |
| INDEX (project_id, created_at) |                                   |                                              |
| INDEX (company_id, created_at) |                                   |                                              |
| INDEX (action_type)            |                                   |                                              |

#### `analytics_task_dwell_time`

| Колонка                       | Тип                               | Описание                      |
|-------------------------------|-----------------------------------|-------------------------------|
| id                            | BIGINT UNSIGNED AUTO_INCREMENT PK |                               |
| task_id                       | INT UNSIGNED NOT NULL             | Задача                        |
| column_id                     | INT UNSIGNED NOT NULL             | Колонка                       |
| project_id                    | INT UNSIGNED NOT NULL             | Проект                        |
| board_id                      | INT UNSIGNED NOT NULL             | Доска                         |
| entered_at                    | DATETIME NOT NULL                 | Время входа в колонку         |
| left_at                       | DATETIME NULL                     | Время выхода (NULL = текущая) |
| dwell_seconds                 | INT UNSIGNED NULL                 | Время в секундах              |
| user_id                       | INT UNSIGNED NULL                 | Кто переместил                |
| INDEX (task_id)               |                                   |                               |
| INDEX (column_id, entered_at) |                                   |                               |

#### `analytics_user_task_load`

| Колонка                                | Тип                               | Описание     |
|----------------------------------------|-----------------------------------|--------------|
| id                                     | BIGINT UNSIGNED AUTO_INCREMENT PK |              |
| user_id                                | INT UNSIGNED NOT NULL             | Пользователь |
| project_id                             | INT UNSIGNED NULL                 | Проект       |
| date                                   | DATE NOT NULL                     | Дата среза   |
| total_tasks                            | INT UNSIGNED NOT NULL             | Всего задач  |
| active_tasks                           | INT UNSIGNED NOT NULL             | В работе     |
| completed_tasks                        | INT UNSIGNED NOT NULL             | Завершено    |
| UNIQUE KEY (user_id, project_id, date) |                                   |              |
| INDEX (user_id)                        |                                   |              |

#### `analytics_ktu_records`

| Колонка                                                    | Тип                               | Описание         |
|------------------------------------------------------------|-----------------------------------|------------------|
| id                                                         | BIGINT UNSIGNED AUTO_INCREMENT PK |                  |
| user_id                                                    | INT UNSIGNED NOT NULL             | Пользователь     |
| project_id                                                 | INT UNSIGNED NOT NULL             | Проект           |
| period_start                                               | DATE NOT NULL                     | Начало периода   |
| period_end                                                 | DATE NOT NULL                     | Конец периода    |
| user_sp_sum                                                | DECIMAL(12,2) NOT NULL            | SP пользователя  |
| total_sp_sum                                               | DECIMAL(12,2) NOT NULL            | Общий SP проекта |
| ktu_value                                                  | DECIMAL(5,2) NOT NULL             | КТУ в процентах  |
| calculated_at                                              | DATETIME NOT NULL                 | Время расчёта    |
| UNIQUE KEY (user_id, project_id, period_start, period_end) |                                   |                  |
| INDEX (project_id, period_start)                           |                                   |                  |

#### `analytics_summary`

| Колонка                                                                 | Тип                               | Описание                                  |
|-------------------------------------------------------------------------|-----------------------------------|-------------------------------------------|
| id                                                                      | BIGINT UNSIGNED AUTO_INCREMENT PK |                                           |
| scope_type                                                              | VARCHAR(32) NOT NULL              | system / company / project / board / user |
| scope_id                                                                | INT UNSIGNED NOT NULL             | ID разреза                                |
| metric_key                                                              | VARCHAR(64) NOT NULL              | Ключ метрики                              |
| metric_value                                                            | DECIMAL(16,4) NOT NULL            | Значение                                  |
| period_start                                                            | DATE NULL                         | Начало периода                            |
| period_end                                                              | DATE NULL                         | Конец периода                             |
| calculated_at                                                           | DATETIME NOT NULL                 | Время расчёта                             |
| UNIQUE KEY (scope_type, scope_id, metric_key, period_start, period_end) |                                   |                                           |

---

## 6. Процесс подключения и развёртывания

### 6.1. Регистрация PHP-сборщика

#### `./config/modules.php`

```php
'analytics' => [
    'class' => 'modules\analytics\Module',
],
```

#### `./config/web.php` — секция `$diConfigs`

```php
__DIR__ . '/../modules/analytics/config/di.php',
```

*(Роутинг на PHP не регистрируется, так как API обслуживается FastAPI).*

#### `./config/migration_namespaces.php`

```php
'modules\\analytics\\infrastructure\\migrations',
```

### 6.2. Подписка на события (`GlobalEventDispatcher`)

В `modules/analytics/Module.php` метод `bootstrap()` регистрирует слушателей:

```php
$globalDispatcher->addListener(TaskCreatedEvent::class, [TaskAnalyticsListener::class, 'handleTaskCreated']);
$globalDispatcher->addListener(TaskMovedToColumnEvent::class, [TaskAnalyticsListener::class, 'handleTaskMovedToColumn']);
// ... для всех событий из п. 3.3
```

Каждый слушатель записывает событие в `analytics_action_log` и отправляет его в Redis через `RedisEventPublisher`.

### 6.3. Запуск Python-сервиса (Docker Compose)

Из одного образа `./services/analytics/Dockerfile` запускаются два контейнера:

```yaml
services:
  analytics-api:
    build: ./services/analytics
    command: uvicorn app.main:app --host 0.0.0.0 --port 8000
    env_file: ./services/analytics/.env
    depends_on: [mysql, redis]

  analytics-worker:
    build: ./services/analytics
    command: python -m app.worker
    env_file: ./services/analytics/.env
    depends_on: [mysql, redis]
```

### 6.4. Проксирование в Nginx

```nginx
location /api/analytics/ {
    proxy_pass http://analytics-api:8000;
    proxy_set_header Host $host;
    proxy_set_header Authorization $http_authorization;
    proxy_set_header X-Real-IP $remote_addr;
}
```

---

## 7. Критерии завершённости

1. **Все таблицы миграций** созданы и применяются через `php yii migrate` (см. п. 5.4).
2. **PHP-слушатели** подписаны на все доменные события из п. 3.3, пишут сырые данные в `analytics_action_log` и отправляют сообщения в Redis.
3. **Python-воркер** (`analytics-worker`) запускается, обрабатывает очередь событий, корректно завершается по `SIGTERM`.
4. **Python FastAPI** (`analytics-api`) покрывает все 5 разрезов аналитики (user, company, project, board, system).
5. **КТУ** рассчитывается корректно с учётом SP и сложности.
6. **Dwell time** корректно считается для каждой колонки.
7. **Полный пересчёт (`rebuild`)** работает идемпотентно по данным `analytics_action_log` и не теряет данные.

---

## 8. Критерии приёмки результатов

### 8.1. Покрытие тестами (≥70%)

- **Python-сервис (`pytest --cov=app`)**: покрытие кода не менее 70%.
- **Обязательные сценарии тестирования:**
  - Событие из Redis → обработка воркером → запись в БД (сквозной тест)
  - Расчёт dwell time при перемещении задачи
  - Расчёт КТУ с SP и без SP
  - GET-запросы по каждому разрезу аналитики (через `httpx.AsyncClient` / `TestClient`)
  - Rebuild analytics (полный пересчёт, проверка идемпотентности)
  - Обработка некорректных/пустых данных (валидация Pydantic, возврат `400`/`422`)
  - Concurrency: два воркера не дублируют записи (идемпотентные upsert-операции)

### 8.2. Swagger-документация (OpenAPI)

- Генерируется автоматически средствами FastAPI на основе Pydantic-схем (`/api/analytics/docs` и `/api/analytics/openapi.json`).
- Описаны все параметры запросов, модели ответов и коды ошибок.

### 8.3. Соответствие кодстайлу

- **Python (`./services/analytics/`):** проходит `ruff check .`, `ruff format --check .` и `mypy app` без ошибок.
- **PHP (`./modules/analytics/`):** `declare(strict_types=1);`, проходит `composer lint` и `composer unclestan:6`.

### 8.4. Документация

- `services/analytics/README.md` — описание сервиса, переменные окружения, запуск API, воркера и скриптов.
- `docs/modules/analytics/` — расширенная документация (`architecture.md`, `api.md`, `events.md`, `calculations.md`).

### 8.5. Обработка ошибок и отказоустойчивость

| Ситуация                                    | Поведение                                                                                                                                                                                   |
|---------------------------------------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| Redis недоступен                            | PHP пишет событие в `analytics_action_log` и логирует ошибку Redis; воркер при восстановлении добирает данные или запускается rebuild; API работает напрямую с MySQL (graceful degradation) |
| MySQL недоступен                            | API возвращает `503 Service Unavailable`; воркер ретраит с экспоненциальной задержкой                                                                                                       |
| Некорректный период (start > end, future)   | `400 Bad Request` / `422 Unprocessable Entity`                                                                                                                                              |
| Пользователь / проект / компания не найдены | `404 Not Found`                                                                                                                                                                             |
| Нет данных за период                        | Пустые коллекции, `200 OK`                                                                                                                                                                  |
| Задача без SP и без complexity              | Исключается из расчёта КТУ (не ошибка)                                                                                                                                                      |
| Повторный rebuild                           | Идемпотентен: результаты перезаписываются, дубликаты не создаются                                                                                                                           |
| Воркер падает во время обработки            | Сообщение не подтверждается (`XACK` не вызван) и обрабатывается повторно (at-least-once); запись в БД идемпотентна                                                                          |

---

## 9. Этапы реализации и дедлайны (20 дней)

| Этап   | Название                                               | Стек    | Дней  | Дедлайн  | Результат                                                  |
|--------|--------------------------------------------------------|---------|-------|----------|------------------------------------------------------------|
| **1**  | **Проектирование и утверждение ТЗ v1.2**               | —       | 1     | День 1   | Утверждённое ТЗ                                            |
| **2**  | **PHP-сборщик: миграции, AR, слушатели, Redis push**   | PHP     | 3     | День 4   | Таблицы БД созданы, события пишутся в `action_log` и Redis |
| **3**  | **Каркас Python-сервиса, Docker, SQLAlchemy-модели**   | Python  | 2     | День 6   | `Dockerfile`, `config.py`, `db.py`, `repositories.py`      |
| **4**  | **Redis-воркер и EventProcessor**                      | Python  | 3     | День 9   | `worker.py`, `event_processor.py`, `php_client.py`         |
| **5**  | **Калькуляторы (Dwell Time, Task Load, КТУ, Summary)** | Python  | 4     | День 13  | Все модули в `app/calculators/`                            |
| **6**  | **Сервис пересчёта (Rebuild) и CLI-скрипты**           | Python  | 2     | День 15  | `rebuild_service.py`, `scripts/*.py`                       |
| **7**  | **REST API (FastAPI-роутеры, Pydantic-схемы, Nginx)**  | Python  | 2     | День 17  | Все эндпоинты по 5 разрезам + OpenAPI                      |
| **8**  | **Документация и ревью**                               | —       | 1     | День 18  | `README.md`, `docs/modules/analytics/`                     |
| **9**  | **Тестирование (pytest, coverage ≥70%, ruff, mypy)**   | Python  | 2     | День 20  | Покрытие ≥70%, все тесты и линтеры зелёные                 |

### 9.1. Диаграмма Ганта (PlantUML)

<p align="center">
  <img src="https://www.plantuml.com/plantuml/png/bPJFIkj05CRtUOgpkujBGvFszjwxgs95Dn9QmKLn4TEXLai2oLZihgqWI8KY28BB-WB-CLAYhQzmveqycJ8GieZZPd88v_lExvkPf1vnD-HTr-VSSCBWX7aSvAi8xB9TArbsgMmRRSi4V10JVCPOZF0DNp769Ium1fpZ7Gmiqpw4lXkHp8AEEpJQjWdEZbCIOtp2bHY9A-fE01U07rIzaCkZkAHgeNILL1VzHAX0NGvQWByYO7x7Q5UezvvSHfZGEWPdo8y37tx3Lk2TiZ0jDXMLBQaqDLaW_HWAgsegruCWN7is1ipdT2mUYw8WpEsKXY0Bf9L0iVnPD-ExkCP4ND1p9YOonpGD48i9-L0WXLILIFgwB9b63eLLCw79Zivw_KwBXOEUnz8DfIrEfEidkK_p1wSZoS9e9r1CVqtOfeaRpYuq6wrze882x7Lx_dcEfRWrmw33hCR_8zvRN4bMmiCbqSgR9MQvBxAeCpEza59D_KzUSup5E6L9wOYAsCGDETFroWN_jZqplWXJZQ_J8dzPNm00" alt="I am file" />
  <br />
</p>

### 9.2. Риски и зависимости

| Риск                                              | Вероятность | Влияние | Митигация                                                |
|---------------------------------------------------|-------------|---------|----------------------------------------------------------|
| Изменение модели событий в PHP-модулях            | Средняя     | Высокое | Единый JSON-контракт событий между PHP и Python          |
| Расхождение схем БД между Yii2-миграциями и ORM   | Средняя     | Среднее | Автоматические интеграционные тесты на реальной схеме БД |
| Redis недоступен                                  | Низкая      | Среднее | Запись в `analytics_action_log` не зависит от Redis      |
| КТУ не совпадает с ожиданиями                     | Средняя     | Среднее | Чёткая формула в документации, unit-тесты                |

---

## Приложение A. Список API-эндпоинтов (FastAPI)

### A.1. Аналитика пользователя

| Метод | Путь                                      | Описание                             |
|-------|-------------------------------------------|--------------------------------------|
| GET   | `/api/analytics/users/{userId}/summary`   | Сводка по пользователю               |
| GET   | `/api/analytics/users/{userId}/actions`   | Действия пользователя (с пагинацией) |
| GET   | `/api/analytics/users/{userId}/task-load` | Нагрузка по задачам                  |
| GET   | `/api/analytics/users/{userId}/projects`  | Количество проектов                  |
| GET   | `/api/analytics/users/{userId}/companies` | Количество компаний                  |

### A.2. Аналитика проекта

| Метод | Путь                                             | Описание               |
|-------|--------------------------------------------------|------------------------|
| GET   | `/api/analytics/projects/{projectId}/summary`    | Сводка по проекту      |
| GET   | `/api/analytics/projects/{projectId}/dwell-time` | Время задач в колонках |
| GET   | `/api/analytics/projects/{projectId}/ktu`        | КТУ участников проекта |

### A.3. Аналитика компании

| Метод | Путь                                           | Описание             |
|-------|------------------------------------------------|----------------------|
| GET   | `/api/analytics/companies/{companyId}/summary` | Сводка по компании   |
| GET   | `/api/analytics/companies/{companyId}/members` | Аналитика участников |

### A.4. Аналитика доски

| Метод | Путь                                         | Описание                     |
|-------|----------------------------------------------|------------------------------|
| GET   | `/api/analytics/boards/{boardId}/summary`    | Сводка по доске              |
| GET   | `/api/analytics/boards/{boardId}/dwell-time` | Время задач в колонках доски |

### A.5. Системная аналитика

| Метод | Путь                            | Описание              |
|-------|---------------------------------|-----------------------|
| GET   | `/api/analytics/system/summary` | Глобальная сводка     |
| GET   | `/api/analytics/system/actions` | Активность по системе |

### A.6. КТУ

| Метод | Путь                                      | Описание                          |
|-------|-------------------------------------------|-----------------------------------|
| GET   | `/api/analytics/ktu/projects/{projectId}` | КТУ по проекту                    |
| GET   | `/api/analytics/ktu/users/{userId}`       | КТУ пользователя по всем проектам |

### A.7. Управление

| Метод | Путь                     | Описание                          |
|-------|--------------------------|-----------------------------------|
| POST  | `/api/analytics/rebuild` | Полный пересчёт аналитики (admin) |

---

## Приложение B. Форматы ответов

Все ответы FastAPI приводятся к стандартному формату DTO ядра (`item`, `items`, `error`).

### B.1. Пример сводки пользователя

```json
{
  "item": {
    "userId": 42,
    "totalActions": 1523,
    "actionsByType": {
      "task.created": 210,
      "task.moved": 890,
      "task.assigned": 45,
      "comment.added": 378
    },
    "taskLoad": {
      "total": 12,
      "active": 5,
      "completed": 7
    },
    "activeProjects": 3,
    "companies": 2,
    "ktuSummary": [
      { "projectId": 1, "projectName": "Project A", "ktu": 34.5 },
      { "projectId": 2, "projectName": "Project B", "ktu": 18.2 }
    ],
    "periodStart": "2026-11-01",
    "periodEnd": "2026-11-30"
  }
}
```

### B.2. Пример dwell time колонок

```json
{
  "items": [
    {
      "columnId": 10,
      "columnName": "To Do",
      "avgDwellSeconds": 86400,
      "avgDwellHuman": "1 day",
      "taskCount": 45
    },
    {
      "columnId": 11,
      "columnName": "In Progress",
      "avgDwellSeconds": 172800,
      "avgDwellHuman": "2 days",
      "taskCount": 30
    },
    {
      "columnId": 12,
      "columnName": "Done",
      "avgDwellSeconds": null,
      "avgDwellHuman": "final",
      "taskCount": 120
    }
  ]
}
```

---

## Приложение C. Команды консоли (Python)

| Команда                                                       | Назначение                         |
|---------------------------------------------------------------|------------------------------------|
| `python -m app.worker`                                        | Запуск воркера обработки очереди   |
| `python scripts/rebuild_analytics.py`                         | Полный пересчёт всей аналитики     |
| `python scripts/calculate_ktu.py --project-id=X`              | Расчёт КТУ для конкретного проекта |
| `python scripts/calculate_ktu.py --all`                       | Расчёт КТУ для всех проектов       |