#!/usr/bin/env bash
# session-exec.sh — команда панели tmux: собрать окружение и стать claude.
#
# ЗАЧЕМ. Раньше tmux запускал claude напрямую, а окружение приезжало флагами
# `tmux new-session -e VAR=value` — то есть секреты лежали в КОМАНДНОЙ СТРОКЕ и
# были видны в обычном `ps` любому пользователю машины. Причём не мельком:
# tmux-сервер живёт с cmdline поднявшей его команды, так что токены висели там
# до перезапуска всего роя (замер 08.09.2026 — в cmdline сервера открытым
# текстом AGENT_BEARER, TELEGRAM_BOT_TOKEN, TELEGRAM_WEBHOOK_TOKEN и ключ сервиса голоса
# при выключенном hidepid).
#
# Теперь в командной строке остаётся только имя агента, а окружение собирается
# уже внутри панели — из тех же файлов (channel.env, agent.env, secrets/),
# которые и так лежат под 0600.
#
# Usage: session-exec.sh <agent>   (запускается tmux, не человеком)
set -euo pipefail

AGENT="${1:?agent required}"
HERE="$(cd "$(dirname "$(realpath "$0")")" && pwd)"

# shellcheck source=lib/agent-env.sh
. "$HERE/lib/agent-env.sh"
# shellcheck source=lib/deep-sleep-continue.sh
. "$HERE/lib/deep-sleep-continue.sh"

resolve_agent_env "$AGENT"

# Откуда запущен агент: плагин показывает в /provider команду перевода на другой ИИ.
# Экспорт здесь, а не в start-agent.sh: панель получает окружение tmux-сервера, не его.
export LABOPS_AGENT_ARCH_DIR="${HERE%/*}"

# Режим относительно pii-proxy выбрал start-agent.sh (lib/pii.sh: pii_mode_resolve_start).
# shellcheck source=lib/pii.sh
. "$HERE/lib/pii.sh"
PII_MODE="$(pii_mode_get "$AGENT")"

# Рой на Codex: панель становится драйвером (плагин в режиме LABOPS_HARNESS=codex), а он уже
# сам держит codex app-server. TUI нет, поэтому флаги claude ниже не нужны. cwd панели —
# каталог плагина (его задаёт start-agent.sh). Путь к server.ts — ПОЛНЫЙ: watchdog, start/stop
# и doctor ищут драйвер агента по cmdline с путём воркспейса (codex_driver_pattern), а с
# ./src/server.ts его не видно — watchdog перезапускал живого агента каждые 30 с.
. "$HERE/lib/harness.sh"
. "$HERE/lib/codex-watch.sh"
if [ "$(harness_current "$AGENT")" = "codex" ]; then
  export LABOPS_HARNESS=codex
  CODEX_HOME="$(codex_home_of "$AGENT")"
  export CODEX_HOME
  CODEX_BIN="$(codex_bin || echo codex)"
  export CODEX_BIN
  # Файл режима драйвер читает сам — на старте и затем каждые несколько секунд: при смене режима
  # он перезапускает app-server и продолжает ту же нить (thread/resume); напрямую — прервав
  # идущий ход и повторив его вход, обратно через прокси — между ходами.
  LABOPS_PII_MODE_FILE="$(pii_mode_file "$AGENT")"
  export LABOPS_PII_MODE_FILE
  exec bun "$PWD/src/server.ts"
fi

CLAUDE_BIN="$(command -v claude 2>/dev/null || echo claude)"

# Продолжить прежнюю сессию, если этот старт — пробуждение из глубокого сна
# (labops-web-app: PR 7 плана тарифов), а не обычный краш-рестарт: см.
# lib/deep-sleep-continue.sh. RESUME_FLAG пуст на обычном старте — тогда
# массив ниже просто не добавляет claude лишний аргумент.
RESUME_FLAG="$(deep_sleep_continue_flag || true)"
# Перезапуск ради смены режима pii-proxy (watchdog, в простое) — тоже продолжение разговора, а
# не новая сессия. Метку забираем всегда, даже если --continue уже дал глубокий сон: иначе она
# пролежала бы до следующего обычного краш-рестарта и продолжила бы не ту сессию.
PII_CONTINUE_FLAG="$(deep_sleep_continue_flag "$(pii_switch_continue_file "$AGENT")" || true)"
RESUME_FLAG="${RESUME_FLAG:-$PII_CONTINUE_FLAG}"
RESUME_ARGS=()
[ -n "$RESUME_FLAG" ] && RESUME_ARGS=("$RESUME_FLAG")

# Агенты, созданные до появления switchModelsOnFlag в шаблоне: settings.json после установки не
# пересобирается, и без ключа CLI берёт настройку машины. Если там false, фильтр безопасности
# ставит сессию на окно выбора модели, которого из Telegram не видно, и агент молчит. Дописываем
# true, только когда ключа нет: явный false остаётся решением оператора. Сбой старту не мешает.
if [ -f "$AGENT_WORKSPACE/settings.json" ]; then
  python3 -I - "$AGENT_WORKSPACE/settings.json" <<'PY' \
    || echo "session-exec: не удалось дописать switchModelsOnFlag в settings.json" >&2
