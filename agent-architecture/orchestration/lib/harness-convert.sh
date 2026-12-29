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
#      (установщик адаптирует их только В сторону codex);
#   3) harness_snapshot_agent / harness_seal_agent / harness_return_agent — запись о переводе на
#      Codex и возврат папки агента по ней (lib/harness_switch_state.py).
#
# Подключается через source; set -e не включает. Нужен python3 и agent-template/codex_workspace.py.

# shellcheck shell=bash

# _hc_root — корень agent-architecture (на два уровня выше этого lib).
_hc_root() { (cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd); }

# Код harness_switch_state.py «записи о переводе нет или она не запечатана».
_HC_NO_RECORD=3

# _hc_build_identity <workspace> <to_harness> <agent_id> <out> — собрать идентичность целевого
# харнеса из исходной в файл <out>. Причина сбоя — в stderr.
_hc_build_identity() {
  local ws="$1" to="$2" agent="$3" out="$4"
  local root at py codex_section claude_section span log rc=0
  root="$(_hc_root)"; at="$root/agent-template"; py="$at/codex_workspace.py"
  codex_section="$at/templates/codex/channel-section.md"

  if [ "$to" = "codex" ]; then
    if [ ! -f "$ws/CLAUDE.md" ]; then
      echo "convert: нет $ws/CLAUDE.md — нечем посеять идентичность codex" >&2
      return 1
    fi
    log="$(python3 "$py" identity --agent-id "$agent" --channel-section "$codex_section" \
      "$ws/CLAUDE.md" "$out" 2>&1)" || rc=$?
  else
    if [ ! -f "$ws/AGENTS.src.md" ]; then
      echo "convert: нет $ws/AGENTS.src.md — нечем посеять идентичность claude" >&2
      return 1
    fi
    # claude-раздел канала берём из шаблона (у codex-born агента своего claude-раздела нет);
    # span codex-раздела = число ## -секций в codex/channel-section.md (канал + web-search).
    claude_section="$(mktemp)" || return 1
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
    log="$(python3 "$py" identity --reverse --agent-id "$agent" \
      --channel-section "$claude_section" --channel-span "$span" \
      "$ws/AGENTS.src.md" "$out" 2>&1)" || rc=$?
    rm -f "$claude_section"
  fi
  # От трассировки Python человеку нужна только последняя строка — сама причина.
  [ "$rc" -eq 0 ] || printf 'convert: %s\n' "${log##*$'\n'}" >&2
  return "$rc"
}

# harness_identity_check <workspace> <to_harness> <agent_id> — соберётся ли идентичность. В папку
# агента ничего не пишет; причина отказа — в stderr.
harness_identity_check() {
  local ws="$1" to="$2" agent="$3" tmp rc=0
  if [ "$to" = "codex" ]; then
    [ ! -f "$ws/CLAUDE.md" ] && [ -f "$ws/AGENTS.src.md" ] && return 0
  else
    [ -f "$ws/CLAUDE.md" ] && return 0
  fi
  tmp="$(mktemp -d)" || return 1
  _hc_build_identity "$ws" "$to" "$agent" "$tmp/identity.md" || rc=1
  if [ "$rc" -eq 0 ] && [ ! -s "$tmp/identity.md" ]; then
    echo "convert: $agent: идентичность получается пустой" >&2
    rc=1
  fi
  rm -rf "$tmp"
  return "$rc"
}

# harness_preseed_identity <workspace> <to_harness> <agent_id> [keep]
# codex: AGENTS.src.md всегда собирается из текущего CLAUDE.md; keep=1 — оставить готовый.
# claude: существующий CLAUDE.md не трогается.
harness_preseed_identity() {
  local ws="$1" to="$2" agent="$3" keep="${4:-0}" out new
  if [ "$to" != "codex" ]; then
    [ -f "$ws/CLAUDE.md" ] && return 0
    _hc_build_identity "$ws" "$to" "$agent" "$ws/CLAUDE.md"
    return
  fi
  out="$ws/AGENTS.src.md"
  if [ "$keep" = "1" ]; then
    [ -f "$out" ] && return 0
    echo "convert: нет $out — нечего оставить как идентичность codex" >&2
    return 1
  fi
  [ ! -f "$ws/CLAUDE.md" ] && [ -f "$out" ] && return 0
  new="$ws/.AGENTS.src.md.new.$$"
  _hc_build_identity "$ws" "$to" "$agent" "$new" || { rm -f "$new"; return 1; }
  if [ -f "$out" ]; then
    if cmp -s "$out" "$new"; then rm -f "$new"; return 0; fi
    chmod --reference="$out" "$new" || { rm -f "$new"; return 1; }
    echo "convert: $agent: прежний AGENTS.src.md отличался — собран заново из CLAUDE.md"
  fi
  mv -f "$new" "$out"
}

