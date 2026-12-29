#!/usr/bin/env bash
# Юнит-тесты lib/harness-convert.sh: посев идентичности в обе стороны и обратная адаптация.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=lib/harness-convert.sh
. "$HERE/harness-convert.sh"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
PASS=0; FAIL=0
check() {
  local name="$1"; shift
  if "$@" >/dev/null 2>&1; then PASS=$((PASS + 1)); else FAIL=$((FAIL + 1)); echo "FAIL: $name" >&2; fi
}

# --- claude → codex: посев AGENTS.src.md из CLAUDE.md ---
WS="$TMP/a"; mkdir -p "$WS/core" "$WS/tools"
cat > "$WS/CLAUDE.md" <<'EOF'
# Dev
Правила в ~/.claude/CLAUDE.md.

## Talking to the operator (channel) -- mandatory
Claude: ответь обычным сообщением.

## Shared brain
хвост
EOF
printf 'см ~/.claude/CLAUDE.md\n' > "$WS/core/AGENTS.md"
check "codex: посев прошёл" harness_preseed_identity "$WS" codex dev
check "codex: AGENTS.src.md создан" test -f "$WS/AGENTS.src.md"
check "codex: codex-путь в идентичности" grep -q '\.codex/AGENTS.md' "$WS/AGENTS.src.md"
check "codex: раздел канала стал codex" grep -q 'delivered to the operator automatically' "$WS/AGENTS.src.md"
# идемпотентность: повторный посев ничего не меняет (установщик потом тоже не трогает)
cp "$WS/AGENTS.src.md" "$TMP/snap"
check "codex: посев идемпотентен" harness_preseed_identity "$WS" codex dev
check "codex: файл не изменён повторным посевом" diff -q "$TMP/snap" "$WS/AGENTS.src.md"

# --- codex → claude: посев CLAUDE.md из AGENTS.src.md (codex-born агент, без CLAUDE.md) ---
WS2="$TMP/b"; mkdir -p "$WS2/core" "$WS2/tools"
cp "$WS/AGENTS.src.md" "$WS2/AGENTS.src.md"
printf 'см ~/.claude-lab/dev/.codex/AGENTS.md\n' > "$WS2/core/AGENTS.md"
check "claude: посев прошёл" harness_preseed_identity "$WS2" claude dev
check "claude: CLAUDE.md создан" test -f "$WS2/CLAUDE.md"
check "claude: раздел канала — claude (не codex)" \
  bash -c "! grep -q 'delivered to the operator automatically' '$WS2/CLAUDE.md'"
check "claude: заголовок раздела канала на месте" \
  grep -q '## Talking to the operator (channel)' "$WS2/CLAUDE.md"
check "claude: claude-путь в идентичности" grep -q '~/.claude/CLAUDE.md' "$WS2/CLAUDE.md"
check "claude: codex-путь из идентичности убран" \
  bash -c "! grep -q '\.codex/AGENTS.md' '$WS2/CLAUDE.md'"

# обратная адаптация доков памяти (установщик claude их не трогает)
check "claude: обратная адаптация прошла" harness_reverse_adapt_core "$WS2" dev
check "claude: упоминание в памяти вернулось к claude" \
  grep -q '~/.claude/CLAUDE.md' "$WS2/core/AGENTS.md"

# --- личность: проверка, пересборка, keep ---
WS3="$TMP/c"; mkdir -p "$WS3"
cp "$TMP/a/CLAUDE.md" "$WS3/CLAUDE.md"
check "check: годная личность" harness_identity_check "$WS3" codex dev
check "check: в папку ничего не записано" test "$(ls -A "$WS3")" = CLAUDE.md
printf '# без раздела канала\n' > "$WS3/CLAUDE.md"
ERR="$(harness_identity_check "$WS3" codex dev 2>&1 >/dev/null)"; RC=$?
check "check: без раздела канала — отказ" test "$RC" -eq 1
check "check: причина в stderr" grep -q 'нет раздела' <<< "$ERR"
check "check: claude с CLAUDE.md — сразу 0" harness_identity_check "$WS3" claude dev

cp "$TMP/a/CLAUDE.md" "$WS3/CLAUDE.md"; echo 'СТАРЫЙ-ИСХОДНИК' > "$WS3/AGENTS.src.md"
check "keep: прежний исходник оставлен" harness_preseed_identity "$WS3" codex dev 1
check "keep: содержимое прежнее" grep -qx 'СТАРЫЙ-ИСХОДНИК' "$WS3/AGENTS.src.md"
OUT="$(harness_preseed_identity "$WS3" codex dev)"
check "codex: исходник пересобран из CLAUDE.md" grep -q '\.codex/AGENTS.md' "$WS3/AGENTS.src.md"
check "codex: об отличии сказано" grep -q 'отличался' <<< "$OUT"
rm "$WS3/AGENTS.src.md"
harness_preseed_identity "$WS3" codex dev 1 >/dev/null 2>&1; RC=$?
check "keep без файла: ошибка" test "$RC" -eq 1
rm "$WS3/CLAUDE.md"; echo 'ТОЛЬКО-ИСХОДНИК' > "$WS3/AGENTS.src.md"
check "codex без CLAUDE.md: исходник оставлен" harness_preseed_identity "$WS3" codex dev
check "codex без CLAUDE.md: цел" grep -qx 'ТОЛЬКО-ИСХОДНИК' "$WS3/AGENTS.src.md"

