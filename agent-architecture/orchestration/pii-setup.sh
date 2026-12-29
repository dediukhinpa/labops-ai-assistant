#!/usr/bin/env bash
# pii-setup.sh — установка маскирования ПДн (сервис псевдонимизации + pii-proxy) для агентов роя.
# Сервис и media-masker - вендоренная библиотека labops-pii (vendor/labops-pii), профиль labops.
#
#   pii-setup.sh host            # один раз на хост: сервис псевдонимизации
#   pii-setup.sh allowed-words   # пересчитать исключения: имена агентов роя (host и agent
#                                # делают это сами; команда - для уже установленных роёв)
#   pii-setup.sh agent <agent>   # на каждого агента: свой pii-proxy + settings.json
#                                # (рой на Codex: прокси к бэкенду ChatGPT; адрес прокси
#                                #  попадает в config.toml при рендере воркспейса, поэтому
#                                #  для Codex этот шаг выполняется ДО него)
#   pii-setup.sh upstream <agent>  # после смены харнеса: только адрес бэкенда в env-файле
#                                # прокси (и рестарт работающего юнита). settings.json, порт,
#                                # код и исключения не трогает; SKIP_PII_PROXY не действует
#
# Зачем: агент должен ходить в модель ТОЛЬКО через локальный pii-proxy, иначе ПДн уходят
# провайдеру немаскированными (152-ФЗ). По умолчанию включено; отключение - SKIP_PII_PROXY=1
# (громкое предупреждение, ответственность на операторе). Идемпотентно.
#
# Развёртка - user-юниты systemd (без root, как на образцовом агенте developer). Они переживают
# перезагрузку только при linger (loginctl enable-linger); если не вышло - предупреждаем,
# а watchdog и start-agent.sh сами пытаются поднять прокси; не поднялся - агент работает
# напрямую с предупреждением оператору (решение владельца 23.11.2026, см. lib/pii.sh).
#
# Переменные (для тестов и нестандартных хостов):
#   PII_SRC_DIR       корень монорепо с pii-proxy/ и vendor/labops-pii/ (по умолчанию - рядом)
#   PII_RUNTIME_DIR   рабочая копия кода (по умолчанию ~/labops-pii-runtime)
#   PII_CONFIG_DIR    секреты сервиса (по умолчанию ~/.config/labops-pii)
#   PII_UNIT_DIR      каталог user-юнитов (по умолчанию ~/.config/systemd/user)
#   PII_SYSTEMCTL     команда systemctl (в тестах - заглушка)
#   PII_SKIP_BUILD=1  не ставить зависимости (bun install, pip) - для тестов
#   PII_HEALTH_WAIT_SEC       сколько секунд ждать /health (по умолчанию 20)
#   PII_TESSERACT_CMD         путь к tesseract (по умолчанию - из PATH)
#   PII_TESSDATA_PREFIX       каталог языковых данных Tesseract (хост без sudo)
#   PII_TESSERACT_LD_LIBRARY_PATH  LD_LIBRARY_PATH для распакованного без sudo Tesseract
set -euo pipefail

HERE="$(cd "$(dirname "$(realpath "$0")")" && pwd)"
# shellcheck source=lib/ui.sh
. "$HERE/lib/ui.sh"
# shellcheck source=lib/pii.sh
. "$HERE/lib/pii.sh"
# shellcheck source=lib/harness.sh
. "$HERE/lib/harness.sh"
# shellcheck source=lib/agents.sh
. "$HERE/lib/agents.sh"

