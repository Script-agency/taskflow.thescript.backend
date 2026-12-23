# TaskFlow Backend — быстрый локальный запуск на Windows 11

Это локальная dev-конфигурация для запуска через Docker Desktop. Она использует PostgreSQL (как указано в исходном `.env.example`), Redis и HTTP на `http://localhost:8080`. HTTPS и сертификаты для локального старта не нужны.

## 1. Требования
- Windows 11 x64.
- Docker Desktop с включённым WSL 2 backend.
- Не запускайте одновременно старую копию проекта на тех же портах 8080.

Установите Docker Desktop: https://www.docker.com/products/docker-desktop/ и запустите его. Дождитесь статуса Engine running.

## 2. Запуск
1. Распакуйте этот архив в короткий путь без кириллицы, например `C:\Projects\TaskFlow`.
2. Откройте PowerShell в папке, где лежит `docker-compose.yml`.
3. Выполните:

```powershell
docker compose up -d --build
```

Первая сборка может занять несколько минут, нужен интернет для загрузки образов и Composer-пакетов.

4. Проверьте контейнеры:

```powershell
docker compose ps
```

5. Посмотрите логи, если какой-то сервис не запустился:

```powershell
docker compose logs --tail=100 app db webserver cache
```

6. Примените миграции:

```powershell
docker compose exec app php yii migrate --interactive=0
```

7. Откройте в браузере:

`http://localhost:8080`

## 3. Полезные команды

```powershell
# Остановить контейнеры, сохранив данные БД и Redis
docker compose down

# Запустить снова
docker compose up -d

# Смотреть логи в реальном времени
docker compose logs -f

# Проверить состояние
docker compose ps

# Проверить PHP и расширения
docker compose exec app php -v
docker compose exec app php -m

# Установить/восстановить Composer-зависимости внутри контейнера
docker compose exec app composer install

# Проверки из composer.json
docker compose exec app composer lint
docker compose exec app composer unclestan:6
```

## 4. Сброс локальной базы (УДАЛИТ ВСЕ ДАННЫЕ БД)
Только если вы осознанно хотите начать с чистой локальной БД:

```powershell
docker compose down -v
docker compose up -d --build
```

Затем снова выполните миграции. Не используйте `down -v`, если в базе есть нужные данные.

## 5. Важно
- `.env` содержит тестовые локальные учётные данные. Не используйте их на сервере и не публикуйте файл.
- Это dev-запуск; проект может требовать внешние сервисы/ключи для отдельных функций (OAuth, email и т.п.).
- В исходном проекте Dockerfile устанавливал `pdo_mysql`, хотя `.env.example` указывает PostgreSQL. Здесь добавлен `pdo_pgsql` и PostgreSQL-сервис.
- Исходный Nginx ожидал отсутствующие TLS-сертификаты; для простого локального запуска конфигурация переведена на HTTP.
- Модуль `extensions` из `EXT-01-03.zip` добавлен в конфигурацию web/console и список пространств миграций.
- Если `docker compose up` завершился ошибкой, пришлите полный вывод ошибки и результат `docker compose ps`.
