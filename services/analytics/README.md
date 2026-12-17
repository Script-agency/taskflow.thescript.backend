# Сервис аналитики TASKFLOW

Python 3.11 / FastAPI обрабатывает события PHP, хранит производные показатели в MySQL и отдаёт REST API. PHP записывает сырые события в `analytics_action_log` и публикует уведомления в Redis Streams. Обработка и пересчёт выполняются в Python.

## Быстрый запуск из корня репозитория

Нужны Docker Compose и свободные порты 3307, 6379 и 8000. Команды ниже поднимают сервис аналитики, MySQL и Redis. Для запросов с JWT и данных PHP дополнительно нужны работающий PHP backend, его миграции и публичный ключ.

1. Скопируйте `.env.example` в `.env`, а `services/analytics/.env.example` в `services/analytics/.env`. В корневом `.env` задайте `DB_USERNAME` и `DB_PASSWORD`. В файле аналитики задайте тот же логин/пароль в `MYSQL_DSN=mysql+aiomysql://<DB_USERNAME>:<DB_PASSWORD>@database:3306/crm`. Если пароль содержит специальные символы URL, закодируйте их. Файлы `.env` не коммитьте.
2. Запустите из корня:

   ```bash
   docker compose up -d --build database cache analytics-api analytics-worker
   docker compose ps
   curl http://localhost:8000/api/analytics/health
   ```

   Для запуска Swagger откройте `http://localhost:8000/api/analytics/docs`; схема доступна по `http://localhost:8000/api/analytics/openapi.json`. `200` с `status=ok` означает доступность MySQL и Redis; `200 degraded` означает отказ Redis при доступной MySQL, `503 degraded` — недоступность MySQL. Подъём контейнеров не создаёт таблицы аналитики.
3. Для работы с реальными данными выполните PHP-миграции, включая `modules/analytics/infrastructure/migrations`, в подготовленном PHP/Yii окружении. Для запросов к PHP включите `app` и `webserver` из корневого Compose; для `webserver` требуются TLS-файлы, перечисленные в `docker-compose.yml`. Поместите публичный ключ JWT в `keys/public.key` (Compose монтирует `keys` в API и воркер) либо настройте `JWT_PUBLIC_KEY`. Используйте тот же ключ, которым PHP/Passport проверяет JWT.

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

```bash
uvicorn app.main:app --host 0.0.0.0 --port 8000
python -m app.worker
python scripts/rebuild_analytics.py --project-id 42 --from 2026-12-01 --to 2026-12-15 --token '<JWT>'
python scripts/calculate_ktu.py --project-id 42 --from 2026-12-01 --to 2026-12-15 --token '<JWT>'
python scripts/calculate_ktu.py --all --token '<JWT>'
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
