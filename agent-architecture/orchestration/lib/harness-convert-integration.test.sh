#!/usr/bin/env bash
# Интеграционный тест конвертации воркспейса: ставим настоящего claude-агента штатным
# agent-template/install.sh, затем конвертируем его в codex теми же либ-функциями, что и
# switch-harness.sh (пред-посев идентичности + рендер целевого харнеса), и проверяем, что
# конфиги codex появились, идентичность взята из «души», а память сохранена нетронутой.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"          # orchestration/lib
ROOT="$(cd "$HERE/../.." && pwd)"              # agent-architecture
AT="$ROOT/agent-template"
# shellcheck source=lib/harness-convert.sh
. "$HERE/harness-convert.sh"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
PASS=0; FAIL=0
check() {
  local name="$1"; shift
  if "$@" >/dev/null 2>&1; then PASS=$((PASS + 1)); else FAIL=$((FAIL + 1)); echo "FAIL: $name" >&2; fi
}

HOME2="$TMP/home"; LAB="$TMP/lab"; mkdir -p "$HOME2" "$LAB/shared"

# 1. Свежий claude-агент штатным установщиком.
printf 'HARNESS=claude\n' > "$LAB/shared/swarm.env"
env -i PATH="$PATH" HOME="$HOME2" CLAUDE_LAB="$LAB" NONINTERACTIVE=1 ENABLE_ALL=n CONFIRM=y \
  AGENT_NAME=Dev LANGUAGE=Russian COMMIT_LANGUAGE=English GITHUB_USERNAME=op \
  MCP_HOST=127.0.0.1 AGENT_BEARER=bearer-x AGENT_SCOPES=decisions \
  bash "$AT/install.sh" > "$TMP/inst-claude.log" 2>&1
WS="$LAB/dev/.claude"
check "claude-агент создан" test -f "$WS/CLAUDE.md"
check "claude: нет codex-конфига" test ! -e "$LAB/dev/.codex/config.toml"

# Метка в памяти и ручная правка идентичности — должны пережить конвертацию.
echo 'ФАКТ-ПАМЯТИ-XYZ-7788' >> "$WS/core/USER.md"
printf '\nРУЧНАЯ-ПРАВКА-ДУШИ-9900\n' >> "$WS/CLAUDE.md"
cp "$WS/core/USER.md" "$TMP/user.before"

# 2. Конвертация claude → codex теми же функциями, что вызовет switch-harness.sh.
printf 'HARNESS=codex\n' > "$LAB/shared/swarm.env"                       # флип
CLAUDE_LAB="$LAB" harness_preseed_identity "$WS" codex dev                # посев «души»
HOME="$HOME2" CLAUDE_LAB="$LAB" harness_render_agent dev codex gpt-6.2-sol \
  > "$TMP/render-codex.log" 2>&1
RC=$?
check "рендер codex завершился успешно" test "$RC" -eq 0

check "codex: config.toml создан" test -f "$LAB/dev/.codex/config.toml"
check "codex: модель в config.toml" grep -q 'gpt-6.2-sol' "$LAB/dev/.codex/config.toml"
check "codex: AGENTS.src.md из CLAUDE.md" test -f "$WS/AGENTS.src.md"
check "codex: AGENTS.md собран" test -f "$WS/AGENTS.md"
check "codex: ручная правка «души» сохранена" grep -q 'РУЧНАЯ-ПРАВКА-ДУШИ-9900' "$WS/AGENTS.src.md"
check "codex: раздел канала стал codex" grep -q 'delivered to the operator automatically' "$WS/AGENTS.src.md"
check "память сохранена (ФАКТ в core/USER.md)" grep -q 'ФАКТ-ПАМЯТИ-XYZ-7788' "$WS/core/USER.md"
check "settings.json не тронут (инертен до удаления)" test -f "$WS/settings.json"

check "codex: агент с общей памятью получил её серверы" \
  grep -q '^\[mcp_servers.second_brain-tasks\]' "$LAB/dev/.codex/config.toml"
check "codex: поллер задач у него на месте" test -f "$WS/scripts/task-poller.sh"

