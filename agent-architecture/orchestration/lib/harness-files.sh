#!/usr/bin/env bash
# harness-files.sh — сверка копии плагина и скриптов агента с репозиторием (switch-harness.sh).
# Подключается через source; set -e не включает и при подключении ничего не делает.
#
#   harness_files_plan <agent> <repo_root>            строки «update|foreign<TAB>путь в .claude»
#   harness_files_apply <agent> <repo_root> <aside>   привести агента к репозиторию
#
# update — содержимое агента есть в истории git этого пути (или файла у агента нет);
# foreign — чья-то своя правка, в том числе когда истории git нет.

_HARNESS_FILES_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=plugin.sh
command -v provision_plugin >/dev/null 2>&1 || . "$_HARNESS_FILES_DIR/plugin.sh"

HARNESS_FILES_NO_PLUGIN=2
HARNESS_FILES_NO_SOURCE=3
HARNESS_PLUGIN_REL="labops-tg-plugin/plugin"
HARNESS_ASIDE_MODE=700

# _harness_tree <каталог> — файлы и ссылки плагина без того, что не является исходником.
# state исключается только в корне: src/state — это исходники.
_harness_tree() {
  find "$1/" -mindepth 1 \
    \( -name node_modules -o -name .claude -o -name __pycache__ -o -path "$1/state" \
       -o -path "$1//state" -o -path "$1/bun.lock" -o -path "$1//bun.lock" \) -prune \
    -o \( -type f -o -type l \) -printf '%P\n'
}

# _harness_history <repo_root> — «blob путь» всех версий из истории HEAD. Не git — пусто.
# log, а не rev-list --objects: тот называет каждый blob один раз, и файл с тем же
# содержимым, что и у соседа, выглядел бы своей правкой.
_harness_history() {
  git -C "$1" -c core.quotePath=false log -m --raw --no-abbrev --no-renames --relative \
    --format= HEAD -- tg-plugin/plugin agent-architecture/agent-template 2>/dev/null \
    | awk -F'\t' '/^:/ { split($1, meta, " "); print meta[4] " " $2 }' || true
}

# _harness_kind <файл агента> <путь в репозитории> <история> — update | foreign.
_harness_kind() {
  local blob
  if [ -f "$1" ] && [ ! -L "$1" ]; then
    blob="$(git hash-object --no-filters "$1" 2>/dev/null || true)"
    if [ -n "$blob" ] && [[ $'\n'"$3"$'\n' == *$'\n'"$blob $2"$'\n'* ]]; then
      echo update
      return 0
    fi
  fi
  echo foreign
}

