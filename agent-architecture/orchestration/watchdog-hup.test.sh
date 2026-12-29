#!/usr/bin/env bash
# watchdog-hup.test.sh — SIGHUP посреди запуска агента: start-agent прежнего харнеса не переживает
# exec. Он ждёт готовности до 90 с и, оставшись жить, вмешивался в сессию уже нового харнеса.
# Настоящий watchdog.sh (копия каталога orchestration), start-agent.sh и tmux — заглушки.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
TMP="$(mktemp -d)"
WD_PID=""
cleanup() {
  local f
  if [ -n "$WD_PID" ]; then kill -9 "$WD_PID" 2>/dev/null || true; fi
  for f in "$TMP/slow.pid" "$TMP/sleep.pid"; do
    if [ -f "$f" ]; then kill -9 "$(cat "$f")" 2>/dev/null || true; fi
  done
  rm -rf "$TMP"
}
trap cleanup EXIT

# shellcheck source=lib/tmux-test-isolation.sh
. "$HERE/lib/tmux-test-isolation.sh"
tmux_test_isolate "$TMP"

pass=0; fail=0
ok()  { echo "✓ $*"; pass=$((pass + 1)); }
bad() { echo "✗ $*"; fail=$((fail + 1)); }

AGENT="wdhup-probe"
export HOME="$TMP/home" CLAUDE_LAB="$TMP/lab"
WS="$CLAUDE_LAB/$AGENT/.claude"
mkdir -p "$HOME" "$WS/state" "$CLAUDE_LAB/shared" "$TMP/bin"

# Первый start-agent (при файле slow) висит, как в ожидании готовности; следующие — сразу.
cp -r "$HERE" "$TMP/orch"
cat > "$TMP/orch/start-agent.sh" <<STUB
#!/usr/bin/env bash
if [ -f "$TMP/slow" ]; then
  rm -f "$TMP/slow"
  sleep 30 &
  echo \$! > "$TMP/sleep.pid"
  echo \$\$ > "$TMP/slow.pid"
  wait
  exit 0
fi
: > "$TMP/session-alive"
STUB
cat > "$TMP/bin/tmux" <<STUB
#!/usr/bin/env bash
case "\$1" in
  has-session) [ -f "$TMP/session-alive" ] ;;
  capture-pane) printf '❯\xc2\xa0\n' ;;
  *) exit 0 ;;
esac
STUB
printf '#!/usr/bin/env bash\necho "Logged in using ChatGPT"\n' > "$TMP/bin/codex"
chmod +x "$TMP/orch/start-agent.sh" "$TMP/bin/tmux" "$TMP/bin/codex"
export PATH="$TMP/bin:$PATH" CODEX_BIN="$TMP/bin/codex"
export WATCHDOG_TICK_SEC=0.1 WATCHDOG_TICKS=2 WATCHDOG_TG_ALERTS=0 NOTIFY_STATE_DIR="$TMP/notify"

wait_for() {   # <секунд> <команда...> — ждать, пока команда не вернёт 0
  local deadline=$(( $(date +%s) + $1 )); shift
  while ! "$@"; do
    [ "$(date +%s)" -lt "$deadline" ] || return 1
    sleep 0.1
  done
}
dead() { ! kill -0 "$(cat "$1")" 2>/dev/null; }

printf 'HARNESS=claude\n' > "$CLAUDE_LAB/shared/swarm.env"
: > "$TMP/slow"
bash "$TMP/orch/watchdog.sh" "$AGENT" >> "$TMP/watchdog.log" 2>&1 &
WD_PID=$!
if wait_for 10 test -s "$TMP/slow.pid"; then
  ok "watchdog ждёт долгий start-agent"
else
  bad "заглушка start-agent не запустилась"
fi
printf 'HARNESS=codex\n' > "$CLAUDE_LAB/shared/swarm.env"
kill -HUP "$WD_PID" 2>/dev/null || true

if wait_for 3 dead "$TMP/slow.pid"; then
  ok "HUP: прежний start-agent завершён"
else
  bad "HUP: прежний start-agent пережил exec"
fi
if wait_for 3 dead "$TMP/sleep.pid"; then
  ok "HUP: дети прежнего start-agent завершены"
else
  bad "HUP: дети прежнего start-agent пережили exec"
fi
if wait_for 10 grep -q 'харнес codex' "$TMP/watchdog.log"; then
  ok "HUP: watchdog перешёл в цикл нового харнеса"
else
  bad "HUP: watchdog не перечитал харнес"
fi
if kill -0 "$WD_PID" 2>/dev/null \
  && tr '\0' ' ' < "/proc/$WD_PID/cmdline" | grep -q "watchdog.sh $AGENT"; then
  ok "HUP: тот же PID, тот же watchdog"
else
  bad "HUP: watchdog сменил PID или умер"
fi

kill -TERM "$WD_PID" 2>/dev/null || true
rc=0; wait "$WD_PID" 2>/dev/null || rc=$?
WD_PID=""
if [ "$rc" = 0 ]; then ok "после HUP ловушка SIGTERM работает"; else bad "SIGTERM после HUP → $rc"; fi

echo "watchdog-hup.test.sh: $pass ok, $fail fail"
[ "$fail" -eq 0 ]
