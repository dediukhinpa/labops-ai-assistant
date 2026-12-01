#!/usr/bin/env bash
# Юнит-тесты switch-harness.sh: разбор аргументов, dry-run, полный мок-прогон перехода
# (реально установленный агент, systemd/вход/pii замоканы) и автоматический откат при сбое.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"          # orchestration
ROOT="$(cd "$HERE/.." && pwd)"                 # agent-architecture
SWITCH="$HERE/switch-harness.sh"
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
  printf '%s %s' "$lab" "$home"
}
run() { CLAUDE_LAB="$1" bash "$SWITCH" "${@:2}" >/dev/null 2>&1; }

# 1-3. Разбор аргументов и no-op.
lab="$(skel_lab 1)"
run "$lab" gemini; check "неизвестный харнес -> rc 1" eq "$?" "1"
run "$lab";        check "без харнеса -> rc 1" eq "$?" "1"
run "$lab" claude; check "claude→claude no-op -> rc 0" eq "$?" "0"

# 4. dry-run ничего не меняет.
lab="$(skel_lab 4)"
CLAUDE_LAB="$lab" bash "$SWITCH" codex --dry-run >/dev/null 2>&1
check "dry-run -> rc 0" eq "$?" "0"
check "dry-run не создал бэкап" eq "$(ls "$lab/shared/backups" 2>/dev/null | wc -l)" "0"
check "dry-run не тронул swarm.env" eq "$(harness_of "$lab")" "claude"

# 5. Полный прогон claude→codex (systemd/вход/pii/рантайм замоканы): переход состоялся.
read -r lab home <<<"$(real_lab 5)"
CLAUDE_LAB="$lab" HOME="$home" SKIP_LOGIN=1 SKIP_PII_PROXY=1 SKIP_RUNTIME_INSTALL=1 \
  SWITCH_UNITCTL=true bash "$SWITCH" codex >/dev/null 2>&1
check "полный прогон claude→codex -> rc 0" eq "$?" "0"
check "swarm.env переключён на codex" eq "$(harness_of "$lab")" "codex"
check "codex config.toml отрендерен" eq "$([ -f "$lab/$AG/.codex/config.toml" ] && echo y)" "y"
check "идентичность codex посеяна" eq "$([ -f "$lab/$AG/.claude/AGENTS.src.md" ] && echo y)" "y"
check "вход ChatGPT — ссылка на общий вход роя" \
  eq "$(readlink "$lab/$AG/.codex/auth.json")" "$lab/shared/codex/auth.json"
check "память сохранена при переходе" \
  eq "$(grep -c 'ФАКТ-ПАМЯТИ-SW-4242' "$lab/$AG/.claude/core/USER.md")" "1"
check "бэкап создан" eq "$([ -d "$lab/shared/backups" ] && echo y)" "y"

# 6. Пустая лаборатория — отказ.
empty="$TMP/empty"; mkdir -p "$empty/shared"; printf 'HARNESS=claude\n' > "$empty/shared/swarm.env"
run "$empty" codex; check "пустой рой -> rc 1" eq "$?" "1"

# 7. Откат: сбой на перезапуске юнитов (SWITCH_UNITCTL=false) -> swarm.env возвращён к claude.
read -r lab home <<<"$(real_lab 7)"
CLAUDE_LAB="$lab" HOME="$home" SKIP_LOGIN=1 SKIP_PII_PROXY=1 SKIP_RUNTIME_INSTALL=1 \
  SWITCH_UNITCTL=false bash "$SWITCH" codex >/dev/null 2>&1
check "сбой перезапуска -> rc 1" eq "$?" "1"
check "откат вернул swarm.env к claude" eq "$(harness_of "$lab")" "claude"
check "откат убрал codex-конфиг" eq "$([ -e "$lab/$AG/.codex/config.toml" ] && echo y || echo n)" "n"
check "память цела после отката" \
  eq "$(grep -c 'ФАКТ-ПАМЯТИ-SW-4242' "$lab/$AG/.claude/core/USER.md")" "1"

