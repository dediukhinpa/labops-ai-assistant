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

echo "harness-convert-integration.test.sh: $PASS ok, $FAIL fail"
[ "$FAIL" -eq 0 ]
