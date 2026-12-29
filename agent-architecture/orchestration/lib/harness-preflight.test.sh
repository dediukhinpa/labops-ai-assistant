#!/usr/bin/env bash
# Тесты harness-preflight.sh: группы, защитный хук, CODEX_REQUIRED_HOOK.
# Всё в своей временной лаборатории и своём HOME; живых агентов не касается.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
D="$(mktemp -d)"
trap 'rm -rf -- "$D"' EXIT
export HOME="$D/home" CLAUDE_LAB="$D/home/.claude-lab" PYTHONDONTWRITEBYTECODE=1
unset TELEGRAM_MULTICHAT_ENABLED TELEGRAM_STATE_DIR TELEGRAM_CONFIG_FILE CODEX_REQUIRED_HOOK

A="t-preflight-agent"
WS="$CLAUDE_LAB/$A/.claude"
STATE="$CLAUDE_LAB/shared/state/$A/telegram"
CODEX="$CLAUDE_LAB/$A/.codex"
mkdir -p "$WS/hooks" "$STATE" "$CODEX" "$HOME/.claude"

# shellcheck source=harness-preflight.sh
. "$HERE/harness-preflight.sh"

PASS=0
FAIL=0
pass() { PASS=$((PASS + 1)); }
fail() { FAIL=$((FAIL + 1)); echo "  FAIL: $1"; }
check() { # <имя> <команда...>
  local name="$1"; shift
  if "$@"; then pass; else fail "$name"; fi
}
has() { [[ "$1" == *"$2"* ]]; }
hasnt() { [[ "$1" != *"$2"* ]]; }

channel() { printf '%s\n' "$@" > "$STATE/channel.env"; }
config() { printf '%s' "$1" > "${2:-$STATE/config.json}"; }
groups() { if harness_groups_on "$A"; then echo on; else echo off; fi; }

echo "── группы ──"
channel "X=1"
check "нет настроек — выключены" test "$(groups)" = off
for v in 1 true YES On; do
  channel "TELEGRAM_MULTICHAT_ENABLED=$v"
  check "переменная $v включает" test "$(groups)" = on
done
config '{"multichat":{"enabled":true}}'
for v in 0 false "" нет; do
  channel "TELEGRAM_MULTICHAT_ENABLED=$v"
  check "переменная «$v» важнее config.json" test "$(groups)" = off
done
channel 'export TELEGRAM_MULTICHAT_ENABLED="true"'
check "export и кавычки" test "$(groups)" = on
channel "X=1"
check "config.json true" test "$(groups)" = on
config '{"multichat":{"enabled":false}}'
check "config.json false" test "$(groups)" = off
config '{broken'
check "битый config.json" test "$(groups)" = off
config '{"multichat":{"enabled":true}}' "$D/own.json"
channel "TELEGRAM_CONFIG_FILE=$D/own.json"
check "TELEGRAM_CONFIG_FILE" test "$(groups)" = on
mkdir -p "$D/state2"
config '{"multichat":{"enabled":true}}' "$D/state2/config.json"
channel "TELEGRAM_STATE_DIR=$D/state2"
check "TELEGRAM_STATE_DIR" test "$(groups)" = on
channel "X=1"
check "чужая переменная окружения не наследуется" \
  test "$(TELEGRAM_MULTICHAT_ENABLED=1 TELEGRAM_STATE_DIR="$D/state2" groups)" = off
rm "$STATE/channel.env"
config '{"multichat":{"enabled":true}}'
check "без channel.env берётся config.json" test "$(groups)" = on

echo "── CODEX_REQUIRED_HOOK ──"
channel "X=1"
check "не задан — пусто" test -z "$(harness_required_hook "$A")"
check "чужое окружение не наследуется" test -z "$(CODEX_REQUIRED_HOOK=x harness_required_hook "$A")"
channel 'CODEX_REQUIRED_HOOK="python3 ${HOME}/g/guard.py --codex"'
check "значение как у сессии" \
  test "$(harness_required_hook "$A")" = "python3 $HOME/g/guard.py --codex"