# 8. Реальный путь (БЕЗ мока SWITCH_UNITCTL): стоп через stop-agent.sh (без sudo), рестарт —
#    SIGHUP watchdog. Watchdog'а в песочнице нет → agent_reexec_watchdog возвращает 1 → откат.
#    Имя агента уникально (swhprobe), поэтому pgrep не заденет никакой живой watchdog.
read -r lab home <<<"$(real_lab 8)"
CLAUDE_LAB="$lab" HOME="$home" SKIP_LOGIN=1 SKIP_PII_PROXY=1 SKIP_RUNTIME_INSTALL=1 \
  SWITCH_READY_WAIT=4 bash "$SWITCH" codex >/dev/null 2>&1
check "реальный путь без watchdog -> rc 1 (откат)" eq "$?" "1"
check "реальный путь: swarm.env возвращён к claude" eq "$(harness_of "$lab")" "claude"
check "реальный путь: codex-конфиг убран откатом" \
  eq "$([ -e "$lab/$AG/.codex/config.toml" ] && echo y || echo n)" "n"
check "реальный путь: память цела" \
  eq "$(grep -c 'ФАКТ-ПАМЯТИ-SW-4242' "$lab/$AG/.claude/core/USER.md")" "1"

# 9. Откат возвращает то, чего нет в архиве: симлинк node_modules плагина и .git в рабочей папке.
read -r lab home <<<"$(real_lab 9)"
mkdir -p "$TMP/nm" "$lab/$AG/.claude/labops-tg-plugin/plugin" "$lab/$AG/.claude/work/.git"
ln -s "$TMP/nm" "$lab/$AG/.claude/labops-tg-plugin/plugin/node_modules"
echo 'ref: refs/heads/main' > "$lab/$AG/.claude/work/.git/HEAD"
CLAUDE_LAB="$lab" HOME="$home" SKIP_LOGIN=1 SKIP_PII_PROXY=1 SKIP_RUNTIME_INSTALL=1 \
  SWITCH_UNITCTL=false bash "$SWITCH" codex >/dev/null 2>&1
check "откат вернул swarm.env (папки с node_modules и .git)" eq "$(harness_of "$lab")" "claude"
check "откат сохранил симлинк node_modules плагина" \
  eq "$(readlink "$lab/$AG/.claude/labops-tg-plugin/plugin/node_modules")" "$TMP/nm"
check "откат сохранил .git рабочей папки" \
  eq "$(cat "$lab/$AG/.claude/work/.git/HEAD" 2>/dev/null)" "ref: refs/heads/main"

# 10. Отключённый оператором агент (юнит disabled, watchdog нет) не роняет перевод: папка
#     конвертируется, но stop/restart зовутся только для работающего агента.
read -r lab home <<<"$(real_lab 10)"
OFF="swhoff"
env -i PATH="$PATH" HOME="$home" CLAUDE_LAB="$lab" NONINTERACTIVE=1 ENABLE_ALL=n CONFIRM=y \
  AGENT_NAME="$OFF" LANGUAGE=Russian COMMIT_LANGUAGE=English GITHUB_USERNAME=op \
  MCP_HOST=127.0.0.1 AGENT_BEARER=bearer-x AGENT_SCOPES=decisions \
  bash "$ROOT/agent-template/install.sh" >/dev/null 2>&1
cat > "$TMP/sysctl-off" <<SH
#!/usr/bin/env bash
[ "\$1 \$2" = "is-enabled claude-agent-$OFF.service" ] && { echo disabled; exit 1; }
exit 1
SH
cat > "$TMP/unitctl" <<SH
#!/usr/bin/env bash
echo "\$1 \$2" >> "$TMP/unitctl.log"
[ "\$2" != "$OFF" ]
SH
chmod +x "$TMP/sysctl-off" "$TMP/unitctl"
CLAUDE_LAB="$lab" HOME="$home" SKIP_LOGIN=1 SKIP_PII_PROXY=1 SKIP_RUNTIME_INSTALL=1 \
  SWITCH_SYSTEMCTL="$TMP/sysctl-off" SWITCH_UNITCTL="$TMP/unitctl" \
  bash "$SWITCH" codex >/dev/null 2>&1
check "отключённый агент не роняет перевод -> rc 0" eq "$?" "0"
check "отключённого агента не останавливали и не запускали" \
  eq "$(grep -c " $OFF\$" "$TMP/unitctl.log")" "0"
