#!/usr/bin/env bash
# harness-preflight.sh — проверки агента ДО перевода на другой харнес (switch-harness.sh).
# Подключается через source; set -e не включает и при подключении ничего не делает.
#
#   harness_groups_on <agent>      0 — у агента включены группы (multichat)
#   harness_guard_problem <agent>  почему агента нельзя переводить на Codex (или пусто)
#   harness_required_hook <agent>  CODEX_REQUIRED_HOOK агента (или пусто)

_HARNESS_PREFLIGHT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=agents.sh
command -v agent_channel_env >/dev/null 2>&1 || . "$_HARNESS_PREFLIGHT_DIR/agents.sh"

# _harness_env_var <agent> <VAR> — значение VAR таким, каким его получит сессия: channel.env
# исполняется оболочкой (как в resolve_agent_env), но в подоболочке, чтобы секреты не остались
# у вызывающего. Код 1 — переменная в файле не задана. Своё окружение не наследуем: перевод
# tony может запускаться из сессии developer с её TELEGRAM_* переменными.
_harness_env_var() {
  local file
  file="$(agent_channel_env "$1" 2>/dev/null)" || return 1
  (
    set +eu
    unset "$2"
    . "$file" >/dev/null 2>&1
    [ -n "${!2+set}" ] || exit 1
    printf '%s' "${!2}"
  )
}

# harness_groups_on <agent> — тот же порядок, что в config.ts плагина: заданная переменная
# TELEGRAM_MULTICHAT_ENABLED важнее multichat.enabled из config.json.
harness_groups_on() {
  local agent="$1" value config state
  if value="$(_harness_env_var "$agent" TELEGRAM_MULTICHAT_ENABLED)"; then
    case "${value,,}" in
      1|true|yes|on) return 0 ;;
      *) return 1 ;;
    esac
  fi
  config="$(_harness_env_var "$agent" TELEGRAM_CONFIG_FILE)" || config=""
  if [ -z "$config" ]; then
    state="$(_harness_env_var "$agent" TELEGRAM_STATE_DIR)" || state=""
    state="${state:-${CLAUDE_LAB:-$HOME/.claude-lab}/shared/state/$agent/telegram}"
    config="$state/config.json"
  fi
  [ -f "$config" ] || return 1
  python3 -I - "$config" <<'PY' 2>/dev/null
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        enabled = json.load(fh)["multichat"]["enabled"]
except Exception:
    sys.exit(1)
sys.exit(0 if enabled is True else 1)
PY
}

# harness_required_hook <agent> — команда обязательного хука Codex из channel.env.
harness_required_hook() {
  local value
  value="$(_harness_env_var "$1" CODEX_REQUIRED_HOOK)" || return 0
  [ -z "$value" ] || printf '%s\n' "$value"
  return 0
}