# 3. Агент без общей памяти (пустой mcpServers, из скриптов и хуков только свои): конвертация не
#    добавляет ему ни серверов, ни поллера, а правила владельца переносит вместо шаблонных.
HOME3="$TMP/home3"; LAB3="$TMP/lab3"; mkdir -p "$HOME3" "$LAB3/shared"
printf 'HARNESS=claude\n' > "$LAB3/shared/swarm.env"
env -i PATH="$PATH" HOME="$HOME3" CLAUDE_LAB="$LAB3" NONINTERACTIVE=1 ENABLE_ALL=n CONFIRM=y \
  AGENT_NAME=Solo LANGUAGE=Russian COMMIT_LANGUAGE=English GITHUB_USERNAME=op \
  MCP_HOST=127.0.0.1 AGENT_BEARER=bearer-x AGENT_SCOPES=decisions CONVERT_WITHOUT_BRAIN=1 \
  bash "$AT/install.sh" > "$TMP/inst-solo.log" 2>&1
WS3="$LAB3/solo/.claude"
printf '{"mcpServers": {}}\n' > "$WS3/.mcp.json"
cp "$AT/hooks/heartbeat-hook.sh" "$WS3/hooks/"
echo 'ПРАВИЛО-ВЛАДЕЛЬЦА-5511' > "$HOME3/.claude/CLAUDE.md"
echo '# Bash rules ПРАВИЛО-BASH-5512' > "$HOME3/.claude/rules/bash.md"
solo_files() { (cd "$WS3" && find scripts hooks -type f ! -name codex_workspace.py | sort); }
solo_files > "$TMP/solo.before"
check "без памяти: в заготовке есть свой хук и нет поллера" \
  test -f "$WS3/hooks/heartbeat-hook.sh" -a ! -e "$WS3/scripts/task-poller.sh"
printf 'HARNESS=codex\n' > "$LAB3/shared/swarm.env"
CLAUDE_LAB="$LAB3" harness_preseed_identity "$WS3" codex solo
HOME="$HOME3" CLAUDE_LAB="$LAB3" harness_render_agent solo codex gpt-6.2-sol \
  > "$TMP/render-solo.log" 2>&1
RC=$?
check "без памяти: рендер успешен" test "$RC" -eq 0
solo_files > "$TMP/solo.after"
check "без памяти: набор скриптов и хуков прежний" cmp "$TMP/solo.before" "$TMP/solo.after"
check "без памяти: codex_workspace.py на месте" test -f "$WS3/scripts/codex_workspace.py"
check "без памяти: нет документов общей памяти" \
  test ! -e "$WS3/AGENT_ROUTER.md" -a ! -e "$WS3/SECONDBRAIN_WRITE_RULES.md"
TOML3="$LAB3/solo/.codex/config.toml"
check "без памяти: config.toml цел, серверов MCP и комментария о мозге нет" python3 -I -c '
import sys
import tomllib

text = open(sys.argv[1], encoding="utf-8").read()
data = tomllib.loads(text)
assert data["model"] == "gpt-6.2-sol"
assert data["model_provider"] == "labops-pii" or "model_provider" not in data
assert data["features"]["enable_request_compression"] is False
assert "mcp_servers" not in data and "second" not in text.lower()
' "$TOML3"
check "без памяти: права config.toml 600" test "$(stat -c %a "$TOML3")" = 600
check "общие правила владельца перенесены" \
  grep -q 'ПРАВИЛО-ВЛАДЕЛЬЦА-5511' "$LAB3/solo/.codex/AGENTS.md"
check "правила языков владельца перенесены" \
  grep -q 'ПРАВИЛО-BASH-5512' "$LAB3/solo/.codex/AGENTS.md"

# 4. Битый .mcp.json — агент считается обычным.
mkdir -p "$TMP/broken"; printf 'не json' > "$TMP/broken/.mcp.json"
harness_without_brain "$TMP/broken"; RC=$?
check "битый .mcp.json: не считается «без памяти»" test "$RC" -eq 1

