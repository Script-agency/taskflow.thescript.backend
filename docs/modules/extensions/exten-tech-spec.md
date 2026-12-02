# Модуль внешних расширений (Extensions) — Техническое задание

> **Версия:** 1.1  
> **Дата:** 2026-11-30  
> **Статус:** Проект  
> **Базовый документ:** ТЗ v1.0

---

## История изменений

| Версия  | Дата        | Изменения                                                                                                                                                                                                                                                                                                                                                              |
|---------|-------------|------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 1.0     | 2026-11-30  | Первоначальная редакция                                                                                                                                                                                                                                                                                                                                                |
| 1.1     | 2026-11-30  | Все ASCII-схемы заменены на PlantUML (контекст, компоненты, последовательности, классы, развёртывание, Gantt); добавлены разделы «Безопасность», «Производительность и масштабирование», «Распределение ролей в команде», «Открытые вопросы и допущения»; добавлены JSON Schema манифеста и матрица совместимости контракта; зафиксирована оценка трудозатрат (405/81) |

---

## 1. Преамбула

### 1.1. Назначение документа

Настоящий документ описывает архитектуру, состав и процесс реализации модуля **Extensions** для CRM-системы TASKFLOW. Модуль предназначен для создания унифицированного механизма подключения внешних расширений (extension-плагинов), написанных на **Python** или **Node.js**, к ядру CRM через единый прокси-контракт взаимодействия.

### 1.2. Общий контекст

Система TASKFLOW CRM построена на принципах DDD, Clean Architecture и CQRS. В текущей реализации вся функциональность жёстко встроена в PHP/Yii2-модули. Отсутствует механизм, позволяющий подключать внешние сервисы (расширения) без модификации ядра.

Модуль внешних расширений решает эту проблему: он предоставляет:

- **Единый прокси-контракт** (Interaction Contract) — стандартизированный протокол обмена данными между ядром CRM и внешними расширениями.
- **Реестр расширений** — механизм регистрации, обнаружения и управления жизненным циклом расширений.
- **Асинхронную загрузку** — расширения не блокируют основной пайп запросов ядра.
- **Прокси-маршрутизацию** — единый API-шлюз, направляющий запросы к зарегистрированным расширениям.

Расширения размещаются в директории `./services/<extension>/bin/` и после пересборки проекта автоматически регистрируются и становятся доступны через единый контракт.

### 1.3. Сроки и трудозатраты

На реализацию модуля отводится **20 календарных дней** с момента утверждения настоящего ТЗ. Этапы и дедлайны — см. раздел 9.

**Оценка трудозатрат:** ≈**405 астрономических часов** на команду из 5 человек (≈**81 астр. ч на человека**), что соответствует 108 академическим часам отработки практики на каждого студента (коэффициент перевода 0,75).

### 1.4. Целевая аудитория

- **Разработчики расширений** — внешние команды и разработчики, создающие расширения для CRM.
- **Администраторы системы** — управление установленными расширениями, мониторинг.
- **DevOps-инженеры** — контейнеризация, CI/CD для расширений.

---

## 2. О модуле

### 2.1. Назначение

Модуль `extensions` предназначен для:

1. **Регистрации расширений** — автоматическое обнаружение расширений в директории `./services/<extension>/bin/`.
2. **Управления жизненным циклом** — запуск, остановка, мониторинг состояния расширений.
3. **Проксирования запросов** — маршрутизация HTTP-запросов из CRM к расширениям через единый контракт.
4. **Асинхронной коммуникации** — обработка событий CRM через Event Bus, доставка уведомлений расширениям.
5. **Предоставления API для расширений** — SDK/клиент для доступа к данным CRM из расширения (через API базового сервиса или прокси).

### 2.2. Принципы работы

- **Асинхронность** — расширения не участвуют в синхронном пайпе HTTP-запроса ядра. Взаимодействие — через очередь событий и REST API прокси.
- **Слабая связанность** — ядро CRM не имеет жёстких зависимостей от расширений. Расширения подключаются через контракт.
- **Изолированность** — каждое расширение работает в собственном контейнере/процессе. Падение расширения не влияет на ядро.
- **Автообнаружение** — расширение достаточно поместить в `./services/<имя>/bin/`, и после пересборки оно будет обнаружено и зарегистрировано.
- **Интероперабельность** — расширения могут быть написаны на Python или Node.js; прокси-модуль обеспечивает единый формат обмена (JSON over HTTP + Event Stream).

### 2.3. Функциональные возможности

#### 2.3.1. Реестр расширений (Extension Registry)

| Функция                             | Описание                                                               |
|-------------------------------------|------------------------------------------------------------------------|
| Автоматическое обнаружение          | Сканирование `./services/*/bin/` при старте / пересборке               |
| Регистрация в БД                    | Сохранение метаданных расширения (имя, версия, эндпоинты, статус)      |
| Health check                        | Периодическая проверка доступности расширения (ping)                   |
| Graceful start/stop                 | Управление жизненным циклом расширения                                 |
| Метрики и мониторинг                | Статистика запросов, ошибок, времени ответа                            |

#### 2.3.2. Прокси-контракт (Interaction Contract)

| Функция                             | Описание                                                               |
|-------------------------------------|------------------------------------------------------------------------|
| HTTP-прокси                         | Проксирование REST-запросов к расширениям по единому маршруту          |
| Event Bridge                        | Подписка на доменные события CRM и доставка в расширения               |
| Auth Proxy                          | Проброс аутентификации/авторизации (JWT-токен)                         |
| Contract Versioning                 | Согласование версии контракта между ядром и расширением                |

#### 2.3.3. SDK для расширений

| Функция                             | Описание                                                               |
|-------------------------------------|------------------------------------------------------------------------|
| Python SDK                          | Клиентская библиотека для расширений на Python                         |
| Node.js SDK                         | Клиентская библиотека для расширений на Node.js                        |
| API Client                          | Доступ к API ядра CRM (чтение задач, проектов, пользователей и т.д.)   |
| Event Listener                      | Подписка на события CRM из расширения                                  |

### 2.4. Вне объёма

Следующие функции **не входят** в объём модуля Extensions v1.1:

- Маркетплейс расширений (UI для поиска и установки).
- Hot-reload расширений без пересборки контейнеров.
- WebSocket / SSE для real-time коммуникации (только REST + Event Queue).
- Расширения на языках, отличных от Python и Node.js.
- Автоматическое тестирование расширений сторонними разработчиками.
- Графический интерфейс управления расширениями — только API и CLI.
- Динамическое выделение портов (используется фиксированный пул из манифеста).
- Мультиверсионное сосуществование одного расширения (одно имя = одна версия).

---

## 3. Архитектура

### 3.1. Контекстная диаграмма

