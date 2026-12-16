# Состояние перезапуска (16.12.2026)

## Что сделано
- Включены компоненты Windows: `Microsoft-Windows-Subsystem-Linux`, `VirtualMachinePlatform`, `Microsoft-Hyper-V-All`.
- Установлены WSL 3.0.5 и Docker Desktop 4.102.0.
- В `docker-compose.yml` сервис `telegram-bot-api` получил healthcheck и мягкую зависимость
  (`condition: service_started`, `required: false`), добавлен скрипт `scripts/start-live.ps1`.
- В `app/main.py` добавлено ожидание готовности Bot API (`_wait_for_telegram_api`), чтобы бот
  не падал в цикле, пока контейнер `telegram-bot-api` ещё стартует.
- Создана задача планировщика `UzbekSTTBot` — при входе в систему (через 45 сек)
  автоматически запускает `scripts/start-live.ps1`.

## Почему перезагрузка
После включения VirtualMachinePlatform/ Hyper-V службы `vmcompute` и `hcs` ещё не созданы
(Windows: «ожидается перезагрузка»). Без них Docker Desktop не может поднять движок.

## После перезагрузки
1. Дождаться входа в систему: задача `UzbekSTTBot` сама поднимет Docker Desktop и стек
   `postgres + redis + telegram-bot-api + bot`.
   Если Docker Desktop при первом запуске попросит принять лицензию/войти — принять.
2. Проверить:
   - `http://127.0.0.1:8080/readyz` → `database: ok`, `redis: ok`, `worker_alive: true`
   - в Telegram: `/start`, затем отправить файл > 20 MB.
3. Логи: `docker compose logs -f bot`

Отключить автозапуск: `Unregister-ScheduledTask -TaskName UzbekSTTBot -Confirm:$false`
