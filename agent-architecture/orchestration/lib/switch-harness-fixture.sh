#!/usr/bin/env bash
# Общая заготовка тестов switch-harness*.test.sh: временная папка, проверки, лаборатория с
# реально установленным агентом. Подключается через source; вызывающий задаёт ROOT.
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

PASS=0; FAIL=0
check() {
  local name="$1"; shift
  if "$@"; then PASS=$((PASS + 1)); else FAIL=$((FAIL + 1)); echo "FAIL: $name" >&2; fi
}
eq() { [ "$1" = "$2" ] || { echo "  ожидалось '$2', получено '$1'" >&2; return 1; }; }
harness_of() { sed -n 's/^HARNESS=//p' "$1/shared/swarm.env"; }

# Пустой каркас лаборатории (для быстрых проверок аргументов).
skel_lab() {
  local lab="$TMP/lab-$1"
  mkdir -p "$lab/shared" "$lab/developer/.claude/core" "$lab/vanessa/.claude/core"
  printf 'HARNESS=%s\n' "${2:-claude}" > "$lab/shared/swarm.env"
  printf '%s' "$lab"
}
# Уникальное имя тест-агента: НЕ "developer" — иначе реальный путь (pgrep watchdog.sh <agent>)
# мог бы послать SIGHUP живому watchdog агента developer на хосте, где идёт тест.
AG="swhprobe"
# Плагин канала агенту: перевод сверяет его с репозиторием и без него на codex отказывает.
REPO="$(cd "$ROOT/.." && pwd)"
give_plugin() {   # <воркспейс>
  mkdir -p "$1/labops-tg-plugin"
  (cd "$REPO/tg-plugin" && tar --exclude=node_modules -cf - plugin) \
    | tar -xf - -C "$1/labops-tg-plugin"
  mkdir -p "$TMP/modules/zz-dep"
  ln -s "$TMP/modules" "$1/labops-tg-plugin/plugin/node_modules"
}
# real_lab <номер> [noplugin]
# Лаборатория с ОДНИМ реально установленным claude-агентом (для прогонов перехода).
real_lab() {
  local lab="$TMP/real-$1" home="$TMP/home-$1"
  mkdir -p "$lab/shared" "$home"
  printf 'HARNESS=claude\n' > "$lab/shared/swarm.env"
  env -i PATH="$PATH" HOME="$home" CLAUDE_LAB="$lab" NONINTERACTIVE=1 ENABLE_ALL=n CONFIRM=y \
    AGENT_NAME="$AG" LANGUAGE=Russian COMMIT_LANGUAGE=English GITHUB_USERNAME=op \
    MCP_HOST=127.0.0.1 AGENT_BEARER=bearer-x AGENT_SCOPES=decisions \
    bash "$ROOT/agent-template/install.sh" >/dev/null 2>&1
  echo 'ФАКТ-ПАМЯТИ-SW-4242' >> "$lab/$AG/.claude/core/USER.md"
  [ "${2:-}" = noplugin ] || give_plugin "$lab/$AG/.claude"
  printf '%s %s' "$lab" "$home"
}
