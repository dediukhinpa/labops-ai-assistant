#!/usr/bin/env bash
# stop-agent.sh — детерминированная остановка ОДНОГО агента.
#
# ЗАЧЕМ ОТДЕЛЬНЫЙ СКРИПТ: у юнита не было ни ExecStop, ни KillMode, поэтому
# systemd убивал только свою cgroup. А сессия claude туда не попадает: tmux-
# сервер общий на весь рой и живёт в cgroup ТОГО агента, который поднял его
# первым (проверено на живом хосте 03.09.2026: сессии всех трёх агентов лежали
# в cgroup claude-agent-carmella). Из этого росли два бага:
#   • `systemctl restart claude-agent-<не-владелец>` не перезапускал сессию —
#     watchdog поднимался, видел живую сессию и не пересоздавал её, так что
#     правки .mcp.json / CLAUDE.md / settings.json молча не доезжали;
#   • `systemctl disable --now` оставлял осиротевший claude с его bun-каналом,
#     держащим webhook-порт, — уже после удаления воркспейса.
# Теперь юнит зовёт этот скрипт в ExecStop и снимает ровно своего агента,
# не трогая ни общий tmux-сервер, ни чужие сессии.
#
# Usage: stop-agent.sh <agent>
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/agents.sh
. "$SCRIPT_DIR/lib/agents.sh"
# shellcheck source=lib/harness.sh
. "$SCRIPT_DIR/lib/harness.sh"
# shellcheck source=lib/codex-watch.sh
. "$SCRIPT_DIR/lib/codex-watch.sh"
# shellcheck source=lib/agent-env.sh
. "$SCRIPT_DIR/lib/agent-env.sh"

AGENT="${1:?agent required}"
SESSION="labops-$AGENT"
WORKSPACE="$CLAUDE_LAB/$AGENT/.claude"

echo "[stop-agent] останавливаю '$AGENT'"

# 0. Маркер «останавливаюсь» — ДО снятия сессии: watchdog этого же юнита ещё жив (systemd шлёт
#    ему SIGTERM только после ExecStop) и без маркера поднял бы агента заново, пока мы ждём
#    драйвер codex (см. agent_stop_mark в lib/agents.sh).
agent_stop_mark "$AGENT"

# 1. Сессия tmux. Именно kill-session, а не kill-server: сервер общий, снос
#    сервера уронил бы сессии всех остальных агентов.
if tmux has-session -t "=$SESSION" 2>/dev/null; then
  tmux kill-session -t "=$SESSION" 2>/dev/null || true
  echo "[stop-agent] сессия $SESSION снята"
else
  echo "[stop-agent] сессии $SESSION не было"
fi

# 2. Поллер доски. Он запущен через setsid, поэтому переживает снятие сессии;
#    ищем по точному совпадению пути в cmdline (см. lib/task-poller-launch.sh:
#    pgrep -f матчил бы и нас самих, путь попадает в нашу собственную cmdline).
stopped_pollers=0
for candidate in "$WORKSPACE/scripts/task-poller.sh" "$WORKSPACE/scripts/task_poller.py"; do
  [ -f "$candidate" ] || continue
  for pid in $(pgrep -x bash 2>/dev/null || true) $(pgrep -x python3 2>/dev/null || true); do
    # 2>/dev/null ДО редиректа ввода: процесс мог исчезнуть между pgrep и чтением.
    if tr '\0' '\n' 2>/dev/null < "/proc/$pid/cmdline" | grep -Fxq "$candidate"; then
      kill "$pid" 2>/dev/null || true
      stopped_pollers=$((stopped_pollers + 1))
    fi
  done
done
echo "[stop-agent] поллеров остановлено: $stopped_pollers"

# 3a. Codex: драйвер — главный процесс панели, и перед выходом он сбрасывает память в общий
#     мозг. Сразу SIGKILL терял этот сброс, поэтому сначала SIGTERM и ожидание (не дольше
#     CODEX_STOP_WAIT_DEFAULT_SEC), и только потом -9. App-server агента — по его порту.
if [ "$(harness_current "$AGENT")" = "codex" ]; then
  # Порт — как у start-agent и watchdog: из channel.env, иначе 6000 + индекс в ростере. Без
  # запасного варианта app-server агента без порта в channel.env оставался сиротой.
  CODEX_PORT="$(agent_env_webhook_port "$AGENT" 2>/dev/null || true)"
  case "$(codex_stop_driver "$AGENT" "$CODEX_PORT")" in
    graceful) echo "[stop-agent] драйвер codex завершился сам (память сброшена)" ;;
    killed) echo "[stop-agent] драйвер codex не вышел за отведённое время — снят принудительно" ;;
  esac
fi

# 3. Осиротевший bun-канал этого агента. kill-session убивает claude, но его
#    ребёнок bun переусыновляется к PID 1 и продолжает держать webhook-порт
#    (та же гонка, что описана в start-agent.sh). Шаблон пути агент-специфичен —
#    чужой канал не заденет.
if pkill -9 -f "$CLAUDE_LAB/$AGENT/.claude/.*/plugin/src/server.ts" 2>/dev/null; then
  echo "[stop-agent] осиротевший канал агента прибран"
fi

# 4. Сессию мог успеть поднять start-agent, запущенный watchdog'ом до появления маркера (он
#    проверяет маркер, но между проверкой и new-session есть окно). Снимаем ещё раз.
if tmux has-session -t "=$SESSION" 2>/dev/null; then
  tmux kill-session -t "=$SESSION" 2>/dev/null || true
  echo "[stop-agent] сессия $SESSION поднялась во время остановки — снята повторно"
fi

echo "[stop-agent] '$AGENT' остановлен"
