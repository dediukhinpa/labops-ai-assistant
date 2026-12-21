#!/usr/bin/env bash
# Выдача права на порт 443 для прямого подключения сервисов — одной командой от root.
# Нужна на действующих серверах (install.sh там уже отработал давно) и как точная команда
# из предупреждения в конце установки. Клиент ничего не вводит: выкатку делаем мы.
#
# Использование (от root):
#   sudo bash connect-port-setup.sh [пользователь-агентов]
# Пользователя лучше передавать аргументом: sudo-rs (Ubuntu 26.04) может не принять
# присваивание переменной перед командой. Если не задан ни аргументом, ни AGENT_OS_USER,
# он определяется: запустивший sudo, если он из роя → единственный пользователь из файлов
# /etc/sudoers.d/labops-agent-systemd-* (их пишет root). Не нашёлся или их несколько —
# право не выдаётся и скрипт говорит, что передать.
#
# Повторный запуск безопасен: файлы просто перезаписываются тем же содержимым.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/connect-port.sh
. "$HERE/lib/connect-port.sh"

if [ "$(id -u)" -ne 0 ] && [ -z "${LABOPS_CONNECT_PORT_HELPER:-}" ]; then
  echo "connect-port-setup: запускать от root: sudo bash $0 <пользователь-агентов>" >&2
  exit 1
fi

# От root разрешён только пользователь из аргумента или из окружения — как в install.sh.
USER_ARG="${1:-${AGENT_OS_USER:-}}"
if ! TARGET_USER="$(connect_port_resolve_user "$USER_ARG" "${SUDO_USER:-}" \
                      "$CONNECT_PORT_SUDOERS_DIR")"; then
  echo "connect-port-setup: не удалось однозначно определить пользователя агентов." >&2
  echo "  Передайте его аргументом: sudo bash $0 <пользователь>" >&2
  exit 1
fi

echo "connect-port-setup: пользователь агентов — $TARGET_USER"
SUDO="" connect_port_install "$TARGET_USER" "$HERE/labops-connect-port" || {
  echo "connect-port-setup: право не выдано. Агент продолжит подключать сервисы прежним" >&2
  echo "  путём (через ChatGPT / claude.ai) — ничего не сломано." >&2
  exit 1
}
if [ "$(id -u)" -eq 0 ]; then
  if runuser -u "$TARGET_USER" -- sudo -k -n "$CONNECT_PORT_HELPER" check >/dev/null 2>&1; then
    echo "connect-port-setup: готово, право подтверждено проверкой от имени $TARGET_USER"
  else
    echo "connect-port-setup: файлы записаны, но проверка от имени $TARGET_USER не прошла" >&2
    echo "  (проверьте, что у пользователя работает sudo и нет правил, переопределяющих это)." >&2
    exit 1
  fi
else
  echo "connect-port-setup: готово (тестовый режим без root)"
fi
