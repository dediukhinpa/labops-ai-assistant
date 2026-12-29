#!/usr/bin/env bash
# Тесты harness-files.sh на выдуманном репозитории и лаборатории во временной папке.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
D="$(mktemp -d)"
trap 'rm -rf -- "$D"' EXIT
export HOME="$D/home" CLAUDE_LAB="$D/lab" PYTHONDONTWRITEBYTECODE=1
export GIT_CONFIG_NOSYSTEM=1 GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@example.invalid
export GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@example.invalid
mkdir -p "$HOME"

# shellcheck source=harness-files.sh
. "$HERE/harness-files.sh"

PASS=0
FAIL=0
pass() { PASS=$((PASS + 1)); }
fail() { FAIL=$((FAIL + 1)); echo "  FAIL: $1"; }
check() { local name="$1"; shift; if "$@"; then pass; else fail "$name"; fi; }
absent() { [ ! -e "$1" ] && [ ! -L "$1" ]; }

R="$D/repo"
P="$R/tg-plugin/plugin"
T="$R/agent-architecture/agent-template"
A="t-files-agent"
WS="$CLAUDE_LAB/$A/.claude"
AP="$WS/labops-tg-plugin/plugin"
PL="labops-tg-plugin/plugin"

mkdir -p "$P/src/state" "$P/tests" "$T/hooks" "$T/scripts"
echo v1 > "$P/src/server.ts"
echo state-v1 > "$P/src/state/store.js"
echo gone > "$P/src/gone.ts"
echo same > "$P/src/twin-a.ts"
echo same > "$P/src/twin-b.ts"
echo '{}' > "$P/package.json"
echo lock > "$P/bun.lock"
echo '{}' > "$P/.mcp.json"
echo hook-v1 > "$T/hooks/stop-hook.sh"
echo script-v1 > "$T/scripts/roll.sh"
echo never > "$T/scripts/not-installed.sh"
git -C "$R" init -q
git -C "$R" add -A
git -C "$R" commit -qm v1
cp -a "$R" "$D/repo-v1"
echo v2 > "$P/src/server.ts"
echo state-v2 > "$P/src/state/store.js"
echo same-v2 > "$P/src/twin-b.ts"
echo new > "$P/src/added.ts"
rm "$P/src/gone.ts"
echo hook-v2 > "$T/hooks/stop-hook.sh"
echo script-v2 > "$T/scripts/roll.sh"
git -C "$R" add -A
git -C "$R" commit -qm v2

# agent_from <репозиторий> — свежий агент с плагином и скриптами из него.
agent_from() {
  rm -rf -- "${CLAUDE_LAB:?}"
  mkdir -p "$AP" "$WS/hooks" "$WS/scripts"
  cp -a "$1/tg-plugin/plugin/." "$AP/"
  cp "$1/agent-architecture/agent-template/hooks/stop-hook.sh" "$WS/hooks/"
  cp "$1/agent-architecture/agent-template/scripts/roll.sh" "$WS/scripts/"
  chmod 750 "$WS/hooks/stop-hook.sh"
}
plan() { harness_files_plan "$A" "$R"; }
line() { printf '%s\t%s' "$1" "$2"; }
has_line() { grep -qxF "$(line "$2" "$3")" <<<"$1"; }

echo "── plan ──"
rc=0; harness_files_plan "$A" "$R" >/dev/null || rc=$?
check "нет плагина — 2" test "$rc" -eq 2
agent_from "$R"
rc=0; harness_files_plan "$A" "$D" >/dev/null || rc=$?
check "нет исходника — 3" test "$rc" -eq 3
check "совпало — пусто" test -z "$(plan)"

mkdir -p "$AP/.claude" "$AP/__pycache__" "$AP/src/__pycache__" "$AP/state" "$D/nm"
echo x > "$AP/.claude/s.json"
echo x > "$AP/__pycache__/a.pyc"
echo x > "$AP/src/__pycache__/b.pyc"
echo x > "$AP/state/run.json"
echo x > "$AP/bun.lock"
ln -s "$D/nm" "$AP/node_modules"
echo mine > "$WS/scripts/my-own.sh"
check "служебное и личный скрипт агента не в плане" test -z "$(plan)"

agent_from "$D/repo-v1"
out="$(plan)"
check "старая версия — update" has_line "$out" update "$PL/src/server.ts"
check "src/state сверяется" has_line "$out" update "$PL/src/state/store.js"
check "близнец по содержимому — update" has_line "$out" update "$PL/src/twin-b.ts"
check "нет у агента — update" has_line "$out" update "$PL/src/added.ts"
check "лишний из истории — update" has_line "$out" update "$PL/src/gone.ts"
check "старый хук — update" has_line "$out" update hooks/stop-hook.sh
check "старый скрипт — update" has_line "$out" update scripts/roll.sh
check "неустановленный скрипт не добавляется" test "${out/not-installed/}" = "$out"
check "своих правок нет" test "${out/foreign/}" = "$out"