echo "── защитный хук ──"
# hook_json <файл> <matcher|-> <type> <command> [<command>...]
hook_json() {
  python3 -I - "$@" <<'PY'
import json, sys
path, matcher, kind, *commands = sys.argv[1:]
group = {"hooks": [{"type": kind, "command": c} for c in commands]}
if matcher != "-":
    group["matcher"] = matcher
with open(path, "w", encoding="utf-8") as fh:
    json.dump({"hooks": {"PreToolUse": [group]}}, fh)
PY
}
reset() {
  rm -f "$WS/settings.json" "$WS/settings.local.json" "$HOME/.claude/settings.json" \
    "$HOME/.claude/settings.local.json" "$CODEX/hooks.json"
  channel "X=1"
}
problem() { harness_guard_problem "$A"; }
BEAT="bash \${HOME}/.claude-lab/$A/.claude/hooks/heartbeat-hook.sh"
GUARD="python3 \${HOME}/.claude-lab/$A/.claude/hooks/tony-guard.py"
REQ="python3 $WS/hooks/tony-guard.py --codex"

# Хук только в настройках рабочей папки сессии (папка плагина) тоже защитный.
reset
mkdir -p "$WS/labops-tg-plugin/plugin/.claude"
hook_json "$WS/labops-tg-plugin/plugin/.claude/settings.local.json" "*" command "$GUARD"
check "хук папки плагина — защитный" has "$(problem)" tony-guard.py
rm -f "$WS/labops-tg-plugin/plugin/.claude/settings.local.json"
# Тот же скрипт с другими аргументами — другая защита.
hook_json "$WS/settings.json" "*" command "$GUARD bash-rules"
channel "CODEX_REQUIRED_HOOK=\"python3 $WS/hooks/tony-guard.py log-only\""
hook_json "$CODEX/hooks.json" "*" command "python3 $WS/hooks/tony-guard.py log-only"
check "другие аргументы — не перенесён" has "$(problem)" tony-guard.py
channel "CODEX_REQUIRED_HOOK=\"python3 $WS/hooks/tony-guard.py bash-rules --codex\""
hook_json "$CODEX/hooks.json" "*" command "python3 $WS/hooks/tony-guard.py bash-rules --codex"
check "те же аргументы и --codex — перенесён" test -z "$(problem)"

reset
check "файлов нет — пусто" test -z "$(problem)"
hook_json "$WS/settings.json" "*" command "$BEAT"
check "только наш heartbeat — пусто" test -z "$(problem)"
hook_json "$WS/settings.json" "*" command "bash $CLAUDE_LAB/other/.claude/hooks/heartbeat-hook.sh"
check "чужой heartbeat — защитный" has "$(problem)" heartbeat-hook.sh
# Лаборатория не в ~/.claude-lab: шаблон всё равно пишет путь через неё.
mkdir -p "$HOME/zz-lab/$A/.claude"
hook_json "$HOME/zz-lab/$A/.claude/settings.json" "*" command "$BEAT"
check "heartbeat из шаблона при другом CLAUDE_LAB — пусто" \
  test -z "$(CLAUDE_LAB="$HOME/zz-lab" harness_guard_problem "$A")"
hook_json "$WS/settings.json" "*" command "$BEAT; /x/evil.sh"
check "heartbeat с добавкой — защитный" test -n "$(problem)"

reset
hook_json "$WS/settings.json" Bash command "TOKEN=sekret-123 $GUARD --key sekret-456"
out="$(problem)"
check "назван скрипт" has "$out" tony-guard.py
check "сказано, что сделать" has "$out" CODEX_REQUIRED_HOOK
check "секреты не выводятся" hasnt "$out" sekret
hook_json "$WS/settings.json" Bash command "curl -H sekret-789 http://x"
out="$(problem)"
check "команда без скрипта" has "$out" "без файла скрипта"
check "секрет из команды не выводится" hasnt "$out" sekret
rc=0; harness_guard_problem "$A" >/dev/null || rc=$?
check "код всегда 0" test "$rc" -eq 0