# harness_guard_problem <agent> — печатает причины (по строке), код всегда 0. Всё непонятное —
# отказ: агент на Codex без своего защитного хука работал бы вообще без запретов.
harness_guard_problem() {
  local agent="$1" lab="${CLAUDE_LAB:-$HOME/.claude-lab}" required out
  required="$(harness_required_hook "$agent")"
  if ! out="$(HARNESS_REQUIRED_HOOK="$required" python3 -I - \
      "$lab/$agent/.claude" "$HOME" "$lab/$agent/.codex/hooks.json" <<'PY'
import json, os, re, shlex, sys

workspace, home, hooks_path = sys.argv[1:4]
required = os.environ.get("HARNESS_REQUIRED_HOOK", "")
SHELLS = {"bash", "sh", "dash", "zsh"}
INTERPRETERS = SHELLS | {"python", "python3", "node", "bun", "env", "timeout", "nice", "exec"}
INLINE_FLAGS = {"-c", "-m", "-e"}
PLUGIN = os.path.join(workspace, "labops-tg-plugin", "plugin", ".claude")
# Единственный аргумент, который перенос вправе добавить: режим вывода для Codex.
CODEX_FLAG = "--codex"
MATCH_ALL = (None, "", "*", ".*")
SCRIPT_NAME = re.compile(r"^[\w.-]{1,64}\.(py|sh|js|ts|mjs|cjs|rb|pl)$")


def expand(text):
    """Подставить домашнюю и рабочую папки так, как это сделала бы оболочка."""
    for name, value in (("HOME", home), ("AGENT_WORKSPACE", workspace)):
        text = text.replace("${%s}" % name, value)
        text = re.sub(r"\$%s(?![A-Za-z0-9_])" % name, lambda _: value, text)
    # Тильду в кавычках оболочка не раскрывает — и мы тоже.
    return re.sub(r"(^|[\s=])~(?=/)", lambda m: m.group(1) + home, text)


def tokens_of(command):
    """Слова простой команды; None — составная или неразбираемая."""
    text = expand(command).strip()
    if "\n" in text or "`" in text or "$(" in text:
        return None
    lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        words = list(lexer)
    except ValueError:
        return None
    if any(word and set(word) <= set("();<>|&") for word in words):
        return None
    return words


def script_of(command):
    """Абсолютный путь скрипта и его аргументы (без --codex) или None."""
    interpreted = False
    words = tokens_of(command) or []
    for index, word in enumerate(words):
        if re.match(r"^[A-Za-z_]\w*=", word):
            continue
        if os.path.basename(word) in INTERPRETERS:
            interpreted = True
            continue
        if interpreted and word.startswith("-"):
            if word in INLINE_FLAGS:
                return None
            continue
        if interpreted and word.isdigit():
            continue
        if not os.path.isabs(word):
            return None
        rest = [arg for arg in words[index + 1:] if arg != CODEX_FLAG]
        return os.path.realpath(word), rest
    return None


def is_heartbeat(command):
    words = tokens_of(command)
    if not words or len(words) > 2:
        return False
    if len(words) == 2 and os.path.basename(words[0]) not in SHELLS:
        return False
    # Шаблон settings.json пишет путь через ~/.claude-lab и тогда, когда лаборатория в другом месте.
    agent = os.path.basename(os.path.dirname(workspace))
    folders = (workspace, os.path.join(home, ".claude-lab", agent, ".claude"))
    own = {os.path.realpath(os.path.join(folder, "hooks", "heartbeat-hook.sh"))
           for folder in folders}
    return os.path.isabs(words[-1]) and os.path.realpath(words[-1]) in own


def public_name(command):
    """Только имя файла скрипта: в самой команде могут быть токены."""
    for word in tokens_of(command) or expand(command).split():
        name = os.path.basename(word.strip("\"';"))
        if SCRIPT_NAME.match(name):
            return name
    return "(команда без файла скрипта)"


def pre_tool_use(path):
    """Пары (matcher, hook) из PreToolUse; файла нет — пусто, непонятный файл — исключение."""
    if not os.path.lexists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    pairs = []
    for group in data.get("hooks", {}).get("PreToolUse", []):
        for hook in group.get("hooks", []):
            if not isinstance(hook, dict):
                raise ValueError("hook")
            pairs.append((group.get("matcher"), hook))
    return pairs


problems = []
sources = (
    ("settings.json агента", os.path.join(workspace, "settings.json")),
    ("settings.local.json агента", os.path.join(workspace, "settings.local.json")),
    # Рабочая папка сессии — папка плагина: её проектные настройки тоже действуют.
    ("settings.json папки плагина", os.path.join(PLUGIN, "settings.json")),
    ("settings.local.json папки плагина", os.path.join(PLUGIN, "settings.local.json")),
    ("~/.claude/settings.json", os.path.join(home, ".claude", "settings.json")),
    ("~/.claude/settings.local.json", os.path.join(home, ".claude", "settings.local.json")),
)
protective = []
for label, path in sources:
    try:
        for _, hook in pre_tool_use(path):
            kind, command = hook.get("type"), hook.get("command")
            if kind != "command" or not isinstance(command, str):
                safe = kind if kind in ("http", "prompt", "agent", "mcp_tool") else "неизвестный"
                problems.append(
                    f"{label}: защитный хук PreToolUse типа «{safe}» на Codex не переносится — "
                    "замените его командным скриптом или уберите")
            elif not is_heartbeat(command):
                protective.append((label, command))
    except Exception:
        problems.append(f"{label}: файл не читается или это не тот JSON — исправьте его: "
                        "без этого не видно, есть ли защитный хук")

registered = False
hooks_broken = False
if protective and required:
    try:
        registered = any(
            matcher in MATCH_ALL and hook.get("type") == "command"
            and hook.get("command") == required and hook.get("async") is not True
            for matcher, hook in pre_tool_use(hooks_path))
    except Exception:
        hooks_broken = True

for label, command in protective:
    script = script_of(required)
    same = bool(required) and (command == required
                               or (script is not None and script_of(command) == script))
    if same and registered:
        continue
    if not required:
        todo = ("задайте в channel.env CODEX_REQUIRED_HOOK с запуском этого же скрипта и "
                "добавьте ту же команду в .codex/hooks.json (PreToolUse, matcher «*»)")
    elif not same:
        todo = ("CODEX_REQUIRED_HOOK запускает другой скрипт или с другими аргументами, а переносится только один "
                "защитный хук — объедините проверки в одном скрипте или уберите лишний хук")
    elif hooks_broken:
        todo = "файл .codex/hooks.json не читается или это не тот JSON — исправьте его"
    else:
        todo = ("добавьте в .codex/hooks.json в PreToolUse (matcher «*») ровно команду из "
                "CODEX_REQUIRED_HOOK")
    problems.append(f"{label}: защитный хук {public_name(command)} не перенесён на Codex — {todo}")

for line in dict.fromkeys(problems):
    print(line)
PY
  )"; then
    out="не удалось проверить защитные хуки агента (сбой python3)"
  fi
  [ -z "$out" ] || printf '%s\n' "$out"
  return 0
}