SRC_DIR="${PII_SRC_DIR:-$(cd "$HERE/../.." && pwd)}"
RUNTIME_DIR="${PII_RUNTIME_DIR:-$HOME/labops-pii-runtime}"
CONFIG_DIR="${PII_CONFIG_DIR:-$HOME/.config/labops-pii}"
UNIT_DIR="${PII_UNIT_DIR:-$HOME/.config/systemd/user}"
SYSTEMCTL="${PII_SYSTEMCTL:-systemctl}"
# Сколько секунд ждём /health после запуска сервиса.
HEALTH_WAIT_SEC="${PII_HEALTH_WAIT_SEC:-20}"
# Сколько секунд ждём user-менеджер systemd после включения linger.
USER_MANAGER_WAIT_SEC="${PII_USER_MANAGER_WAIT_SEC:-30}"
# Пароль HTTP-токена: байт случайности для secrets.token_urlsafe (>= 32 по README сервиса).
TOKEN_BYTES=32
# Адрес и порт media-masker (OCR для фото и PDF); 8310 занят voice-transcriber.
MEDIA_MASKER_URL_DEFAULT="http://127.0.0.1:8320"
MEDIA_MASKER_PORT=8320
# Рабочая копия вендоренной библиотеки: labops_pii/ + общий venv сервиса и media-masker.
LIB_NAME="labops-pii"
LIB_DIR="$RUNTIME_DIR/$LIB_NAME"
# Список зависимостей и закреплённые версии лежат рядом с шаблонами юнитов в pii-proxy/deploy.
DEPLOY_DIR="$RUNTIME_DIR/pii-proxy/deploy"

warn_disabled() {
  warn "SKIP_PII_PROXY=1: маскирование ПДн ОТКЛЮЧЕНО - агент пойдёт в модель напрямую,"
  warn "персональные данные уйдут провайдеру модели без псевдонимизации (152-ФЗ)."
  warn "Включить: запускать без SKIP_PII_PROXY."
}

ucmd() {   # systemctl --user с рабочим XDG_RUNTIME_DIR (из sudo/su его может не быть)
  XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}" "$SYSTEMCTL" --user "$@"
}

find_bun() {
  local c
  for c in "$(command -v bun 2>/dev/null || true)" "$HOME/.local/bin/bun" "$HOME/.bun/bin/bun"; do
    if [ -n "$c" ] && [ -x "$c" ]; then printf '%s' "$c"; return 0; fi
  done
  return 1
}

find_python() {   # labops-pii требует Python >= 3.12
  local c
  for c in python3.12 python3.13 python3; do
    if command -v "$c" >/dev/null 2>&1 \
       && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' 2>/dev/null; then
      command -v "$c"; return 0
    fi
  done
  return 1
}

# Копия кода в стабильное место: юниты не должны исполнять код из рабочего checkout, где
# ветки переключают и деревья переносят.
sync_sources() {
  mkdir -p "$RUNTIME_DIR"
  # Агент создаётся из копии роя без pii-*: код уже лежит в рабочей копии после шага host.
  if [ -d "$SRC_DIR/pii-proxy" ] || [ ! -d "$RUNTIME_DIR/pii-proxy/deploy" ]; then
    [ -d "$SRC_DIR/pii-proxy" ] || die "нет $SRC_DIR/pii-proxy - установка идёт не из монорепо?"
    mkdir -p "$RUNTIME_DIR/pii-proxy"
    # src/ заменяем целиком: модули, переехавшие в библиотеку или удалённые в репо, иначе
    # остаются в рабочей копии мёртвым дублем (node_modules и state лежат вне src/)
    rm -rf "$RUNTIME_DIR/pii-proxy/src"
    (cd "$SRC_DIR/pii-proxy" && tar --exclude=node_modules --exclude=.venv --exclude=__pycache__ \
        --exclude=data -cf - .) | (cd "$RUNTIME_DIR/pii-proxy" && tar -xf -)
  fi
  local vendor="$SRC_DIR/vendor/$LIB_NAME"
  sync_ts_lib "$vendor"
  if [ ! -d "$vendor/labops_pii" ] && [ -d "$LIB_DIR/labops_pii" ]; then return 0; fi
  [ -d "$vendor/labops_pii" ] || die "нет $vendor/labops_pii - вендоренная библиотека не найдена"
  mkdir -p "$LIB_DIR"
  # Пакет заменяем целиком (без tar поверх): файлы, пропавшие в новом теге, не должны остаться.
  rm -rf "$LIB_DIR/labops_pii"
  # ts/ уже лежит в $RUNTIME_DIR/vendor (sync_ts_lib): в копию Python-части он не нужен
  (cd "$vendor" && tar --exclude=__pycache__ --exclude=./ts -cf - .) \
    | (cd "$LIB_DIR" && tar -xf -)
}