agent_from "$R"
echo edited > "$AP/src/server.ts"
echo unknown > "$AP/src/extra.ts"
echo edited > "$WS/scripts/roll.sh"
echo v1 > "$AP/src/added.ts"
out="$(plan)"
check "своя правка — foreign" has_line "$out" foreign "$PL/src/server.ts"
check "неизвестный файл в плагине — foreign" has_line "$out" foreign "$PL/src/extra.ts"
check "своя правка скрипта — foreign" has_line "$out" foreign scripts/roll.sh
check "версия другого пути — foreign" has_line "$out" foreign "$PL/src/added.ts"

agent_from "$D/repo-v1"
cp -a "$R" "$D/nogit"
rm -rf -- "$D/nogit/.git"
out="$(harness_files_plan "$A" "$D/nogit")"
check "без истории git — foreign" has_line "$out" foreign "$PL/src/server.ts"

agent_from "$R"
rm -rf -- "$AP"
ln -s "$P" "$AP"
check "ссылка на исходник — расхождений нет" test -z "$(plan)"
agent_from "$R"
mv "$AP/src" "$D/foreign-src"
ln -s "$D/foreign-src" "$AP/src"
out="$(plan)"
check "каталог-ссылка — одна строка foreign" test "$out" = "$(line foreign "$PL/src")"
harness_files_apply "$A" "$R" "$D/aside-dirlink" >/dev/null 2>&1
check "apply снимает каталог-ссылку" test ! -L "$AP/src"
check "чужой каталог не тронут" test -f "$D/foreign-src/server.ts"

echo "── apply ──"
agent_from "$D/repo-v1"
echo unknown > "$AP/src/extra.ts"
echo mine > "$WS/scripts/my-own.sh"
rc=0; harness_files_apply "$A" "$R" "$D/aside" >/dev/null 2>&1 || rc=$?
check "apply — 0" test "$rc" -eq 0
check "после apply план пуст" test -z "$(plan)"
check "новая версия на месте" test "$(cat "$AP/src/server.ts")" = v2
check "старая версия в aside" test "$(cat "$D/aside/$PL/src/server.ts")" = v1
check "лишний файл убран" absent "$AP/src/gone.ts"
check "лишние файлы в aside" test -f "$D/aside/$PL/src/gone.ts" -a -f "$D/aside/$PL/src/extra.ts"
check "прежний скрипт в aside" test "$(cat "$D/aside/scripts/roll.sh")" = script-v1
check "права скрипта сохранены" test "$(stat -c %a "$WS/hooks/stop-hook.sh")" = 750
check "недостающий скрипт не добавлен" absent "$WS/scripts/not-installed.sh"
check "личный скрипт на месте" test "$(cat "$WS/scripts/my-own.sh")" = mine
check "aside закрыт" test "$(stat -c %a "$D/aside")" = 700

agent_from "$D/repo-v1"
harness_files_apply "$A" "$R" "$D/aside" >/dev/null 2>&1
check "прежнее в aside не перезаписано" test -f "$D/aside/scripts/roll.sh.1"

agent_from "$D/repo-v1"
cp -a "$D/repo-v1/tg-plugin" "$D/other-checkout"
rm -rf -- "$WS/labops-tg-plugin"
ln -s "$D/other-checkout" "$WS/labops-tg-plugin"
harness_files_apply "$A" "$R" "$D/aside-link" >/dev/null 2>&1
check "ссылка на чужой checkout заменена копией" test ! -L "$WS/labops-tg-plugin"
check "чужой checkout не изменён" test "$(cat "$D/other-checkout/plugin/src/server.ts")" = v1
check "чужой checkout цел" test -f "$D/other-checkout/plugin/src/gone.ts"

agent_from "$R"
rm -rf -- "$AP"
ln -s "$P" "$AP"
rc=0; harness_files_apply "$A" "$R" "$D/aside-src" >/dev/null 2>&1 || rc=$?
check "ссылка на исходник: apply 0, исходник цел" \
  test "$rc" -eq 0 -a -f "$P/src/server.ts" -a -L "$AP"

rm -rf -- "${CLAUDE_LAB:?}"
rc=0; harness_files_apply "$A" "$R" "$D/aside-none" >/dev/null 2>&1 || rc=$?
check "apply без плагина — 2" test "$rc" -eq 2

# Файл плагина вне списка provision_plugin обновить нечем: apply обязан сказать об этом.
agent_from "$R"
echo x > "$P/outside-provision.txt"
rc=0; harness_files_apply "$A" "$R" "$D/aside-rest" >/dev/null 2>&1 || rc=$?
check "остались расхождения — 1" test "$rc" -eq 1
rm "$P/outside-provision.txt"

check "source без вывода под set -euo pipefail" \
  test -z "$(bash -c 'set -euo pipefail; . "$1"' _ "$HERE/harness-files.sh" 2>&1)"

echo "harness-files.test.sh: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
