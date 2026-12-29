#!/usr/bin/env bash
# Юнит-тесты lib/codex-watch.sh: состояние входа Codex, heartbeat, пути и шаблоны процессов.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
export CLAUDE_LAB="$TMP/lab"
# Свой HOME: codex_bin смотрит в ~/.local — настоящие копии на машине не должны влиять.
export HOME="$TMP/userhome"
# shellcheck source=codex-watch.sh
. "$HERE/codex-watch.sh"

pass=0; fail=0
eq() { if [ "$1" = "$2" ]; then pass=$((pass + 1)); else fail=$((fail + 1)); echo "FAIL: $3 (got '$1', want '$2')"; fi; }

# Поддельный codex: отвечает на `login status` текстом из FAKE_LOGIN и кодом FAKE_RC; пишет,
# с каким CODEX_HOME его позвали.
cat > "$TMP/codex" <<'EOF'
#!/usr/bin/env bash
[ "$1 $2" = "login status" ] || exit 2
printf '%s' "$CODEX_HOME" > "$FAKE_HOME_LOG"
echo "WARNING: something noisy"
echo "$FAKE_LOGIN"
exit "${FAKE_RC:-0}"
EOF
chmod +x "$TMP/codex"
export CODEX_BIN="$TMP/codex" FAKE_HOME_LOG="$TMP/home.log"

eq "$(codex_home_of dev)" "$TMP/lab/dev/.codex" "CODEX_HOME агента"
eq "$(codex_bin)" "$TMP/codex" "CODEX_BIN главнее PATH"

FAKE_LOGIN="Logged in using ChatGPT" eq "$(FAKE_LOGIN="Logged in using ChatGPT" codex_auth_state dev)" chatgpt "вход по подписке"
eq "$(cat "$TMP/home.log")" "$TMP/lab/dev/.codex" "login status зовётся с CODEX_HOME агента"
eq "$(FAKE_LOGIN="Logged in using an API key - sk-***" codex_auth_state dev)" apikey "вход по ключу API"
eq "$(FAKE_LOGIN="Not logged in" FAKE_RC=1 codex_auth_state dev)" none "входа нет"
eq "$(FAKE_LOGIN="???" FAKE_RC=0 codex_auth_state dev)" unknown "непонятный ответ — не тревога"
eq "$(FAKE_LOGIN="" FAKE_RC=124 codex_auth_state dev)" unknown "таймаут login status — не «не вошёл»"
eq "$(FAKE_LOGIN="panic: boom" FAKE_RC=101 codex_auth_state dev)" unknown "падение codex — не «не вошёл»"
eq "$(PATH=/nonexistent HOME="$TMP" CODEX_BIN="$TMP/missing" codex_auth_state dev)" "unknown" "бинаря нет — не тревога о входе"
case "$(codex_login_hint dev)" in *"CODEX_HOME=$TMP/lab/shared/codex codex login --device-auth"*) pass=$((pass + 1)) ;; *) fail=$((fail + 1)); echo "FAIL: подсказка входа" ;; esac
eq "$(FAKE_LOGIN="Logged in using ChatGPT" codex_auth_state_home "$TMP/lab/shared/codex")" chatgpt "вход по общему CODEX_HOME"
eq "$(cat "$TMP/home.log")" "$TMP/lab/shared/codex" "общий вход проверяется в общем каталоге"

# Общий вход: ссылки на auth.json и lock-файлы; свой вход агента переезжает в общий.
mkdir -p "$TMP/lab/a1/.codex" "$TMP/lab/a2/.codex"
echo '{"own":1}' > "$TMP/lab/a1/.codex/auth.json"
codex_link_shared_auth a1; eq "$?" 0 "ссылки агента a1"
eq "$(readlink "$TMP/lab/a1/.codex/auth.json")" "$TMP/lab/shared/codex/auth.json" "auth.json — ссылка на общий"
eq "$(cat "$TMP/lab/shared/codex/auth.json")" '{"own":1}' "свой вход a1 стал общим"
eq "$(stat -c %a "$TMP/lab/shared/codex/auth.json")" 600 "общий auth.json 600"
eq "$(stat -c %a "$TMP/lab/shared/codex")" 700 "общий каталог 700"
[ -f "$TMP/lab/shared/codex/auth.lock" ] && [ -L "$TMP/lab/a1/.codex/auth.json.lock" ]; eq "$?" 0 "lock-файлы общие"
echo '{"other":1}' > "$TMP/lab/a2/.codex/auth.json"
codex_link_shared_auth a2
eq "$(cat "$TMP/lab/a2/.codex/auth.json")" '{"own":1}' "второй агент видит общий вход"
eq "$(ls "$TMP/lab/a2/.codex" | grep -c '^auth.json.bak-')" 1 "чужой вход a2 отложен в .bak"
codex_link_shared_auth a2; eq "$?" 0 "повторный вызов идемпотентен"
eq "$(ls "$TMP/lab/a2/.codex" | grep -c '^auth.json.bak-')" 1 "повтор ничего не откладывает"