check "работающий агент перезапущен" eq "$(grep -c "^restart $AG\$" "$TMP/unitctl.log")" "1"
check "папка отключённого агента сконвертирована" \
  eq "$([ -f "$lab/$OFF/.codex/config.toml" ] && echo y)" "y"

# 11. pii-proxy: прокси агента ведёт к ChatGPT, а settings.json claude остаётся без прокси
#     (pii-setup.sh agent зовётся после флипа). systemctl — заглушка, сеть не нужна.
pii_run() {   # <lab> <home> <SWITCH_UNITCTL>
  CLAUDE_LAB="$1" HOME="$2" SKIP_LOGIN=1 SKIP_RUNTIME_INSTALL=1 SWITCH_UNITCTL="$3" \
    PII_RUNTIME_DIR="$2/rt" PII_CONFIG_DIR="$2/cfg" PII_UNIT_DIR="$2/units" PII_SKIP_BUILD=1 \
    PII_SYSTEMCTL="$TMP/pii-sysctl" PII_TESSERACT_CMD="$TMP/none" bash "$SWITCH" codex >/dev/null 2>&1
}
printf '#!/usr/bin/env bash\necho "$*" >> "%s"\n' "$TMP/pii-sysctl.log" > "$TMP/pii-sysctl"
chmod +x "$TMP/pii-sysctl"
read -r lab home <<<"$(real_lab 11)"
pii_run "$lab" "$home" true
check "перевод с pii-proxy -> rc 0" eq "$?" "0"
envf="$lab/$AG/.claude/secrets/pii-proxy.env"
port="$(sed -n 's/^PII_PROXY_PORT=//p' "$envf")"
check "upstream прокси — ChatGPT" \
  eq "$(sed -n 's/^PII_PROXY_UPSTREAM=//p' "$envf")" "https://chatgpt.com"
check "config.toml ходит через этот прокси" \
  eq "$(grep -c "127.0.0.1:$port/backend-api/codex" "$lab/$AG/.codex/config.toml")" "1"
check "settings.json claude без ANTHROPIC_BASE_URL" \
  eq "$(grep -c 'ANTHROPIC_BASE_URL' "$lab/$AG/.claude/settings.json")" "0"

# 12. Откат с уже существовавшим прокси: upstream claude вернулся, прокси перезапущен.
read -r lab home <<<"$(real_lab 12)"
mkdir -p "$lab/$AG/.claude/secrets"
printf 'PII_PROXY_PORT=6377\nPII_PROXY_UPSTREAM=https://api.anthropic.com\n' \
  > "$lab/$AG/.claude/secrets/pii-proxy.env"
: > "$TMP/pii-sysctl.log"
pii_run "$lab" "$home" false
check "откат с прокси -> rc 1" eq "$?" "1"
check "откат вернул upstream claude" \
  eq "$(sed -n 's/^PII_PROXY_UPSTREAM=//p' "$lab/$AG/.claude/secrets/pii-proxy.env")" \
  "https://api.anthropic.com"
check "откат перезапустил прокси" \
  eq "$(grep -c "try-restart labops-pii-proxy@$AG.service" "$TMP/pii-sysctl.log")" "1"

