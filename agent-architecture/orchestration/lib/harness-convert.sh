#!/usr/bin/env bash
# lib/harness-convert.sh — конвертация воркспейса агента между харнесами (для switch-harness.sh).
#
# Рендер конфигов целевого харнеса (config.toml ⇄ settings.json/.mcp.json, глобальные правила,
# .codex home, symlink скиллов) делает штатный agent-template/install.sh: его fill_template —
# skip-if-exists, поэтому память (core/), канал и agent.env/bearer он сохраняет. Здесь — только
# то, чего установщик при переводе сам НЕ делает:
#   1) harness_preseed_identity — посеять идентичность целевого харнеса из уже существующей
#      «души» (а не из шаблона), чтобы ручные правки характера сохранились побайтно;
#   2) harness_reverse_adapt_core — при переходе НА claude вернуть упоминания в доках памяти
#      (установщик адаптирует их только В сторону codex).
#
# Подключается через source; set -e не включает. Нужен python3 и agent-template/codex_workspace.py.

# shellcheck shell=bash

# _hc_root — корень agent-architecture (на два уровня выше этого lib).
_hc_root() { (cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd); }

# harness_preseed_identity <workspace> <to_harness> <agent_id>
# Создаёт файл идентичности целевого харнеса из исходного, если его ещё нет. Идемпотентно:
# если целевой файл уже есть — ничего не делает (установщик его потом не тронет).
harness_preseed_identity() {
  local ws="$1" to="$2" agent="$3"
  local root at py codex_section claude_section span rc=0
  root="$(_hc_root)"; at="$root/agent-template"; py="$at/codex_workspace.py"
  codex_section="$at/templates/codex/channel-section.md"

  if [ "$to" = "codex" ]; then
    [ -f "$ws/AGENTS.src.md" ] && return 0
    if [ ! -f "$ws/CLAUDE.md" ]; then
      echo "convert: нет $ws/CLAUDE.md — нечем посеять идентичность codex" >&2
      return 1
    fi
    python3 "$py" identity --agent-id "$agent" --channel-section "$codex_section" \
      "$ws/CLAUDE.md" "$ws/AGENTS.src.md" || rc=$?
  else
    [ -f "$ws/CLAUDE.md" ] && return 0
    if [ ! -f "$ws/AGENTS.src.md" ]; then
      echo "convert: нет $ws/AGENTS.src.md — нечем посеять идентичность claude" >&2
      return 1
    fi
    # claude-раздел канала берём из шаблона (у codex-born агента своего claude-раздела нет);
    # span codex-раздела = число ## -секций в codex/channel-section.md (канал + web-search).
    claude_section="$(mktemp)"
    awk '
      /^## / {
        if ($0 ~ /^## Talking to the operator \(channel\)/) { inblk=1 }
        else if (inblk) { exit }
      }
      inblk { print }
    ' "$at/templates/CLAUDE.md.template" > "$claude_section"
    if [ ! -s "$claude_section" ]; then
      rm -f "$claude_section"
      echo "convert: в CLAUDE.md.template не найден раздел о канале" >&2
      return 1
    fi
    span="$(grep -c '^## ' "$codex_section")"
    python3 "$py" identity --reverse --agent-id "$agent" --channel-section "$claude_section" \
      --channel-span "$span" "$ws/AGENTS.src.md" "$ws/CLAUDE.md" || rc=$?
    rm -f "$claude_section"
  fi
  return "$rc"
}

# harness_reverse_adapt_core <workspace> <agent_id>
# Обратная адаптация упоминаний в доках памяти при переходе codex→claude (установщик claude их
# не трогает, а они остались с codex-упоминаниями). Идемпотентно, содержимое памяти сохраняется.
harness_reverse_adapt_core() {
  local ws="$1" agent="$2" root at py f
  root="$(_hc_root)"; at="$root/agent-template"; py="$at/codex_workspace.py"
  local files=()
  for f in "$ws/core/AGENTS.md" "$ws/core/USER.md" "$ws/core/rules.md" "$ws/tools/TOOLS.md"; do
    [ -f "$f" ] && files+=("$f")
  done
  [ "${#files[@]}" -eq 0 ] && return 0
  python3 "$py" adapt --reverse --agent-id "$agent" "${files[@]}"
}

# harness_without_brain <workspace> — 0, если агент намеренно живёт без общей памяти: его
# .mcp.json читается, а серверов second_brain* в нём нет. Нет файла или он не разбирается — 1:
# тогда агент конвертируется как обычный.
harness_without_brain() {
  [ -f "$1/.mcp.json" ] || return 1
  python3 -I - "$1/.mcp.json" <<'PY'
import json
import sys

try:
    with open(sys.argv[1], encoding="utf-8") as handle:
        servers = json.load(handle)["mcpServers"]
    has_brain = any(name.startswith("second_brain") for name in servers)
except (OSError, ValueError, KeyError, TypeError, AttributeError):
    sys.exit(1)
sys.exit(1 if has_brain else 0)
PY
}