# Проверка входа: первый проход и каждые N; N=1 — каждый проход (раньше — никогда).
due() { if codex_auth_check_due "$1" "$2"; then echo y; else echo n; fi; }
eq "$(due 1 10)$(due 2 10)$(due 10 10)$(due 11 10)$(due 21 10)" "ynnyy" "проверка входа раз в 10 проходов"
eq "$(due 1 1)$(due 2 1)$(due 3 1)" "yyy" "N=1 — каждый проход"
eq "$(due 1 0)$(due 2 0)" "yy" "N=0 — как каждый проход, без деления на ноль"

# Порядок поиска без CODEX_BIN: закреплённая копия, ~/.local/bin/codex, PATH.
. "$HERE/codex-install.sh"
PINNED="$(codex_install_root)/$CODEX_PINNED_VERSION/bin/codex"
mkdir -p "$(dirname "$PINNED")" "$HOME/.local/bin" "$TMP/pathbin"
for f in "$PINNED" "$HOME/.local/bin/codex" "$TMP/pathbin/codex"; do
  cp "$TMP/codex" "$f"
done
found() { (unset CODEX_BIN; PATH="$TMP/pathbin:$PATH" codex_bin); }
eq "$(found)" "$PINNED" "закреплённая копия главнее чужой ~/.local/bin/codex"
eq "$(PATH="$TMP/pathbin:$PATH" codex_bin)" "$TMP/codex" "CODEX_BIN главнее копии"
# Без заранее подключённого установщика версия берётся из него лениво.
eq "$(env -u CODEX_BIN bash -c 'set -u; . "$1"; codex_bin' _ "$HERE/codex-watch.sh")" \
  "$PINNED" "ленивое подключение codex-install.sh"
rm "$PINNED"
eq "$(found)" "$HOME/.local/bin/codex" "копии нет — ~/.local/bin/codex"
rm "$HOME/.local/bin/codex"
eq "$(found)" "$TMP/pathbin/codex" "нет и её — PATH"

HB="$TMP/hb"
codex_heartbeat_stale "$HB" 60; eq "$?" 0 "нет heartbeat = устарел"
date +%s > "$HB"
codex_heartbeat_stale "$HB" 60; eq "$?" 1 "свежий heartbeat"
echo $(( $(date +%s) - 120 )) > "$HB"
codex_heartbeat_stale "$HB" 60; eq "$?" 0 "старый heartbeat"
echo "мусор" > "$HB"
codex_heartbeat_stale "$HB" 60; eq "$?" 0 "нечисловой heartbeat = устарел"

# Шаблоны процессов: драйвер этого агента, а не соседа; app-server по порту агента.
eq "$(printf '%s' "$TMP/lab/dev/.claude/labops-tg-plugin/plugin/src/server.ts" | grep -cE "$(codex_driver_pattern dev)")" 1 "драйвер агента"
eq "$(printf '%s' "$TMP/lab/devops/.claude/labops-tg-plugin/plugin/src/server.ts" | grep -cE "$(codex_driver_pattern dev)")" 0 "драйвер соседа не задет"
eq "$(printf '%s' '/x/codex app-server -c mcp_servers.labops-channel.url="http://127.0.0.1:6003/mcp"' | grep -cE "$(codex_appserver_pattern 6003)")" 1 "app-server по порту"
eq "$(printf '%s' '/x/codex app-server -c mcp_servers.labops-channel.url="http://127.0.0.1:60031/mcp"' | grep -cE "$(codex_appserver_pattern 6003)")" 0 "чужой порт не задет"

# Драйвер, запущенный ровно той строкой, что в session-exec.sh, виден codex_driver_pid: живой
# процесс с поддельным bun в cwd каталога плагина (как у панели tmux).
PLUGIN_DIR="$TMP/lab/dev/.claude/labops-tg-plugin/plugin"
mkdir -p "$PLUGIN_DIR/src" "$TMP/fakebin"
# Поддельный bun — bash-скрипт: его cmdline = «bash <bun> <аргументы>», аргументы остаются.
# По SIGTERM гасит и свой sleep, чтобы после теста не оставалось сирот.
printf '#!/usr/bin/env bash\nsleep 30 & S=$!\ntrap "kill $S; exit 0" TERM\nwait\n' \
  > "$TMP/fakebin/bun"
chmod +x "$TMP/fakebin/bun"
EXEC_LINE="$(grep -m1 -E '^[[:space:]]*exec bun ' "$HERE/../session-exec.sh" | sed -E 's/^[[:space:]]+//')"
eq "$([ -n "$EXEC_LINE" ] && echo found)" found "строка запуска драйвера в session-exec.sh"
( cd "$PLUGIN_DIR" && PATH="$TMP/fakebin:$PATH" eval "$EXEC_LINE" ) &
DRIVER_SHELL=$!
DRIVER_FOUND=""
for _ in $(seq 1 50); do
  DRIVER_FOUND="$(codex_driver_pid dev)"
  [ -n "$DRIVER_FOUND" ] && break
  sleep 0.1