<p align="center">
  <img src="https://www.plantuml.com/plantuml/png/RL31Zfim4BtxAwQSTWzRf1vxg1RORLTgiuj8fAfIBWwCmC7Oo3PfKDH_hx53P98eYfXvyzvutdlMXYepT9nyCWrs23sdJ13TCj5JHJiePTTBWSAipSWH59Q6YffZGEbfsT8QhmdaZ4EqITO_l__w-0rPiOBietYDu4GkY-sSwbR3IbO3nmYe1WU4Z5p9lLsy8CrOoCjiISKOqivGo7ezJ9zqq5lny8FB7UKEUM6wfwPiK3qwfIMGXUneK6WcnNm6FEHlUVo7iIzUO0bsiFHMOCsqKQCZsERArN64GWu6bPlxyiwfYbMrj-FBa98CfW6toX6cblopF-9ZVNhwvfpCSLs0EQkvjtzV-nU8a1L2j4PrO2N22dK3CRp8iaK5xsZ-IjMw1ztavEX1Hf3OSFFHD58yReNsMtHCunqJSrZ9ZIYredUBVTxhKBKBLUcDAhlxL1cAiYaG7wypwOx-2c-RJKwyuH36ANLDN6TXVslOfOik8yyegg7Z_m40" alt="I am file" />
  <br />
</p>

### 3.2. Компонентная архитектура

<p align="center">
  <img src="https://www.plantuml.com/plantuml/png/PP71RXCn443l_eeX9pXKbJXoG8KGr4ChXJGAGbKEhdVO7SLhhyQp9Il4YIkVm6TmG-8RqZ_2q_L2b9vstkpupNXyaSIozAqtpwJ15g7pbe99EmgTPTk2YsqN0mQvaS4ZC3gneVPeJ6VTpjO8iyFFmv_3huVlXzyFFs2n5mo9OaZmV7cvFFz4zFB53BwQVoAOhR2c93pCm2R8aF_UlgFauZtoi3MtL_GPtU0ymhKDkGNdt2LQBmtC6tIxhVbcZdrBZli1Lh4NP7MMKBKQgKPSCshMwoNCFM6GJ6_wh7mV-OlbwbIwkDVFMwQgHfMMKAKt_LroJ7UFnWyzzWWVcUGHLoWym5MioPqQvp48MoUmiPugAt4SThvHvmPPjrOkc7ku1bjRyAaeHJzEfR6UnxsygieEjoDwIbB295Rwz1zOpfF4xbHyZSBaLEezkcd0AQlhn9Hh4yAQMiow1NDaM5b1LMMPlkRPsUjyALCUGIbdJLdVX3ht1CUbfTbKVfowm53rhVyB" alt="I am file" />
  <br />
</p>

### 3.3. Поток HTTP-запроса через прокси

<p align="center">
  <img src="https://www.plantuml.com/plantuml/png/TP11Qnin48Nl-XNJd6A8sT2cbn1CWWbn2mqcc9P2ByDgwXNHQbHfDl7--yvQyR9RcejipVlUqxozpO99kjQR3z9GIn0zkc2m5awmzew2cAY4grt4873sk7VXy2kStss_m0CAlMA_E0FCS1Jcx4_dFi9TZ8hV7uH2TXmoV6FRUIec5UUMRU93_yITK3e2vU-SUQAzovBw0j1-hcv4ulXQQN04D-ivDpAwtRQNXaFroFPjBnMDAMPOhaetk8Q7-nrK65r51wbk0hQqgcuYIhCo1L5MAodvczCh9clqfiEt6ZgtBYjVDwPCPfgkbmdIS9tAj5VDCpzt4SgR1hq0dVQ7mABlTS429t01Qt4lP0RVSXe_OcEuggMZgbUNLr31vyjFXdocIVfxSIq9MXI4yuQpN43af6VDGP9QlbCQt8j9aSrQNPlTRWk9_dIKnUX4v_gj_n4qaj1gmlMOjtmfWHSW_4pwy_N7Rc46w_8KdIX73faqThxfAFolzoXIiEPMZwxrVm40" alt="I am file" />
  <br />
</p>

### 3.4. Поток событий (Event Bridge)

<p align="center">
  <img src="https://www.plantuml.com/plantuml/png/RP51RnCn48Nl_XL3JecKAA9mue2gaefBW1QGk4IgPktPhbMllNZ6LVBlcJZ9XXKSLXhF-_p6R_QM1REKFfWtqb5FC0JqqGpQzDOF60Lcdr8c-99S2JG3P3YUfyJda1eCzwyKPUDvGB4TvShU5PwY5RhBtZtJrhDGF8ENmvJ-Jixp_LuLzYa-5YfKwLhzntX3mRzIFlnA-ULiV2gdxEYuY_E7WtGfhhycHujwGKNZKB119fXj2DrgIoAK5Gxf-GHjje_6rCMiFXv3mWTmv-H0nvSORQesvb8W9l7jmOmTLMiEbIZ-hbMRCX3QRXUvD6opRyW1NLvhAgxtQgZgQPEIFPbJOoArFZf0AxeG6Dqocv3IC0ww0DSPLoTTXDeyVFln4zPFJpKL6moYRjOICynlzlk5EMAhlmThrr1WJOC-b4om1l4zfIB_ifHpodNcT26P91zW_WvGXFf1UBcBj1zIf2WU0pHeNrBRmbjUtl3oFIyCHLU_gvV-8tN2LYXNFq-iEJiiBEJChSAb3ty0" alt="I am file" />
  <br />
</p>

Гарантии доставки:

- **At-least-once**: событие может быть доставлено повторно (расширение обязано обрабатывать дубликаты по `eventId`).
- **Порядок не гарантируется** между событиями одного типа.
- **Максимум 3 попытки** доставки; после — dead-letter (лог + опциональная ручная переотправка).

### 3.5. Обнаружение и регистрация расширения

<p align="center">
  <img src="https://www.plantuml.com/plantuml/png/TP91RnCn48Nl_XMcfnOftJi7L21KGhGYKAcdIcYwEsq7TiUMnud8l-V5wpWiKY-HFUzpvhsdlR9CAM-dqRt9BponZoE9EkfpIFx3CE4S0KWlaJJxiqytNnuqlaI_5_7y9xEQ1BLk4El3ZbENjdhcoJp0vSjh6TdsbdbQLtPVmEkx9NTBAaziUKF9E1NaTlEVYQ0vmU8zZJ8GdCuRxvVKvwEx7_mibkiwN1pUq2CPOzd-xllDWoB8pnQcOEkFopzRX_utfqqAFPl18ZrNRxFWNEdAhzuVWljt7ZKud310GDoj9_MN7HBj17_HlUqUHJi7xKWyYGv-gk4lVrdGMKLwg31Zx71SLRwX_f1cHb41XDtS2fyVYGj7OpxneeLmW5VDBwSKqkmOipaCKd0CALUHHpJMdZOVtxxMvMWMrrJAvlJFTWZGKIdaRKG5kOrAUHYNhz3tGJE9Od8UOfQWD5wuogpQXXC59nYTKhJbFBmInR4ExWe_-EB_0W00" alt="I am file" />
  <br />