# _hc_state <команда> <аргументы...> — harness_switch_state.py.
_hc_state() { python3 -I "$(_hc_root)/orchestration/lib/harness_switch_state.py" "$@"; }

# harness_state_dir <agent_id> — каталог записи о переводе.
harness_state_dir() {
  printf '%s/%s/.codex/labops-switch\n' "${CLAUDE_LAB:-$HOME/.claude-lab}" "$1"
}

# _hc_record_command <snapshot|seal> <agent_id>
_hc_record_command() {
  _hc_state "$1" --workspace "${CLAUDE_LAB:-$HOME/.claude-lab}/$2/.claude" \
    --state-dir "$(harness_state_dir "$2")"
}

# harness_snapshot_agent <agent_id> — опись папки агента перед переводом на Codex.
harness_snapshot_agent() { _hc_record_command snapshot "$1"; }

# harness_seal_agent <agent_id> — после перевода: записать созданное и изменённое.
harness_seal_agent() { _hc_record_command seal "$1"; }

# harness_reverse_adapt_core <workspace> <agent_id> [относительный путь...]
# Обратная адаптация упоминаний в доках памяти при переходе codex→claude (установщик claude их
# не трогает, а они остались с codex-упоминаниями). Без списка — все доки. Идемпотентно.
harness_reverse_adapt_core() {
  local ws="$1" agent="$2" root at py f
  root="$(_hc_root)"; at="$root/agent-template"; py="$at/codex_workspace.py"
  shift 2
  [ "$#" -gt 0 ] || set -- core/AGENTS.md core/USER.md core/rules.md tools/TOOLS.md
  local files=()
  for f in "$@"; do
    [ -f "$ws/$f" ] && files+=("$ws/$f")
  done
  [ "${#files[@]}" -eq 0 ] && return 0
  python3 "$py" adapt --reverse --agent-id "$agent" "${files[@]}"
}

# harness_without_brain <workspace> — 0, если агент намеренно живёт без общей памяти: в его
# .mcp.json нет серверов second_brain*. У рождённого на Codex .mcp.json нет — тогда смотрим
# config.toml (или отложенный) рядом. Файла нет или он не разбирается — 1: обычный агент.
harness_without_brain() {
  local file="$1/.mcp.json"
  [ -f "$file" ] || file="$1/../.codex/config.toml"
  [ -f "$file" ] || file="$file.parked"
  [ -f "$file" ] || return 1
  python3 -I - "$file" <<'PY'
import json
import sys
import tomllib

path = sys.argv[1]
try:
    with open(path, "rb") as handle:
        if path.endswith(".json"):
            servers = json.load(handle)["mcpServers"]
        else:
            servers = tomllib.load(handle).get("mcp_servers", {})
    has_brain = any(name.startswith("second_brain") for name in servers)
except (OSError, ValueError, KeyError, TypeError, AttributeError):
    sys.exit(1)
sys.exit(1 if has_brain else 0)
PY
}

