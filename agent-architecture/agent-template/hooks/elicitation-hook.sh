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
mkdir -p "$WS/logs"
OUT=$(python3 "$HOOK" 2>>"$WS/logs/hooks.log") || OUT=""
if [ -n "$OUT" ]; then
    printf '%s\n' "$OUT"
else
    echo "$DECLINE"
fi
exit 0