</p>

### 3.6. Контракт взаимодействия (Interaction Contract)

#### 3.6.1. Регистрационный манифест расширения

Каждое расширение должно содержать файл `manifest.json` в корне своей директории:

```json
{
  "name": "my-extension",
  "version": "1.0.0",
  "description": "Описание расширения",
  "language": "python",
  "entrypoint": "main.py",
  "port": 8081,
  "contractVersion": "1.0",
  "endpoints": {
    "api": "/api/ext/my-extension",
    "health": "/health",
    "events": "/__events"
  },
  "subscribedEvents": [
    "TaskCreatedEvent",
    "TaskUpdatedEvent"
  ],
  "permissions": {
    "readTasks": true,
    "readProjects": false,
    "writeTasks": false
  }
}
```

#### 3.6.2. Формат запроса к расширению (через прокси)

```http
GET /api/ext/<extension-name>/<path>?<query>
Headers:
X-Contract-Version: 1.0
X-Extension-Token: <shared-secret>
Authorization: Bearer <user-jwt>
X-User-Id: <user-id>

Body: (для POST/PUT/PATCH) — произвольный JSON
```

#### 3.6.3. Формат ответа расширения

```json
{
  "success": true,
  "data": { },
  "error": null,
  "meta": {
    "extension": "my-extension",
    "version": "1.0.0",
    "processingTime": 12
  }
}
```

#### 3.6.4. Формат события (доставка в расширение)

```http
POST /__events
Content-Type: application/json

{
"eventId": "evt_abc123",
"eventType": "TaskCreatedEvent",
"timestamp": "2025-07-19T12:00:00Z",
"payload": {
"taskId": 42,
"projectId": 7,
"createdBy": 15
}
}
```

### 3.7. События, на которые подписывается модуль Extensions

Модуль Extensions сам подписывается на все доменные события через `GlobalEventDispatcher`, и перенаправляет их в расширения, которые указали соответствующие типы событий в `subscribedEvents` манифеста.

| Событие                      | Модуль-источник | Назначение                        |
|------------------------------|-----------------|-----------------------------------|
| `TaskCreatedEvent`           | tasks           | Уведомление о новой задаче        |
| `TaskUpdatedEvent`           | tasks           | Обновление задачи                 |
| `TaskMovedToColumnEvent`     | tasks           | Перемещение задачи по колонкам    |
| `TaskAssignedEvent`          | tasks           | Назначение исполнителя            |
| `TaskDeletedEvent`           | tasks           | Удаление задачи                   |
| `ProjectCreatedEvent`        | projects        | Создание проекта                  |
| `ProjectUpdatedEvent`        | projects        | Обновление проекта                |
| `CompanyCreatedEvent`        | company         | Создание компании                 |
| `CompanyMemberAddedEvent`    | company         | Добавление участника компании     |

**Реализация подписки:** если существующий `GlobalEventDispatcher` поддерживает wildcard (`addListener('*', ...)`), используется он; иначе — фиксированный список событий собирается при bootstrap из манифестов зарегистрированных расширений (см. п. 11.4 «Открытые вопросы»).

### 3.8. Диаграмма классов домена

<p align="center">
  <img src="https://www.plantuml.com/plantuml/png/TLJ1Rjim3BtxAxGU1yJOUHYo1bc06LYN8Hrw6NPWP3PHOai2HGNhrlrxQI5GxKH53mtVuoCVHIQtWO4uzbtrZlVOe_8T65k5ex4U27gbEmXXmKnc6naRxUoz-OlgGrLvq4VOeRffNI-Q6YqRVhfH_wgaKQi_Z3OOPmMPATEgZwfpTYUVBVGeKP2YAJuXfRmHr6BGP3nVm1tONPIcOmmjqvDtnl8OzOw6M509n3KJQ7x8ZPPJH7820ySWLFPzdv3KeKtr9-pg30xIk1tSRh5TdL3IiezVlmSdIBq9WsGW3i7PioCm5gbfS_PdmVS87U-_GU3b7lLHk1OOsVGuPTUN518vkiCGngyp49fGqje5ZmG2HzzUm__bxsgl9-WYhhS7r3mi5stiBzz8uERxOlcpULXLvt-hpMQzaNBv62wUBHq5U9Ezvl7624xVCzUxt5-griF1KTvvRsoEhcqqRPAasNBvylo4tWN3Zj9jIpcaHz2ecbniapCcUl2-CnfOCkhX7D-I_o2dCOGxi2AZOifNPh_i35gUT33saI0mHSsHyFMhzsLRydRcd3uYJNkUgQ5B5hwsAmsgwdgkCbwzDOpwz5pNvPQbuL9wqKPn8Z7nF2_leSgWUZ-RZVTUPF8b5zdHsOxusMn-zJDoYxQDVVS2" alt="I am file" />
  <br />
</p>

### 3.9. Диаграмма развёртывания

<p align="center">
  <img src="https://www.plantuml.com/plantuml/png/NLBDZjCm4BxxAOPm0QGqRH6qv81sGu4YiLLWTmz8N8RQQKrIEx9TjH7gXHC7JZm9Gbe1Gi0hk6_4f0dTRHKfyNm_tun7ER4EZLik2dRBpSL2G5cWLCpcKfLeS05ASm4VM8BJV6RqKl4dkj06RcV3x566BD662zDY3wU31mFEDepXr14G-2_-jx_QVgBt3_yJ_5__n__QVlRVwVlDVzr-z5Tr7G1Qk6HiroiOwMak38orTG5rRa27DiyAlGgLS2jjyhVgJgjBZEGpSVTQgcPIhOa_JL_0StHYXHMnr65I4wq8ov8awJYDtaZPR_ZJigGGD4vcD3y4JzTEA2krid2c-R8G0TkqTh5suQ8AnNz5dLMvkLPmlzFhDN5aJm_odg5rDDHXYgQr6x9F2Ecyjz3lxjsJOpSTgzhDqU4xj9HmLfs_UWd3JdVd6IKtgDU2Imk3bjfLR4CFkuGmVDmi0s8ONroavn1XAICQ9xh76gAMrFk8TnJ1TK5WSwiOviwLSHGTxo4UTeUzczh9WRQvRItgxqMZP7ziXZmHYjCF-Gy0" alt="I am file" />
  <br />
</p>

---

## 4. Технологии

### 4.1. Базовый стек (ядро модуля)

