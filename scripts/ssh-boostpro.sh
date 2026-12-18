#!/usr/bin/env bash
# Подключение к учебному серверу boostpro (UNO).
#
# Сервер засыпает после ~10 минут простоя и сам по SSH не просыпается, поэтому
# скрипт сначала будит его run-командой через API, затем открывает ssh.
#
# Использование:
#   ./scripts/ssh-boostpro.sh                  # интерактивная сессия
#   ./scripts/ssh-boostpro.sh 'docker ps'      # выполнить команду и выйти
#
# Ключ UNO_API_KEY берётся из .env в корне проекта.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="$ROOT/.env"
API="https://console.uno.place/api/v1"
BOX_ID="${UNO_BOX_ID:-79649}"

if [[ ! -f "$ENV_FILE" ]]; then
  echo "Нет файла $ENV_FILE — в нём должен быть UNO_API_KEY" >&2
  exit 1
fi

set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a
: "${UNO_API_KEY:?UNO_API_KEY не задан в .env}"

# Параметры SSH берём у API, чтобы не дублировать их руками.
read -r SSH_USER SSH_PORT SSH_HOST < <(
  curl -sf "$API/boxes/$BOX_ID" -H "Authorization: Bearer $UNO_API_KEY" |
    python3 -c 'import sys, json; d = json.load(sys.stdin); print(d["ssh_user"], d["ssh_port"], d["ssh_host"])'
)

# У сервера включён bot_protected: без human_confirmed API откажет.
wake() {
  curl -sf -o /dev/null -X POST "$API/boxes/$BOX_ID/run" \
    -H "Authorization: Bearer $UNO_API_KEY" -H "Content-Type: application/json" \
    -d '{"cmd":"true","timeout_s":30,"wait_s":30,"human_confirmed":true}' || true
}

if ! nc -z -w 3 "$SSH_HOST" "$SSH_PORT" 2>/dev/null; then
  echo "Сервер спит — бужу…"
  wake
fi

for attempt in 1 2 3 4 5; do
  if ssh -o ConnectTimeout=15 -p "$SSH_PORT" "$SSH_USER@$SSH_HOST" "$@"; then
    exit 0
  fi
  echo "Попытка ${attempt} не удалась — бужу ещё раз…" >&2
  wake
done

echo "Не удалось подключиться к $SSH_HOST:$SSH_PORT" >&2
exit 1