done
eq "$([ -n "$DRIVER_FOUND" ] && echo seen)" seen "живой драйвер из session-exec.sh виден watchdog"
eq "$(codex_driver_pid devops)" "" "драйвер не приписан соседу"
pkill -f "$(codex_driver_pattern dev)" 2>/dev/null || true
wait "$DRIVER_SHELL" 2>/dev/null || true

# codex_stop_driver: SIGTERM и ожидание brain-flush; упрямый драйвер — SIGKILL после ожидания.
eq "$(codex_stop_driver dev)" none "драйвера нет — нечего останавливать"
start_fake_driver() {   # <тело скрипта bun>
  printf '#!/usr/bin/env bash\n%s\n' "$1" > "$TMP/fakebin/bun"
  chmod +x "$TMP/fakebin/bun"
  ( cd "$PLUGIN_DIR" && PATH="$TMP/fakebin:$PATH" eval "$EXEC_LINE" ) &
  for _ in $(seq 1 50); do [ -n "$(codex_driver_pid dev)" ] && break; sleep 0.1; done
}
# Штатный: на SIGTERM «сбрасывает память» и выходит.
export FLUSH_MARK="$TMP/flushed"
rm -f "$FLUSH_MARK"
start_fake_driver 'sleep 30 & S=$!
trap "kill $S; sleep 1; echo flushed > \"$FLUSH_MARK\"; exit 0" TERM
wait'
eq "$(CODEX_STOP_WAIT=10 codex_stop_driver dev)" graceful "SIGTERM: драйвер вышел сам"
eq "$(cat "$FLUSH_MARK" 2>/dev/null)" flushed "успел сбросить память до выхода"
# Упрямый: SIGTERM игнорирует — после ожидания SIGKILL.
start_fake_driver 'trap "" TERM; while :; do sleep 1; done'
eq "$(CODEX_STOP_WAIT=1 codex_stop_driver dev)" killed "SIGTERM проигнорирован — SIGKILL"
eq "$(codex_driver_pid dev)" "" "после остановки драйвера нет"
wait 2>/dev/null || true

# Простой агента: очередь драйвера, папка-очередь и возраст дневника.
unset TELEGRAM_STATE_DIR
IWS="$TMP/lab/idle/.claude"
ISTATE="$TMP/lab/shared/state/idle/telegram"
mkdir -p "$IWS/core/active" "$IWS/state/codex-inbox/failed" "$ISTATE"
idle() { if codex_agent_idle idle "$IWS" "${1:-10}"; then echo y; else echo n; fi; }
eq "$(codex_state_root idle)" "$ISTATE" "каталог состояния по умолчанию"
eq "$(TELEGRAM_STATE_DIR=/env/state codex_state_root idle)" /env/state "каталог из окружения"
eq "$(idle)" n "нет дневника — простоя нет"
eq "$(idle 0)" n "нет дневника и порог 0 — простоя нет"
echo "запись" > "$IWS/core/active/episodic.md"
eq "$(idle)" n "свежий дневник — не простой"
eq "$(idle 0)" y "порог 0 — простой сразу"
touch -d '-11 min' "$IWS/core/active/episodic.md"
eq "$(idle)" y "дневник старше порога — простой"
eq "$(idle 12)" n "порог больше возраста дневника"
: > "$ISTATE/codex-queue.json"
eq "$(idle)" n "есть codex-queue.json — не простой"
rm "$ISTATE/codex-queue.json"
: > "$IWS/state/codex-inbox/task.json"
eq "$(idle)" n "задача в папке-очереди — не простой"
rm "$IWS/state/codex-inbox/task.json"
: > "$IWS/state/codex-inbox/.tmp.json"
: > "$IWS/state/codex-inbox/failed/old.json"
: > "$IWS/state/codex-inbox/.silent-supported"
eq "$(idle)" y "имена с точкой и failed/ не считаются"
# channel.env главнее окружения — как у resolve_agent_env.
printf 'TELEGRAM_STATE_DIR="%s"\n' "$TMP/custom-state" > "$ISTATE/channel.env"
eq "$(TELEGRAM_STATE_DIR=/env/state codex_state_root idle)" "$TMP/custom-state" \
  "каталог из channel.env"
mkdir -p "$TMP/custom-state"; : > "$TMP/custom-state/codex-queue.json"
eq "$(idle)" n "очередь в переопределённом каталоге"
eq "$(codex_episodic_stamp "$TMP/nowhere" || echo none)" none "отметки без дневника нет"

echo "codex-watch.test.sh: $pass ok, $fail fail"
[ "$fail" -eq 0 ]