| Компонент                      | Технология                             | Назначение                            |
|--------------------------------|----------------------------------------|---------------------------------------|
| **Язык (прокси-модуль)**       | PHP 8.1+                               | Основной язык модуля Extensions       |
| **Фреймворк**                  | Yii2 2.0.45+                           | DI, Console, AR                       |
| **База данных**                | MySQL 8.0                              | Реестр расширений, метрики            |
| **Кэш / очередь**              | Redis 7.0                              | Event Bridge, очередь событий         |
| **HTTP-клиент**                | Yii2 HttpClient / Guzzle               | Прокси-запросы к расширениям          |
| **Документация API**           | Swagger-PHP 5.8 (zircote/swagger-php)  | OpenAPI                               |
| **Тесты**                      | Codeception 4/5                        | Unit + API                            |
| **Статический анализ**         | PHPStan 2.2                            | Качество кода                         |
| **Code Style**                 | PHP-CS-Fixer 3.95                      | PSR-12                                |

### 4.2. Технологии расширений

| Компонент                      | Технология          | Назначение                            |
|--------------------------------|---------------------|---------------------------------------|
| **Язык расширений (опция 1)**  | Python 3.11+        | Язык разработки расширения            |
| **Веб-фреймворк (Python)**     | FastAPI / Flask     | HTTP-сервер расширения                |
| **Язык расширений (опция 2)**  | Node.js 20+         | Язык разработки расширения            |
| **Веб-фреймворк (Node.js)**    | Express / Fastify   | HTTP-сервер расширения                |
| **SDK Python**                 | requests + pydantic | Клиент для взаимодействия с CRM       |
| **SDK Node.js**                | axios + zod         | Клиент для взаимодействия с CRM       |

### 4.3. Инфраструктура

| Компонент                     | Технология      | Назначение                           |
|-------------------------------|-----------------|--------------------------------------|
| **Контейнеризация**           | Docker 24+      | Изоляция расширений                  |
| **Оркестрация**               | Docker Compose  | Управление сервисами расширений      |
| **CI/CD**                     | GitHub Actions  | Сборка, тестирование, деплой         |
| **Supervisor**                | supervisor      | Управление процессами воркеров       |

### 4.4. Документирование

- Документация по примеру существующих модулей (`docs/modules/extensions/`).
- Swagger-аннотации для всех эндпоинтов API модуля.
- README модуля с описанием назначения и команд.
- README шаблона расширения для разработчиков.

---

## 5. Структура файлов и папок модуля

### 5.1. Модуль Extensions (PHP/Yii2)

```text
modules/extensions/
├── Module.php
├── README.md
├── config/
│   ├── di.php
│   └── routing.php
├── domain/
│   ├── entity/
│   │   └── Extension.php
│   ├── valueObject/
│   │   ├── ExtensionId.php
│   │   ├── ExtensionStatus.php
│   │   ├── ExtensionEndpoint.php
│   │   └── ContractVersion.php
│   ├── repository/
│   │   └── IExtensionRepository.php
│   └── event/
│       └── ExtensionRegisteredEvent.php
├── application/
│   ├── command/
│   │   ├── DiscoverExtensionsCommand.php
│   │   ├── StartExtensionCommand.php
│   │   ├── StopExtensionCommand.php
│   │   └── ProcessExtensionEventCommand.php
│   ├── query/
│   │   ├── GetExtensionQuery.php
│   │   ├── ListExtensionsQuery.php
│   │   └── GetExtensionStatusQuery.php
│   ├── handler/
│   │   ├── DiscoverExtensionsHandler.php
│   │   ├── StartExtensionHandler.php
│   │   ├── StopExtensionHandler.php
│   │   ├── ProcessExtensionEventHandler.php
│   │   ├── GetExtensionHandler.php
│   │   ├── ListExtensionsHandler.php
│   │   └── GetExtensionStatusHandler.php
│   ├── dto/
│   │   ├── ExtensionDto.php
│   │   ├── ExtensionStatusDto.php
│   │   └── ExtensionEventDto.php
│   ├── service/
│   │   ├── ExtensionRegistry.php
│   │   ├── ExtensionLauncher.php
│   │   ├── HealthChecker.php
│   │   ├── EventDistributor.php
│   │   └── ContractValidator.php
│   └── port/
│       ├── IExtensionProcessManager.php
│       └── IExtensionHttpClient.php
├── infrastructure/
│   ├── client/
│   │   ├── HttpExtensionClient.php
│   │   └── DockerProcessManager.php
│   ├── queue/
│   │   ├── RedisExtensionQueue.php
│   │   └── ExtensionQueueJob.php
│   ├── listener/
│   │   └── EventBridgeListener.php
│   ├── worker/
│   │   └── EventDeliveryWorker.php
│   ├── repository/
│   │   └── DbExtensionRepository.php
│   ├── persistence/
│   │   └── ExtensionAR.php
│   ├── discovery/
│   │   ├── FilesystemDiscovery.php
│   │   └── ManifestParser.php
│   └── migrations/
│       └── m260719_000001_create_extensions_table.php
└── presentation/
├── controller/
│   ├── ExtensionProxyController.php
│   ├── ExtensionAdminController.php
│   └── ExtensionEventController.php
└── request/
├── RegisterExtensionRequest.php
└── ExtensionActionRequest.php
```

### 5.2. SDK для расширений (Python)

```text
sdk/python/
├── setup.py
├── pyproject.toml
├── README.md
├── taskflow_ext/
│   ├── __init__.py
│   ├── client.py
│   ├── events.py
│   ├── models.py
│   ├── contract.py
│   └── exceptions.py
└── examples/
└── simple_extension/
├── manifest.json
├── main.py
└── requirements.txt
```

### 5.3. SDK для расширений (Node.js)

```text
sdk/nodejs/
├── package.json
├── README.md
├── tsconfig.json
├── src/
│   ├── index.ts
│   ├── client.ts
│   ├── events.ts
│   ├── contract.ts
│   ├── types.ts
│   └── errors.ts
└── examples/
└── simple-extension/
├── manifest.json
├── server.ts
└── package.json
```

### 5.4. Директория сервисов (расширений)

```text
services/
├── _template/
│   ├── bin/
│   │   ├── manifest.json
│   │   ├── main.py
│   │   ├── Dockerfile
│   │   └── requirements.txt
│   └── README.md
├── example-python/
│   └── bin/
│       ├── manifest.json
│       ├── main.py
│       ├── Dockerfile
│       └── requirements.txt
└── example-node/
└── bin/
├── manifest.json
├── server.js
├── Dockerfile
└── package.json
```

### 5.5. Таблицы БД

#### `ext_extension`