# TS-часть библиотеки (@labops/pii) в раскладку, которую ждёт pii-proxy: tsconfig.json прокси
# ссылается на ../vendor/labops-pii/ts/src, то есть на $RUNTIME_DIR/vendor/labops-pii/ts.
# Пакет заменяем целиком; node_modules (zod) там не вендорится, его ставит install_ts_deps.
sync_ts_lib() {
  local vendor="$1" dest="$RUNTIME_DIR/vendor/$LIB_NAME/ts"
  if [ ! -d "$vendor/ts/src" ]; then
    # Агент создаётся из копии без исходников: ts уже лежит в рабочей копии после шага host
    [ -d "$dest/src" ] || die "нет $vendor/ts/src - вендоренная TS-часть labops-pii не найдена"
    return 0
  fi
  rm -rf "$dest"
  mkdir -p "$dest"
  (cd "$vendor/ts" && tar --exclude=node_modules -cf - .) | (cd "$dest" && tar -xf -)
  TS_LIB_FRESH=1
}

# zod для вендоренной TS-части: рядом с её файлами, иначе импорт 'zod' не находится (resolve идёт
# от реального пути файла, а не от pii-proxy). Версия закреплена вендоренным bun.lock.
install_ts_deps() {
  local dest="$RUNTIME_DIR/vendor/$LIB_NAME/ts"
  [ "${PII_SKIP_BUILD:-0}" = "1" ] && return 0
  if [ "${TS_LIB_FRESH:-0}" = "1" ] || [ ! -d "$dest/node_modules" ]; then
    (cd "$dest" && "$(find_bun)" install --production --frozen-lockfile) \
      || die "bun install для вендоренной TS-части labops-pii не удался (нужен bun в PATH)"
  fi
}

# Зависимости библиотеки в общий venv (код подключает PYTHONPATH юнита, pip-пакета нет).
install_lib_deps() {
  local py
  [ "${PII_SKIP_BUILD:-0}" = "1" ] && return 0
  py="$(find_python)" || die "нужен Python >= 3.12 для labops-pii (apt install python3.12-venv)"
  if [ ! -x "$LIB_DIR/.venv/bin/python" ]; then
    step "venv и зависимости labops-pii (несколько минут: natasha, pymorphy3, opencv)"
    "$py" -m venv "$LIB_DIR/.venv"
  fi
  "$LIB_DIR/.venv/bin/pip" install -q -r "$DEPLOY_DIR/labops-pii.requirements.txt" \
    -c "$DEPLOY_DIR/labops-pii.constraints.txt"
}

# Добавляет KEY=VALUE в env-файл, если ключа ещё нет (оператор мог задать своё значение).
# Так обновляются env-файлы, созданные до перехода на labops-pii: прежние имена переменных
# библиотека читает как есть, нужно лишь дописать новые настройки.
ensure_env_key() {   # <env-file> <KEY> <VALUE>
  if ! grep -q "^$2=" "$1"; then
    echo "$2=$3" >> "$1"
    ok "env сервиса: добавлено $2=$3"
  fi
}

render_unit() {   # <template> <dest> - подстановка путей
  local tpl="$1" dst="$2" bun_bin="${3:-}"
  mkdir -p "$(dirname "$dst")"
  sed -e "s|__INSTALL_DIR__|${INSTALL_DIR_FOR_UNIT}|g" \
      -e "s|__ENV_FILE__|${ENV_FILE_FOR_UNIT:-}|g" \
      -e "s|__AGENT_HOME__|$(pii_lab)|g" -e "s|__BUN_BIN__|$bun_bin|g" "$tpl" > "$dst"
}

ensure_linger() {
  command -v loginctl >/dev/null 2>&1 || return 0
  if loginctl show-user "$(id -un)" -p Linger 2>/dev/null | grep -q 'Linger=yes'; then return 0; fi
  loginctl enable-linger "$(id -un)" 2>/dev/null \
    || warn "linger не включён: сервисы маскирования не поднимутся после перезагрузки. Выполните: sudo loginctl enable-linger $(id -un)"
}