import json, os, shutil, sys
path = os.path.realpath(sys.argv[1])
with open(path, encoding="utf-8") as fh:
    data = json.load(fh)
if "switchModelsOnFlag" not in data:
    data["switchModelsOnFlag"] = True
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    shutil.copymode(path, tmp)
    os.replace(tmp, path)
PY
fi

# Хуки уведомления о лимите подписки. Скрипт едет вместе с копией плагина (cwd панели), поэтому
# в шаблоне settings.json их нет: копия без скрипта не должна получить ни одной нашей записи.
# Свои записи узнаём по пути scripts/limit-hook.sh, чужие не трогаем; незнакомый вид hooks —
# файл не меняем. Идёт до копии pii-direct, чтобы хуки попали и в неё.
if [ -f "$AGENT_WORKSPACE/settings.json" ]; then
  python3 -I - "$AGENT_WORKSPACE/settings.json" "$PWD/scripts/limit-hook.sh" <<'PY' \
    || echo "session-exec: не удалось зарегистрировать limit-hook.sh в settings.json" >&2
import copy, json, os, shutil, sys
MARK = "/scripts/limit-hook.sh"
TIMEOUT_S = 5
EVENTS = ("StopFailure", "Stop", "UserPromptSubmit")
MATCHER = "*"
path, script = os.path.realpath(sys.argv[1]), sys.argv[2]
with open(path, encoding="utf-8") as fh:
    data = json.load(fh)


def known_shape(hooks):
    return isinstance(hooks, dict) and all(
        isinstance(groups, list) and all(
            isinstance(g, dict) and isinstance(g.get("hooks"), list)
            and all(isinstance(h, dict) for h in g["hooks"])
            for g in groups)
        for groups in hooks.values())


def ours(hook):
    return isinstance(hook.get("command"), str) and MARK in hook["command"]


if not isinstance(data, dict) or not known_shape(data.get("hooks", {})):
    sys.exit("hooks в settings.json неожиданного вида, файл не меняем")
before = copy.deepcopy(data)
hooks = data.get("hooks", {})
quoted = "'" + script.replace("'", "'\\''") + "'"
entry = {"type": "command", "command": f"bash {quoted}", "timeout": TIMEOUT_S}
installed = os.path.isfile(script)

for event in list(dict.fromkeys([*hooks, *(EVENTS if installed else ())])):
    wanted = installed and event in EVENTS
    groups, placed, touched = [], False, False
    for group in hooks.get(event, []):
        inner = []
        for hook in group["hooks"]:
            if not ours(hook):
                inner.append(hook)
                continue
            # Оставляем одну запись на своём месте. StopFailure нужен на любой сбой, не только
            # на лимит: продолжение после лимита может упасть на другой ошибке.
            fits = event != "StopFailure" or group.get("matcher") == MATCHER
            if wanted and fits and not placed:
                inner.append({**hook, **entry})
                placed = True
            else:
                touched = True
        if inner or not group["hooks"]:
            groups.append({**group, "hooks": inner})
    if wanted and not placed:
        groups.append({"matcher": MATCHER, "hooks": [dict(entry)]})
        touched = True
    if groups:
        hooks[event] = groups
    elif touched:
        del hooks[event]

if hooks:
    data["hooks"] = hooks
elif before.get("hooks"):
    del data["hooks"]

if data != before:
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    shutil.copymode(path, tmp)
    os.replace(tmp, path)
PY
fi

# Напрямую (pii-proxy не ответил на старте): та же настройка без ANTHROPIC_BASE_URL, иначе
# claude ходил бы в мёртвый прокси. Копию пересобираем на каждом старте из settings.json, чтобы
# хуки и модель не расходились с оригиналом; адрес из окружения тоже убираем. Через прокси
# (норма) запуск прежний, побайтно.
SETTINGS_FILE="$AGENT_WORKSPACE/settings.json"
if [ "$PII_MODE" = "$PII_MODE_DIRECT" ]; then
  DIRECT_SETTINGS="$AGENT_WORKSPACE/state/settings.pii-direct.json"
  mkdir -p "$(dirname "$DIRECT_SETTINGS")"
  if python3 - "$SETTINGS_FILE" "$DIRECT_SETTINGS" <<'PY'
import json, os, sys
src, dst = sys.argv[1], sys.argv[2]
with open(src, encoding="utf-8") as fh:
    data = json.load(fh)
env = data.get("env")
if isinstance(env, dict):
    env.pop("ANTHROPIC_BASE_URL", None)