| Колонка            | Тип                                | Описание                             |
|--------------------|------------------------------------|--------------------------------------|
| id                 | INT UNSIGNED AUTO_INCREMENT PK     | Первичный ключ                       |
| name               | VARCHAR(128) NOT NULL UNIQUE       | Уникальное имя расширения            |
| version            | VARCHAR(32) NOT NULL               | Версия                               |
| description        | TEXT NULL                          | Описание                             |
| language           | VARCHAR(16) NOT NULL               | python / node                        |
| entrypoint         | VARCHAR(256) NOT NULL              | Путь к точке входа                   |
| port               | INT UNSIGNED NOT NULL              | Внутренний порт расширения           |
| contract_version   | VARCHAR(16) NOT NULL               | Версия контракта                     |
| status             | ENUM('inactive','active','error')  | Статус                               |
| endpoints_api      | VARCHAR(512) NULL                  | API-эндпоинт (JSON)                  |
| endpoints_health   | VARCHAR(512) NULL                  | Health-эндпоинт                      |
| endpoints_events   | VARCHAR(512) NULL                  | Events-эндпоинт                      |
| subscribed_events  | JSON NULL                          | Список подписанных событий           |
| permissions        | JSON NULL                          | Разрешения                           |
| container_id       | VARCHAR(128) NULL                  | ID Docker-контейнера                 |
| health_last_check  | DATETIME NULL                      | Время последней проверки             |
| health_last_ok     | DATETIME NULL                      | Время последнего успешного ответа    |
| error_message      | TEXT NULL                          | Последняя ошибка                     |
| created_at         | DATETIME NOT NULL                  | Время регистрации                    |
| updated_at         | DATETIME NOT NULL                  | Время обновления                     |
| INDEX (status)     |                                    |                                      |
| INDEX (name)       |                                    |                                      |

---

## 6. Процесс подключения модуля

### 6.1. Регистрация модуля Extensions в системе

#### `config/modules.php`

```php
'extensions' => [
'class' => 'modules\extensions\Module',
'controllerNamespace' => 'modules\extensions\presentation\controller',
],
```

#### `config/web.php` — секция `$diConfigs`

```php
__DIR__ . '/../modules/extensions/config/di.php',
```

#### `config/web.php` — секция `urlManager.rules`

```php
require __DIR__ . '/../modules/extensions/config/routing.php',
```

#### `config/console.php`

```php
__DIR__ . '/../modules/extensions/config/di.php',
```

#### `config/migration_namespaces.php`

```php
'modules\\extensions\\infrastructure\\migrations',
```

### 6.2. DI-контейнер (`config/di.php`)

Файл `modules/extensions/config/di.php` регистрирует:

- **Репозитории:** `IExtensionRepository` → `DbExtensionRepository`
- **Сервисы:** `ExtensionRegistry`, `ExtensionLauncher`, `HealthChecker`, `EventDistributor`, `ContractValidator`
- **Порты:** `IExtensionProcessManager` → `DockerProcessManager`, `IExtensionHttpClient` → `HttpExtensionClient`
- **Слушатели:** `EventBridgeListener` — подписка на `GlobalEventDispatcher`
- **Discovery:** `FilesystemDiscovery`, `ManifestParser`
- **Хендлеры:** все хендлеры команд и запросов
- **Очередь:** `RedisExtensionQueue`

### 6.3. Подписка на события (GlobalEventDispatcher)

В `config/di.php` или в `bootstrap()` методе Module:

```php
$globalDispatcher->addListener('*', [EventBridgeListener::class, 'handleEvent']);
```

Либо подписка на конкретные события, которые указаны хотя бы в одном манифесте расширения.

### 6.4. Регистрация нового расширения

**Шаг 1.** Создать директорию расширения:

```bash
mkdir -p services/my-extension/bin/
```

**Шаг 2.** Создать `services/my-extension/bin/manifest.json` (см. п. 3.6.1).

**Шаг 3.** Создать точку входа (main.py / server.js), реализующую контракт.

**Шаг 4.** Запустить команду обнаружения:

```bash
php yii extensions/discover/run
```

**Шаг 5.** (Опционально) Пересобрать Docker Compose:

```bash
docker-compose up -d --build
```

После пересборки расширение автоматически запускается в контейнере, прокси-модуль обнаруживает его и начинает маршрутизировать запросы.

### 6.5. Прокси-маршрутизация

Все запросы к расширениям проходят через единый эндпоинт:

```text
/api/ext/<extension-name>/<path>
```

Примеры:

| Метод | Путь                                    | Назначение                         |
|-------|-----------------------------------------|------------------------------------|
| GET   | `/api/ext/my-extension/v1/resource`     | Прокси-запрос к расширению         |
| POST  | `/api/ext/my-extension/v1/action`       | Прокси-запрос с телом              |
| GET   | `/api/extensions/admin/list`            | Список зарегистрированных          |
| POST  | `/api/extensions/admin/register`        | Ручная регистрация                 |
| POST  | `/api/extensions/admin/stop/{name}`     | Остановка расширения               |
| POST  | `/api/extensions/admin/start/{name}`    | Запуск расширения                  |

### 6.6. Proxy (Nginx)

Для маршрутизации запросов к расширениям через единый API-гейтвей:

```nginx
location /api/ext/ {
proxy_pass http://app:8080;
proxy_set_header Host $host;
proxy_set_header X-Real-IP $remote_addr;
}
```

Внутри модуля Extensions прокси-контроллер перенаправляет запрос к конкретному контейнеру расширения по имени сервиса Docker.

### 6.7. Docker Compose — интеграция расширений

```yaml
# docker-compose.yml (дополнение)
services:
# ... существующие сервисы

ext-my-extension:
build:
context: ./services/my-extension/bin
dockerfile: Dockerfile
container_name: ext-my-extension
restart: unless-stopped
ports:
- "8081:8081"
environment:
- CRM_API_URL=http://app:8080
- EXTENSION_TOKEN=${EXTENSION_TOKEN}
depends_on:
- app
networks:
- taskflow-network
```

---

## 7. Критерии завершённости

1. **Реестр расширений** — таблица `ext_extension` создана, миграции применяются.
2. **Автоматическое обнаружение** — команда `php yii extensions/discover/run` находит все расширения в `./services/*/bin/`.
3. **Прокси-маршрутизация** — запросы `/api/ext/<name>/**` корректно перенаправляются к соответствующему расширению.
4. **Контракт взаимодействия** — версионирование, валидация манифеста, обработка ошибок.
5. **Event Bridge** — доменные события CRM доставляются подписанным расширениям.
6. **SDK Python** — опубликован клиент для расширений на Python.
7. **SDK Node.js** — опубликован клиент для расширений на Node.js.
8. **Health Check** — периодическая проверка доступности расширений, обновление статуса.
9. **Docker-изоляция** — каждое расширение запускается в отдельном контейнере.
10. **CLI-команды** — `extensions/discover/run`, `extensions/list`, `extensions/status`, `extensions/start`, `extensions/stop`.

---

## 8. Критерии приёмки результатов

### 8.1. Покрытие тестами (≥70%)

