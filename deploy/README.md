# Развёртывание

Файлы здесь написаны, но не запускались ни разу. Все шаги выполняет человек.

## Шаги

1. Установить пакет и `claude`: `uv sync` в `/opt/agent-orchestrator`, `claude` по пути из `config.toml`
   (`claude_bin` должен совпадать с путём в sudoers: абсолютный путь).
2. `sudo deploy/install.sh /usr/local/bin/claude`. Скрипт создаёт пользователей `orchestrator` и `agent`,
   группу `orchestrator-ui`, правило sudoers, каталоги и unit.
   Правило: `orchestrator` без пароля запускает от `agent` только `claude`, `git`, `/bin/sh`, `/usr/bin/env`
   и `/bin/kill`; `Defaults:orchestrator !use_pty` оставляет процессы агента без pty.
3. Один раз войти под `agent` и выполнить `claude` для авторизации (подписка, не API-ключ).
4. Заполнить `/etc/agent-orchestrator/env`: `AO_GITHUB_TOKEN` (права на PR и push), `AO_TELEGRAM_TOKEN`.
5. Проверить конфиг: `agent-orchestrator check-config --config /etc/agent-orchestrator/config.toml`.
6. Добавить пользователей приложения в группу сокета: `sudo usermod -aG orchestrator-ui <user>`.
7. `sudo systemctl enable --now agent-orchestrator`, затем `ao project list`.

## Заметки

- Сокет `/run/agent-orchestrator/api.sock` с правами 0660 и группой `orchestrator-ui` (группа ставится при старте, если она есть).
- Токены только в `env`, не в `config.toml`. В логи они не попадают.
- Остановка (`systemctl stop`): текущая попытка прерывается, состояние задачи не меняется, шаг идёт заново после старта.
- Сообщение о падении сервиса: раскомментировать `OnFailure=` в unit и создать `agent-orchestrator-failed@.service`.
