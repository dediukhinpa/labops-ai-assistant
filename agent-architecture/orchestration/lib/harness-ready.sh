#!/usr/bin/env bash
# harness-ready.sh — готов ли агент после перевода или отката (switch-harness.sh).
# Подключается через source; set -e не включает и при подключении ничего не делает.
#
#   harness_ready_reason <agent> <harness> <since_epoch>   причина неготовности или пусто
#   harness_wait_ready <agent> <harness> <since> <timeout> <stable>
#       0 — готов непрерывно <stable> секунд; 1 — нет, причина в HARNESS_READY_REASON

_HARNESS_READY_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=agent-env.sh
command -v agent_env_webhook_port >/dev/null 2>&1 || . "$_HARNESS_READY_DIR/agent-env.sh"
# shellcheck source=codex-watch.sh
command -v codex_auth_state >/dev/null 2>&1 || . "$_HARNESS_READY_DIR/codex-watch.sh"
# shellcheck source=pii.sh
command -v pii_proxy_healthy >/dev/null 2>&1 || . "$_HARNESS_READY_DIR/pii.sh"

HARNESS_READY_NO_LOGIN="нет входа в ChatGPT (нужен вход по подписке)"
HARNESS_READY_APIKEY="Codex вошёл по API-ключу, а нужен вход по подписке ChatGPT"
# Пауза между проверками, секунд.
HARNESS_READY_POLL_SEC="${HARNESS_READY_POLL_SEC:-1}"
HARNESS_USEC_PER_SEC=1000000

# _harness_pane_pid <agent> — PID процесса панели агента или пусто.
_harness_pane_pid() {
  tmux display-message -p -t "=labops-$1:^.{top-left}" '#{pane_pid}' 2>/dev/null || true
}

# _harness_descends <pid> <предок> — 0, если pid это сам предок или его потомок.
_harness_descends() {
  local pid="$1" stat rest
  while [ -n "$pid" ] && [ "$pid" -gt 1 ]; do
    [ "$pid" = "$2" ] && return 0
    stat="$(cat "/proc/$pid/stat" 2>/dev/null)" || return 1
    # Имя процесса в скобках может содержать пробелы: читаем поля после последней «)».
    rest="${stat##*) }"
    rest="${rest#* }"
    pid="${rest%% *}"
  done
  return 1
}

# _harness_port_reason <port> <pid панели> — порт должен слушать процесс этой панели. Без ss
# или без PID в его выводе довольствуемся тем, что порт слушается.
_harness_port_reason() {
  local port="$1" pane="$2" lines pids pid
  if ! command -v ss >/dev/null 2>&1; then
    (exec 3<>"/dev/tcp/127.0.0.1/$port") 2>/dev/null || echo "webhook-порт $port не слушается"
    return 0
  fi
  lines="$(ss -ltnpH 2>/dev/null | awk -v port=":$port" \
    'substr($4, length($4) - length(port) + 1) == port' || true)"
  if [ -z "$lines" ]; then
    echo "webhook-порт $port не слушается"
    return 0
  fi
  pids="$(grep -o 'pid=[0-9]*' <<<"$lines" | cut -d= -f2 || true)"
  [ -n "$pids" ] || return 0
  for pid in $pids; do
    _harness_descends "$pid" "$pane" && return 0
  done
  echo "webhook-порт $port занят посторонним процессом, а не процессом панели агента"
}

# _harness_heartbeat_reason <agent> <since> — heartbeat не старше запуска.
_harness_heartbeat_reason() {
  local file="${CLAUDE_LAB:-$HOME/.claude-lab}/$1/.claude/state/heartbeat" value
  value="$(cat "$file" 2>/dev/null || true)"
  case "$value" in
    ''|*[!0-9]*) echo "нет heartbeat после запуска"; return 0 ;;
  esac
  [ "$value" -ge "$2" ] || echo "heartbeat не обновлялся после запуска"
}

harness_ready_reason() {
  local agent="$1" harness="$2" since="$3" pane port reason url
  local ws="${CLAUDE_LAB:-$HOME/.claude-lab}/$agent/.claude"
  case "$harness" in
    codex)
      case "$(codex_auth_state "$agent")" in
        none) echo "$HARNESS_READY_NO_LOGIN"; return 0 ;;
        apikey) echo "$HARNESS_READY_APIKEY"; return 0 ;;
      esac ;;
    claude) ;;
    *) echo "неизвестный харнес: $harness"; return 0 ;;
  esac
  pane="$(_harness_pane_pid "$agent")"
  if [ -z "$pane" ]; then echo "нет сессии tmux labops-$agent"; return 0; fi

  if [ "$harness" = claude ] && [ ! -d "$ws/labops-tg-plugin/plugin" ]; then
    _harness_heartbeat_reason "$agent" "$since"
    return 0
  fi
  if [ "$harness" = codex ] && [ -z "$(codex_driver_pid "$agent" || true)" ]; then
    echo "драйвер Codex не запущен"
    return 0
  fi
  port="$(agent_env_webhook_port "$agent" || true)"
  if [ -z "$port" ]; then echo "не определён webhook-порт агента"; return 0; fi
  reason="$(_harness_port_reason "$port" "$pane")"
  if [ -n "$reason" ]; then echo "$reason"; return 0; fi
  [ "$harness" = codex ] || return 0

  reason="$(_harness_heartbeat_reason "$agent" "$since")"
  if [ -n "$reason" ]; then echo "$reason"; return 0; fi
  url="$(pii_agent_base_url "$agent")"
  if [ -z "$url" ]; then echo "у агента на Codex не настроен pii-proxy"; return 0; fi
  if ! pii_proxy_healthy "$url"; then echo "pii-proxy не отвечает на /health"; return 0; fi
  if [ "$(pii_mode_get "$agent")" = "$PII_MODE_DIRECT" ]; then
    echo "агент работает напрямую, мимо pii-proxy"
  fi
  return 0
}

harness_wait_ready() {
  local agent="$1" harness="$2" since="$3" timeout="$4" stable="$5"
  local now started ok_since="" ok_pane="" pane reason
  HARNESS_READY_REASON=""
  started="${EPOCHREALTIME/[.,]/}"
  while :; do
    pane="$(_harness_pane_pid "$agent")"
    reason="$(harness_ready_reason "$agent" "$harness" "$since")"
    now="${EPOCHREALTIME/[.,]/}"
    if [ -z "$reason" ]; then
      if [ -n "$ok_since" ] && [ "$pane" != "$ok_pane" ]; then
        HARNESS_READY_REASON="процесс панели агента перезапускается"
        ok_since=""
      fi
      if [ -z "$ok_since" ]; then ok_since="$now"; ok_pane="$pane"; fi
      if (( now - ok_since >= stable * HARNESS_USEC_PER_SEC )); then
        HARNESS_READY_REASON=""
        return 0
      fi
    else
      HARNESS_READY_REASON="$reason"
      ok_since=""
      case "$reason" in
        "$HARNESS_READY_NO_LOGIN"|"$HARNESS_READY_APIKEY") return 1 ;;
      esac
    fi
    if (( now - started >= timeout * HARNESS_USEC_PER_SEC )); then
      HARNESS_READY_REASON="${HARNESS_READY_REASON:-готовность не продержалась $stable с}"
      return 1
    fi
    sleep "$HARNESS_READY_POLL_SEC"
  done
}