- **Unit-тесты**: не менее 70% покрытия кода модуля (измеряется PHPUnit с clover / pcov).
- **API-тесты (Codeception)**: покрытие всех эндпоинтов модуля.
- **Обязательные сценарии тестирования:**
  - Обнаружение нового расширения в файловой системе
  - Регистрация расширения в БД
  - Прокси-запрос к расширению (200, 404, 500)
  - Доставка события в расширение
  - Health check (OK / timeout / error)
  - Graceful start/stop расширения
  - Валидация манифеста (корректный / некорректный)
  - Версионирование контракта (совместимая / несовместимая версия)
  - Обработка недоступного расширения (503)
  - Список расширений (пустой / с данными)

### 8.2. Swagger-документация (OpenAPI)

- Все эндпоинты аннотированы `#[OA\Get]`, `#[OA\Post]`, `#[OA\Schema]` и т.д.
- Генерация swagger.json: `GET docs/swagger/json` включает модуль Extensions.
- Описаны все параметры запросов, тела ответов, коды ошибок.

### 8.3. Соответствие кодстайлу

- `declare(strict_types=1);` в каждом PHP-файле.
- Соответствие `PSR-12` (согласно `docs/specification/code-style.md`).
- Проходит `composer lint` без ошибок.
- Проходит `composer unclestan:6` (PHPStan level 6).

### 8.4. Документация по примеру проекта

- `modules/extensions/README.md` — краткое описание модуля, архитектура, команды.
- `docs/modules/extensions/` — расширенная документация:
  - `architecture.md` — схема потоков данных (PlantUML-исходники + рендер)
  - `api.md` — описание эндпоинтов с примерами запросов/ответов
  - `contract.md` — спецификация контракта взаимодействия
  - `events.md` — список событий и механизм доставки
  - `discovery.md` — процесс обнаружения и регистрации
  - `sdk-python.md` — руководство по Python SDK
  - `sdk-nodejs.md` — руководство по Node.js SDK
  - `docker.md` — контейнеризация расширений
  - `worker.md` — запуск, мониторинг, супервизор

### 8.5. Дополнительно

- Миграции протестированы на чистой БД (`php yii migrate`).
- Docker Compose-шаблон для расширения работает.
- Примеры расширений (Python + Node.js) включены в репозиторий.

### 8.6. Обработка ошибок и отказоустойчивость

| Ситуация                                       | Поведение                                                                                         |
|------------------------------------------------|---------------------------------------------------------------------------------------------------|
| Расширение недоступно (timeout)                | Прокси возвращает `503 Service Unavailable`; статус расширения → `error`                          |
| Манифест расширения некорректен                | Расширение не регистрируется; ошибка логируется; CLI показывает причину                           |
| Версия контракта несовместима                  | Прокси возвращает `426 Upgrade Required` с указанием ожидаемой версии                             |
| Расширение не отвечает на health check         | После N неудачных попыток → статус `error`; автоматический restart (опционально)                  |
| Event Bridge не может доставить событие        | Retry 3 раза с экспоненциальной задержкой (1s, 2s, 4s); после исчерпания → dead-letter            |
| Docker-контейнер расширения упал               | Docker Compose `restart: unless-stopped` перезапускает; статус обновляется при следующем check    |
| Некорректный запрос к прокси                   | `400 Bad Request`                                                                                 |
| Расширение не найдено                          | `404 Not Found`                                                                                   |
| Дублирующееся имя расширения                   | Ошибка регистрации; существующее расширение не перезаписывается                                   |
| Дубликат события в расширении                  | Расширение обязано обрабатывать идемпотентно по `eventId`; at-least-once гарантия                 |
| Rebuild/перерегистрация                        | Идемпотентна: upsert по `name`; старые метаданные перезаписываются                                |

---

## 9. Этапы реализации и дедлайны (20 дней)

| Этап   | Название                                              | Дней  | Дедлайн    | Результат                                                               |
|--------|-------------------------------------------------------|-------|------------|-------------------------------------------------------------------------|
| **1**  | **Проектирование и утверждение ТЗ**                   | 1     | День 1     | Утверждённое ТЗ                                                         |
| **2**  | **Создание каркаса модуля Extensions**                | 2     | День 3     | Module.php, config/, структура папок, миграция `ext_extension`          |
| **3**  | **Реестр расширений + автообнаружение**               | 3     | День 6     | ExtensionRegistry, FilesystemDiscovery, ManifestParser, CLI-команды     |
| **4**  | **Прокси-маршрутизация (ExtensionProxyController)**   | 3     | День 9     | Прокси-контроллер, HTTP-клиент, маршрутизация `/api/ext/<name>/**`      |
| **5**  | **Event Bridge + очередь**                            | 3     | День 12    | EventBridgeListener, RedisExtensionQueue, EventDeliveryWorker           |
| **6**  | **Docker-изоляция + управление контейнерами**         | 2     | День 14    | DockerProcessManager, шаблон Dockerfile, docker-compose-расширение      |
| **7**  | **SDK Python + SDK Node.js + примеры**                | 3     | День 17    | SDK-библиотеки, примеры расширений (Python + Node.js), README           |
| **8**  | **Swagger + документация**                            | 1     | День 18    | Аннотации, docs/, README модуля, документация SDK                       |
| **9**  | **Тесты (unit + api)**                                | 2     | День 20    | Покрытие ≥70%, все тесты зелёные                                        |

### 9.1. Диаграмма Ганта

<p align="center">
  <img src="https://www.plantuml.com/plantuml/png/fPJFgjD05CRtUOhZIaKIRdBrghkBtAu4ARWiBePcI5Fhf6J6Fztr3wXGeKl1ZT8dgAMfeMfyXJDlv9dGWP15dIA5q7REz_k-BpdaMYgMguG9fRnRQi1VSHYFM2gyRfuDULz1VIuXkeYk_33oBqBFwuK1u5SznGeBFEWvblNtBMxmDvPO09QW5_J_5WiwsUCE2tkoniylOCGa8KE8sSJhHGJxWXiQFD1r1lYBM3kzm9zw1PrtYWkPPa9QLMHKqkjTakmR5kGmqtCzXNj0zbiohUZpdUo8I92zjRRwowF-lkr03MPO-cHh51-DobJ27_JxFLLRjPKF0kYyuKB1apoD4swSA_sXhbfGy4_j-Qi0RhB-IvxxDRKonOxaLgU70Jo_UGhTYHfaWhZFifW7GsaS_X2zf8paefTjXqUaUykIXETcT5TtMj0mLTTpMwDrsnzJ__NnxYtXpckHAXApSNgtbShz2TbTOGh-TqLkI-0YFlyfDpCuvxPcxYlHj3axe_LpMAI6Ytiuop-rU0toFsDOdljwDkWdGbYku_eseEv9hCM9RMzmtP9Ow3LTwXVdNm00" alt="I am file" />
  <br />
</p>

### 9.2. Риски и зависимости

