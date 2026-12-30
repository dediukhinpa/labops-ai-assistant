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

# cwd панели — каталог плагина. По умолчанию копия старая, без limit-hook.sh. Пробел и кавычки в
# пути проверяют экранирование команды хука.
OLD_PLUGIN="$TMP/plugin old"
NEW_PLUGIN="$TMP/plugin o'new \"q\""
mkdir -p "$OLD_PLUGIN" "$NEW_PLUGIN/scripts"
printf '#!/usr/bin/env bash\ncat >/dev/null\ntouch "%s"\n' "$TMP/hook.ran" \
  > "$NEW_PLUGIN/scripts/limit-hook.sh"
cd "$OLD_PLUGIN"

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

# 4b. Хуки лимита добавлены; чужие записи, порядок, права и symlink целы.
REAL="$TMP/real settings.json"
cat > "$REAL" <<'JSON'
{"model": "m", "switchModelsOnFlag": true, "hooks": {
  "Stop": [{"matcher": "*", "hooks": [{"type": "command", "command": "bash stop.sh"}]}],
  "StopFailure": [{"matcher": "x", "hooks": [{"type": "command",
                                              "command": "bash my-limit-hook.sh"}]}],
  "PreCompact": []}}
JSON
chmod 640 "$REAL"
rm -f -- "${SETTINGS:?}"; ln -s "$REAL" "$SETTINGS"
cd "$NEW_PLUGIN"
run X=1
[ -L "$SETTINGS" ] || fail "symlink settings.json заменён файлом"
[ "$(stat -c %a "$REAL")" = 640 ] || fail "хуки: права settings.json изменились"
check_hooks() {  # <файл> <каталог плагина>
  python3 - "$1" "$2" "$TMP/hook.ran" <<'PY'
import json, os, subprocess, sys
path, plugin, ran = sys.argv[1:4]
data = json.load(open(path, encoding="utf-8"))
hooks = data["hooks"]
assert data["model"] == "m" and hooks["PreCompact"] == [], data
assert hooks["Stop"][0]["hooks"][0]["command"] == "bash stop.sh", hooks
assert hooks["StopFailure"][0]["hooks"][0]["command"] == "bash my-limit-hook.sh", hooks
for event, matcher in (("StopFailure", "rate_limit"), ("Stop", "*"), ("UserPromptSubmit", "*")):
    found = [(g, h) for g in hooks[event] for h in g["hooks"]
             if "/scripts/limit-hook.sh" in h["command"]]
    assert len(found) == 1, (event, found)
    group, hook = found[0]
    assert group["matcher"] == matcher and hook["timeout"] == 5, (event, group)
    assert hook["type"] == "command" and hook["command"].startswith("bash '"), hook
    # Команда с пробелом и кавычками в пути запускает скрипт именно этой копии.
    if os.path.exists(ran):
        os.remove(ran)
    subprocess.run(hook["command"], shell=True, check=True, input=b"{}")
    assert os.path.exists(ran), hook["command"]
PY
}
check_hooks "$REAL" "$NEW_PLUGIN" || fail "хуки лимита зарегистрированы неверно"

# 4c. Повторный запуск файл не переписывает.
stamp="$(stat -c '%i %y' "$REAL")"
run X=1
[ "$(stat -c '%i %y' "$REAL")" = "$stamp" ] || fail "повторный запуск переписал settings.json"

# 4d. Устаревший путь заменяется, дубль убирается.
python3 - "$REAL" <<'PY'
import json, sys
data = json.load(open(sys.argv[1], encoding="utf-8"))
stale = {"type": "command", "command": "bash '/old/scripts/limit-hook.sh'", "timeout": 5}
for group in data["hooks"]["Stop"]:
    for hook in group["hooks"]:
        if "/scripts/limit-hook.sh" in hook["command"]:
            hook.update(stale)
data["hooks"]["Stop"].append({"matcher": "*", "hooks": [stale]})
json.dump(data, open(sys.argv[1], "w", encoding="utf-8"))
PY
run X=1
check_hooks "$REAL" "$NEW_PLUGIN" || fail "устаревший путь или дубль не исправлены"
! grep -q '/old/scripts' "$REAL" || fail "остался устаревший путь"

# 4e. Режим напрямую: хуки есть и в копии pii-direct.
PII_FILE="$( . "$HERE/lib/pii.sh"; pii_mode_file "$AGENT" )"
mkdir -p "$(dirname "$PII_FILE")"
( . "$HERE/lib/pii.sh"; printf '%s\n' "$PII_MODE_DIRECT" > "$PII_FILE" )
run X=1
grep -qF "ARG=$WS/state/settings.pii-direct.json" "$TMP/out.log" || fail "копия не подключена"
check_hooks "$WS/state/settings.pii-direct.json" "$NEW_PLUGIN" || fail "нет хуков в pii-direct"
rm -f -- "${PII_FILE:?}"

# 4f. Копия плагина без скрипта: наших записей не остаётся, чужие целы.
cd "$OLD_PLUGIN"
run X=1
python3 - "$REAL" <<'PY' || fail "старая копия плагина: наши записи не убраны или задеты чужие"
import json, sys
hooks = json.load(open(sys.argv[1], encoding="utf-8"))["hooks"]
assert set(hooks) == {"Stop", "StopFailure", "PreCompact"}, hooks
for event, command in (("Stop", "bash stop.sh"), ("StopFailure", "bash my-limit-hook.sh")):
    assert [h["command"] for g in hooks[event] for h in g["hooks"]] == [command], hooks
PY

# 4g. Незнакомый вид hooks и битый файл не меняются и старту не мешают.
cd "$NEW_PLUGIN"
rm -f -- "${SETTINGS:?}"
for hooks in '[]' 'null' '{"Stop":{}}' '{"Stop":[1]}' '{"Stop":[{"hooks":"x"}]}'; do
  content="{\"switchModelsOnFlag\":true,\"hooks\":$hooks}"
  printf '%s' "$content" > "$SETTINGS"
  run X=1
  [ -f "$TMP/out.log" ] || fail "claude не запущен при settings.json: $content"
  [ "$(cat "$SETTINGS")" = "$content" ] || fail "settings.json не должен был измениться: $content"
done
for content in '[]' '{битый'; do
  printf '%s' "$content" > "$SETTINGS"
  run X=1
  [ -f "$TMP/out.log" ] || fail "claude не запущен при settings.json: $content"
  [ "$(cat "$SETTINGS")" = "$content" ] || fail "settings.json не должен был измениться: $content"
done
cd "$OLD_PLUGIN"
echo '{}' > "$SETTINGS"

# 5. Сбой сборки JSON (python3 падает) — запуск как раньше, без метки.
printf '#!/usr/bin/env bash\nexit 1\n' > "$TMP/bin/python3"; chmod +x "$TMP/bin/python3"
run X=1
[ -f "$TMP/out.log" ] || fail "сбой python: claude не запущен"
[ "$(mcp_count)" = 1 ] || fail "сбой python: должен быть один --mcp-config"
grep -q '^BRIDGE_ENV=unset$' "$TMP/out.log" || fail "сбой python: метка осталась"

echo "session-exec.test.sh: OK"