# 5. Полный круг claude → codex → claude, дважды. Шаги те же, что у switch-harness.sh.
tree() {  # <папка агента>: всё дерево с правами, целями ссылок и суммами; без state/ и logs/
  (cd "$1" && find . \( -path ./state -o -path ./logs \) -prune -o -printf '%y %m %p %l\n' | sort
   find . \( -path ./state -o -path ./logs \) -prune -o -type f -print0 | sort -z \
     | xargs -0 sha256sum)
}
same_tree() { diff <(printf '%s\n' "$1") <(tree "$2"); }
to_codex() {  # <home> <lab> <agent>
  local ws="$2/$3/.claude"
  HOME="$1" CLAUDE_LAB="$2" harness_identity_check "$ws" codex "$3" &&
  CLAUDE_LAB="$2" harness_snapshot_agent "$3" &&
  HOME="$1" CLAUDE_LAB="$2" harness_preseed_identity "$ws" codex "$3" &&
  printf 'HARNESS=codex\n' > "$2/shared/swarm.env" &&
  sed -i 's|^PII_PROXY_UPSTREAM=.*|PII_PROXY_UPSTREAM=codex-upstream|' \
    "$ws/secrets/pii-proxy.env" &&
  HOME="$1" CLAUDE_LAB="$2" harness_render_agent "$3" codex gpt-6.2-sol &&
  CLAUDE_LAB="$2" harness_seal_agent "$3"
}
to_claude() {  # <home> <lab> <agent> <aside>
  printf 'HARNESS=claude\n' > "$2/shared/swarm.env" &&
  HOME="$1" CLAUDE_LAB="$2" harness_return_agent "$3" sonnet "$4"
}
pii_env() {  # <папка агента> <порт>
  mkdir -p "$1/secrets"
  printf 'PII_PROXY_PORT=%s\nPII_PROXY_UPSTREAM=https://api.anthropic.com\n' "$2" \
    > "$1/secrets/pii-proxy.env"
  chmod 600 "$1/secrets/pii-proxy.env"
}

for kind in brain solo; do
  H="$TMP/h-$kind"; L="$TMP/l-$kind"; mkdir -p "$H" "$L/shared/skills/memory-consolidate"
  printf 'HARNESS=claude\n' > "$L/shared/swarm.env"
  extra=(); [ "$kind" = brain ] || extra=(CONVERT_WITHOUT_BRAIN=1)
  env -i PATH="$PATH" HOME="$H" CLAUDE_LAB="$L" NONINTERACTIVE=1 ENABLE_ALL=n CONFIRM=y \
    AGENT_NAME=Rt MCP_HOST=127.0.0.1 AGENT_BEARER=bearer-x AGENT_SCOPES=decisions \
    ${extra[@]+"${extra[@]}"} bash "$AT/install.sh" > "$TMP/inst-$kind.log" 2>&1
  W="$L/rt/.claude"; pii_env "$W" 6377
  ln -s "$L/shared/skills" "$W/skills"
  if [ "$kind" = solo ]; then
    printf '{"mcpServers": {}}\n' > "$W/.mcp.json"
    cp "$AT/hooks/heartbeat-hook.sh" "$W/hooks/"
    echo 'СВОЙ-СТАРЫЙ-ИСХОДНИК' > "$W/AGENTS.src.md"
  fi
  before="$(tree "$W")"

  for round in 1 2; do
    n="$kind, круг $round"
    check "$n: перевод на codex" to_codex "$H" "$L" rt
    check "$n: личность из CLAUDE.md" grep -q 'Talking to the operator' "$W/AGENTS.src.md"
    check "$n: навыки видны codex" test -d "$W/.agents/skills/memory-consolidate"
    check "$n: порт прокси в config.toml" grep -q '127.0.0.1:6377/' "$L/rt/.codex/config.toml"
    [ "$round" = 1 ] || check "$n: своя строка config.toml цела" \
      grep -q '# СВОЯ-НАСТРОЙКА' "$L/rt/.codex/config.toml"
    check "$n: возврат" to_claude "$H" "$L" rt "$TMP/aside-$kind-$round"
    check "$n: дерево .claude побайтно прежнее" same_tree "$before" "$W"
    check "$n: config.toml отложен" \
      test ! -e "$L/rt/.codex/config.toml" -a -f "$L/rt/.codex/config.toml.parked"
    [ "$round" = 2 ] || echo '# СВОЯ-НАСТРОЙКА' >> "$L/rt/.codex/config.toml.parked"
  done

  # Правки между кругами и на codex.
  printf '\nПРАВКА-МЕЖДУ-КРУГАМИ\n' >> "$W/CLAUDE.md"
  sed -i 's|^PII_PROXY_PORT=.*|PII_PROXY_PORT=6388|' "$W/secrets/pii-proxy.env"
  check "$kind: третий перевод" to_codex "$H" "$L" rt
  check "$kind: правка CLAUDE.md в личности" grep -q 'ПРАВКА-МЕЖДУ-КРУГАМИ' "$W/AGENTS.md"
  check "$kind: порт в отложенном config.toml обновлён" \
    grep -q '127.0.0.1:6388/' "$L/rt/.codex/config.toml"
  echo 'ПРАВКА-НА-CODEX' >> "$W/AGENTS.src.md"
  echo 'ПАМЯТЬ-USER' >> "$W/core/USER.md"
  echo 'ПАМЯТЬ-ЭПИЗОД' >> "$W/core/active/episodic.md"
  check "$kind: возврат с правками" to_claude "$H" "$L" rt "$TMP/aside-$kind-3"
  check "$kind: правка личности сохранена рядом" \
    bash -c "grep -q 'ПРАВКА-НА-CODEX' '$W'/AGENTS.src.codex-*.md"
  check "$kind: CLAUDE.md не тронут" grep -q 'ПРАВКА-МЕЖДУ-КРУГАМИ' "$W/CLAUDE.md"
  check "$kind: память USER цела" grep -q 'ПАМЯТЬ-USER' "$W/core/USER.md"
  check "$kind: память эпизодов цела" grep -q 'ПАМЯТЬ-ЭПИЗОД' "$W/core/active/episodic.md"
  if [ "$kind" = solo ]; then
    check "solo: прежний AGENTS.src.md вернулся" grep -qx 'СВОЙ-СТАРЫЙ-ИСХОДНИК' "$W/AGENTS.src.md"
    check "solo: поллер не добавлен" test ! -e "$W/scripts/task-poller.sh"
  fi
