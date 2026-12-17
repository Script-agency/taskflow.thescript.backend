# Сервис аналитики TASKFLOW

Python 3.11 / FastAPI обрабатывает события PHP, хранит производные показатели в MySQL и отдаёт REST API. PHP записывает сырые события в `analytics_action_log` и публикует уведомления в Redis Streams. Обработка и пересчёт выполняются в Python.

## Быстрый запуск из корня репозитория

Нужны Docker Compose и свободные порты 3307, 6379 и 8000. Выполняйте команды из корня репозитория. Сначала поднимем API и проверим его состояние. Для обработки событий и защищённых запросов затем подключим PHP и ключ JWT.

1. Создайте файлы настроек. Если `.env` уже существует, сохраните его и проверьте значения вручную.

   Windows PowerShell

   ```powershell
   Copy-Item .env.example .env
   Copy-Item services/analytics/.env.example services/analytics/.env
   ```

   Linux/macOS

   ```bash
   cp -n .env.example .env
   cp -n services/analytics/.env.example services/analytics/.env
   ```

   В корневом `.env` задайте `DB_USERNAME` и `DB_PASSWORD`. В файле аналитики задайте тот же логин и пароль в `MYSQL_DSN=mysql+aiomysql://<DB_USERNAME>:<DB_PASSWORD>@database:3306/crm`. Если пароль содержит специальные символы URL, закодируйте их. Файлы `.env` не коммитьте.
2. Запустите из корня:

   ```bash
   docker compose up -d --build database cache analytics-api
   docker compose ps
   curl http://localhost:8000/api/analytics/health
   ```

   В PowerShell при необходимости используйте `curl.exe`. Пример успешного ответа — `{"status":"ok","mysql":"ok","redis":"ok"}`.

   Для запуска Swagger откройте `http://localhost:8000/api/analytics/docs`; схема доступна по `http://localhost:8000/api/analytics/openapi.json`. `200` с `status=ok` означает доступность MySQL и Redis; `200 degraded` означает отказ Redis при доступной MySQL, `503 degraded` — недоступность MySQL. Подъём контейнеров не создаёт таблицы аналитики.
3. Проверьте ответ. При первом запуске БД может ещё инициализироваться. Повторите `curl http://localhost:8000/api/analytics/health` через несколько секунд. Если ответ содержит `mysql: error`, проверьте `docker compose logs database analytics-api` и совпадение паролей в двух `.env`.
4. Для работы с данными подготовьте PHP/Yii по [руководству разработчика](../../docs/developer-guide.md). Укажите публичный ключ JWT в `keys/public.key` либо настройте `JWT_PUBLIC_KEY`. Используйте ключ вашего Passport. В корневом `.env` задайте `ANALYTICS_SERVICE_KEY` по инструкции в разделе «Доступ фонового сервиса к PHP». Для `webserver` нужны TLS-файлы из `docker-compose.yml`. После подготовки PHP запустите команды ниже.

   ```bash
   docker compose up -d --build app webserver
   docker compose exec app php yii migrate --interactive=0
   docker compose up -d --build analytics-worker
   docker compose logs --tail=100 analytics-worker
   ```

   Миграции изменяют выбранную БД. Выполняйте их только в подготовленном окружении разработки. Проверьте `PHP_API_URL` в `services/analytics/.env`, если адрес PHP отличается от `https://webserver`.

Окружение PHP и сертификаты описаны в [руководстве разработчика](../../docs/developer-guide.md). Запуск API и Swagger из шага 2 не требует готового PHP/Passport; защищённые методы и обработка событий требуют.

## Конфигурация

Образец: [`.env.example`](.env.example). Настройки читает `app/config.py`.

