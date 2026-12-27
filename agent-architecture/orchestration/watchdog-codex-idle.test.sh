#!/usr/bin/env bash
# watchdog-codex-idle.test.sh — разбор памяти в простое на харнесе Codex.
#
# Настоящий watchdog.sh с заглушками tmux/pgrep/pkill/ss/start-agent. reflect-nudge.sh —
# заглушка, считающая вызовы; режим MEMORY_NUDGE_CHECK она отдаёт настоящему скрипту, чтобы
# правило «запись о разборе не новость» проверялось то же, что в работе.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
TMP="$(mktemp -d)"
WD_PID=""
cleanup() {
  if [ -n "$WD_PID" ]; then kill -9 "$WD_PID" 2>/dev/null || true; fi
  rm -rf "$TMP"
}
trap cleanup EXIT

# shellcheck source=lib/tmux-test-isolation.sh
. "$HERE/lib/tmux-test-isolation.sh"
tmux_test_isolate "$TMP"

pass=0; fail=0
ok()  { echo "✓ $*"; pass=$((pass + 1)); }
bad() { echo "✗ $*"; fail=$((fail + 1)); }

AGENT="wdidle-probe"
export HOME="$TMP/home" CLAUDE_LAB="$TMP/lab"
unset TELEGRAM_STATE_DIR MEMORY_IDLE_CONSOLIDATE_MIN
WS="$CLAUDE_LAB/$AGENT/.claude"
STATE="$CLAUDE_LAB/shared/state/$AGENT/telegram"
EPISODIC="$WS/core/active/episodic.md"
mkdir -p "$HOME" "$WS/state" "$WS/scripts" "$WS/core/active" "$WS/core/passive" "$STATE" \
  "$TMP/bin"
printf 'HARNESS=codex\n' > "$CLAUDE_LAB/shared/swarm.env"
printf '%s\n' "$AGENT" > "$CLAUDE_LAB/agents.conf"

cp -r "$HERE" "$TMP/orch"
printf '#!/usr/bin/env bash\nexit 0\n' > "$TMP/orch/start-agent.sh"

# Здоровый агент: сессия есть, драйвер «жив», порт слушается. Вызов ss — метка прохода.
printf '#!/usr/bin/env bash\nexit 0\n' > "$TMP/bin/tmux"
printf '#!/usr/bin/env bash\n[ "$1" = "-f" ] && echo 999999\n' > "$TMP/bin/pgrep"
printf '#!/usr/bin/env bash\nexit 0\n' > "$TMP/bin/pkill"
cat > "$TMP/bin/ss" <<STUB
#!/usr/bin/env bash
echo pass >> "$TMP/passes.log"
echo "LISTEN 0 128 127.0.0.1:6000 0.0.0.0:*"
STUB
printf '#!/usr/bin/env bash\necho "Logged in using ChatGPT"\n' > "$TMP/bin/codex"
chmod +x "$TMP/bin/"* "$TMP/orch/start-agent.sh"

cat > "$WS/scripts/reflect-nudge.sh" <<STUB
#!/usr/bin/env bash
if [ "\${MEMORY_NUDGE_CHECK:-0}" = 1 ]; then
  exec bash "$HERE/../agent-template/scripts/reflect-nudge.sh"
fi
echo "\$*" >> "$TMP/calls.log"
STUB

export PATH="$TMP/bin:$PATH" CODEX_BIN="$TMP/bin/codex"
export WATCHDOG_TICK_SEC=0.05 WATCHDOG_TICKS=2 WATCHDOG_TG_ALERTS=0 NOTIFY_STATE_DIR="$TMP/notify"
# Heartbeat из будущего не устаревает за время теста.
echo $(( $(date +%s) + 3600 )) > "$WS/state/heartbeat"

calls()  { grep -c . "$TMP/calls.log" 2>/dev/null || true; }
passes() { grep -c . "$TMP/passes.log" 2>/dev/null || true; }
# Дождаться ещё нескольких проходов надзора (не дольше 10 с).
wait_passes() {
  local want=$(( $(passes) + 4 )) deadline=$(( $(date +%s) + 10 ))
  while [ "$(passes)" -lt "$want" ]; do
    [ "$(date +%s)" -lt "$deadline" ] || { bad "цикл надзора не крутится"; return 0; }
    sleep 0.05
  done
}
expect_calls() {   # <число> <описание>
  wait_passes
  if [ "$(calls)" -eq "$1" ]; then ok "$2"; else bad "$2 (вызовов $(calls), ждали $1)"; fi
}
# Запись дневника заданной давности: <минут назад> <текст>.
entry() {
  printf '\n### %s [stop-hook] {fact}\n\n%s\n' \
    "$(date -u -d "-$1 min" '+%Y-%m-%d %H:%M')" "$2" >> "$EPISODIC"
  touch -d "-$1 min" "$EPISODIC"
}
run_watchdog() {
  bash "$TMP/orch/watchdog.sh" "$AGENT" >> "$TMP/watchdog.log" 2>&1 &
  WD_PID=$!
}
stop_watchdog() {
  kill -TERM "$WD_PID" 2>/dev/null || true
  wait "$WD_PID" 2>/dev/null || true
  WD_PID=""
}

: > "$TMP/calls.log"; : > "$TMP/passes.log"
run_watchdog
expect_calls 0 "нет дневника — вызова нет"
entry 0 "свежий ход"
expect_calls 0 "дневник свежий — вызова нет"
: > "$STATE/codex-queue.json"
touch -d '-60 min' "$EPISODIC"
expect_calls 0 "есть codex-queue.json — вызова нет"
rm -f "$STATE/codex-queue.json"
expect_calls 1 "простой — ровно один вызов за период"
if grep -qx -- '--reason idle' "$TMP/calls.log"; then
  ok "вызов с --reason idle"
else
  bad "неверные аргументы вызова"
fi

stop_watchdog
run_watchdog
expect_calls 1 "перезапуск watchdog не повторяет вызов того же периода"

# Разбор прошёл: отметка сдвинута, stop-hook записал ход разбора.
date -u -d '-40 min' '+%Y-%m-%dT%H:%M:%SZ' > "$WS/core/passive/.consolidated-at"
# Дневник собираем заново: настоящая запись до отметки разбора, запись о разборе — после.
: > "$EPISODIC"
entry 50 "разобранный ход"
entry 30 "[maintenance] разобрал новые записи"
expect_calls 1 "запись о разборе не открывает новый период"

entry 20 "новая просьба оператора выполнена"
expect_calls 2 "новый ход — после порога ещё один вызов"
stop_watchdog

# Негодный порог не роняет демон и заменяется умолчанием (10 минут).
for value in abc 08 ''; do
  : > "$TMP/passes.log"
  MEMORY_IDLE_CONSOLIDATE_MIN="$value" run_watchdog
  wait_passes
  if kill -0 "$WD_PID" 2>/dev/null; then
    ok "порог '$value' — watchdog жив"
  else
    bad "порог '$value' уронил watchdog"
  fi
  stop_watchdog
done
: > "$TMP/calls.log"
entry 0 "ещё один ход"
MEMORY_IDLE_CONSOLIDATE_MIN=0 run_watchdog
expect_calls 1 "порог 0 — вызов сразу и один"
stop_watchdog

echo "watchdog-codex-idle.test.sh: $pass ok, $fail fail"
[ "$fail" -eq 0 ]