# require_user_manager — без user-менеджера systemd юниты маскирования не поставить.
# Пользователь агентов, созданный установщиком от root, не входил ни по SSH, ни через su -l:
# user-менеджера у него нет, и `systemctl --user daemon-reload` под set -e обрывал скрипт
# голым «Failed to connect to bus» — установка на Codex (без маскирования не ставится)
# останавливалась на шаге 5b. Linger ему включает install.sh от root; здесь — проверка до
# минут установки зависимостей, попытка включить linger самому (с polkit это можно) и
# понятная подсказка вместо ошибки D-Bus.
user_manager_up() { ucmd show-environment >/dev/null 2>&1; }
require_user_manager() {
  local i
  user_manager_up && return 0
  ensure_linger
  for i in $(seq 1 "$USER_MANAGER_WAIT_SEC"); do
    user_manager_up && return 0
    sleep 1
  done
  die "у $(id -un) нет user-менеджера systemd (systemctl --user не отвечает) —
    сервисы маскирования не запустить. Выполните от root: loginctl enable-linger $(id -un)
    и повторите установку."
}

wait_health() {   # <url> <name>
  local i
  [ "${PII_SKIP_BUILD:-0}" = "1" ] && return 0
  for i in $(seq 1 "$HEALTH_WAIT_SEC"); do
    if pii_proxy_healthy "$1"; then ok "$2: /health отвечает"; return 0; fi
    sleep 1
  done
  warn "$2: /health не ответил за ${HEALTH_WAIT_SEC}с: systemctl --user status ${3:-$2}"
  return 1
}

# sync_allowed_words [<агент>...] — имена агентов роя в исключения маскирования.
# Имя агента («Rodriguez», «Родригес») детектор принимает за ФИО, и модель видит токен вместо
# имени: переспрашивает оператора, кто это, или подставляет в ответ не тот токен (рой Дианы,
# 24.11.2026). Слова собирает lib/pii_allowed_words.py: agent-id, имя из заголовка CLAUDE.md
# и варианты кириллицей; ручные слова оператора в PII_ALLOWED_WORDS сохраняются.
# Аргументы - агенты, которых ещё нет в ростере (Codex: прокси ставится до воркспейса).
# Сервис читает список при старте, поэтому при изменении перезапускаем его, если он запущен.
# Таблицы замен у сервиса в памяти: прокси видят новый boot_id и маскируют историю заново.
sync_allowed_words() {
  local env_file="$CONFIG_DIR/pseudonymizer.env" args=() id heading md state
  [ -f "$env_file" ] || return 0
  local lab
  lab="$(pii_lab)"   # до local CLAUDE_LAB: объявление скрыло бы переданное значение
  # shellcheck disable=SC2034  # CLAUDE_LAB читает list_agents из lib/agents.sh
  local CLAUDE_LAB="$lab"
  while IFS= read -r id; do
    [ -n "$id" ] || continue
    md="$CLAUDE_LAB/$id/.claude/CLAUDE.md"
    heading=""
    [ -f "$md" ] && heading="$(grep -m1 '^# ' "$md" 2>/dev/null || true)"
    args+=("$id=$heading")
  done < <({ list_agents; printf '%s\n' "$@"; } | awk 'NF && !seen[$0]++')
  [ "${#args[@]}" -gt 0 ] || return 0
  state="$(python3 "$HERE/lib/pii_allowed_words.py" sync "$env_file" "${args[@]}")" || {
    warn "не обновил исключения маскирования (имена агентов) - сервис работает со старым списком"
    return 0
  }
  [ "$state" = "changed" ] || return 0
  ok "имена агентов в исключениях маскирования: $env_file"
  if ucmd is-active --quiet labops-pseudonymizer.service 2>/dev/null; then
    ucmd restart labops-pseudonymizer.service \
      || warn "не перезапустил labops-pseudonymizer - новые исключения заработают после рестарта"
    wait_health "$PII_PSEUDONYMIZER_URL_DEFAULT" "pseudonymizer" "labops-pseudonymizer" || true
  fi
}