done

# 6. Агент, рождённый на Codex: возврат на Claude, снова Codex и снова Claude.
for kind in born bornsolo; do
  H="$TMP/h-$kind"; L="$TMP/l-$kind"; mkdir -p "$H" "$L/shared"
  printf 'HARNESS=codex\n' > "$L/shared/swarm.env"
  extra=(); [ "$kind" = born ] || extra=(CONVERT_WITHOUT_BRAIN=1)
  env -i PATH="$PATH" HOME="$H" CLAUDE_LAB="$L" NONINTERACTIVE=1 ENABLE_ALL=n CONFIRM=y \
    AGENT_NAME=Rt MCP_HOST=brain.example AGENT_BEARER=born-token AGENT_SCOPES=decisions \
    PII_PROXY_URL=http://127.0.0.1:6377 \
    ${extra[@]+"${extra[@]}"} bash "$AT/install.sh" > "$TMP/inst-$kind.log" 2>&1
  W="$L/rt/.claude"; pii_env "$W" 6377
  [ "$kind" = born ] || harness_toml_without_brain "$L/rt/.codex/config.toml"
  check "$kind: заготовка без CLAUDE.md" test ! -e "$W/CLAUDE.md" -a -f "$W/AGENTS.src.md"
  echo 'ПРАВКА-РОЖДЁННОГО' >> "$W/AGENTS.src.md"
  check "$kind: возврат на claude" to_claude "$H" "$L" rt "$TMP/aside-$kind"
  check "$kind: CLAUDE.md посеян" grep -q 'ПРАВКА-РОЖДЁННОГО' "$W/CLAUDE.md"
  check "$kind: settings.json и .mcp.json есть" test -f "$W/settings.json" -a -f "$W/.mcp.json"
  check "$kind: config.toml отложен" test -f "$L/rt/.codex/config.toml.parked"
  if [ "$kind" = born ]; then
    check "born: токен в .mcp.json прежний" grep -q 'Bearer born-token' "$W/.mcp.json"
    check "born: адрес памяти прежний" grep -q 'http://brain.example:5001/mcp' "$W/.mcp.json"
    check "born: умолчаний нет" bash -c "! grep -qE 'CHANGE_ME|127\.0\.0\.1' '$W/.mcp.json'"
  else
    check "bornsolo: серверов памяти нет" bash -c "! grep -q second_brain '$W/.mcp.json'"
  fi
  before="$(tree "$W")"
  check "$kind: снова codex" to_codex "$H" "$L" rt
  check "$kind: и обратно" to_claude "$H" "$L" rt "$TMP/aside-$kind-2"
  check "$kind: дерево прежнее" same_tree "$before" "$W"
done

echo "harness-convert-integration.test.sh: $PASS ok, $FAIL fail"
[ "$FAIL" -eq 0 ]