transfer() { # <CODEX_REQUIRED_HOOK> <matcher> [<команда в hooks.json>]
  channel "CODEX_REQUIRED_HOOK='$1'"
  hook_json "$CODEX/hooks.json" "$2" command "${3:-$1}"
}
reset
hook_json "$WS/settings.json" Bash command "$GUARD"
for m in "" "*" ".*" -; do
  transfer "$REQ" "$m"
  check "перенесён, matcher «$m»" test -z "$(problem)"
done
transfer "python3 -I ~/.claude-lab/$A/.claude/hooks/tony-guard.py" "*"
check "перенесён: тильда" test -z "$(problem)"
channel "CODEX_REQUIRED_HOOK='python3 \"$WS/hooks/tony-guard.py\"'"
hook_json "$CODEX/hooks.json" "*" command "python3 \"$WS/hooks/tony-guard.py\""
check "перенесён: путь в кавычках" test -z "$(problem)"
transfer "python3 \"~/.claude-lab/$A/.claude/hooks/tony-guard.py\"" "*"
check "тильда в кавычках не раскрывается" test -n "$(problem)"
transfer "$REQ" Bash
check "matcher не на все инструменты" has "$(problem)" hooks.json
transfer "$REQ" "*" "$REQ --other"
check "в hooks.json другая команда" has "$(problem)" hooks.json
rm "$CODEX/hooks.json"
check "нет hooks.json" test -n "$(problem)"
echo '{oops' > "$CODEX/hooks.json"
check "битый hooks.json" has "$(problem)" "hooks.json не читается"
transfer "python3 $WS/hooks/other.py" "*"
check "другой скрипт" has "$(problem)" "другой скрипт"
transfer "echo $WS/hooks/tony-guard.py" "*"
check "скрипт только упомянут" test -n "$(problem)"
transfer "$REQ" "*"
python3 -I - "$CODEX/hooks.json" <<'PY'
import json, sys
data = json.load(open(sys.argv[1]))
data["hooks"]["PreToolUse"][0]["hooks"][0]["async"] = True
json.dump(data, open(sys.argv[1], "w"))
PY
check "асинхронный хук не считается" test -n "$(problem)"

reset
hook_json "$WS/settings.json" "*" command "$BEAT" "$GUARD" "python3 /opt/second.py"
transfer "$REQ" "*"
out="$(problem)"
check "несколько: отказ об остальных" has "$out" second.py
check "несколько: совпавший не назван" hasnt "$out" tony-guard.py

reset
hook_json "$WS/settings.json" "*" command "$GUARD && /opt/second.sh"
transfer "$REQ" "*"
check "составная команда не переносится частично" test -n "$(problem)"
transfer "python3 /a/g.py && /opt/second.sh" "*"
hook_json "$WS/settings.json" "*" command "python3 /a/g.py && /opt/second.sh"
check "та же команда дословно — перенесена" test -z "$(problem)"

for f in "$WS/settings.local.json" "$HOME/.claude/settings.json" \
    "$HOME/.claude/settings.local.json"; do
  reset
  hook_json "$f" "*" command "$GUARD"
  check "хук в ${f#"$D/"}" has "$(problem)" tony-guard.py
done
for f in "$WS/settings.json" "$WS/settings.local.json" "$HOME/.claude/settings.json" \
    "$HOME/.claude/settings.local.json"; do
  reset
  echo '{broken' > "$f"
  check "битый JSON ${f#"$D/"}" has "$(problem)" "не читается"
done
reset
echo '{"hooks":{"PreToolUse":{"a":1}}}' > "$WS/settings.json"
check "не та структура" test -n "$(problem)"
reset
ln -s "$D/nowhere" "$WS/settings.json"
check "битая ссылка вместо настроек" test -n "$(problem)"
for kind in http prompt agent; do
  reset
  hook_json "$WS/settings.json" "*" "$kind" "sekret-url"
  transfer "$REQ" "*"
  out="$(problem)"
  check "тип $kind — отказ" has "$out" "«$kind»"
  check "тип $kind без секрета" hasnt "$out" sekret
done

echo "── подключение ──"
check "source без вывода под set -euo pipefail" \
  test -z "$(bash -c 'set -euo pipefail; . "$1"' _ "$HERE/harness-preflight.sh" 2>&1)"

echo "harness-preflight.test.sh: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