cmd_host() {
  if ! pii_enabled; then warn_disabled; return 0; fi
  say "Сервис псевдонимизации (один на хост)"
  require_user_manager
  sync_sources
  local token_file env_file
  token_file="$CONFIG_DIR/pseudonymizer.token"
  env_file="$CONFIG_DIR/pseudonymizer.env"
  mkdir -p "$CONFIG_DIR"; chmod 700 "$CONFIG_DIR"
  install_lib_deps
  if [ ! -s "$token_file" ]; then
    # Токен общий для сервиса и всех прокси хоста; в argv не попадает.
    umask 077
    python3 -c "import secrets; print(secrets.token_urlsafe($TOKEN_BYTES))" > "$token_file"
    ok "создан токен сервиса: $token_file (600)"
  fi
  chmod 600 "$token_file"
  if [ ! -s "$env_file" ]; then
    umask 077
    {
      echo "PSEUDONYMIZER_API_TOKEN=$(tr -d '\n' < "$token_file")"
      echo "PSEUDONYMIZER_STORE=memory"
      echo "PSEUDONYMIZER_RETENTION_HOURS=24"
      echo "PSEUDONYMIZER_MASK_LEGAL_ENTITY=true"
      # Адреса маскируются по решению владельца (этап Г плана 152-ФЗ): профиль labops их не включает
      echo "PSEUDONYMIZER_ADDRESS_MASK=true"
      echo "PSEUDONYMIZER_HOST=127.0.0.1"
      echo "PSEUDONYMIZER_PORT=$PII_PSEUDONYMIZER_PORT"
    } > "$env_file"
  fi
  chmod 600 "$env_file"
  ensure_env_key "$env_file" PSEUDONYMIZER_ADDRESS_MASK true
  sync_allowed_words
  INSTALL_DIR_FOR_UNIT="$LIB_DIR" ENV_FILE_FOR_UNIT="$env_file" \
    render_unit "$DEPLOY_DIR/pseudonymizer.user.service.template" \
      "$UNIT_DIR/labops-pseudonymizer.service"
  ucmd daemon-reload
  ucmd enable --now labops-pseudonymizer.service \
    || warn "не удалось запустить labops-pseudonymizer (нет systemctl --user?)"
  ensure_linger
  wait_health "$PII_PSEUDONYMIZER_URL_DEFAULT" "pseudonymizer" "labops-pseudonymizer" || true
  install_media_masker
}

# Есть ли рабочий Tesseract с языками rus и eng (иначе media-masker не стартует).
tesseract_ready() {
  local cmd="${PII_TESSERACT_CMD:-tesseract}" langs
  command -v "$cmd" >/dev/null 2>&1 || [ -x "$cmd" ] || return 1
  langs="$(TESSDATA_PREFIX="${PII_TESSDATA_PREFIX:-${TESSDATA_PREFIX:-}}" \
    LD_LIBRARY_PATH="${PII_TESSERACT_LD_LIBRARY_PATH:-${LD_LIBRARY_PATH:-}}" \
    "$cmd" --list-langs 2>&1)" || return 1
  grep -qx 'rus' <<< "$langs" && grep -qx 'eng' <<< "$langs"
}

warn_no_tesseract() {
  warn "Tesseract (rus+eng) не найден: media-masker НЕ установлен."
  warn "Фото и PDF не будут маскироваться: прокси агентов получит PII_PROXY_IMAGE_POLICY=strip"
  warn "(вложения заменяются пометкой и модели не передаются)."
  warn "Установить: sudo apt-get install tesseract-ocr tesseract-ocr-rus tesseract-ocr-eng"
  warn "tesseract-ocr-osd, затем повторить: pii-setup.sh host (см. pii-proxy/docs/media-masker.md)."
}