# harness_toml_without_brain <config.toml> — убрать серверы second_brain* и комментарий над ними.
# Таблица идёт от своего заголовка до следующего заголовка или комментария.
harness_toml_without_brain() {
  python3 -I - "$1" <<'PY'
import os
import re
import sys

BRAIN_TABLE = r"(?m)^(?:#.*\n)*\[mcp_servers\.second_brain[^\]]*\]\n(?:(?![\[#]).*\n)*"

path = sys.argv[1]
with open(path, encoding="utf-8") as handle:
    text = handle.read().rstrip("\n") + "\n"
text = re.sub(BRAIN_TABLE, "", text)
tmp = f"{path}.tmp"
with open(tmp, "w", encoding="utf-8") as handle:
    handle.write(text.rstrip("\n") + "\n")
os.chmod(tmp, 0o600)
os.replace(tmp, path)
PY
}

# harness_seed_global_rules <agent_id> <codex_home> — общие правила владельца (~/.claude/CLAUDE.md
# и rules/) для Codex. Без этого установщик взял бы шаблон, и правила владельца потерялись бы.
# Уже существующие файлы не трогаем.
harness_seed_global_rules() {
  local agent="$1" codex_home="$2" root rule
  root="$(_hc_root)"
  mkdir -p "$codex_home/rules" || return 1
  chmod 700 "$codex_home" || return 1
  if [ -f "$HOME/.claude/CLAUDE.md" ] && [ ! -f "$codex_home/AGENTS.md" ]; then
    cp "$HOME/.claude/CLAUDE.md" "$codex_home/AGENTS.md" || return 1
    python3 "$root/agent-template/codex_workspace.py" adapt --agent-id "$agent" \
      "$codex_home/AGENTS.md" || return 1
  fi
  for rule in "$HOME"/.claude/rules/*.md; do
    [ -f "$rule" ] || continue
    [ -f "$codex_home/rules/$(basename "$rule")" ] && continue
    cp "$rule" "$codex_home/rules/" || return 1
  done
  return 0
}

# harness_render_agent <agent_id> <target_harness> <model>
# Отрендерить конфиги целевого харнеса поверх существующего воркспейса, переиспользуя штатный
# agent-template/install.sh. Его fill_template — skip-if-exists, поэтому память (core/), канал,
# agent.env/bearer и уже посеянную идентичность он СОХРАНЯЕТ; создаются только недостающие файлы
# целевого харнеса (config.toml ⇄ settings.json/.mcp.json, глобальные правила, .codex home,
# symlink скиллов). Харнес установщик берёт из swarm.env — он уже должен быть переключён.
# Значения берём из сохранённого agent.env; pii-адрес (codex) детерминирован через pii_proxy_port.
harness_render_agent() {
  local agent="$1" target="$2" model="$3"
  local root at lab ws env_file bearer scopes lang pii_env="" no_brain="" new_toml=""
  root="$(_hc_root)"; at="$root/agent-template"
  lab="${CLAUDE_LAB:-$HOME/.claude-lab}"
  ws="$lab/$agent/.claude"; env_file="$ws/agent.env"
  bearer="$(sed -n 's/^AGENT_BEARER=//p'   "$env_file" 2>/dev/null | tail -1)"
  scopes="$(sed -n 's/^AGENT_SCOPES=//p'    "$env_file" 2>/dev/null | tail -1)"
  lang="$(sed -n 's/^SUMMARY_LANGUAGE=//p'  "$env_file" 2>/dev/null | tail -1)"
  : "${lang:=Russian}"; : "${bearer:=CHANGE_ME}"; : "${scopes:=decisions}"
  if [ "$target" = "codex" ]; then
    # shellcheck source=/dev/null
    . "$root/orchestration/lib/agents.sh" 2>/dev/null || true
    # shellcheck source=/dev/null
    . "$root/orchestration/lib/pii.sh" 2>/dev/null || true
    local port; port="$(CLAUDE_LAB="$lab" pii_proxy_port "$agent" 2>/dev/null || true)"
    [ -n "$port" ] && pii_env="http://127.0.0.1:$port"
    harness_seed_global_rules "$agent" "$lab/$agent/.codex" || return 1
    if harness_without_brain "$ws"; then
      no_brain=1
      [ -f "$lab/$agent/.codex/config.toml" ] || new_toml="$lab/$agent/.codex/config.toml"
    fi
  fi
  env -i PATH="$PATH" HOME="$HOME" CLAUDE_LAB="$lab" \
    NONINTERACTIVE=1 ENABLE_ALL=n CONFIRM=y \
    AGENT_NAME="$agent" LANGUAGE="$lang" COMMIT_LANGUAGE=English GITHUB_USERNAME=labops \
    PRIMARY_MODEL="$model" MCP_HOST=127.0.0.1 \
    AGENT_BEARER="$bearer" AGENT_SCOPES="$scopes" \
    ${pii_env:+PII_PROXY_URL="$pii_env"} ${no_brain:+CONVERT_WITHOUT_BRAIN=1} \
    bash "$at/install.sh" || return 1
  [ -z "$new_toml" ] || harness_toml_without_brain "$new_toml"
}
