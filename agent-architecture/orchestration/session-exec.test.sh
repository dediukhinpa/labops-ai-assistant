#!/usr/bin/env bash
# Юнит-тест session-exec.sh (ветка claude): мост прямого подключения идёт вторым --mcp-config
# и первый файл не теряется; нет файла моста, LABOPS_DIRECT_CONNECT=off или сбой сборки JSON —
# аргументы как раньше. Подставной claude пишет свои аргументы в журнал; живых tmux и claude нет.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
TMP="$(mktemp -d "${TMPDIR:-/tmp}/session exec.XXXXXX")"
trap 'rm -rf -- "${TMP:?}"' EXIT

fail() { echo "FAIL: $1"; exit 1; }

AGENT="probe"
export HOME="$TMP/home" CLAUDE_LAB="$TMP/lab dir"
WS="$CLAUDE_LAB/$AGENT/.claude"
BRIDGE="$WS/skills/connect-service/scripts/direct_bridge.py"
mkdir -p "$HOME/.local/bin" "$WS/state" "$CLAUDE_LAB/shared/state/$AGENT/telegram" "$TMP/bin"
cat > "$CLAUDE_LAB/shared/state/$AGENT/telegram/channel.env" <<'ENV'
TELEGRAM_BOT_TOKEN=111111:AAtest-token
TELEGRAM_WEBHOOK_TOKEN=test-webhook
TELEGRAM_ALLOWED_USER_IDS=42
TELEGRAM_WEBHOOK_PORT=6097
ENV
chmod 600 "$CLAUDE_LAB/shared/state/$AGENT/telegram/channel.env"
echo '{}' > "$WS/.mcp.json"
echo '{}' > "$WS/settings.json"

# Подставной claude: по одному аргументу в строку и метка моста из окружения.
cat > "$TMP/bin/claude" <<STUB
#!/usr/bin/env bash
{ printf 'BRIDGE_ENV=%s\n' "\${LABOPS_DIRECT_BRIDGE:-unset}"; printf 'ARG=%s\n' "\$@"; } > "$TMP/out.log"
STUB
chmod +x "$TMP/bin/claude"
export PATH="$TMP/bin:$PATH"

run() { rm -f -- "${TMP:?}/out.log"; ( unset LABOPS_DIRECT_BRIDGE; env "$@" bash "$HERE/session-exec.sh" "$AGENT" ) >/dev/null 2>&1; }
mcp_count() { grep -c '^ARG=--mcp-config$' "$TMP/out.log" || true; }

# 1. Файла моста нет — как раньше: один --mcp-config, метки нет.
run X=1
[ -f "$TMP/out.log" ] || fail "claude не запущен"
[ "$(mcp_count)" = 1 ] || fail "без моста должен быть один --mcp-config"
grep -q '^BRIDGE_ENV=unset$' "$TMP/out.log" || fail "метка моста без моста"
grep -qF "ARG=$WS/.mcp.json" "$TMP/out.log" || fail "нет прежнего .mcp.json"

# 2. Файл моста есть — второй --mcp-config, первый на месте, JSON верный, метка выставлена.
mkdir -p "$(dirname "$BRIDGE")"; echo '#' > "$BRIDGE"
run X=1
[ "$(mcp_count)" = 2 ] || fail "с мостом должно быть два --mcp-config"
grep -qF "ARG=$WS/.mcp.json" "$TMP/out.log" || fail "первый файл потерян"
grep -q '^BRIDGE_ENV=1$' "$TMP/out.log" || fail "нет метки LABOPS_DIRECT_BRIDGE=1"
JSON="$(grep '^ARG={' "$TMP/out.log" | head -1)"; JSON="${JSON#ARG=}"
python3 - "$JSON" "$BRIDGE" "$WS" "$CLAUDE_LAB" <<'PY' || fail "JSON моста неверный (пробелы в путях?)"
import json, sys
cfg = json.loads(sys.argv[1])["mcpServers"]["connect"]
assert cfg["command"] == "python3", cfg
assert cfg["args"] == [sys.argv[2], "--workspace", sys.argv[3], "--lab", sys.argv[4]], cfg
PY

# 3. Выключатель off — как без моста.
run LABOPS_DIRECT_CONNECT=off
[ "$(mcp_count)" = 1 ] || fail "off: должен быть один --mcp-config"
grep -q '^BRIDGE_ENV=unset$' "$TMP/out.log" || fail "off: метка моста осталась"

# 4. Агент без .mcp.json, мост есть — только мост.
mv "$WS/.mcp.json" "$WS/.mcp.json.bak"
run X=1
[ "$(mcp_count)" = 1 ] || fail "без .mcp.json должен остаться только мост"
grep -q '^BRIDGE_ENV=1$' "$TMP/out.log" || fail "без .mcp.json: нет метки"
mv "$WS/.mcp.json.bak" "$WS/.mcp.json"

# 4a. switchModelsOnFlag: нет ключа — дописан true, остальное и права целы; явный false не трогаем;
# битый settings.json не меняется и старту не мешает.
SETTINGS="$WS/settings.json"
printf '{"model":"m","env":{"A":"б"}}' > "$SETTINGS"; chmod 600 "$SETTINGS"
run X=1
python3 - "$SETTINGS" <<'PY' || fail "switchModelsOnFlag не дописан или потеряны другие ключи"
import json, sys
data = json.load(open(sys.argv[1], encoding="utf-8"))
assert data == {"model": "m", "env": {"A": "б"}, "switchModelsOnFlag": True}, data
PY
[ "$(stat -c %a "$SETTINGS")" = 600 ] || fail "права settings.json изменились"
for content in '{"switchModelsOnFlag": false}' '{битый'; do
  printf '%s' "$content" > "$SETTINGS"
  run X=1
  [ -f "$TMP/out.log" ] || fail "claude не запущен при settings.json: $content"
  [ "$(cat "$SETTINGS")" = "$content" ] || fail "settings.json не должен был измениться: $content"
done
echo '{}' > "$SETTINGS"

# 5. Сбой сборки JSON (python3 падает) — запуск как раньше, без метки.
printf '#!/usr/bin/env bash\nexit 1\n' > "$TMP/bin/python3"; chmod +x "$TMP/bin/python3"
run X=1
[ -f "$TMP/out.log" ] || fail "сбой python: claude не запущен"
[ "$(mcp_count)" = 1 ] || fail "сбой python: должен быть один --mcp-config"
grep -q '^BRIDGE_ENV=unset$' "$TMP/out.log" || fail "сбой python: метка осталась"

echo "session-exec.test.sh: OK"