tmp = f"{dst}.tmp"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump(data, fh, indent=2, ensure_ascii=False)
os.chmod(tmp, 0o600)
os.replace(tmp, dst)
PY
  then
    SETTINGS_FILE="$DIRECT_SETTINGS"
  fi
  unset ANTHROPIC_BASE_URL
fi

# --settings обязателен, а не декоративен: CWD — каталог плагина, поэтому
# .mcp.json находится, но claude канонизирует симлинк плагина в его настоящее
# место (/home/.../labops-tg-plugin/plugin) ВНЕ дерева workspace. Поиск конфига
# идёт вверх уже оттуда и до $AGENT_WORKSPACE/settings.json не доходит — то есть
# НИ ОДИН хук workspace (heartbeat, SessionStart recall, Stop) не срабатывает.
# Явная загрузка settings.json это чинит.
#
# --mcp-config — по той же причине, что и --settings, только про инструменты.
# .mcp.json, который claude находит сам, лежит в CWD панели (каталог плагина) и
# регистрирует ровно один сервер — labops-channel. Файл воркспейса
# $AGENT_WORKSPACE/.mcp.json с second_brain-memory, -memory_router,
# -agent_router и -tasks не находился никогда: поиск идёт вверх от
# канонизированного пути плагина, мимо дерева воркспейса. Без --mcp-config в
# сессии просто нет инструментов общей памяти, и агент физически не может
# выполнить SECONDBRAIN_WRITE_RULES.md («recall ПЕРЕД записью») и работать с
# доской задач. Флаг ДОПОЛНЯЕТ найденное (заменял бы --strict-mcp-config),
# поэтому канал остаётся на месте.
#
# Обнаружено у клиента 22.09.2026: у всех трёх агентов ни одного вызова
# mcp__second_brain-* за двое суток. Маскировалось тем, что фоновые хуки
# (heartbeat, recall на старте, flush при остановке) ходят в мозг напрямую
# через curl (lib/mcp-call.sh), в обход сессии, и работали штатно.
#
# Файла может не быть (агент без мозга — штатный порядок первой установки):
# тогда флаг не добавляем, иначе claude не стартует вовсе и агент молчит.
MCP_ARGS=()
if [ -f "$AGENT_WORKSPACE/.mcp.json" ]; then
  MCP_ARGS=(--mcp-config "$AGENT_WORKSPACE/.mcp.json")
fi

# Мост прямого подключения сервисов (MCP `connect`): запущен в сессии ВСЕГДА, если файл моста
# есть и не выставлен LABOPS_DIRECT_CONNECT=off. Именно «всегда», а не «когда есть подключения»:
# claude 2.1.353 не умеет добавлять сервер на лету, а мост сам отдаёт новые инструменты через
# tools/list_changed после подключения. Второй --mcp-config дополняет первый (проверено: оба
# сервера видны в /mcp). JSON собирает python3, чтобы пробелы и кавычки в путях не ломали его;
# в нём только пути, ключей нет. Любой сбой — запуск как раньше, без моста и без метки.
BRIDGE_PY="$AGENT_WORKSPACE/skills/connect-service/scripts/direct_bridge.py"
BRIDGE_ARGS=()
unset LABOPS_DIRECT_BRIDGE
if [ "${LABOPS_DIRECT_CONNECT:-}" != "off" ] && [ -f "$BRIDGE_PY" ]; then
  # lab — как в плагине: CLAUDE_LAB, иначе два уровня вверх от рабочей папки.
  BRIDGE_LAB="${CLAUDE_LAB:-$(dirname "$(dirname "$AGENT_WORKSPACE")")}"
  if BRIDGE_JSON="$(python3 -I - "$BRIDGE_PY" "$AGENT_WORKSPACE" "$BRIDGE_LAB" <<'PY' 2>/dev/null
import json, sys
bridge, workspace, lab = sys.argv[1:4]
cfg = {"mcpServers": {"connect": {
    "command": "python3",
    "args": [bridge, "--workspace", workspace, "--lab", lab],
}}}
print(json.dumps(cfg))
PY
)" && [ -n "$BRIDGE_JSON" ]; then
    BRIDGE_ARGS=(--mcp-config "$BRIDGE_JSON")
    export LABOPS_DIRECT_BRIDGE=1
  fi
fi

# exec, а не запуск дочерним: панель должна БЫТЬ процессом claude. Иначе
# pane_pid указывал бы на эту обёртку, и всё, что смотрит на процесс панели —
# детектор дрейфа версии (lib/cli-version.sh) и снятие агента (stop-agent.sh) —
# видело бы bash вместо claude.
exec "$CLAUDE_BIN" \
  --settings "$SETTINGS_FILE" \
  ${MCP_ARGS[@]+"${MCP_ARGS[@]}"} \
  ${BRIDGE_ARGS[@]+"${BRIDGE_ARGS[@]}"} \
  --dangerously-skip-permissions \
  --dangerously-load-development-channels server:labops-channel \
  "${RESUME_ARGS[@]}"