| Переменная | Назначение |
| --- | --- |
| `MYSQL_DSN` | Асинхронный URL MySQL/MariaDB; в Compose хост `database:3306` |
| `REDIS_URL` | Redis для очереди `analytics:events` и кэша |
| `PHP_API_URL`, `PHP_API_VERIFY_SSL` | URL PHP API и проверка его TLS-сертификата |
| `JWT_ALGORITHM`, `OAUTH2_CLIENT_ID` | Проверка токена и ожидаемый OAuth-клиент |
| `OAUTH2_PUBLIC_KEY_PATH`, `JWT_PUBLIC_KEY` | Путь к публичному ключу RS256 или его содержимое |
| `PHP_API_TOKEN` | Необязательный служебный токен для CLI/воркера, если токен не передан явно |
| `APP_ENV`, `DEBUG`, `DEBUG_LVL`, `LOG_LEVEL` | Режим приложения и логирование |
| `ANALYTICS_TIMEZONE` | Часовой пояс для дат аналитики; пустое значение использует локальную дату |

## Команды

### Доступ фонового сервиса к PHP

Для обработки событий и полного пересчёта проектов разных владельцев задайте
в корневом `.env` переменную `ANALYTICS_SERVICE_KEY` со случайным секретом
длиной не менее 32 символов. Например, сгенерируйте значение командой
`python -c "import secrets; print(secrets.token_urlsafe(32))"`.
Docker Compose передаёт одно значение PHP, API и воркеру. Не коммитьте секрет
и используйте защищённое соединение между сервисами.

При заданном ключе фоновые задачи читают только разрешённые данные через
`GET /analytics/internal-data`. Обычные пользовательские запросы продолжают
использовать JWT и проверки прав PHP. Без ключа внутренний маршрут недоступен,
а фоновые запросы используют прежний механизм `PHP_API_TOKEN`, если он задан.
Для полного пересчёта этот пользовательский токен может не иметь доступа
ко всем проектам. После изменения ключа пересоздайте контейнеры `app`,
`analytics-api` и `analytics-worker`.

Из корня репозитория:

```bash
docker compose up -d analytics-api analytics-worker
docker compose logs -f analytics-api analytics-worker
docker compose stop analytics-worker
docker compose up -d analytics-worker
```

Локально из `services/analytics` создайте виртуальное окружение и установите зависимости. Для интеграционных тестов нужны отдельные MySQL и Redis с настройками из `.env` и таблицами аналитики.

```bash
python -m venv .venv
```

Активируйте окружение. На Windows используйте `.venv\Scripts\Activate.ps1`, на Linux/macOS — `source .venv/bin/activate`. Затем установите зависимости через `python -m pip install -r requirements-dev.txt`.

Для API и воркера используйте отдельные терминалы из `services/analytics`.

```bash
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

```bash
python -m app.worker
```

Для разового пересчёта замените ID, даты и `<JWT>` своими значениями. Команды изменяют показатели в выбранной БД.

```bash
python scripts/rebuild_analytics.py --project-id 42 --from 2026-12-01 --to 2026-12-15 --token '<JWT>'
python scripts/calculate_ktu.py --project-id 42 --from 2026-12-01 --to 2026-12-15 --token '<JWT>'
python scripts/calculate_ktu.py --all --token '<JWT>'
```

Для проверки кода используйте отдельную тестовую БД и Redis.

```bash
ruff check .
ruff format --check .
mypy app/
pytest --cov=app --cov-report=term-missing
```

`rebuild_analytics.py` поддерживает `--batch-size`, `--lock-timeout`, `--skip-redis` и `--skip-php`; последний режим берёт доступные данные только из журнала и не заменяет запросы к PHP, если нужен полный снимок. Оба CLI берут токен из `PHP_API_TOKEN`, если `--token` не задан. Посмотрите `--help` перед запуском пересчёта.

## Документация

- [Архитектура](../../docs/modules/analytics/architecture.md)
- [API и примеры](../../docs/modules/analytics/api.md)
- [События и контракт Redis](../../docs/modules/analytics/events.md)
- [Формулы](../../docs/modules/analytics/calculations.md)
- [Воркер и мониторинг](../../docs/modules/analytics/worker.md)
