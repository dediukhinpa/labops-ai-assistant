#!/usr/bin/env bash
# Elicitation hook -- MCP-сервер просит ответ человека: вопрос уходит в его Telegram-чат.
# Тело в scripts/elicitation_hook.py. Любой сбой -> decline и код 0: окно в tmux никто не
# увидит, и сессия зависла бы. Подключение: templates/settings.json.template (Elicitation).
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WS="${AGENT_WORKSPACE:-$(cd "$SCRIPT_DIR/.." && pwd)}"
DECLINE='{"hookSpecificOutput":{"hookEventName":"Elicitation","action":"decline"}}'
HOOK="$WS/scripts/elicitation_hook.py"

if [ ! -f "$HOOK" ]; then
    echo "$DECLINE"
    exit 0
fi
mkdir -p "$WS/logs" 2>/dev/null || true
if ! command -v python3 >/dev/null 2>&1; then
    echo "$DECLINE"
    exit 0
fi
# Журнал недоступен -- не повод оставить сессию без ответа.
LOG="$WS/logs/hooks.log"
{ : >>"$LOG"; } 2>/dev/null || LOG=/dev/null
# exec: родитель python -- сама обёртка. Когда хук убит (прерванный ход, перезапуск сессии),
# python видит смену родителя и выходит, а не держит вопрос открытым до предела (310 с).
# Обёртку запускает промежуточный sh: убит может быть только он, поэтому его pid передаётся тоже.
OUT="$(ELICITATION_HOOK_PARENT_PID="$PPID" exec python3 "$HOOK" 2>>"$LOG")" || OUT=""
printf '%s\n' "${OUT:-$DECLINE}"
exit 0