# --- агент без общей памяти по config.toml ---
mkdir -p "$TMP/d/.claude" "$TMP/d/.codex"
printf 'model = "m"\n' > "$TMP/d/.codex/config.toml"
check "toml без серверов: без памяти" harness_without_brain "$TMP/d/.claude"
mv "$TMP/d/.codex/config.toml" "$TMP/d/.codex/config.toml.parked"
check "parked без серверов: без памяти" harness_without_brain "$TMP/d/.claude"
printf '[mcp_servers.second_brain-memory]\nurl = "u"\n' > "$TMP/d/.codex/config.toml.parked"
harness_without_brain "$TMP/d/.claude"; RC=$?
check "toml с мозгом: обычный агент" test "$RC" -eq 1

# --- чтение agent.env ---
printf 'export AGENT_BEARER="tok-1"\nAGENT_SCOPES=a,b\n' > "$TMP/agent.env"
check "env: export и кавычки" test "$(_hc_env_value "$TMP/agent.env" AGENT_BEARER)" = tok-1
check "env: без export" test "$(_hc_env_value "$TMP/agent.env" AGENT_SCOPES)" = a,b
check "env: нет ключа" test -z "$(_hc_env_value "$TMP/agent.env" MCP_HOST)"

# --- порт прокси в config.toml ---
printf '%s\n' '[model_providers.other]' 'base_url = "http://127.0.0.1:1111/x"' \
  '[model_providers.labops-pii]' 'name = "labops-pii"' \
  'base_url = "http://127.0.0.1:6300/backend-api/codex"' '# своя строка' > "$TMP/c.toml"
chmod 600 "$TMP/c.toml"
check "порт: правка прошла" _hc_sync_proxy_port "$TMP/c.toml" 6377
check "порт: у labops-pii новый" grep -q '127.0.0.1:6377/backend-api/codex' "$TMP/c.toml"
check "порт: чужой провайдер не тронут" grep -q '127.0.0.1:1111/x' "$TMP/c.toml"
check "порт: прочее цело, права 600" \
  test "$(grep -c 'своя строка' "$TMP/c.toml")$(stat -c %a "$TMP/c.toml")" = 1600

# --- адреса общей памяти в отложенном config.toml ---
cat > "$TMP/b.toml" <<'EOF'
[mcp_servers.second_brain-memory]
url = "http://old:5001/mcp"
bearer_token_env_var = "AGENT_BEARER"

[mcp_servers.second_brain-memory_router]
url = "http://old:5002/mcp"

[mcp_servers.own]
url = "http://own/mcp"
EOF
chmod 600 "$TMP/b.toml"
echo 'export SECOND_BRAIN_MEMORY_URL="http://new:5001/mcp"' > "$TMP/b.env"
check "память: правка прошла" _hc_sync_brain_urls "$TMP/b.toml" "$TMP/b.env"
check "память: адрес из agent.env" grep -qx 'url = "http://new:5001/mcp"' "$TMP/b.toml"
check "память: не заданный в agent.env не тронут" grep -qx 'url = "http://old:5002/mcp"' "$TMP/b.toml"
check "память: чужой сервер не тронут" grep -qx 'url = "http://own/mcp"' "$TMP/b.toml"
check "память: права 600" test "$(stat -c %a "$TMP/b.toml")" = 600

# --- общие правила владельца ---
export HOME="$TMP/home"; mkdir -p "$HOME/.claude/rules"
CH="$TMP/ch"
echo 'ПРАВИЛА-1' > "$HOME/.claude/CLAUDE.md"; echo 'BASH-1' > "$HOME/.claude/rules/bash.md"
harness_seed_global_rules dev "$CH"; _hc_record_rules "$CH"
echo 'ПРАВИЛА-2' > "$HOME/.claude/CLAUDE.md"; echo 'BASH-2' > "$HOME/.claude/rules/bash.md"
harness_seed_global_rules dev "$CH" 2>/dev/null; _hc_record_rules "$CH"
check "правила: собраны заново" grep -q 'ПРАВИЛА-2' "$CH/AGENTS.md"
check "правила: rules обновлены" grep -q 'BASH-2' "$CH/rules/bash.md"
check "правила: нетронутые не копятся в .prev" \
  bash -c "! compgen -G '$CH/AGENTS.md.prev-*' && ! compgen -G '$CH/rules/*.prev-*'"
echo 'РУКАМИ' >> "$CH/AGENTS.md"
ERR="$(harness_seed_global_rules dev "$CH" 2>&1)"
check "правила: ручная правка сохранена в .prev" \
  grep -rq 'РУКАМИ' "$CH" --include='AGENTS.md.prev-*'
check "правила: об этом сказано" grep -q 'прежний сохранён' <<< "$ERR"

echo "harness-convert.test.sh: $PASS ok, $FAIL fail"
[ "$FAIL" -eq 0 ]