# 13. --agent: переводится только он; соседа не останавливают, его файлы и харнес роя прежние.
NEIGH="swhneigh"
two_agents_lab() {   # <номер>
  local lab home
  read -r lab home <<<"$(real_lab "$1")"
  env -i PATH="$PATH" HOME="$home" CLAUDE_LAB="$lab" NONINTERACTIVE=1 ENABLE_ALL=n CONFIRM=y \
    AGENT_NAME="$NEIGH" LANGUAGE=Russian COMMIT_LANGUAGE=English GITHUB_USERNAME=op \
    MCP_HOST=127.0.0.1 AGENT_BEARER=bearer-x AGENT_SCOPES=decisions \
    bash "$ROOT/agent-template/install.sh" >/dev/null 2>&1
  printf '%s %s' "$lab" "$home"
}
tree_sum() { (cd "$1" && find . -type f -print0 | sort -z | xargs -0 sha256sum | sha256sum); }
agent_line() { grep '^HARNESS_AGENT_' "$1/shared/swarm.env" || true; }
run_agent() {   # <lab> <home> <SWITCH_UNITCTL> <аргументы…>
  CLAUDE_LAB="$1" HOME="$2" SKIP_LOGIN=1 SKIP_PII_PROXY=1 SKIP_RUNTIME_INSTALL=1 \
    SWITCH_UNITCTL="$3" bash "$SWITCH" "${@:4}" >/dev/null 2>&1
}
cat > "$TMP/unitctl-one" <<SH
#!/usr/bin/env bash
echo "\$1 \$2" >> "$TMP/unitctl-one.log"
SH
chmod +x "$TMP/unitctl-one"
read -r lab home <<<"$(two_agents_lab 13)"
before="$(tree_sum "$lab/$NEIGH")"
run_agent "$lab" "$home" "$TMP/unitctl-one" codex --agent "$AG" --dry-run
check "--agent --dry-run -> rc 0" eq "$?" "0"
check "--agent --dry-run ничего не записал" eq "$(agent_line "$lab")" ""
run_agent "$lab" "$home" "$TMP/unitctl-one" codex --agent "$AG"
check "--agent: перевод -> rc 0" eq "$?" "0"
check "--agent: строка агента записана" eq "$(agent_line "$lab")" "HARNESS_AGENT_SWHPROBE=codex"
check "--agent: харнес роя прежний" eq "$(harness_of "$lab")" "claude"
check "--agent: config.toml агента создан" eq "$([ -f "$lab/$AG/.codex/config.toml" ] && echo y)" "y"
check "--agent: сосед не тронут" eq "$(tree_sum "$lab/$NEIGH")" "$before"
check "--agent: у соседа нет .codex" eq "$([ -e "$lab/$NEIGH/.codex" ] && echo y || echo n)" "n"
check "--agent: соседа не останавливали и не запускали" \
  eq "$(grep -c " $NEIGH\$" "$TMP/unitctl-one.log")" "0"
check "--agent: в бэкапе только он" \
  eq "$(cd "$lab"/shared/backups/* && echo *.tgz)" "$AG.tgz"
run_agent "$lab" "$home" true codex --agent "$AG"
check "--agent: повтор — делать нечего, rc 0" eq "$?" "0"

# 14. Пока у агента свой харнес, перевод всего роя отказывает и ничего не меняет.
run_agent "$lab" "$home" true codex
check "рой при своём харнесе агента -> rc 1" eq "$?" "1"
check "рой при своём харнесе агента: swarm.env прежний" eq "$(harness_of "$lab")" "claude"

# 15. Возврат одного агента к харнесу роя убирает его строку.
run_agent "$lab" "$home" true claude --agent "$AG"
check "--agent: возврат -> rc 0" eq "$?" "0"
check "--agent: возврат убрал строку" eq "$(agent_line "$lab")" ""

# 16. Сбой при переводе одного агента: откат только его, харнес роя и сосед прежние.
read -r lab home <<<"$(two_agents_lab 16)"
before="$(tree_sum "$lab/$NEIGH")"
run_agent "$lab" "$home" false codex --agent "$AG"
check "--agent: сбой -> rc 1" eq "$?" "1"
check "--agent: откат убрал строку" eq "$(agent_line "$lab")" ""
check "--agent: откат убрал codex-конфиг" \
  eq "$([ -e "$lab/$AG/.codex/config.toml" ] && echo y || echo n)" "n"
check "--agent: откат не тронул соседа" eq "$(tree_sum "$lab/$NEIGH")" "$before"

# 17. Неизвестный агент и --agent без значения — отказ до любых изменений.
run_agent "$lab" "$home" true codex --agent nosuch
check "--agent: неизвестный агент -> rc 1" eq "$?" "1"
run_agent "$lab" "$home" true codex --agent
check "--agent без id -> rc 1" eq "$?" "1"
check "--agent: отказы ничего не записали" eq "$(agent_line "$lab")" ""

echo "switch-harness.test.sh: $PASS ok, $FAIL fail"
[ "$FAIL" -eq 0 ]
