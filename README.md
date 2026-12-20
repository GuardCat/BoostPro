# Boost PRO

Учебный проект интенсива **Boost Pro** Школы Вани Замесина.

## Что внутри

- `AGENTS.md` — правила работы в репозитории (без системных установок, Python через `uv`, секреты в `.env`, git-правила).
- `README.md` — этот файл: краткий перечень содержимого проекта.
- `.gitignore` — исключения: `.venv/`, `.env`, кэши Python, файлы ОС и редакторов.
- `.env` — локальные секреты (не в репозитории): `UNO_API_KEY` и переменные для запуска.
- `.memory/` — внутренняя память проекта: факты, журнал работ, шпаргалка по серверу
  (`infra/uno-server.md`). **Вне git**, локальная; правила ведения — в `.memory/README.md`
  и в `AGENTS.md`.
- `scripts/ssh-boostpro.sh` — подключение к серверу: будит его через API (он засыпает после
  ~10 минут простоя) и открывает `ssh`; параметры хоста берёт из API, ключ — из `.env`.
- `1-server-and-agent/` — материалы Воркшопа 1 «Сервер и агент» (исходники школы, не правим):
  `what-to-do.md` — план занятия и задания 1–7; `skills/new-vps-setup` — скилл базовой
  защиты VPS (диагностика, UFW, Fail2ban); `skills/server-runtime` — скилл установки Hermes
  на VPS и службы 24/7; `tools/telegram_access.py` — резервный доступ к `my.telegram.org`
  через `hosts`.
- `2-personal-agent/` — материалы Воркшопа 2 «Свой Джарвис» (исходники школы, не правим):
  `what-to-do.md` — план занятия и задания 1–8; `prompts/` — памятки (`assistant-rules.md`,
  `about-me-interview.md`, `my-task.md`); `skills/` — учебные скиллы (`mail`, `calendar`,
  `metrics`, `research`, `voice-input`, `pc-link`, `brief-schedule-interview`);
  `data/` — учебные данные (`metrics.csv`, `inbox-sample/`, `calendar-sample.ics`,
  `unsafe-message.txt`).
- `3-telegram-bot-and-office/` — материалы Воркшопа 3 «Telegram-бот и офис» (исходники школы,
  не правим): `what-to-do.md` — план занятия и задания 1–6; `skills/` — учебные скиллы
  (`task`, `office`, `telegram-source`, `cron-board-interview`); `data/` — учебная переписка
  (`team-chat.md`, `team-chat.json`).
- `.opencode/skills/new-vps-setup/` — скилл `new-vps-setup`, установленный для opencode
  **только в этом проекте** (копия из материалов ВШ 1; глобально скиллы обучения не ставим —
  см. `AGENTS.md`, правило 7).

## Что развёрнуто на сервере (ВШ 1)

| Что | Где |
|---|---|
| Hermes Agent v1.0.7 (git-установка) | `/home/hermes/.hermes/hermes-agent`, пользователь `hermes` |
| Модель | провайдер plusvibe (`https://plusvibeapi.ru/v1`), `deepseek-v4.1-flash-1214` |
| Рабочая папка ассистента | `/home/hermes/BOOST/projects/assistant` (`results/`, `drafts/`, `README.md`) |
| Telegram-шлюз | бот **@SafeWeb_bot**, служба `hermes-gateway` (systemd, `enabled`), владелец — только `435522875` |
| Логи Hermes | `/home/hermes/.hermes/logs/` (`agent.log`, `gateway.log`) |

Секреты (`PLUSVIBE_API_KEY`, `TELEGRAM_BOT_TOKEN`) — только в `/home/hermes/.hermes/.env`
(права `600`), не в репозитории. Подробности и грабли — в `.memory/` (вне git).

## Окружение

```bash
uv venv            # локальное окружение .venv
uv sync            # зависимости из pyproject.toml
uv run python ...  # запуск без активации окружения
```

## UNO — облако (сайты и серверы)

Ключ хранится в `.env` как `UNO_API_KEY` (файл в `.gitignore`, права `600`).
Базовый URL API: `https://console.uno.place`, заголовок `Authorization: Bearer $UNO_API_KEY`.

**Сервер для курса (создан, бесплатный план до 29.01.2027):**

| Параметр | Значение |
|---|---|
| Имя / ID | `boostpro` / `79649` |
| ОС | Ubuntu 24.04 (Docker отключён и убран из автозапуска — освободили ~50 МБ RAM) |
| Ресурсы | 1 GB RAM, 1 vCPU, 10 GB диск |
| SSH | `uno@boostpro-mjmngp23cs.app.uno4.dev`, порт `30010` |
| Адрес сайта | `https://boostpro-mjmngp23cs.app.uno4.dev` (после открытия порта 80) |

Команды на сервере — через API, без SSH-пароля:

```bash
curl -s -X POST https://console.uno.place/api/v1/boxes/79649/run \
  -H "Authorization: Bearer $UNO_API_KEY" -H "Content-Type: application/json" \
  -d '{"cmd":"docker ps","timeout_s":300,"wait_s":60,"human_confirmed":true}'
```

`human_confirmed: true` обязателен: у сервера включён `bot_protected`, без флага API отвечает
`BOT_PROTECTED_CONFIRMATION_REQUIRED`. Запускать что-то на сервере — только с согласия владельца.

### Включить и держать включённым

Два разных эндпоинта, разница принципиальная:

| Запрос | Что делает |
|---|---|
| `POST /api/v1/boxes/79649/run` | будит ящик **только на время команды** — порт `30010` после неё закрывается через секунды |
| `POST /api/v1/boxes/79649/wake` | включает сервер и держит его живым весь idle-таймаут (600 с), возвращает `{"status":"running"}` и бюджет |

```bash
curl -s -X POST https://console.uno.place/api/v1/boxes/79649/wake \
  -H "Authorization: Bearer $UNO_API_KEY" -H "Content-Type: application/json" -d '{}'
```

Дальше он сам засыпает через 10 минут без активности — отдельно гасить не нужно.
Настройка `always_on` (круглосуточно) через API не переключается: `PATCH /boxes/79649`
её молча игнорирует и возвращает `always_on: false`, это свойство задаётся при создании сервера.
Бюджет плана (на 18.12.2026): ~1794 RAM-часов из 1800, хватает на 1.8 GB круглосуточно.

### SSH к серверу

Спящий ящик SSH сам не будит (будет `Connection timed out`), поэтому подключаемся через скрипт —
он сначала делает `POST /wake`, потом открывает сессию:

```bash
./scripts/ssh-boostpro.sh                 # интерактивная сессия
./scripts/ssh-boostpro.sh 'docker ps'     # выполнить команду и выйти
```

Вручную то же самое: разбудить запросом `/wake` выше, затем
`ssh -p 30010 uno@boostpro-mjmngp23cs.app.uno4.dev`.

Справочник для агентов: `https://console.uno.place/llms.txt`.