| Риск                                                    | Вероятность  | Влияние  | Митигация                                                               |
|---------------------------------------------------------|--------------|----------|-------------------------------------------------------------------------|
| Изменение модели событий в ядре CRM                     | Средняя      | Высокое  | Версионирование событий, адаптеры в EventBridgeListener                 |
| Docker-окружение недоступно на staging/prod             | Низкая       | Среднее  | Fallback-режим: прямой запуск процесса (без Docker)                     |
| Несовместимость версий SDK с API CRM                    | Средняя      | Среднее  | Версионирование SDK, CI-тесты совместимости                             |
| Производительность при 10+ расширениях                  | Низкая       | Среднее  | Пул соединений, кэширование маршрутов, асинхронная доставка событий     |
| Задержки при доставке событий через Redis-очередь       | Низкая       | Низкое   | Retry-механизм, мониторинг глубины очереди, алерты                      |
| Wildcard `addListener('*')` не поддерживается ядром     | Средняя      | Среднее  | Fallback: динамическая подписка на список событий из манифестов         |

---

## 10. Модель безопасности

### 10.1. Аутентификация прокси

- Все прокси-запросы к расширениям сопровождаются заголовком `X-Extension-Token` (shared secret), значение задаётся переменной окружения `EXTENSION_TOKEN` и не хранится в репозитории.
- Значение токена генерируется при первичной настройке (`openssl rand -hex 32`) и ротируется по регламенту эксплуатации.
- Расширение обязано отклонять запросы без корректного `X-Extension-Token` (ответ `401 Unauthorized`).

### 10.2. Авторизация и permissions

- `Authorization: Bearer <user-jwt>` пробрасывается из ядра в расширение без изменения.
- `X-User-Id` пробрасывается только после валидации JWT ядром.
- `permissions` из манифеста используются прокси-слоем как декларативная декларация минимально необходимых прав; фактическое ограничение доступа к данным CRM — на стороне API ядра по JWT-скоупам.
- Расширение не должно полагаться на `permissions` как на средство защиты — это контрактная декларация для аудита.

### 10.3. Изоляция

- Каждое расширение запускается в отдельном Docker-контейнере.
- Порты расширений **не публикуются** на хост; доступ только внутри `taskflow-network`.
- Расширения не имеют доступа к MySQL/Redis ядра напрямую — только через HTTP API прокси.
- Health-эндпоинт расширения доступен только внутри Docker-сети.

### 10.4. Секреты и ротация

- `EXTENSION_TOKEN` хранится в `.env`/секретах CI, не коммитится.
- JWT-секреты ядра не передаются расширениям.
- Ротация `EXTENSION_TOKEN` — плановая (раз в N месяцев) и внеплановая (при компрометации); процедура: обновить секрет → перезапустить контейнеры расширений → перезапустить прокси.

---

## 11. Производительность и масштабирование

### 11.1. Таймауты и лимиты

| Параметр                            | Значение по умолчанию | Настраивается |
|-------------------------------------|-----------------------|---------------|
| Таймаут прокси-запроса к расширению | 10 с                  | да            |
| Таймаут health check                | 2 с                   | да            |
| Периодичность health check          | 30 с                  | да            |
| Размер тела прокси-запроса          | 1 МБ                  | да            |
| Max concurrent requests на ext      | 20                    | да            |
| Retry доставки события              | 3 (1s, 2s, 4s)        | да            |
| TTL события в очереди               | 24 ч                  | да            |

### 11.2. Метрики и мониторинг

- Счётчики: количество прокси-запросов, ошибок (4xx, 5xx), таймаутов по каждому расширению.
- Гистограммы: время ответа прокси, время health check.
- Очередь: глубина, скорость обработки, количество retry, dead-letter count.
- Дашборд: статус каждого расширения (active/error), последняя успешная проверка.

### 11.3. Масштабирование

- Горизонтальное масштабирование прокси-модуля за счёт stateless-природы (состояние в MySQL/Redis).
- Воркеров `EventDeliveryWorker` можно запускать несколько; блокировка по имени расширения — через Redis-lock.
- При росте числа расширений (>20) — вынести прокси в отдельный сервис с собственным пулом соединений.

### 11.4. Открытые вопросы к ядру CRM

| Вопрос                                                                                   | Влияние                                     | Решение / допущение                                                                       |
|------------------------------------------------------------------------------------------|---------------------------------------------|-------------------------------------------------------------------------------------------|
| Поддерживает ли `GlobalEventDispatcher` wildcard-подписку (`'*'`)?                       | Подписка EventBridgeListener на все события | Если нет — при bootstrap собираем список типов событий из манифестов и подписываемся явно |
| Как ядро валидирует JWT? Пробрасываем ли токен как есть или обмениваем на service-token? | Модель auth-проксирования                   | Пробрасываем как есть; валидация — на стороне API ядра                                    |
| Есть ли централизованный сервис секретов (Vault, KMS)?                                   | Хранение `EXTENSION_TOKEN`                  | Если нет — `.env` + секреты CI                                                            |
| Один порт на расширение или динамическое выделение?                                      | Манифест и Docker-сеть                      | Фиксированный пул 8081–8099; проверка уникальности при регистрации                        |

---

## 12. Распределение ролей в команде (5 человек × 81 астр. ч)

| Роль                            | Зона ответственности                                            | Основные артефакты                                                                            |
|---------------------------------|-----------------------------------------------------------------|-----------------------------------------------------------------------------------------------|
| **Team Lead / PM**              | Планирование, коммуникация, снятие блокеров, приёмка            | Бэклог, отчёт по практике, координация спринтов                                               |
| **Backend A (PHP)**             | Реестр, discovery, proxy-router, admin-API                      | `ExtensionRegistry`, `FilesystemDiscovery`, `ExtensionProxyController`, `HttpExtensionClient` |
| **Backend B (PHP)**             | Event Bridge, worker, health-check, очереди                     | `EventBridgeListener`, `RedisExtensionQueue`, `EventDeliveryWorker`, `HealthChecker`          |
| **SDK / Integration Developer** | Python SDK, Node.js SDK, примеры расширений, Dockerfile-шаблоны | `sdk/python`, `sdk/nodejs`, `services/_template`, `services/example-*`                        |
| **DevOps / QA / Docs**          | Docker Compose, supervisor, CI, тест-кейсы, документация        | `docker-compose.yml`, `docs/modules/extensions/`, тест-сьюты                                  |

**Общие правила:**

- Роли — не жёсткие «касты»: все умеют запустить модуль и пример расширения, понимают контракт.
- Код-ревью обязательно (хотя бы выборочное).
- Ежедневный стендап 15 минут; демо в конце каждого спринта (неделя).
- Индивидуальный краткий отчёт (1–2 стр.) от каждого студента по итогам — что делал, чему научился, какие сложности.

---

## Приложение A. Список API-эндпоинтов

### A.1. Прокси-эндпоинты