# media-masker: OCR-маскирование вложений. Нет Tesseract - предупреждаем и идём дальше
# (политика агентов станет strip), чтобы установка псевдонимизации не ломалась целиком.
install_media_masker() {
  local token_file env_file
  token_file="$CONFIG_DIR/media-masker.token"
  env_file="$CONFIG_DIR/media-masker.env"
  if ! tesseract_ready; then warn_no_tesseract; return 0; fi
  say "media-masker (OCR фото и PDF, один на хост)"
  if [ ! -s "$token_file" ]; then
    umask 077
    python3 -c "import secrets; print(secrets.token_urlsafe($TOKEN_BYTES))" > "$token_file"
    ok "создан токен media-masker: $token_file (600)"
  fi
  chmod 600 "$token_file"
  umask 077
  {
    echo "MEDIA_MASKER_API_TOKEN=$(tr -d '\n' < "$token_file")"
    echo "MEDIA_MASKER_HOST=127.0.0.1"
    echo "MEDIA_MASKER_PORT=$MEDIA_MASKER_PORT"
    echo "MEDIA_MASKER_MASK_LEGAL_ENTITY=true"
    # Адреса закрашиваются и на картинках, как в тексте (флаг читается с labops-pii 0.3.0)
    echo "MEDIA_MASKER_ADDRESS_MASK=true"
    [ -z "${PII_TESSERACT_CMD:-}" ] || echo "MEDIA_MASKER_TESSERACT_CMD=$PII_TESSERACT_CMD"
    [ -z "${PII_TESSDATA_PREFIX:-}" ] || echo "TESSDATA_PREFIX=$PII_TESSDATA_PREFIX"
    [ -z "${PII_TESSERACT_LD_LIBRARY_PATH:-}" ] \
      || echo "LD_LIBRARY_PATH=$PII_TESSERACT_LD_LIBRARY_PATH"
  } > "$env_file"
  chmod 600 "$env_file"
  INSTALL_DIR_FOR_UNIT="$LIB_DIR" ENV_FILE_FOR_UNIT="$env_file" \
    render_unit "$DEPLOY_DIR/media-masker.user.service.template" \
      "$UNIT_DIR/labops-media-masker.service"
  ucmd daemon-reload
  ucmd enable --now labops-media-masker.service \
    || warn "не удалось запустить labops-media-masker (нет systemctl --user?)"
  wait_health "$MEDIA_MASKER_URL_DEFAULT" "media-masker" "labops-media-masker" || true
}

# Идемпотентная правка settings.json агента: ANTHROPIC_BASE_URL и второй SessionEnd-хук.
patch_settings() {   # <settings.json> <url> <agent>
  local hook_cmd
  hook_cmd="AGENT_ID=$3 PSEUDONYMIZER_URL=$PII_PSEUDONYMIZER_URL_DEFAULT"
  hook_cmd+=" PSEUDONYMIZER_TOKEN_FILE=$CONFIG_DIR/pseudonymizer.token"
  hook_cmd+=" bash $RUNTIME_DIR/pii-proxy/hooks/session-end.sh"
  python3 - "$1" "$2" "$hook_cmd" <<'PY'
import json, os, sys
path, url, hook_cmd = sys.argv[1:4]
d = json.load(open(path))
d.setdefault("env", {})["ANTHROPIC_BASE_URL"] = url
# Хук SessionEnd удаляет тред сессии в сервисе: без него таблица замен живёт до срока хранения.
groups = d.setdefault("hooks", {}).setdefault("SessionEnd", [{"matcher": "*", "hooks": []}])
entries = [h for g in groups for h in g.get("hooks", [])]
if not any("pii-proxy/hooks/session-end.sh" in h.get("command", "") for h in entries):
    groups[0].setdefault("hooks", []).append(
        {"type": "command", "timeout": 8, "command": hook_cmd})
tmp = path + ".tmp"
with open(tmp, "w") as f:
    json.dump(d, f, indent=2, ensure_ascii=False)
    f.write("\n")
os.replace(tmp, path)
PY
}

# Строки env прокси про вложения. Есть токен media-masker - mask, иначе strip: прокси с
# политикой mask без токена не стартует, а passthrough пустил бы ПДн с картинок к модели.
media_env_lines() {
  local token_file="$CONFIG_DIR/media-masker.token"
  if [ -s "$token_file" ]; then
    echo "PII_PROXY_IMAGE_POLICY=mask"
    echo "MEDIA_MASKER_URL=$MEDIA_MASKER_URL_DEFAULT"
    echo "MEDIA_MASKER_API_TOKEN=$(tr -d '\n' < "$token_file")"
  else
    echo "PII_PROXY_IMAGE_POLICY=strip"
  fi
}

# Старый env-файл (политика passthrough/strip, нет токена маскера): если media-masker уже
# установлен - переводим на mask; иначе оставляем и предупреждаем про strip.
upgrade_media_policy() {   # <env-file>
  local f="$1" token_file="$CONFIG_DIR/media-masker.token"
  if grep -qs '^MEDIA_MASKER_API_TOKEN=.' "$f"; then return 0; fi
  if [ -s "$token_file" ]; then
    sed -i '/^PII_PROXY_IMAGE_POLICY=/d' "$f"
    media_env_lines >> "$f"
    ok "env прокси: вложения теперь через media-masker (mask)"
  else
    warn "media-masker не установлен: вложения в $f не маскируются (политика: $(sed -n 's/^PII_PROXY_IMAGE_POLICY=//p' "$f"))"
  fi
}