# _hc_mcp_without_brain <.mcp.json> — убрать серверы second_brain* из свежесозданного файла.
_hc_mcp_without_brain() {
  python3 -I - "$1" <<'PY'
import json
import os
import sys

path = sys.argv[1]
with open(path, encoding="utf-8") as handle:
    data = json.load(handle)
servers = data.get("mcpServers", {})
data["mcpServers"] = {k: v for k, v in servers.items() if not k.startswith("second_brain")}
tmp = f"{path}.tmp"
with open(tmp, "w", encoding="utf-8") as handle:
    json.dump(data, handle, indent=2)
    handle.write("\n")
os.chmod(tmp, 0o600)
os.replace(tmp, path)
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

# Суммы собранных общих правил: по ним видно, правил ли их человек после сборки. Лежат вне
# labops-switch, потому что тот переписывается каждым переводом и уезжает при возврате.
_HC_RULES_SUMS="labops-global-rules.sha256"

# _hc_put_rule <новый файл> <codex_home> <имя> — поставить собранный файл правил на место.
# Прежний, правленный после прошлой сборки (или собранный без суммы), остаётся рядом.
_hc_put_rule() {
  local new="$1" codex_home="$2" name="$3" dst old_sum sum prev
  dst="$codex_home/$name"
  if [ -f "$dst" ] && ! cmp -s "$new" "$dst"; then
    old_sum="$(awk -v n="$name" '$2 == n {print $1}' \
      "$codex_home/$_HC_RULES_SUMS" 2>/dev/null || true)"
    sum="$(sha256sum < "$dst")"
    if [ "${sum%% *}" != "$old_sum" ]; then
      prev="$dst.prev-$(date +%Y%m%d-%H%M%S)"
      cp -p "$dst" "$prev" || return 1
      echo "convert: $dst отличался от собранного ранее — прежний сохранён: $prev" >&2
    fi
  fi
  mv -f "$new" "$dst"
}

# harness_seed_global_rules <agent_id> <codex_home> — общие правила владельца (~/.claude/CLAUDE.md
# и rules/) для Codex. Без этого установщик взял бы шаблон, и правила владельца потерялись бы.
# Есть ~/.claude/CLAUDE.md — правила собираются заново из текущих; нет — готовое не трогаем.
harness_seed_global_rules() {
  local agent="$1" codex_home="$2" root rule name new
  root="$(_hc_root)"
  mkdir -p "$codex_home/rules" || return 1
  chmod 700 "$codex_home" || return 1
  if [ -f "$HOME/.claude/CLAUDE.md" ]; then
    new="$codex_home/.AGENTS.md.new.$$"
    cp "$HOME/.claude/CLAUDE.md" "$new" || return 1
    python3 "$root/agent-template/codex_workspace.py" adapt --agent-id "$agent" "$new" || return 1
    _hc_put_rule "$new" "$codex_home" AGENTS.md || return 1
  fi
  for rule in "$HOME"/.claude/rules/*.md; do
    [ -f "$rule" ] || continue
    name="rules/$(basename "$rule")"
    if [ -f "$HOME/.claude/CLAUDE.md" ]; then
      new="$codex_home/$name.new.$$"
      cp "$rule" "$new" || return 1
      _hc_put_rule "$new" "$codex_home" "$name" || return 1
    elif [ ! -f "$codex_home/$name" ]; then
      cp "$rule" "$codex_home/$name" || return 1
    fi
  done
  return 0
}

# _hc_record_rules <codex_home> — запомнить суммы после установщика: он дописывает в AGENTS.md
# раздел о языках. Только для пересобранного, иначе ручная правка сошла бы за сборку.
_hc_record_rules() {
  local codex_home="$1" rule
  [ -f "$HOME/.claude/CLAUDE.md" ] || return 0
  (
    cd "$codex_home" || exit 1
    files=(AGENTS.md)
    for rule in "$HOME"/.claude/rules/*.md; do
      [ -f "rules/$(basename "$rule")" ] && files+=("rules/$(basename "$rule")")
    done
    sha256sum "${files[@]}" > "$_HC_RULES_SUMS"
  )
}

# _hc_sync_proxy_port <config.toml> <порт> — порт локального прокси в base_url провайдера
# labops-pii. Остальные строки не меняются.
_hc_sync_proxy_port() {
  python3 -I - "$1" "$2" <<'PY'
import os
import re
import stat
import sys

path, port = sys.argv[1], sys.argv[2]
with open(path, encoding="utf-8", newline="") as handle:
    text = handle.read()
pattern = re.compile(
    r'(?m)^(\[model_providers\.labops-pii\][^\n]*\n(?:(?!\[)[^\n]*\n)*?'
    r'base_url\s*=\s*"http://(?:127\.0\.0\.1|localhost):)\d+'
)
new = pattern.sub(lambda match: match.group(1) + port, text)
if new != text:
    mode = stat.S_IMODE(os.stat(path).st_mode)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as handle:
        handle.write(new)
    os.chmod(tmp, mode)
    os.replace(tmp, path)
PY
}

# _hc_sync_brain_urls <config.toml> <agent.env> — адреса общей памяти из agent.env в отложенный
# ранее config.toml: пока агент жил на Claude, они могли смениться. Чего в agent.env нет, не трогаем.
_hc_sync_brain_urls() {
  local toml="$1" env_file="$2" key name value args=()
  for key in MEMORY MEMORY_ROUTER AGENT_ROUTER TASKS; do
    value="$(_hc_env_value "$env_file" "SECOND_BRAIN_${key}_URL")"
    name="$(tr '[:upper:]' '[:lower:]' <<< "$key")"
    [ -z "$value" ] || args+=("second_brain-$name" "$value")
  done
  [ "${#args[@]}" -gt 0 ] || return 0
  python3 -I - "$toml" "${args[@]}" <<'PY2'
import json
import os
import re
import stat
import sys

path, pairs = sys.argv[1], sys.argv[2:]
with open(path, encoding="utf-8", newline="") as handle:
    text = handle.read()
new = text
for name, url in zip(pairs[::2], pairs[1::2]):
    pattern = re.compile(
        r"(?m)^(\[mcp_servers\.%s\][^\n]*\n(?:(?!\[)[^\n]*\n)*?url\s*=\s*)\"[^\"\n]*\""
        % re.escape(name)
    )
    new = pattern.sub(lambda match: match.group(1) + json.dumps(url), new)
if new != text:
    mode = stat.S_IMODE(os.stat(path).st_mode)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as handle:
        handle.write(new)
    os.chmod(tmp, mode)
    os.replace(tmp, path)
PY2
}

# _hc_env_value <agent.env> <ключ> — значение из agent.env: установщик пишет «export KEY="…"».
# Значения не печатаются никуда, кроме подстановки у вызывающего.
_hc_env_value() {
  local value=""
  if [ -f "$1" ]; then
    value="$(sed -n "s/^\(export \)\{0,1\}$2=//p" "$1" | tail -n 1)"
  fi
  case "$value" in
    \"*\") value="${value#\"}"; value="${value%\"}" ;;
    \'*\') value="${value#\'}"; value="${value%\'}" ;;
  esac
  printf '%s' "$value"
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
  local root at lab ws env_file bearer scopes lang pii_env="" no_brain="" new_toml="" new_mcp=""
  local codex_home toml port="" rc=0 host key value
  local urls=()
  root="$(_hc_root)"; at="$root/agent-template"
  lab="${CLAUDE_LAB:-$HOME/.claude-lab}"
  ws="$lab/$agent/.claude"; env_file="$ws/agent.env"
  codex_home="$lab/$agent/.codex"; toml="$codex_home/config.toml"
  bearer="$(_hc_env_value "$env_file" AGENT_BEARER)"
  scopes="$(_hc_env_value "$env_file" AGENT_SCOPES)"
  lang="$(_hc_env_value "$env_file" SUMMARY_LANGUAGE)"
  # Адреса общей памяти берём агентские: без них установщик подставил бы локальные умолчания.
  host="$(_hc_env_value "$env_file" MCP_HOST)"
  for key in MEMORY MEMORY_ROUTER AGENT_ROUTER TASKS; do
    value="$(_hc_env_value "$env_file" "SECOND_BRAIN_${key}_URL")"
    [ -z "$value" ] || urls+=("SECOND_BRAIN_${key}_URL=$value")
  done
  : "${lang:=Russian}"; : "${bearer:=CHANGE_ME}"; : "${scopes:=decisions}"
  if [ "$target" = "codex" ]; then
    # shellcheck source=/dev/null
    . "$root/orchestration/lib/agents.sh" 2>/dev/null || true
    # shellcheck source=/dev/null
    . "$root/orchestration/lib/pii.sh" 2>/dev/null || true
    port="$(CLAUDE_LAB="$lab" pii_proxy_port "$agent" 2>/dev/null || true)"
    [ -n "$port" ] && pii_env="http://127.0.0.1:$port"
    if [ ! -f "$toml" ] && [ -f "$toml.parked" ]; then
      mv "$toml.parked" "$toml" || return 1
      _hc_sync_brain_urls "$toml" "$env_file" || return 1
    fi
    harness_seed_global_rules "$agent" "$codex_home" || return 1
  fi
  if harness_without_brain "$ws"; then
    no_brain=1
    if [ "$target" = "codex" ]; then
      [ -f "$toml" ] || new_toml="$toml"
    else
      [ -f "$ws/.mcp.json" ] || new_mcp="$ws/.mcp.json"
    fi
  fi
  env -i PATH="$PATH" HOME="$HOME" CLAUDE_LAB="$lab" \
    NONINTERACTIVE=1 ENABLE_ALL=n CONFIRM=y \
    AGENT_NAME="$agent" LANGUAGE="$lang" COMMIT_LANGUAGE=English GITHUB_USERNAME=labops \
    PRIMARY_MODEL="$model" MCP_HOST="${host:-127.0.0.1}" ${urls[@]+"${urls[@]}"} \
    AGENT_BEARER="$bearer" AGENT_SCOPES="$scopes" \
    ${pii_env:+PII_PROXY_URL="$pii_env"} ${no_brain:+CONVERT_WITHOUT_BRAIN=1} \
    bash "$at/install.sh" || rc=$?
  if [ "$target" = "codex" ]; then
    _hc_record_rules "$codex_home" || rc=1
  fi
  [ "$rc" -eq 0 ] || return 1
  [ -z "$new_mcp" ] || _hc_mcp_without_brain "$new_mcp" || return 1
  [ "$target" = "codex" ] || return 0
  [ -z "$new_toml" ] || harness_toml_without_brain "$new_toml" || return 1
  [ -z "$port" ] || _hc_sync_proxy_port "$toml" "$port" || return 1
  # Установщик с ENABLE_ALL=n навыки не подключает, а на Claude агент их видел.
  if [ -e "$ws/skills" ] && [ ! -e "$ws/.agents/skills" ] && [ ! -L "$ws/.agents/skills" ]; then
    mkdir -p "$ws/.agents" && ln -s ../skills "$ws/.agents/skills" || return 1
  fi
  return 0
}

# _hc_save_unrecorded_identity <workspace> <agent_id> — записи о переводе нет: если AGENTS.src.md
# расходится с тем, что дал бы CLAUDE.md, копия остаётся рядом (следующий перевод соберёт заново).
_hc_save_unrecorded_identity() {
  local ws="$1" agent="$2" tmp saved
  { [ -f "$ws/CLAUDE.md" ] && [ -f "$ws/AGENTS.src.md" ]; } || return 0
  tmp="$(mktemp -d)" || return 1
  if ! _hc_build_identity "$ws" codex "$agent" "$tmp/identity.md" \
      || ! cmp -s "$tmp/identity.md" "$ws/AGENTS.src.md"; then
    saved="AGENTS.src.codex-$(date +%Y%m%d-%H%M%S).md"
    cp -p "$ws/AGENTS.src.md" "$ws/$saved" || { rm -rf "$tmp"; return 1; }
    echo "convert: $agent: личность с Codex сохранена рядом: $ws/$saved"
  fi
  rm -rf "$tmp"
}

# harness_return_agent <agent_id> <model> <aside> — вернуть агента на Claude целиком. Убранное
# переводом складывается в <aside>. swarm.env уже должен быть переключён на claude.
harness_return_agent() {
  local agent="$1" model="$2" aside="$3"
  local lab ws toml events kind rel rc=0
  local edited=()
  lab="${CLAUDE_LAB:-$HOME/.claude-lab}"
  ws="$lab/$agent/.claude"; toml="$lab/$agent/.codex/config.toml"
  { mkdir -p "$aside" && chmod 700 "$aside"; } || return 1
  events="$(_hc_state restore --workspace "$ws" --state-dir "$(harness_state_dir "$agent")" \
    --aside "$aside")" || rc=$?
  if [ "$rc" -eq "$_HC_NO_RECORD" ]; then
    _hc_save_unrecorded_identity "$ws" "$agent" || return 1
  elif [ "$rc" -ne 0 ]; then
    return "$rc"
  fi
  while IFS=$'\t' read -r kind rel; do
    case "$kind" in
      saved) echo "convert: $agent: правки личности, сделанные на Codex, сохранены: $ws/$rel" ;;
      kept)  echo "convert: $agent: оставил (изменён после перевода): $ws/$rel" ;;
      edited)
        echo "convert: $agent: не возвращаю к прежнему (правили после перевода): $ws/$rel"
        case "$rel" in core/*|tools/*) edited+=("$rel") ;; esac ;;
    esac
  done <<< "$events"
  harness_preseed_identity "$ws" claude "$agent" || return 1
  # Установщик — только рождённому на Codex: остальным он добавил бы скрипты и поллер, которых
  # у них не было.
  if [ ! -f "$ws/settings.json" ] || [ ! -f "$ws/.mcp.json" ]; then
    harness_render_agent "$agent" claude "$model" >/dev/null || return 1
  fi
  if [ "$rc" -eq "$_HC_NO_RECORD" ]; then
    harness_reverse_adapt_core "$ws" "$agent" || return 1
  elif [ "${#edited[@]}" -gt 0 ]; then
    harness_reverse_adapt_core "$ws" "$agent" "${edited[@]}" || return 1
  fi
  # config.toml откладываем: по нему судят, что агент на Codex. В нём доверие к хуку и правки.
  if [ -f "$toml" ]; then
    mv -f "$toml" "$toml.parked" || return 1
  fi
  echo "convert: $agent: возвращён на Claude; убранное переводом лежит в $aside"
}