| Метод  | Путь                                 | Описание                               |
|--------|--------------------------------------|----------------------------------------|
| GET    | `/api/ext/{name}/{path}`             | Прокси-запрос GET к расширению         |
| POST   | `/api/ext/{name}/{path}`             | Прокси-запрос POST к расширению        |
| PUT    | `/api/ext/{name}/{path}`             | Прокси-запрос PUT к расширению         |
| PATCH  | `/api/ext/{name}/{path}`             | Прокси-запрос PATCH к расширению       |
| DELETE | `/api/ext/{name}/{path}`             | Прокси-запрос DELETE к расширению      |

### A.2. Админ-эндпоинты

| Метод  | Путь                                          | Описание                                 |
|--------|-----------------------------------------------|------------------------------------------|
| GET    | `/api/extensions/admin/list`                  | Список всех зарегистрированных           |
| GET    | `/api/extensions/admin/view/{name}`           | Детали расширения                        |
| POST   | `/api/extensions/admin/discover`              | Запуск обнаружения                       |
| POST   | `/api/extensions/admin/register`              | Ручная регистрация                       |
| POST   | `/api/extensions/admin/start/{name}`          | Запуск расширения                        |
| POST   | `/api/extensions/admin/stop/{name}`           | Остановка расширения                     |
| POST   | `/api/extensions/admin/restart/{name}`        | Перезапуск расширения                    |
| DELETE | `/api/extensions/admin/unregister/{name}`     | Удаление расширения из реестра           |

### A.3. Эндпоинты событий (внутренние)

| Метод | Путь                                    | Описание                                |
|-------|-----------------------------------------|-----------------------------------------|
| POST  | `/api/extensions/internal/dispatch`     | Внутренний эндпоинт для ретрая событий  |

---

## Приложение B. Форматы ответов

Все ответы соответствуют стандартным DTO ядра (SuccessDto, ItemDto, CollectionDto, ErrorDto).

### B.1. Пример списка расширений

```json
{
  "items": [
    {
      "id": 1,
      "name": "my-extension",
      "version": "1.0.0",
      "description": "Моё расширение",
      "language": "python",
      "status": "active",
      "contractVersion": "1.0",
      "healthLastCheck": "2025-07-19T12:00:00Z",
      "healthLastOk": "2025-07-19T12:00:00Z",
      "createdAt": "2025-07-18T10:00:00Z"
    }
  ],
  "pagination": {
    "page": 1,
    "perPage": 20,
    "total": 1
  }
}
```

### B.2. Пример прокси-ответа

```json
{
  "success": true,
  "data": {
    "result": "data from extension"
  },
  "error": null,
  "meta": {
    "extension": "my-extension",
    "version": "1.0.0",
    "processingTime": 45
  }
}
```

### B.3. Пример ошибки прокси

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "EXT_UNAVAILABLE",
    "message": "Extension 'my-extension' is not available",
    "details": "Connection refused: http://ext-my-extension:8081/health"
  },
  "meta": {
    "extension": "my-extension",
    "version": null,
    "processingTime": 0
  }
}
```

---

## Приложение C. Команды консоли

| Команда                                       | Назначение                                    |
|-----------------------------------------------|-----------------------------------------------|
| `php yii extensions/discover/run`             | Обнаружение и регистрация новых расширений    |
| `php yii extensions/list`                     | Список зарегистрированных расширений          |
| `php yii extensions/status/{name}`            | Статус расширения                             |
| `php yii extensions/start/{name}`             | Запуск расширения (Docker)                    |
| `php yii extensions/stop/{name}`              | Остановка расширения                          |
| `php yii extensions/restart/{name}`           | Перезапуск расширения                         |
| `php yii extensions/event/deliver`            | Запуск воркера доставки событий               |

---

## Приложение D. Шаблон манифеста расширения

```json
{
  "name": "my-extension",
  "version": "1.0.0",
  "description": "Описание моего расширения",
  "language": "python",
  "entrypoint": "main.py",
  "port": 8081,
  "contractVersion": "1.0",
  "endpoints": {
    "api": "/api/ext/my-extension",
    "health": "/health",
    "events": "/__events"
  },
  "subscribedEvents": [
    "TaskCreatedEvent",
    "TaskUpdatedEvent",
    "ProjectCreatedEvent"
  ],
  "permissions": {
    "readTasks": true,
    "readProjects": true,
    "writeTasks": false,
    "readUsers": false
  }
}
```

---

## Приложение E. Шаблон Dockerfile для расширения

### Python

```dockerfile
FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8081

CMD ["python", "main.py"]
```

### Node.js

```dockerfile
FROM node:20-alpine

WORKDIR /app

COPY package*.json ./
RUN npm ci --only=production

COPY . .

EXPOSE 8081

CMD ["node", "server.js"]
```

---

## Приложение F. JSON Schema манифеста расширения

```json
{
  "$schema": "http://json-schema.org/draft-07/schema#",
  "title": "Extension Manifest",
  "type": "object",
  "required": ["name", "version", "language", "entrypoint", "port", "contractVersion", "endpoints", "subscribedEvents"],
  "additionalProperties": false,
  "properties": {
    "name": {
      "type": "string",
      "pattern": "^[a-z][a-z0-9-]{1,63}$",
      "description": "Уникальное имя расширения (kebab-case)"
    },
    "version": {
      "type": "string",
      "pattern": "^\\d+\\.\\d+\\.\\d+$"
    },
    "description": { "type": "string", "maxLength": 1024 },
    "language": { "type": "string", "enum": ["python", "node"] },
    "entrypoint": { "type": "string" },
    "port": { "type": "integer", "minimum": 8081, "maximum": 8099 },
    "contractVersion": { "type": "string", "pattern": "^\\d+\\.\\d+$" },
    "endpoints": {
      "type": "object",
      "required": ["health", "events"],
      "additionalProperties": false,
      "properties": {
        "api": { "type": "string" },
        "health": { "type": "string" },
        "events": { "type": "string" }
      }
    },
    "subscribedEvents": {
      "type": "array",
      "items": { "type": "string" },
      "uniqueItems": true
    },
    "permissions": {
      "type": "object",
      "additionalProperties": { "type": "boolean" }
    }
  }
}
```

---

## Приложение G. Матрица совместимости версий контракта

| Ядро \ Расширение  | 1.0     | 1.1                        | 2.0                      |
|--------------------|---------|----------------------------|--------------------------|
| **1.0**            | ✓       | ✓ (обратная совместимость) | ✗ (426 Upgrade Required) |
| **1.1**            | ✓       | ✓                          | ✗ (426)                  |
| **2.0**            | ✗ (426) | ✗ (426)                    | ✓                        |

**Правило:** ядро принимает расширения с `contractVersion.major ≤ ядро.major`; при несовпадении major — `426 Upgrade Required` с указанием поддерживаемых версий. Несовпадение minor допускается (считается обратно совместимым).

---