# Адреса бэкендов моделей по харнесам.
UPSTREAM_CLAUDE="https://api.anthropic.com"
UPSTREAM_CODEX="https://chatgpt.com"

# align_upstream <env-file> <upstream> — env-файл прокси пережил перевод роя на другой харнес:
# адрес бэкенда в нём от прежнего, и каждый ход модели падал бы. Меняем только между двумя
# штатными адресами; свой адрес оператора не трогаем. 0 — адрес изменён, нужен рестарт прокси.
align_upstream() {
  local cur
  cur="$(sed -n 's/^PII_PROXY_UPSTREAM=//p' "$1" | tail -n 1)"
  [ "$cur" != "$2" ] || return 1
  case "$cur" in
    "$UPSTREAM_CLAUDE"|"$UPSTREAM_CODEX") ;;
    *) warn "env прокси: нестандартный PII_PROXY_UPSTREAM=$cur — оставляю (ожидался $2)"; return 1 ;;
  esac
  sed -i "s|^PII_PROXY_UPSTREAM=.*|PII_PROXY_UPSTREAM=$2|" "$1"
  ok "env прокси: upstream $cur → $2"
}

warn_no_tesseract_agent() {
  warn "агент $1: media-masker не подключён, фото и PDF модели не передаются (strip)."
  warn "Поставьте Tesseract и выполните pii-setup.sh host, затем повторите agent $1."
}

cmd_agent() {
  local agent="${1:?использование: pii-setup.sh agent <agent-id>}" env_file port token_file ws settings
  local harness upstream restart=0
  if ! pii_enabled; then warn_disabled; return 0; fi
  [[ "$agent" =~ ^[a-z0-9][a-z0-9-]{0,30}$ ]] || die "недопустимое имя агента: $agent"
  harness="$(harness_current "$agent")" || die "не прочитать харнес агента"
  ws="$(pii_lab)/$agent/.claude"
  settings="$ws/settings.json"
  if [ "$harness" = "codex" ]; then
    # Codex при входе через ChatGPT ходит на chatgpt.com/backend-api/codex/responses; прокси
    # передаёт путь как есть. settings.json у Codex нет: адрес прокси — model_provider в
    # config.toml, его вписывает рендер воркспейса (PII_PROXY_URL).
    upstream="$UPSTREAM_CODEX"
  else
    upstream="$UPSTREAM_CLAUDE"
    [ -f "$settings" ] || die "нет $settings - сначала создайте воркспейс агента"
  fi
  token_file="$CONFIG_DIR/pseudonymizer.token"
  [ -s "$token_file" ] || die "нет токена сервиса ($token_file) - сначала: pii-setup.sh host"
  say "pii-proxy агента $agent"
  require_user_manager
  env_file="$(pii_proxy_env_file "$agent")"
  mkdir -p "$ws/secrets" "$ws/state"; chmod 700 "$ws/secrets" 2>/dev/null || true
  if [ -s "$env_file" ]; then
    note "env-файл прокси уже есть - оставляю: $env_file"
    upgrade_media_policy "$env_file"
    if align_upstream "$env_file" "$upstream"; then restart=1; fi
  else
    port="$(pii_pick_port "$agent")" || die "нет свободного порта в диапазоне ${PII_PROXY_BASE_PORT}+"
    umask 077
    {
      echo "PII_PROXY_PORT=$port"
      echo "PII_PROXY_HOST=127.0.0.1"
      echo "PII_PROXY_UPSTREAM=$upstream"
      echo "PII_PROXY_AGENT_ID=$agent"
      echo "PII_PROXY_ALERT_FILE=$(pii_stuck_file "$agent")"
      echo "PSEUDONYMIZER_URL=$PII_PSEUDONYMIZER_URL_DEFAULT"
      echo "PSEUDONYMIZER_API_TOKEN=$(tr -d '\n' < "$token_file")"
      echo "PSEUDONYMIZER_TIMEOUT_MS=10000"
      media_env_lines
    } > "$env_file"
    ok "env прокси: $env_file (порт $port, 600)"
  fi
  chmod 600 "$env_file"
  if grep -qsx 'PII_PROXY_IMAGE_POLICY=strip' "$env_file"; then
    warn_no_tesseract_agent "$agent"
  fi
  port="$(pii_proxy_port "$agent")"
  sync_sources
  install_ts_deps
  if [ "${PII_SKIP_BUILD:-0}" != "1" ] && [ ! -d "$RUNTIME_DIR/pii-proxy/node_modules" ]; then
    (cd "$RUNTIME_DIR/pii-proxy" && "$(find_bun)" install --frozen-lockfile) \
      || die "bun install для pii-proxy не удался (нужен bun в PATH)"
  fi
  INSTALL_DIR_FOR_UNIT="$RUNTIME_DIR/pii-proxy" ENV_FILE_FOR_UNIT="" \
    render_unit "$RUNTIME_DIR/pii-proxy/deploy/pii-proxy@.user.service.template" \
      "$UNIT_DIR/labops-pii-proxy@.service" "$(find_bun || echo bun)"
  ucmd daemon-reload
  ucmd enable --now "labops-pii-proxy@$agent.service" \
    || warn "не удалось запустить labops-pii-proxy@$agent (watchdog попробует сам)"
  # enable --now не трогает уже работающий юнит: без рестарта он держал бы прежний адрес.
  if [ "$restart" = "1" ]; then
    ucmd restart "labops-pii-proxy@$agent.service" \
      || warn "не перезапустил labops-pii-proxy@$agent — прокси держит прежний адрес бэкенда"
  fi
  if [ "$harness" = "codex" ]; then
    # Хука SessionEnd для сервиса нет: таблицу замен нити чистит срок хранения сервиса.
    ok "pii-proxy агента: http://127.0.0.1:$port → $upstream (адрес войдёт в config.toml)"
  else
    # ANTHROPIC_BASE_URL пишем в settings.json ПОСЛЕ создания юнита: если установка оборвётся
    # раньше, агент не окажется настроенным на несуществующий прокси.
    patch_settings "$settings" "http://127.0.0.1:$port" "$agent"
    ok "settings.json: ANTHROPIC_BASE_URL=http://127.0.0.1:$port, хук SessionEnd"
  fi
  wait_health "http://127.0.0.1:$port" "pii-proxy $agent" "labops-pii-proxy@$agent" || true
  sync_allowed_words "$agent"
}

