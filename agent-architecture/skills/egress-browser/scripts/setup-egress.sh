#!/usr/bin/env bash
# setup-egress.sh — ставит пользовательскую часть egress-браузера и печатает шаги под root.
# Запускать под пользователем агентов (НЕ root). Берёт параметры из egress.env.
#
#   EGRESS_CONFIG=/path/to/egress.env bash setup-egress.sh
#   (по умолчанию egress.env ищется рядом со скриптом, затем в ~/.config/egress-browser/)
# Уборка ресурсов — отдельный скилл resource-hygiene (agent-tidy).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONF="${EGRESS_CONFIG:-}"
[ -z "$CONF" ] && { [ -f "$HERE/egress.env" ] && CONF="$HERE/egress.env"; }
[ -z "$CONF" ] && CONF="$HOME/.config/egress-browser/egress.env"
[ -f "$CONF" ] || { echo "НЕТ конфига: $CONF — скопируй egress.env.example и заполни"; exit 1; }
# shellcheck source=/dev/null
. "$CONF"

: "${EGRESS_VPS_HOST:?задай EGRESS_VPS_HOST в egress.env}"
: "${EGRESS_VPS_USER:=tunnel}"
: "${EGRESS_VPS_KEY:=$HOME/.ssh/egress_tunnel}"
: "${EGRESS_SOCKS_PORT:=1080}"
: "${EGRESS_SESSION:=egress}"
: "${EGRESS_INIT:=$HOME/.agent-browser/egress-stealth.js}"
: "${EGRESS_AGENT_USER:=$(id -un)}"

command -v agent-browser >/dev/null || echo "ВНИМАНИЕ: agent-browser не в PATH — поставь его перед использованием"
command -v ssh >/dev/null || { echo "нет ssh"; exit 1; }

echo "== 1. Обёртка egress-web в ~/.local/bin =="
mkdir -p "$HOME/.local/bin"
install -m 0755 "$HERE/egress-web" "$HOME/.local/bin/egress-web"
echo "  установлен ~/.local/bin/egress-web"

echo "== 2. stealth init-script =="
mkdir -p "$(dirname "$EGRESS_INIT")"
install -m 0644 "$HERE/egress-stealth.js" "$EGRESS_INIT"
echo "  установлен $EGRESS_INIT"

echo "== 3. Конфиг в ~/.config/egress-browser/egress.env =="
mkdir -p "$HOME/.config/egress-browser"
[ "$CONF" = "$HOME/.config/egress-browser/egress.env" ] || install -m 0600 "$CONF" "$HOME/.config/egress-browser/egress.env"
echo "  $HOME/.config/egress-browser/egress.env"

echo "== 4. Ключ туннеля =="
if [ ! -f "$EGRESS_VPS_KEY" ]; then
  mkdir -p "$(dirname "$EGRESS_VPS_KEY")"; chmod 700 "$(dirname "$EGRESS_VPS_KEY")"
  ssh-keygen -t ed25519 -N "" -C egress-tunnel -f "$EGRESS_VPS_KEY" >/dev/null
  echo "  создан ключ $EGRESS_VPS_KEY"
else
  echo "  ключ уже есть: $EGRESS_VPS_KEY"
fi
echo "  --- ПУБЛИЧНЫЙ КЛЮЧ: добавь на VPS в /home/$EGRESS_VPS_USER/.ssh/authorized_keys с ограничением ---"
echo "  restrict,port-forwarding $(cat "$EGRESS_VPS_KEY.pub")"

echo "== 5. Юнит туннеля (установить под ROOT) =="
UNIT="$(sed \
  -e "s|__AGENT_USER__|$EGRESS_AGENT_USER|g" \
  -e "s|__KEY__|$EGRESS_VPS_KEY|g" \
  -e "s|__PORT__|$EGRESS_SOCKS_PORT|g" \
  -e "s|__VPS_USER__|$EGRESS_VPS_USER|g" \
  -e "s|__VPS_HOST__|$EGRESS_VPS_HOST|g" \
  "$HERE/egress-tunnel.service.template")"
echo "  --- /etc/systemd/system/egress-tunnel.service ---"
printf '%s\n' "$UNIT" | sed 's/^/    /'
echo "  --- затем под root: ---"
echo "    systemctl daemon-reload && systemctl enable --now egress-tunnel"

echo
echo "Готово (пользовательская часть). Остаётся операторски: (а) на VPS — юзер $EGRESS_VPS_USER с"
echo "ключом выше и фаерволом (внутрь только SSH); (б) поставить юнит туннеля под root (шаг 5);"
echo "(в) проверить: egress-web open https://api.ipify.org && egress-web get text body == IP VPS;"
echo "(г) внести '$EGRESS_SESSION' в HYGIENE_PROTECT_SESSIONS скилла resource-hygiene."
