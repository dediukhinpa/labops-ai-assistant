#!/usr/bin/env bash
# Тесты harness-ready.sh: настоящий tmux на СВОЁМ сокете, поддельные драйвер, прокси и codex.
# Каждый вызов tmux идёт через обёртку с -S: общий сервер роя не задевается ни при каком сбое.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
D="$(mktemp -d)"
# shellcheck source=tmux-test-isolation.sh
. "$(dirname "$0")/tmux-test-isolation.sh"
tmux_test_isolate "$D"
export HOME="$D/home" CLAUDE_LAB="$D/lab" PYTHONDONTWRITEBYTECODE=1
export HARNESS_READY_POLL_SEC=0.2 D
SOCK="$D/sock"
PIDS=()
cleanup() {
  local p
  for p in ${PIDS[@]+"${PIDS[@]}"}; do kill "$p" 2>/dev/null || true; done
  /usr/bin/tmux -S "$SOCK" kill-server 2>/dev/null || true
  rm -rf -- "$D"
}
trap cleanup EXIT
mkdir -p "$HOME" "$D/bin"
printf '#!/bin/sh\nexec /usr/bin/tmux -S "%s" -f /dev/null "$@"\n' "$SOCK" > "$D/bin/tmux"
cat > "$D/bin/codex" <<'EOF'
#!/bin/sh
case "$(cat "$D/auth")" in
  chatgpt) echo "Logged in using ChatGPT" ;;
  apikey) echo "Logged in using an API key" ;;
  none) echo "Not logged in" ;;
  *) echo "strange" ;;
esac
EOF
chmod +x "$D/bin/tmux" "$D/bin/codex"
export PATH="$D/bin:$PATH" CODEX_BIN="$D/bin/codex"
cat > "$D/listen.py" <<'EOF'
import http.server, sys

class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass

http.server.HTTPServer(("127.0.0.1", int(sys.argv[1])), Handler).serve_forever()
EOF

A="t-ready-agent"
WS="$CLAUDE_LAB/$A/.claude"
SERVER="$WS/labops-tg-plugin/plugin/src/server.ts"
PORT=47701
PROXY_PORT=47710
S="labops-$A"
mkdir -p "$(dirname "$SERVER")" "$WS/state" "$CLAUDE_LAB/$A/.codex" \
  "$CLAUDE_LAB/shared/state/$A/telegram"
cp "$D/listen.py" "$SERVER"
echo "TELEGRAM_WEBHOOK_PORT=$PORT" > "$CLAUDE_LAB/shared/state/$A/telegram/channel.env"

# shellcheck source=harness-ready.sh
. "$HERE/harness-ready.sh"

PASS=0
FAIL=0
pass() { PASS=$((PASS + 1)); }
fail() { FAIL=$((FAIL + 1)); echo "  FAIL: $1"; }
# expect <имя> <харнес> <кусок причины | пусто> [since]
expect() {
  local got
  got="$(harness_ready_reason "$A" "$2" "${4:-$SINCE}")"
  if { [ -z "$3" ] && [ -z "$got" ]; } || { [ -n "$3" ] && [[ "$got" == *"$3"* ]]; }; then
    pass
  else
    fail "$1: получено «$got»"
  fi
}
check() { local name="$1"; shift; if "$@"; then pass; else fail "$name"; fi; }