# cmd_upstream <agent> — прокси, уже настроенный у агента, направить на бэкенд его харнеса.
# Нужен при переводе и откате: полный `agent` правит settings.json, а прокси в нём у агента может
# быть выключен намеренно. SKIP_PII_PROXY не проверяем: env-файл с чужим адресом всё равно
# сломал бы каждый ход, идущий через этот прокси.
cmd_upstream() {
  local agent="${1:?использование: pii-setup.sh upstream <agent-id>}" env_file harness upstream unit
  [[ "$agent" =~ ^[a-z0-9][a-z0-9-]{0,30}$ ]] || die "недопустимое имя агента: $agent"
  env_file="$(pii_proxy_env_file "$agent")"
  [ -s "$env_file" ] || return 0
  harness="$(harness_current "$agent")" || die "не прочитать харнес агента"
  if [ "$harness" = "codex" ]; then
    upstream="$UPSTREAM_CODEX"
  else
    upstream="$UPSTREAM_CLAUDE"
  fi
  align_upstream "$env_file" "$upstream" || return 0
  unit="labops-pii-proxy@$agent.service"
  # Остановленный юнит не поднимаем: новый адрес он прочтёт при следующем запуске.
  ucmd is-active --quiet "$unit" 2>/dev/null || return 0
  ucmd restart "$unit" \
    || die "не перезапустил labops-pii-proxy@$agent — прокси держит прежний адрес бэкенда"
  wait_health "http://127.0.0.1:$(pii_proxy_port "$agent")" "pii-proxy $agent" \
    "labops-pii-proxy@$agent" || true
}

case "${1:-}" in
  host)  cmd_host ;;
  agent) shift; cmd_agent "${1:-}" ;;
  upstream) shift; cmd_upstream "${1:-}" ;;
  allowed-words) if pii_enabled; then sync_allowed_words; fi ;;
  *) echo "использование: pii-setup.sh host | agent <agent-id> | upstream <agent-id> | allowed-words" >&2; exit 2 ;;
esac
