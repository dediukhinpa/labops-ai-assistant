#!/usr/bin/env bash
# setup-hygiene.sh — ставит resource-hygiene (agent-tidy/agent-sweep) под пользователем агентов.
#   HYGIENE_CONFIG=/path/to/hygiene.env bash setup-hygiene.sh
#   (по умолчанию hygiene.env ищется рядом со скриптом, затем в ~/.config/agent-hygiene/)
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONF="${HYGIENE_CONFIG:-}"
[ -z "$CONF" ] && { [ -f "$HERE/hygiene.env" ] && CONF="$HERE/hygiene.env"; }
[ -z "$CONF" ] && CONF="$HOME/.config/agent-hygiene/hygiene.env"
if [ ! -f "$CONF" ]; then
  echo "НЕТ конфига: $CONF — ставлю пример, отредактируй его потом"
  mkdir -p "$HOME/.config/agent-hygiene"
  install -m 0644 "$HERE/hygiene.env.example" "$HOME/.config/agent-hygiene/hygiene.env"
  CONF="$HOME/.config/agent-hygiene/hygiene.env"
fi
# shellcheck source=/dev/null
. "$CONF"
: "${HYGIENE_SCRATCH_DIRS:=}"

echo "== Обёртки в ~/.local/bin =="
mkdir -p "$HOME/.local/bin"
for f in agent-tidy agent-sweep; do
  install -m 0755 "$HERE/$f" "$HOME/.local/bin/$f"
  echo "  установлен ~/.local/bin/$f"
done

echo "== Конфиг =="
mkdir -p "$HOME/.config/agent-hygiene"
[ "$CONF" = "$HOME/.config/agent-hygiene/hygiene.env" ] || install -m 0644 "$CONF" "$HOME/.config/agent-hygiene/hygiene.env"
echo "  $HOME/.config/agent-hygiene/hygiene.env"

echo "== Scratch-каталоги =="
for d in $HYGIENE_SCRATCH_DIRS; do
  d="$(eval echo "$d")"
  mkdir -p "$d" && echo "  создан/есть: $d"
done

echo
echo "Готово. Рутина: agent-tidy (сессии НЕ трогает). Закрыть сессии — только явно: agent-sweep --yes."
echo "Защищённые сессии: ${HYGIENE_PROTECT_SESSIONS:-<не заданы>} — проверь hygiene.env."