wait_port() { # <порт> <1 слушается | 0 свободен>
  local i state
  for ((i = 0; i < 100; i++)); do
    if (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null; then state=1; else state=0; fi
    [ "$state" = "$2" ] && return 0
    sleep 0.1
  done
  echo "порт $1 не в состоянии $2" >&2
  return 1
}
pane_start() { tmux new-session -d -s "$S" "$@"; }
pane_stop() { tmux kill-session -t "=$S" 2>/dev/null || true; wait_port "$PORT" 0; }
outside() { # посторонний слушатель порта агента
  python3 "$D/listen.py" "$PORT" &
  OUTSIDE=$!
  PIDS+=("$OUTSIDE")
  wait_port "$PORT" 1
}
outside_stop() { kill "$OUTSIDE"; wait "$OUTSIDE" 2>/dev/null || true; wait_port "$PORT" 0; }

# Сервер tmux поднимаем посторонней сессией: иначе путь драйвера окажется в его cmdline.
tmux new-session -d -s keep sleep 600
python3 "$D/listen.py" "$PROXY_PORT" &
PROXY=$!
PIDS+=("$PROXY")
wait_port "$PROXY_PORT" 1
printf 'model_provider = "labops-pii"\n[model_providers.labops-pii]\nbase_url = "%s"\n' \
  "http://127.0.0.1:$PROXY_PORT/backend-api/codex" > "$D/config.toml"
cp "$D/config.toml" "$CLAUDE_LAB/$A/.codex/config.toml"
SINCE="$(date +%s)"
beat() { echo "${1:-$(date +%s)}" > "$WS/state/heartbeat"; }
echo chatgpt > "$D/auth"
beat

echo "── codex ──"
echo none > "$D/auth"; expect "нет входа" codex "нет входа в ChatGPT"
echo apikey > "$D/auth"; expect "вход по ключу" codex "API-ключу"
echo strange > "$D/auth"; expect "непонятный ответ — не про вход" codex "нет сессии tmux"
echo chatgpt > "$D/auth"; expect "нет сессии" codex "нет сессии tmux"
expect "неизвестный харнес" gemini "неизвестный харнес"
pane_start sleep 600
expect "нет драйвера" codex "драйвер Codex не запущен"
pane_stop
pane_start python3 "$SERVER" 47702
wait_port 47702 1
expect "порт не слушается" codex "не слушается"
outside
expect "порт у постороннего" codex "посторонним"
outside_stop
pane_stop
pane_start python3 "$SERVER" "$PORT"
wait_port "$PORT" 1
expect "готов" codex ""
rm "$WS/state/heartbeat"; expect "нет heartbeat" codex "нет heartbeat"
beat junk; expect "мусор в heartbeat" codex "нет heartbeat"
beat $((SINCE - 10)); expect "старый heartbeat" codex "не обновлялся"
beat
rm "$CLAUDE_LAB/$A/.codex/config.toml"
expect "прокси не настроен" codex "не настроен pii-proxy"
sed "s/$PROXY_PORT/47719/" "$D/config.toml" > "$CLAUDE_LAB/$A/.codex/config.toml"
expect "прокси лежит" codex "не отвечает на /health"
cp "$D/config.toml" "$CLAUDE_LAB/$A/.codex/config.toml"
echo direct > "$WS/state/pii-mode"; expect "режим direct" codex "напрямую"
rm "$WS/state/pii-mode"

echo "── wait ──"
HARNESS_READY_REASON=old
started=$SECONDS
rc=0; harness_wait_ready "$A" codex "$SINCE" 10 2 || rc=$?
check "готов — 0" test "$rc" -eq 0
check "причина очищена" test -z "$HARNESS_READY_REASON"
check "держался не меньше stable" test $((SECONDS - started)) -ge 1
echo apikey > "$D/auth"
started=$SECONDS
rc=0; harness_wait_ready "$A" codex "$SINCE" 30 1 || rc=$?
check "вход по ключу — сразу 1" test "$rc" -eq 1 -a $((SECONDS - started)) -lt 10
check "причина дошла до вызывающего" test "$HARNESS_READY_REASON" = "$HARNESS_READY_APIKEY"
echo none > "$D/auth"
started=$SECONDS
rc=0; harness_wait_ready "$A" codex "$SINCE" 30 1 || rc=$?
check "нет входа — сразу 1" test "$rc" -eq 1 -a $((SECONDS - started)) -lt 10
echo chatgpt > "$D/auth"
rc=0; harness_wait_ready "$A" codex "$SINCE" 2 30 || rc=$?
check "не продержался stable — 1" test "$rc" -eq 1
check "и причина об этом" test "${HARNESS_READY_REASON/не продержалась/}" != "$HARNESS_READY_REASON"
pane_stop
rc=0; harness_wait_ready "$A" codex "$SINCE" 1 1 || rc=$?
check "не готов — 1 с причиной" \
  test "$rc" -eq 1 -a "$HARNESS_READY_REASON" = "нет сессии tmux $S"

echo "── claude с каналом ──"
expect "нет сессии" claude "нет сессии tmux"
# Порт слушает не сам процесс панели, а его потомок.
pane_start bash -c 'python3 "$1" "$2"; true' _ "$D/listen.py" "$PORT"
wait_port "$PORT" 1
rm "$WS/state/heartbeat"
expect "порт у потомка панели, heartbeat не нужен" claude ""
pane_stop
pane_start sleep 600
expect "порт не слушается" claude "не слушается"
outside
expect "порт у постороннего" claude "посторонним"
printf '#!/bin/sh\necho "LISTEN 0 5 127.0.0.1:%s 0.0.0.0:*"\n' "$PORT" > "$D/bin/ss"
chmod +x "$D/bin/ss"
hash -r
expect "ss без pid — достаточно, что слушается" claude ""
rm "$D/bin/ss"
mkdir "$D/noss"
for tool in cat grep head; do ln -s "$(command -v "$tool")" "$D/noss/$tool"; done
cp "$D/bin/tmux" "$D/noss/tmux"
hash -r
got="$(PATH="$D/noss"; hash -r; harness_ready_reason "$A" claude "$SINCE")"
check "без ss, порт слушается: «$got»" test -z "$got"
outside_stop
got="$(PATH="$D/noss"; hash -r; harness_ready_reason "$A" claude "$SINCE")"
check "без ss, порт свободен" test "$got" = "webhook-порт $PORT не слушается"

echo "── claude без канала ──"
mv "$WS/labops-tg-plugin" "$D/plugin-aside"
expect "нет heartbeat" claude "нет heartbeat"
beat $((SINCE - 10)); expect "старый heartbeat" claude "не обновлялся"
beat; expect "готов по heartbeat" claude ""
# Панель, которая всё время перезапускается, готовой не считается.
( while :; do
    tmux respawn-pane -k -t "=$S:^.{top-left}" sleep 600 2>/dev/null || true
    sleep 0.7
  done ) &
FLAP=$!
PIDS+=("$FLAP")
rc=0; harness_wait_ready "$A" claude "$SINCE" 5 3 || rc=$?
kill "$FLAP"; wait "$FLAP" 2>/dev/null || true
check "перезапуски панели — не готов" test "$rc" -eq 1
rc=0; harness_wait_ready "$A" claude "$SINCE" 10 1 || rc=$?
check "после перезапусков — готов" test "$rc" -eq 0

check "source без вывода под set -euo pipefail" \
  test -z "$(bash -c 'set -euo pipefail; . "$1"' _ "$HERE/harness-ready.sh" 2>&1)"

echo "harness-ready.test.sh: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
