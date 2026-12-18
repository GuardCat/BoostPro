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
| ОС | Ubuntu 24.04 + Docker |
| Ресурсы | 1 GB RAM, 1 vCPU, 10 GB диск |
| SSH | `uno@boostpro-mjmngp23cs.app.uno4.dev`, порт `30010` |
| Адрес сайта | `https://boostpro-mjmngp23cs.app.uno4.dev` (после открытия порта 80) |

Команды на сервере — через API, без SSH-пароля:

```bash
curl -s -X POST https://console.uno.place/api/v1/boxes/79649/run \
  -H "Authorization: Bearer $UNO_API_KEY" -H "Content-Type: application/json" \
  -d '{"cmd":"docker ps","timeout_s":300,"wait_s":60}'
```

### SSH к серверу

Сервер засыпает после ~10 минут простоя, и спящий ящик SSH сам не будит
(будет `Connection timed out`). Поэтому подключаемся через скрипт — он сначала
будит сервер, потом открывает сессию:

```bash
./scripts/ssh-boostpro.sh                 # интерактивная сессия
./scripts/ssh-boostpro.sh 'docker ps'     # выполнить команду и выйти
```

Вручную то же самое: `ssh -p 30010 uno@boostpro-mjmngp23cs.app.uno4.dev`
(предварительно разбудив сервер run-командой выше; у сервера включён `bot_protected`,
поэтому в API-запросе нужен `"human_confirmed": true`).

Справочник для агентов: `https://console.uno.place/llms.txt`.