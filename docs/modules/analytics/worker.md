# Воркер аналитики

Точка входа — `python -m app.worker`; в Compose это сервис `analytics-worker`. Воркер подключается к MySQL, PHP API и Redis Stream `analytics:events`, создаёт/использует группу `analytics-workers`, читает новые и забирает зависшие сообщения. Обработка направляется в калькуляторы через `EVENT_CALCULATOR_ROUTES`.

## Запуск и остановка

Из корня репозитория после настройки [`services/analytics/.env`](../../../services/analytics/README.md):

```bash
docker compose up -d analytics-worker
docker compose logs -f analytics-worker
docker compose stop --timeout 30 analytics-worker
```

При `SIGTERM` или `SIGINT` воркер завершает текущую обработку, не берёт новую пачку, закрывает Redis/PHP/MySQL соединения и пишет `Analytics worker stopped gracefully`. Не ставьте таймаут остановки меньше времени обработки вашего самого долгого события: принудительное завершение оставит неподтверждённое сообщение для повтора.

По умолчанию воркер читает до 10 сообщений за раз, блокирует чтение до 1 секунды и возвращает зависшие события после 60 секунд простоя. Ошибки подключения/обработки логируются, повторное подключение использует задержку от 1 до 30 секунд. Подтверждение `XACK` происходит только после успешной обработки. Это at-least-once доставка, поэтому повтор события допустим.

## Мониторинг

```bash
docker compose ps analytics-worker analytics-api cache database
docker compose logs --tail=100 analytics-worker
docker compose exec cache redis-cli XINFO GROUPS analytics:events
docker compose exec cache redis-cli XPENDING analytics:events analytics-workers
curl http://localhost:8000/api/analytics/health
```

`XPENDING` показывает число неподтверждённых сообщений; растущая очередь вместе с повторяющимися ошибками в логах требует проверить доступность MySQL/PHP API и валидность payload. `/health` проверяет MySQL и Redis API-сервиса, но не подтверждает, что воркер обработал каждое событие. После устранения причины воркер возвращает зависшие события и повторяет обработку. При ошибке публикации PHP пишет fallback-лог по пути `@runtime/logs/analytics_fallback.log`.

Для ручного восстановления показателей используйте `python scripts/rebuild_analytics.py --help` и [описание пересчёта](calculations.md). Контракт сообщений описан в [events.md](events.md).