harness_files_plan() {
  local agent="$1" repo="$2"
  local ws="${CLAUDE_LAB:-$HOME/.claude-lab}/$agent/.claude"
  local src="$repo/tg-plugin/plugin" dest="$ws/$HARNESS_PLUGIN_REL"
  local template="$repo/agent-architecture/agent-template"
  local history rel file sub linked=""
  [ -d "$dest" ] || return "$HARNESS_FILES_NO_PLUGIN"
  [ -d "$src" ] || return "$HARNESS_FILES_NO_SOURCE"
  history="$(_harness_history "$repo")"

  # Папка плагина, ведущая ссылкой на сам исходник, расходиться с ним не может.
  if [ "$(realpath "$dest")" != "$(realpath "$src")" ]; then
    while IFS= read -r rel; do
      # Ссылка на каталог вместо каталога: сообщаем о ней самой, а не о файлах за ней.
      if [[ -n "$linked" && "$rel" == "$linked"/* ]]; then continue; fi
      linked=""
      if [ -L "$dest/$rel" ] && [ -d "$dest/$rel" ]; then linked="$rel"; fi
      if [ -z "$linked" ] && [ -f "$dest/$rel" ] && cmp -s "$src/$rel" "$dest/$rel"; then
        continue
      fi
      if [ -e "$dest/$rel" ] || [ -L "$dest/$rel" ]; then
        printf '%s\t%s\n' "$(_harness_kind "$dest/$rel" "tg-plugin/plugin/$rel" "$history")" \
          "$HARNESS_PLUGIN_REL/$rel"
      else
        printf 'update\t%s\n' "$HARNESS_PLUGIN_REL/$rel"
      fi
    done < <({ _harness_tree "$src"; _harness_tree "$dest"; } | LC_ALL=C sort -u)
  fi

  # Скрипты и хуки: только те, что у агента уже есть.
  for sub in hooks scripts; do
    for file in "$template/$sub"/*; do
      rel="$sub/${file##*/}"
      [ -f "$file" ] || continue
      [ -e "$ws/$rel" ] || [ -L "$ws/$rel" ] || continue
      cmp -s "$file" "$ws/$rel" && continue
      printf '%s\t%s\n' \
        "$(_harness_kind "$ws/$rel" "agent-architecture/agent-template/$rel" "$history")" "$rel"
    done
  done
  return 0
}

# _harness_aside <ws> <aside> <путь> — сохранить копию файла или ссылки в <aside>.
_harness_aside() {
  local target="$2/$3" n=1
  while [ -e "$target" ] || [ -L "$target" ]; do
    target="$2/$3.$n"
    n=$((n + 1))
  done
  mkdir -p "$(dirname "$target")" && cp -a "$1/$3" "$target"
}

# harness_modules_missing <agent> <repo_root> <план> — 0, если каналу агента не на чем запускаться:
# своих node_modules нет, а обновление плагина их не принесёт.
harness_modules_missing() {
  local dest="${CLAUDE_LAB:-$HOME/.claude-lab}/$1/.claude/$HARNESS_PLUGIN_REL"
  [ ! -d "$dest/node_modules/" ] || return 1
  [ -z "$3" ] || [ ! -d "$2/tg-plugin/plugin/node_modules/" ]
}

harness_files_apply() {
  local agent="$1" repo="$2" aside="$3"
  local ws="${CLAUDE_LAB:-$HOME/.claude-lab}/$agent/.claude"
  local src="$repo/tg-plugin/plugin" dest="$ws/$HARNESS_PLUGIN_REL"
  local template="$repo/agent-architecture/agent-template"
  local plan kind rel tmp mode rc=0 provision=1
  plan="$(harness_files_plan "$agent" "$repo")" || rc=$?
  [ "$rc" -eq 0 ] || return "$rc"
  mkdir -p "$aside" && chmod "$HARNESS_ASIDE_MODE" "$aside" || return 1
  # Рабочие модули агента запоминаем: provision_plugin переставил бы ссылку на checkout, из
  # которого идёт перевод, или снял бы её вовсе, если там модулей нет.
  local modules="" link="$dest/node_modules"
  if [ -d "$link/" ]; then
    modules="$(readlink -f "$link")" || return 1
    if [ ! -L "$ws/labops-tg-plugin" ] && [ ! -L "$dest" ] && [ -L "$link" ]; then
      modules="$(readlink "$link")" || return 1
    fi
  fi

  # Ссылки вместо самого плагина снимаем: иначе правки ушли бы в чужой checkout.
  if [ -L "$ws/labops-tg-plugin" ]; then
    _harness_aside "$ws" "$aside" labops-tg-plugin || return 1
    rm -f "$ws/labops-tg-plugin" || return 1
  elif [ -L "$dest" ]; then
    if [ "$(realpath "$dest")" = "$(realpath "$src")" ]; then
      provision=0
    else
      _harness_aside "$ws" "$aside" "$HARNESS_PLUGIN_REL" || return 1
      rm -f "$dest" || return 1
    fi
  fi

  # Изменённые и лишние файлы плагина убираем в aside, свежие положит provision_plugin.
  while IFS=$'\t' read -r kind rel; do
    [[ "$rel" == "$HARNESS_PLUGIN_REL"/* ]] || continue
    # После снятия ссылки выше старых файлов на месте уже нет.
    [ -e "$ws/$rel" ] || [ -L "$ws/$rel" ] || continue
    _harness_aside "$ws" "$aside" "$rel" || return 1
    rm -f "$ws/$rel" || return 1
  done <<<"$plan"
  if [ "$provision" -eq 1 ]; then
    provision_plugin "$repo/tg-plugin" "$ws" >&2 || rc=$?
    # Собственный каталог модулей (не ссылку) provision_plugin не трогает.
    if [ -n "$modules" ] && { [ -L "$link" ] || [ ! -e "$link" ]; }; then
      ln -sfn "$modules" "$link" || return 1
    fi
    [ "$rc" -eq 0 ] || return 1
  fi

  while IFS=$'\t' read -r kind rel; do
    case "$rel" in hooks/*|scripts/*) ;; *) continue ;; esac
    mode="$(stat -L -c %a "$ws/$rel" 2>/dev/null || stat -c %a "$template/$rel")" || return 1
    _harness_aside "$ws" "$aside" "$rel" || return 1
    tmp="$ws/$rel.new.$$"
    install -m "$mode" "$template/$rel" "$tmp" && mv -f "$tmp" "$ws/$rel" \
      || { rm -f "$tmp"; return 1; }
  done <<<"$plan"

  plan="$(harness_files_plan "$agent" "$repo")" || return 1
  if [ -n "$plan" ]; then
    echo "[harness-files] $agent: после обновления остались расхождения:" >&2
    printf '%s\n' "$plan" >&2
    return 1
  fi
  return 0
}
