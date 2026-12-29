#!/usr/bin/env bash
# switch-harness.sh <claude|codex> — перевод ВСЕГО роя на другой харнес одной командой.
#
# Харнес (claude | codex) один на весь рой и хранится в shared/swarm.env. Установщик менять
# его у существующего роя отказывается — это «отдельная процедура». Вот она:
#   1) проверки до любых изменений: группы, защитные хуки, личность, копия плагина и скриптов;
#   2) доустановка рантайма целевого харнеса, если его нет;
#   3) вход в целевую подписку, ВСТРОЕННЫЙ в команду (codex: codex login --device-auth;
#      claude: интерактивный /login) — пропускается, если уже залогинено;
#   4) для codex — общий сервис маскирования (прокси агентов — после шага 7);
#   5) остановка агентов (отключённых оператором не трогаем);
#   6) архив папок остановленных агентов: в нём вся их память, из него делается откат;
#   7) переключение swarm.env, прокси агентов, конвертация файлов. Перевод на codex запоминает,
#      что создал и изменил (lib/harness_switch_state.py), возврат убирает ровно это;
#   8) подъём агентов (SIGHUP watchdog, без sudo) и проверка, что они действительно работают.
# Сбой или прерывание после шага 5 — автоматический откат и проверка, что агент снова работает.
#
# Запускать ОТ ПОЛЬЗОВАТЕЛЯ АГЕНТОВ (у него лаборатория и swarm.env), не от root.
#
# Использование:
#   bash switch-harness.sh codex            # перевести рой на Codex (ChatGPT)
#   bash switch-harness.sh claude           # перевести рой на Claude Code
#   bash switch-harness.sh codex --dry-run  # показать план, ничего не меняя
#   bash switch-harness.sh codex --agent <id>  # перевести только одного агента; остальные
#                            не останавливаются, в swarm.env пишется HARNESS_AGENT_<ID>
#   --keep-codex-identity    взять готовый AGENTS.src.md, а не собирать его из CLAUDE.md
#   --refresh-files          перезаписать плагин и скрипты агента, даже если в них свои правки
#                            (прежние файлы останутся в бэкапе)
#   --trust-hook             ВЛАДЕЛЕЦ подтверждает защитный хук агента (CODEX_REQUIRED_HOOK)
#   --recover                прошлый перевод оборвался (kill -9, перезагрузка): вернуть агентов
#
# Переменные:
#   PRIMARY_MODEL=<модель>   модель для всех агентов после перехода (умолчание — дефолт
#                            целевого харнеса: sonnet для claude, gpt-6.2-sol для codex)
#   SKIP_LOGIN=1             не выполнять встроенный вход (если подписка уже готова)
#   SKIP_RUNTIME_INSTALL=1   не доустанавливать рантайм (если бинарь целевого харнеса уже есть)
#   SKIP_PII_PROXY=1         не поднимать pii-proxy (codex) — только если он уже настроен
#   SWITCH_READY_WAIT=<с>    сколько ждать готовности агента (180)
#   SWITCH_STABLE_SEC=<с>    сколько готовый агент должен продержаться (10)
#   CLAUDE_LAB=<путь>        нестандартная лаборатория (по умолчанию ~/.claude-lab)

set -euo pipefail
# Минимальный PATH systemd не включает ~/.local/bin, где живут нативные claude/codex.
export PATH="$HOME/.local/bin:$PATH"

HERE="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=lib/agents.sh
source "$HERE/lib/agents.sh"
# shellcheck source=lib/harness.sh
source "$HERE/lib/harness.sh"
# shellcheck source=lib/codex-watch.sh
source "$HERE/lib/codex-watch.sh"
# shellcheck source=lib/codex-install.sh
source "$HERE/lib/codex-install.sh"
# shellcheck source=lib/pii.sh
source "$HERE/lib/pii.sh"
# shellcheck source=lib/harness-convert.sh
source "$HERE/lib/harness-convert.sh"
# shellcheck source=lib/harness-preflight.sh
source "$HERE/lib/harness-preflight.sh"
# shellcheck source=lib/harness-files.sh
source "$HERE/lib/harness-files.sh"
# shellcheck source=lib/harness-ready.sh
source "$HERE/lib/harness-ready.sh"

REPO_ROOT="$(cd "$HERE/../.." && pwd)"
# Старт claude после обновления CLI занимает до 90 с (start-agent.sh), плюс запас.
READY_WAIT_SEC="${SWITCH_READY_WAIT:-180}"
STABLE_SEC="${SWITCH_STABLE_SEC:-10}"
# Запас места сверх двойного размера папок (архив и распаковка при откате), КБ.
DISK_RESERVE_KB=204800

# `|| true`: терминал мог закрыться посреди перевода, и ошибка записи не должна его менять.
log()  { printf '[switch-harness] %s\n' "$*" || true; }
step() { printf '\n[switch-harness] == %s ==\n' "$*" || true; }
warn() { printf '[switch-harness] ВНИМАНИЕ: %s\n' "$*" >&2 || true; }
die()  { printf '[switch-harness] ОШИБКА: %s\n' "$*" >&2; exit 1; }

# ── Аргументы ─────────────────────────────────────────────────────
TARGET=""
DRY_RUN=0
ONLY_AGENT=""
KEEP_IDENTITY=0
REFRESH_FILES=0
TRUST_HOOK=0
RECOVER=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    claude|codex) TARGET="$1" ;;
    --dry-run)    DRY_RUN=1 ;;
    --agent)      ONLY_AGENT="${2:-}"; [ -n "$ONLY_AGENT" ] || die "--agent: не указан id агента"; shift ;;
    --keep-codex-identity) KEEP_IDENTITY=1 ;;
    --refresh-files) REFRESH_FILES=1 ;;
    --trust-hook) TRUST_HOOK=1 ;;
    --recover)    RECOVER=1 ;;
    -h|--help)    sed -n '2,/^set -euo/{/^#/p}' "$0"; exit 0 ;;
    *)            die "неизвестный аргумент: $1 (ожидается: claude|codex [--agent <id>] [--dry-run])" ;;
  esac
  shift
done
if [ "$RECOVER" = "1" ]; then
  # Кого и куда возвращать, записано в отметке; молча пропущенный аргумент ввёл бы в заблуждение.
  [ -z "$TARGET$ONLY_AGENT" ] || die "--recover запускается без харнеса и без --agent"
else
  [ -n "$TARGET" ] || die "не указан целевой харнес: claude или codex"
  harness_is_known "$TARGET" || die "неизвестный харнес '$TARGET' (ожидается: $HARNESS_KNOWN)"
fi

if [ "$(id -u)" -eq 0 ]; then
  die "запусти от пользователя агентов, не от root (swarm.env лежит в его лаборатории)."
fi

LAB="${CLAUDE_LAB:-$HOME/.claude-lab}"
# ── Отметка «перевод идёт» ────────────────────────────────────────
# kill -9, нехватка памяти и перезагрузка ловушками не ловятся: swarm.env уже новый, а файлы агента
# нет. По отметке следующий запуск это видит, а --recover возвращает агентов из архива.
MARKER="$LAB/shared/harness-switch.running"
mark_running() {
  local tmp="$MARKER.$$"
  mkdir -p "$LAB/shared"
  ( umask 077; declare -p AGENTS RUNNING PROXY_BEFORE BACKUP_DIR CURRENT TARGET ONLY_AGENT \
      | sed 's/^declare /declare -g /' > "$tmp" ) \
    && mv -f "$tmp" "$MARKER"
}
# Замок на всё время работы: два перевода или восстановления сразу затёрли бы друг друга. Снимается
# сам, когда процесс умирает. Просмотр плана файлов не создаёт и замок лишь проверяет.
LOCK="$LAB/shared/harness-switch.lock"
if [ "$DRY_RUN" = "1" ]; then
  if [ -f "$LOCK" ]; then exec {LOCK_FD}< "$LOCK"; else LOCK_FD=""; fi
else
  mkdir -p "$LAB/shared"
  exec {LOCK_FD}>> "$LOCK"
fi
[ -z "$LOCK_FD" ] || flock -n "$LOCK_FD" || die "другой перевод или восстановление уже идёт."
[ "$DRY_RUN" = "0" ] || [ -z "$LOCK_FD" ] || exec {LOCK_FD}<&-
if [ -f "$MARKER" ]; then
  [ "$RECOVER" = "1" ] || die "прошлый перевод оборвался на полпути. Вернуть агентов из архива:
    bash $HERE/switch-harness.sh --recover
  Если они работают как надо и возвращать нечего, удалите отметку: $MARKER"
elif [ "$RECOVER" = "1" ]; then
  log "оборванного перевода нет — восстанавливать нечего."
  exit 0
fi

# ── Предполётная проверка ─────────────────────────────────────────
# detect_state — кого и откуда переводим.
detect_state() {
  CURRENT="$(harness_current "$ONLY_AGENT")" || die "не удалось прочитать текущий харнес из swarm.env"
  MODEL="${PRIMARY_MODEL:-$(harness_default_model "$TARGET")}"

  mapfile -t AGENTS < <(list_agents)
  if [ "${#AGENTS[@]}" -eq 0 ]; then
    die "в лаборатории $LAB нет агентов — переключать нечего (для нового роя просто поставь его на нужном харнесе)."
  fi
  if [ -n "$ONLY_AGENT" ]; then
    printf '%s\n' "${AGENTS[@]}" | grep -qxF -- "$ONLY_AGENT" \
      || die "агента '$ONLY_AGENT' нет в лаборатории $LAB (есть: ${AGENTS[*]})"
    AGENTS=("$ONLY_AGENT")
    SCOPE="агент $ONLY_AGENT"
  else
    # Собственный харнес агента сильнее харнеса роя: перевод роя его бы не коснулся, а конфиги
    # агента были бы уже сконвертированы. Поэтому сначала агента возвращают к харнесу роя.
    OVERRIDES="$(harness_agent_overrides)"
    [ -z "$OVERRIDES" ] \
      || die "у агентов свой харнес ($(tr '\n' ' ' <<< "$OVERRIDES")): сначала верни их: switch-harness.sh $CURRENT --agent <id>"
    SCOPE="рой"
  fi

  # agent_disabled <agent> — агент отключён оператором: юнит есть, но disabled, и watchdog не
  # запущен. Такого агента конвертируем вместе с роем (харнес один на всех), но не останавливаем и
  # не поднимаем: watchdog у него нет, и ожидание его готовности откатывало перевод всего роя.
  # Нет юнита вовсе (is-enabled не отвечает disabled) — агент не отключён, это ошибка, как раньше.
  agent_disabled() {
    pgrep -f "watchdog\.sh[[:space:]]+$1\$" >/dev/null 2>&1 && return 1
    [ "$("${SWITCH_SYSTEMCTL:-systemctl}" is-enabled "claude-agent-$1.service" 2>/dev/null || true)" \
      = "disabled" ]
  }
  # Состояние снимаем один раз, до остановки: после неё работавший агент неотличим от отключённого.
  RUNNING=()
  DISABLED=()
  for agent in "${AGENTS[@]}"; do
    if agent_disabled "$agent"; then DISABLED+=("$agent"); else RUNNING+=("$agent"); fi
  done

  log "рой: $LAB"
  log "агенты (${#AGENTS[@]}): ${AGENTS[*]}"
  [ "${#DISABLED[@]}" -eq 0 ] \
    || log "отключены оператором (конвертирую, но не запускаю): ${DISABLED[*]}"
  [ -z "$ONLY_AGENT" ] || log "перевожу только: $ONLY_AGENT (остальные агенты не затрагиваются)"
  log "харнес: $CURRENT → $TARGET"
  [ "${SKIP_LOGIN:-0}" = "1" ] && log "встроенный вход: пропущен (SKIP_LOGIN=1)"
  [ "$DRY_RUN" = "1" ] && log "режим: --dry-run (ничего не меняется)"

  if [ "$CURRENT" = "$TARGET" ]; then
    log "$SCOPE уже на $TARGET — делать нечего."
    exit 0
  fi
}
if [ "$RECOVER" = "1" ]; then
  # shellcheck source=/dev/null
  . "$MARKER"   # AGENTS, RUNNING, PROXY_BEFORE, BACKUP_DIR, CURRENT, TARGET, ONLY_AGENT
  DISABLED=()
  log "восстанавливаю после оборванного перевода $CURRENT → $TARGET: ${AGENTS[*]}"
else
  detect_state
fi

# ── Проверки до любых изменений ───────────────────────────────────
# agent_model <agent> — модель, которая будет у агента: существующий конфиг целевого харнеса не
# перезаписывается (модель — решение владельца), значит и модель в нём останется прежней.
agent_model() {
  local have="" home="$LAB/$1/.codex" f
  if [ "$TARGET" = claude ]; then
    have="$(jq -r '.model // empty' "$LAB/$1/.claude/settings.json" 2>/dev/null || true)"
  else
    for f in "$home/config.toml" "$home/config.toml.parked"; do
      [ -z "$have" ] || break
      have="$(sed -n 's/^model = "\(.*\)"$/\1/p' "$f" 2>/dev/null | head -n 1 || true)"
    done
  fi
  printf '%s' "${have:-$MODEL}"
}
# confirm_hook <agent> <команда> — доверие к защитному хуку даёт владелец, и спросить его надо
# до остановки агента. 0 — подтвердил сейчас, флагом или раньше.
declare -A HOOK_OK=()
# Подтверждение относится к паре «команда + hooks.json»: сменилось любое — спросить заново.
hook_sum() { { printf '%s\n' "$2"; cat "$LAB/$1/.codex/hooks.json"; } | sha256sum | cut -d' ' -f1; }
hook_record() { printf '%s/%s/.codex/labops-hook-trusted.sha256' "$LAB" "$1"; }
confirm_hook() {
  local answer=""
  if [ "$TRUST_HOOK" = "1" ] \
     || [ "$(cat "$(hook_record "$1")" 2>/dev/null || true)" = "$(hook_sum "$1" "$2")" ]; then
    HOOK_OK[$1]=1
    return 0
  fi
  [ -t 0 ] && [ "$DRY_RUN" != "1" ] || return 1
  printf '[switch-harness] %s: защитный хук на Codex: %s\nПодтвердить его? Введите «да»: ' "$1" "$2"
  read -r answer || true
  [ "$answer" = "да" ] || return 1
  HOOK_OK[$1]=1
}
# preflight_codex <agent> — причины отказа по строке в BLOCKS, остальное — предупреждения.
preflight_codex() {
  local a="$1" ws="$LAB/$1/.claude" problem plan rc=0 foreign hook again
  if harness_groups_on "$a"; then
    warn "$a: группы на Codex не принимаются. Агент будет отвечать только в личке операторов;" \
      "сообщения групп и личка других людей отбрасываются."
  fi
  problem="$(harness_guard_problem "$a")"
  [ -z "$problem" ] || BLOCKS+=("$a: $problem")
  hook="$(harness_required_hook "$a")"
  if [ -n "$hook" ] && [ -z "$problem" ] && ! confirm_hook "$a" "$hook"; then
    if [ "$DRY_RUN" = "1" ]; then
      log "$a: понадобится подтверждение защитного хука владельцем (вопрос в терминале или --trust-hook)"
    else
      BLOCKS+=("$a: защитный хук не подтверждён владельцем: запустите в терминале или с --trust-hook")
    fi
  fi
  if [ "$KEEP_IDENTITY" = "1" ]; then
    [ -f "$ws/AGENTS.src.md" ] || BLOCKS+=("$a: --keep-codex-identity, но нет $ws/AGENTS.src.md")
  elif ! problem="$(harness_identity_check "$ws" codex "$a" 2>&1)"; then
    BLOCKS+=("$a: личность не собирается: $problem")
  elif [ -f "$ws/AGENTS.src.md" ] && [ -f "$ws/CLAUDE.md" ]; then
    log "$a: личность будет собрана из текущего CLAUDE.md, а не из лежащего рядом AGENTS.src.md" \
      "(оставить его: --keep-codex-identity)"
  fi
  plan="$(harness_files_plan "$a" "$REPO_ROOT")" || rc=$?
  case "$rc" in
    0) ;;
    2) BLOCKS+=("$a: нет плагина канала ($ws/labops-tg-plugin/plugin), драйвер Codex запускать нечем"); return 0 ;;
    *) BLOCKS+=("$a: не удалось сверить плагин с $REPO_ROOT/tg-plugin (код $rc)"); return 0 ;;
  esac
  if harness_modules_missing "$a" "$REPO_ROOT" "$plan"; then
    BLOCKS+=("$a: у плагина нет node_modules, канал не запустится: cd $REPO_ROOT/tg-plugin/plugin && bun install")
  fi
  [ -n "$plan" ] || return 0
  foreign="$(sed -n 's/^foreign\t//p' <<< "$plan")"
  if [ -n "$foreign" ] && [ "$REFRESH_FILES" != "1" ]; then
    again="bash $HERE/switch-harness.sh codex${ONLY_AGENT:+ --agent $ONLY_AGENT} --refresh-files"
    BLOCKS+=("$a: в плагине или скриптах свои правки, обновить их молча нельзя:
$(sed 's/^/    /' <<< "$foreign")
    Перенесите правки в репозиторий или перезапишите файлы (прежние останутся в бэкапе): $again")
  else
    log "$a: плагин и скрипты отстали от репозитория, обновлю файлов: $(wc -l <<< "$plan")"
  fi
}
preflight_claude() {
  local a="$1" problem plan=""
  problem="$(harness_identity_check "$LAB/$a/.claude" claude "$a" 2>&1)" \
    || BLOCKS+=("$a: личность не собирается: $problem")
  plan="$(harness_files_plan "$a" "$REPO_ROOT" 2>/dev/null)" || true
  [ -z "$plan" ] \
    || warn "$a: плагин и скрипты отличаются от репозитория ($(wc -l <<< "$plan") файлов), оставляю как есть"
}
# Каталоги .claude, которые перевод способен изменить. В архив идут они, .codex и файлы верхнего
# уровня. Остальное (рабочие папки, chats, logs — гигабайты) перевод не трогает: архив с ними
# означал бы минуты простоя, а при откате они просто переносятся обратно (restore_agent).
ARCHIVE_DIRS="core tools agents scripts hooks secrets state labops-tg-plugin skills .agents"
# agent_parts <agent> — что архивировать, по строке, пути от лаборатории.
agent_parts() {
  local d
  (cd "$LAB" && find "$1/.claude" -mindepth 1 -maxdepth 1 ! -type d -print)
  for d in $ARCHIVE_DIRS; do
    if [ -d "$LAB/$1/.claude/$d" ] && [ ! -L "$LAB/$1/.claude/$d" ]; then echo "$1/.claude/$d"; fi
  done
  if [ -d "$LAB/$1/.codex" ]; then echo "$1/.codex"; fi
}
# need_kb — сколько места нужно на архив и распаковку при откате (только переводимые агенты).
need_kb() {
  local a sum=0 one
  for a in "${AGENTS[@]}"; do
    [ -d "$LAB/$a/.claude" ] || continue
    one="$(agent_parts "$a" | (cd "$LAB" && tr '\n' '\0' \
      | du -skc --exclude=node_modules --exclude=.git --files0-from=- 2>/dev/null) \
      | tail -n 1 | cut -f1 || true)"
    sum=$((sum + ${one:-0}))
  done
  printf '%s' "$((sum * 2 + DISK_RESERVE_KB))"
}
preflight() {
  step "Проверки до начала"
  local a b need free
  BLOCKS=()
  for a in "${AGENTS[@]}"; do
    [ -d "$LAB/$a/.claude" ] || { warn "$a: нет воркспейса — пропуск"; continue; }
    if [ "$TARGET" = codex ]; then preflight_codex "$a"; else preflight_claude "$a"; fi
    log "$a: модель после перехода: $(agent_model "$a")"
    [ -z "${PRIMARY_MODEL:-}" ] || [ "$(agent_model "$a")" = "$PRIMARY_MODEL" ] \
      || warn "$a: PRIMARY_MODEL=$PRIMARY_MODEL не применяется, у агента уже есть конфиг $TARGET"
  done
  need="$(need_kb)"; free="$(df --output=avail -k "$LAB" | tail -n 1 | tr -d ' ')"
  [ "$free" -ge "$need" ] \
    || BLOCKS+=("мало места: свободно $((free / 1024)) МБ, нужно $((need / 1024)) МБ")
  if [ "$TARGET" = codex ] && [ "$DRY_RUN" = "1" ] && [ "$(shared_auth)" != chatgpt ]; then
    log "вход в ChatGPT не выполнен: перевод начнётся с него, до этого агенты не останавливаются"
  fi
  [ "${#BLOCKS[@]}" -eq 0 ] || {
    for b in "${BLOCKS[@]}"; do warn "$b"; done
    die "перевод не начат, ничего не изменено (причины выше)."
  }
  return 0
}
shared_auth() { codex_auth_state_home "$(codex_shared_home)" 2>/dev/null || true; }

# ── Бэкап ─────────────────────────────────────────────────────────
TS="$(date +%Y%m%d-%H%M%S)"
[ "$RECOVER" = "1" ] || BACKUP_DIR="$LAB/shared/backups/harness-switch-$CURRENT-to-$TARGET-$TS"
# Общие файлы — сразу; папки агентов — после их остановки (archive_agents).
backup_shared() {
  step "Бэкап → $BACKUP_DIR"
  if [ "$DRY_RUN" = "1" ]; then
    log "· (план) бэкап swarm.env и shared/codex; после остановки — папки ${AGENTS[*]}"
    return 0
  fi
  mkdir -p "$BACKUP_DIR"
  chmod 700 "$BACKUP_DIR"
  if [ -f "$LAB/shared/swarm.env" ]; then cp -a "$LAB/shared/swarm.env" "$BACKUP_DIR/"; fi
  if [ -d "$LAB/shared/codex" ]; then cp -a "$LAB/shared/codex" "$BACKUP_DIR/shared-codex"; fi
}
# archive_agents — архив папок ОСТАНОВЛЕННЫХ агентов. С работающего снимать нельзя: за время
# входа в подписку он успевает записать память, и откат стёр бы её.
archive_agents() {
  step "Архив папок агентов"
  [ "$DRY_RUN" = "1" ] && { log "· (план) архив ${AGENTS[*]} с проверкой, что он читается"; return 0; }
  local a parts rc
  for a in "${AGENTS[@]}"; do
    [ -d "$LAB/$a/.claude" ] || continue
    mapfile -t parts < <(agent_parts "$a")
    # Код 1 — файл менялся во время чтения (журнал watchdog): архив при этом полный. 2 — сбой.
    rc=0
    tar -C "$LAB" --exclude='*/node_modules' --exclude='*/.git' \
      -czf "$BACKUP_DIR/$a.tgz.partial" "${parts[@]}" || rc=$?
    [ "$rc" -le 1 ] \
      && tar -tzf "$BACKUP_DIR/$a.tgz.partial" >/dev/null \
      && mv "$BACKUP_DIR/$a.tgz.partial" "$BACKUP_DIR/$a.tgz" \
      || { warn "$a: архив не создан"; return 1; }
  done
  log "архив готов"
  return 0
}

# ── Шаг 2: доустановка рантайма целевого харнеса ──────────────────
# Нативные бинари ставятся под ~/.local (без root). codex_install_pinned идемпотентен; claude
# ставим его же официальным установщиком, только если бинаря ещё нет (при codex→claude его может
# не быть вовсе — требование владельца доустанавливать окружение целевого харнеса).
install_claude_runtime() {
  command -v claude >/dev/null 2>&1 && { log "claude уже установлен: $(command -v claude)"; return 0; }
  log "ставлю Claude Code CLI (нативный бинарь в ~/.local/bin)…"
  local tmp; tmp="$(mktemp)"
  if curl -fsSL https://claude.ai/install.sh -o "$tmp" \
     || curl -fsSL https://downloads.claude.ai/claude-code-releases/bootstrap.sh -o "$tmp"; then
    bash "$tmp"; local rc=$?; rm -f "$tmp"
    [ "$rc" -eq 0 ] || return 1
  else
    rm -f "$tmp"; return 1
  fi
  command -v claude >/dev/null 2>&1
}
ensure_runtime() {
  step "Доустановка рантайма ($TARGET), если нужно"
  if [ "${SKIP_RUNTIME_INSTALL:-0}" = "1" ]; then log "рантайм: доустановка пропущена (SKIP_RUNTIME_INSTALL=1)"; return 0; fi
  if [ "$DRY_RUN" = "1" ]; then
    log "· (план) проверить бинарь $TARGET и доустановить при отсутствии (под ~/.local, без root)"
    return 0
  fi
  case "$TARGET" in
    claude) install_claude_runtime || die "не удалось установить Claude Code CLI" ;;
    codex)  { out="$(codex_install_pinned)" && log "codex готов: $out"; } || die "не удалось установить Codex CLI" ;;
  esac
}

# ── Шаг 3: встроенный вход в целевую подписку ─────────────────────
# Headless-токены для агентского трафика запрещены правилом репо — вход интерактивный, но вшит
# в команду (оператор проходит его один раз здесь же). Пропускается, если уже залогинено.
creds_valid() {  # claude: валиден ли OAuth-токен на диске
  local f="$HOME/.claude/.credentials.json"
  [ -s "$f" ] || return 1
  [ -n "$(jq -r '.claudeAiOauth.accessToken // empty' "$f" 2>/dev/null)" ]
}
login_claude_interactive() {
  command -v tmux >/dev/null 2>&1 || { warn "нет tmux для входа claude"; return 1; }
  local sess="labops-login-$$"
  log "claude: нужен вход. В ДРУГОМ терминале на этом сервере выполни:  tmux attach -t =$sess"  # tmux-target-ok: текст подсказки оператору, не вызов tmux; цель уже точная (=$sess)
  log "       внутри набери /login и пройди вход — окно закроется само."
  # Сервер tmux переживёт перевод: без закрытия он унаследовал бы замок и держал его.
  tmux new-session -d -s "$sess" "claude --dangerously-skip-permissions" \
    2>/dev/null {LOCK_FD}>&- || return 1
  local i=0 max="${CLAUDE_LOGIN_WAIT:-300}"
  while [ "$i" -lt "$max" ]; do creds_valid && break; sleep 3; i=$((i + 3)); done
  tmux kill-session -t "=$sess" 2>/dev/null || true
  creds_valid
}
ensure_login() {
  if [ "${SKIP_LOGIN:-0}" = "1" ]; then log "встроенный вход: пропущен (SKIP_LOGIN=1)"; return 0; fi
  step "Встроенный вход в подписку $TARGET"
  if [ "$DRY_RUN" = "1" ]; then
    log "· (план) войти в $TARGET, если не залогинено (codex: login --device-auth; claude: /login в tmux)"
    return 0
  fi
  if [ "$TARGET" = codex ]; then
    local home; home="$(codex_shared_home)"
    mkdir -p "$home"; chmod 700 "$home"
    if [ "$(codex_auth_state_home "$home" 2>/dev/null)" = chatgpt ]; then
      log "codex: уже залогинен в ChatGPT — вход не нужен"; return 0
    fi
    log "codex: вход в ChatGPT (открой ссылку, введи код — один раз):"
    CODEX_HOME="$home" "$(codex_bin)" login --device-auth || die "вход codex не удался"
    [ "$(shared_auth)" = chatgpt ] || die "после входа codex состояние не 'chatgpt'"
  else
    if creds_valid; then log "claude: уже залогинен — вход не нужен"; return 0; fi
    login_claude_interactive || die "вход claude не удался (нет валидного токена)"
  fi
}

# check_auth — без входа ChatGPT агент на Codex не поднимется. Проверяем до остановки, даже при
# SKIP_LOGIN=1: иначе узнали бы об этом ценой простоя и отката.
check_auth() {
  [ "$TARGET" = codex ] && [ "$DRY_RUN" != "1" ] && [ -z "${SWITCH_UNITCTL:-}" ] || return 0
  case "$(shared_auth)" in
    none|apikey) die "нет входа в ChatGPT по подписке, агенты не остановлены. $(codex_login_hint)" ;;
  esac
}

# ── Шаг 4: pii-proxy (только codex; без него codex-агент стартовать откажется) ──
# До остановки роя — только общий сервис хоста. Прокси агентов настраиваются ПОСЛЕ флипа
# (pii_agents): pii-setup.sh agent берёт харнес из swarm.env. До флипа там claude, и он прописал
# бы прокси upstream api.anthropic.com (каждый ход codex падал бы), а ещё включил бы прокси в
# settings.json агентов, которые пока работают на claude.
ensure_pii() {
  [ "$TARGET" = codex ] || return 0
  step "Общий сервис маскирования (обязателен для codex)"
  if [ "$DRY_RUN" = "1" ]; then
    log "· (план) pii-setup.sh host; прокси каждого агента — после флипа (systemctl --user, без root)"
    return 0
  fi
  if [ "${SKIP_PII_PROXY:-0}" = "1" ]; then log "pii-proxy: пропущен (SKIP_PII_PROXY=1)"; return 0; fi
  bash "$HERE/pii-setup.sh" host || die "не удалось поднять host pii-proxy"
}

pii_unit_ctl() {   # systemctl --user для юнитов прокси (PII_SYSTEMCTL подменяет команду в тестах)
  XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}" \
    "${PII_SYSTEMCTL:-systemctl}" --user "$@"
}

# proxy_unit_state <agent> — состояние юнита прокси: «<enabled|disabled> <active|inactive>».
proxy_unit_state() {
  local unit="labops-pii-proxy@$1.service" enabled=disabled active=inactive
  if pii_unit_ctl is-enabled "$unit" >/dev/null 2>&1; then enabled=enabled; fi
  if pii_unit_ctl is-active "$unit" >/dev/null 2>&1; then active=active; fi
  printf '%s %s' "$enabled" "$active"
}
# proxy_unit_restore <agent> <состояние> — вернуть юнит в прежнее состояние. Работавший прокси
# перезапускаем: его env-файл уже прежний, а процесс держит адрес другого харнеса.
proxy_unit_restore() {
  local unit="labops-pii-proxy@$1.service"
  case "$2" in
    enabled*) pii_unit_ctl enable "$unit" >/dev/null 2>&1 || return 1 ;;
    *) pii_unit_ctl disable "$unit" >/dev/null 2>&1 || true ;;
  esac
  case "$2" in
    *" active") pii_unit_ctl restart "$unit" >/dev/null 2>&1 || return 1 ;;
    *) pii_unit_ctl stop "$unit" >/dev/null 2>&1 || true ;;
  esac
}

# ── Управление агентом БЕЗ sudo (через его watchdog) ──────────────────────────────
# Переход не трогает systemd: на system-unit хостах у пользователя-агента нет sudo на
# `systemctl stop/restart` (проверено на живом сервере — раньше переход там отваливался).
# Поэтому:
#   • стоп сессии — штатный stop-agent.sh (ставит stop-mark, снимает сессию/драйвер/канал, без sudo);
#   • «рестарт» на новый харнес — SIGHUP работающему watchdog: он делает exec самого себя (тот же
#     PID), перечитывает swarm.env и поднимает агента в новом рантайме (см. on_hup в watchdog.sh).
# Тесты подменяют оба шага через SWITCH_UNITCTL (<action> <agent>) — тогда без реальных процессов.
agent_ctl() {  # <action: stop|restart> <agent>
  local action="$1" agent="$2"
  if [ -n "${SWITCH_UNITCTL:-}" ]; then "$SWITCH_UNITCTL" "$action" "$agent"; return $?; fi
  case "$action" in
    stop)    bash "$HERE/stop-agent.sh" "$agent" ;;
    restart) agent_reexec_watchdog "$agent" ;;
    *)       warn "agent_ctl: неизвестное действие '$action'"; return 1 ;;
  esac
}

# agent_reexec_watchdog <agent> — SIGHUP работающему watchdog агента, чтобы он переподнялся на
# новый харнес. Без sudo (тот же пользователь). Нет watchdog — честно сообщаем и возвращаем 1
# (без супервизора перезапуск на новый харнес из скрипта невозможен).
agent_reexec_watchdog() {
  local agent="$1" pids
  pids="$(pgrep -f "watchdog\.sh[[:space:]]+${agent}\$" 2>/dev/null || true)"
  if [ -z "$pids" ]; then
    warn "$agent: не найден работающий watchdog — перезапусти агента вручную (из скрипта без sudo нельзя)"
    return 1
  fi
  # shellcheck disable=SC2086
  kill -HUP $pids 2>/dev/null || { warn "$agent: не удалось послать SIGHUP watchdog ($pids)"; return 1; }
  log "$agent: watchdog ($pids) получил SIGHUP — переподнимется на новый харнес"
  return 0
}
agent_ready() {  # <agent> <харнес> <эпоха запуска>: агент действительно работает
  HARNESS_READY_REASON=""
  [ -n "${SWITCH_UNITCTL:-}" ] && return 0            # в тестах юниты замоканы
  harness_wait_ready "$1" "$2" "$3" "$READY_WAIT_SEC" "$STABLE_SEC"
}

# ── Точка невозврата: стоп → флип → конвертация → рестарт ──────────
stop_all() {
  step "Остановка агентов ($CURRENT)"
  [ "$DRY_RUN" = "1" ] && { log "· (план) stop-agent.sh для каждого агента (stop-mark + снятие сессии, без sudo)"; return 0; }
  local a
  for a in "${RUNNING[@]}"; do
    agent_stop_mark "$a" 2>/dev/null || true          # watchdog не перезапустит во время свопа
    agent_ctl stop "$a" || warn "$a: остановка вернула ошибку (возможно уже остановлен)"
  done
  return 0
}
flip_to() {  # <харнес>: весь рой или только выбранный агент
  if [ -n "$ONLY_AGENT" ]; then harness_switch_agent "$ONLY_AGENT" "$1"; else harness_switch_swarm "$1"; fi
}
flip_swarm() {
  step "Переключение swarm.env → $TARGET"
  if [ "$DRY_RUN" = "1" ]; then
    log "· (план) записать харнес $TARGET ($SCOPE)"
    return 0
  fi
  flip_to "$TARGET"
}
# update_files — плагин и скрипты агента привести к репозиторию (что именно, показали проверки).
# Только на Codex: драйвер живёт в плагине, и старая копия запустила бы старый драйвер.
update_files() {
  [ "$TARGET" = codex ] && [ "$DRY_RUN" != "1" ] || return 0
  local a plan
  for a in "${AGENTS[@]}"; do
    [ -d "$LAB/$a/.claude" ] || continue
    plan="$(harness_files_plan "$a" "$REPO_ROOT")" || { warn "$a: сверка плагина не удалась"; return 1; }
    [ -n "$plan" ] || continue
    if [ "$REFRESH_FILES" != "1" ] && grep -q '^foreign' <<< "$plan"; then
      warn "$a: в плагине или скриптах появились свои правки"; return 1
    fi
    harness_files_apply "$a" "$REPO_ROOT" "$BACKUP_DIR/old-files-$a" \
      || { warn "$a: плагин и скрипты не обновились"; return 1; }
    log "$a: плагин и скрипты обновлены"
  done
  return 0
}
# snapshot_agents — запомнить папку до перевода на Codex, чтобы возврат убрал ровно созданное.
snapshot_agents() {
  [ "$TARGET" = codex ] && [ "$DRY_RUN" != "1" ] || return 0
  local a
  for a in "${AGENTS[@]}"; do
    [ -d "$LAB/$a/.claude" ] || continue
    harness_snapshot_agent "$a" || { warn "$a: не удалось запомнить состояние"; return 1; }
    printf '%s\n' "${PROXY_BEFORE[$a]}" > "$(harness_state_dir "$a")/proxy-unit" || return 1
  done
  return 0
}
# pii_agents — прокси каждого агента для Codex. После флипа (харнес уже codex) и до конвертации:
# порт из env-файла прокси попадает в config.toml. Отключённому агенту прокси настраиваем, но не
# держим запущенным: при включении агента его поднимет start-agent.sh (pii_proxy_revive).
pii_agents() {
  [ "$TARGET" = codex ] || return 0
  step "pii-proxy агентов"
  [ "$DRY_RUN" = "1" ] && { log "· (план) pii-setup.sh agent <id> для каждого агента"; return 0; }
  if [ "${SKIP_PII_PROXY:-0}" = "1" ]; then log "pii-proxy: пропущен (SKIP_PII_PROXY=1)"; return 0; fi
  local a
  PROXY_TOUCHED=1
  for a in "${AGENTS[@]}"; do
    bash "$HERE/pii-setup.sh" agent "$a" || { warn "$a: pii-proxy не настроен"; return 1; }
  done
  for a in "${DISABLED[@]}"; do
    pii_unit_ctl disable --now "labops-pii-proxy@$a.service" >/dev/null 2>&1 || true
  done
  return 0
}
env_sum() { sha256sum "$(pii_proxy_env_file "$1")" 2>/dev/null | cut -d' ' -f1 || true; }
# convert_to_claude <agent> — файлы агента, затем его прокси. Прокси общий у обоих харнесов:
# оставь его как есть, и ходы Claude ушли бы на адрес ChatGPT.
convert_to_claude() {
  local a="$1" born=0 before unit="" record
  record="$(harness_state_dir "$a")/proxy-unit"
  if [ -f "$record" ]; then unit="$(cat "$record")"; fi
  [ -f "$LAB/$a/.claude/settings.json" ] || born=1
  before="$(env_sum "$a")"
  harness_return_agent "$a" "$MODEL" "$BACKUP_DIR/removed-$a" \
    || { warn "$a: возврат файлов не удался"; return 1; }
  if [ "$born" = "1" ]; then
    # Агент рождён на Codex: прокси Claude у него ещё не настраивали.
    if [ "${SKIP_PII_PROXY:-0}" != "1" ]; then
      PROXY_TOUCHED=1
      bash "$HERE/pii-setup.sh" agent "$a" || { warn "$a: pii-proxy не настроен"; return 1; }
    fi
    return 0
  fi
  [ -n "$before" ] || return 0
  PROXY_TOUCHED=1
  bash "$HERE/pii-setup.sh" upstream "$a" || { warn "$a: прокси не переведён на Claude"; return 1; }
  # Записи о переводе нет (его делала старая версия) — юнит остаётся в нынешнем состоянии.
  [ -n "$unit" ] || unit="${PROXY_BEFORE[$a]}"
  proxy_unit_restore "$a" "$unit" || { warn "$a: прокси не перезапущен"; return 1; }
  return 0
}
convert_to_codex() {
  local a="$1" ws="$LAB/$1/.claude"
  harness_preseed_identity "$ws" codex "$a" "$KEEP_IDENTITY" \
    || { warn "$a: личность не собрана"; return 1; }
  harness_render_agent "$a" codex "$MODEL" >"$BACKUP_DIR/render-$a.log" 2>&1 \
    || { warn "$a: рендер конфигов не удался, журнал: $BACKUP_DIR/render-$a.log"; return 1; }
  # Сообщения о сохранённых правках человека не должны остаться только в журнале.
  grep '^convert: ' "$BACKUP_DIR/render-$a.log" || true
  # Вход ChatGPT один на рой, у агента — ссылки на него (как в new-agent.sh): без них
  # start-agent.sh отказывает «Codex не вошёл в ChatGPT», хотя вход роя выполнен.
  codex_link_shared_auth "$a" || { warn "$a: общий вход ChatGPT не привязан"; return 1; }
  harness_seal_agent "$a" || { warn "$a: запись о переводе не сохранена"; return 1; }
  trust_hook "$a"
}
# trust_hook <agent> — драйвер не начнёт ходы, пока обязательный хук не подтверждён.
trust_hook() {
  local a="$1" ws="$LAB/$1/.claude" hook args=()
  hook="$(harness_required_hook "$a")"
  [ -n "$hook" ] || return 0
  [ "${HOOK_OK[$a]:-0}" != "1" ] || args=(--yes)
  (cd "$ws/labops-tg-plugin/plugin" \
    && CODEX_HOME="$LAB/$a/.codex" AGENT_WORKSPACE="$ws" CODEX_REQUIRED_HOOK="$hook" \
       CODEX_BIN="$(codex_bin)" bun scripts/codex-hook-trust.ts "${args[@]}") \
    || { warn "$a: защитный хук не подтверждён"; return 1; }
  hook_sum "$a" "$hook" > "$(hook_record "$a")"
}
convert_all() {
  step "Конвертация воркспейсов → $TARGET"
  [ "$DRY_RUN" = "1" ] && { log "· (план) файлы $TARGET для каждого агента (память сохраняется)"; return 0; }
  local a
  for a in "${AGENTS[@]}"; do
    [ -d "$LAB/$a/.claude" ] || continue
    "convert_to_$TARGET" "$a" || return 1
  done
  return 0
}
restart_all() {
  step "Подъём агентов на $TARGET и проверка готовности"
  [ "$DRY_RUN" = "1" ] && { log "· (план) SIGHUP watchdog каждого агента и ожидание готовности"; return 0; }
  local a since
  since="$(date +%s)"
  RESTARTED=1
  : > "$BACKUP_DIR/$STARTED_STAMP" || return 1
  for a in "${RUNNING[@]}"; do
    agent_ctl restart "$a" || { warn "$a: переподъём агента не удался"; return 1; }
  done
  for a in "${RUNNING[@]}"; do
    agent_ready "$a" "$TARGET" "$since" \
      || { warn "$a: не готов на $TARGET: ${HARNESS_READY_REASON:-причина неизвестна}"; return 1; }
    log "$a: работает на $TARGET"
    if [ "$TARGET" = claude ] && ! pii_gate "$a"; then
      warn "$a: pii-proxy не отвечает, агент работает напрямую, без маскирования"
    fi
  done
  return 0
}
# restore_agent <agent> — вернуть папки агента из бэкапа. В архив не входят node_modules (в том
# числе симлинк node_modules плагина) и .git, поэтому текущую папку не удаляем, а откладываем и
# переносим из неё ровно то, чего нет в архиве. Иначе после отката плагин канала не стартовал
# бы, а git-история в рабочей папке пропадала. Отложенная копия остаётся в бэкапе.
# Архив сначала распаковывается рядом целиком: если он не распакуется (кончилось место), нынешняя
# папка агента остаётся нетронутой, а не половинчатой.
restore_agent() {
  local a="$1" fresh="$BACKUP_DIR/restore-$1" aside="$BACKUP_DIR/replaced-$1" part n=1 old
  # Повторное восстановление (--recover) не должно класть папку внутрь отложенной раньше.
  while [ -e "$LAB/$a/.claude" ] && [ -e "$aside/.claude" ]; do
    aside="$BACKUP_DIR/replaced-$a.$n"; n=$((n + 1))
  done
  mkdir -p "$aside" && rm -rf "${fresh:?}" && mkdir -p "$fresh" || return 1
  # -p: без него права режет umask, и 664 после отката становилось 644.
  if ! tar -C "$fresh" -xpzf "$BACKUP_DIR/$a.tgz" || [ ! -d "$fresh/$a/.claude" ]; then
    rm -rf "${fresh:?}"
    return 1
  fi
  for part in .claude .codex; do
    if [ -e "$LAB/$a/$part" ]; then mv "$LAB/$a/$part" "$aside/$part" || return 1; fi
    [ -e "$fresh/$a/$part" ] || continue
    if ! mv "$fresh/$a/$part" "$LAB/$a/$part"; then
      [ ! -e "$aside/$part" ] || mv "$aside/$part" "$LAB/$a/$part"
      return 1
    fi
  done
  rm -rf "${fresh:?}"
  for old in "$aside" "$BACKUP_DIR/replaced-$a" "$BACKUP_DIR/replaced-$a".*; do
    [ -d "$old" ] || continue
    bring_back "$a" "$old" || return 1
    keep_new_memory "$a" "$old" \
      || warn "$a: память, записанная на $TARGET, осталась в $old/.claude/core"
  done
  return 0
}
# bring_back <агент> <отложенная папка> — вернуть то, чего нет в архиве: рабочие каталоги целиком,
# затем node_modules и .git внутри прочих.
bring_back() {
  local a="$1" aside="$2" path
  while IFS= read -r -d '' path; do
    case " $ARCHIVE_DIRS " in *" ${path##*/} "*) continue ;; esac
    [ -e "$LAB/$a/$path" ] || mv "$aside/$path" "$LAB/$a/$path" || return 1
  done < <(cd "$aside" && find .claude -mindepth 1 -maxdepth 1 -type d -print0 2>/dev/null)
  while IFS= read -r -d '' path; do
    [ -e "$LAB/$a/$path" ] || [ -L "$LAB/$a/$path" ] && continue
    mkdir -p "$LAB/$a/$(dirname "$path")" && mv "$aside/$path" "$LAB/$a/$path" || return 1
  done < <(cd "$aside" && find . \( -name node_modules -o -name .git \) -prune -print0)
  return 0
}
# Доки памяти, текст которых перевод приспосабливает к харнесу: целиком назад их не вернуть.
ADAPTED_DOCS="core/AGENTS.md core/USER.md core/rules.md"
STARTED_STAMP="started"
# keep_new_memory <agent> <отложенная папка> — агент успел поработать на новом харнесе и записал в
# core/: архив снят раньше и этого не знает. Такие файлы возвращаются, приспособленные к другому
# харнесу кладутся рядом.
keep_new_memory() {
  local a="$1" old="$2/.claude" ws="$LAB/$1/.claude" stamp="$BACKUP_DIR/$STARTED_STAMP" rel to rc=0
  [ -f "$stamp" ] && [ -d "$old/core" ] || return 0
  while IFS= read -r -d '' rel; do
    cmp -s "$old/$rel" "$ws/$rel" && continue
    to="$rel"
    case " $ADAPTED_DOCS " in *" $rel "*) to="${rel%.md}.$TARGET-$TS.md" ;; esac
    if mkdir -p "$(dirname "$ws/$to")" && cp -p "$old/$rel" "$ws/$to"; then
      log "$a: сохранена память, записанная на $TARGET: $to"
    else
      rc=1
    fi
  done < <(cd "$old" && find core -type f -newer "$stamp" -print0)
  return "$rc"
}

# rollback — вернуть всё из архива и проверить, что агенты снова работают. Повторно не входит.
rollback() {
  set +e   # отказ одного шага не должен обрывать откат остальных
  MIDWAY=0
  trap '' INT TERM HUP
  if [ "$RECOVER" = "1" ]; then step "Восстановление из бэкапа $BACKUP_DIR"
  else warn "СБОЙ перехода — откат из бэкапа $BACKUP_DIR"; fi
  local a since failed=() lost=()
  # Полуподнятый агент снимается, пока swarm.env ещё целевой: stop-agent.sh судит о харнесе по
  # нему и иначе не остановил бы драйвер Codex как положено.
  if [ "$RESTARTED" = "1" ]; then
    for a in "${RUNNING[@]}"; do agent_ctl stop "$a" >/dev/null 2>&1 || true; done
  fi
  flip_to "$CURRENT" 2>/dev/null || true
  if [ -f "$BACKUP_DIR/swarm.env" ]; then cp -a "$BACKUP_DIR/swarm.env" "$LAB/shared/swarm.env"; fi
  for a in "${AGENTS[@]}"; do
    if [ -f "$BACKUP_DIR/$a.tgz" ]; then
      restore_agent "$a" || {
        lost+=("$a")
        warn "$a: файлы из архива НЕ восстановлены (место на диске?): архив $BACKUP_DIR/$a.tgz," \
          "отложенное — $BACKUP_DIR/replaced-$a"
      }
    fi
    if [ "$PROXY_TOUCHED" = "1" ]; then
      proxy_unit_restore "$a" "${PROXY_BEFORE[$a]}" || warn "$a: прокси не вернулся в прежнее состояние"
    fi
  done
  # Не восстановленный агент продолжит писать память: по отметке её вернёт --recover.
  [ -e "$BACKUP_DIR/$STARTED_STAMP" ] || : > "$BACKUP_DIR/$STARTED_STAMP"
  since="$(date +%s)"
  for a in "${RUNNING[@]}"; do agent_ctl restart "$a" 2>/dev/null || failed+=("$a"); done
  for a in "${RUNNING[@]}"; do
    case " ${failed[*]:-} " in *" $a "*) continue ;; esac
    if agent_ready "$a" "$CURRENT" "$since"; then
      log "$a: снова работает на $CURRENT"
    else
      failed+=("$a"); warn "$a: после отката не готов на $CURRENT: ${HARNESS_READY_REASON:-?}"
    fi
  done
  # Отметка остаётся, пока файлы не возвращены: после освобождения места поможет --recover.
  if [ "${#lost[@]}" -gt 0 ]; then
    AGENTS=("${lost[@]}")
    local running=()
    for a in "${RUNNING[@]}"; do
      case " ${lost[*]} " in *" $a "*) running+=("$a") ;; esac
    done
    RUNNING=("${running[@]}")
    mark_running || true
    die "откат НЕ ЗАВЕРШЁН, файлы не восстановлены: ${lost[*]}. Освободите место и запустите: bash $HERE/switch-harness.sh --recover"
  fi
  rm -f "$MARKER"
  [ "${#failed[@]}" -eq 0 ] \
    || die "файлы возвращены к $CURRENT, но НЕ РАБОТАЮТ: ${failed[*]}. Проверьте: systemctl status claude-agent-<id>. Бэкап: $BACKUP_DIR"
  if [ "$RECOVER" = "1" ]; then log "агенты восстановлены на $CURRENT. Бэкап: $BACKUP_DIR"; exit 0; fi
  die "переход откатан к $CURRENT. Бэкап сохранён: $BACKUP_DIR"
}

# ── Конвейер перехода ─────────────────────────────────────────────
# Порядок важен: до stop_all ничего не меняется (при сбое просто die, рой не тронут). Начиная со
# стопа любой сбой, прерывание или неожиданный выход запускает откат.
MIDWAY=0
RESTARTED=0
PROXY_TOUCHED=0
if [ "$RECOVER" = "1" ]; then
  [ -d "$BACKUP_DIR" ] || die "нет бэкапа $BACKUP_DIR — восстановить нечем."
  if [ "$DRY_RUN" = "1" ]; then
    log "· (план) остановить, вернуть на $CURRENT и поднять: ${AGENTS[*]}; архив: $BACKUP_DIR"
    log "dry-run завершён — изменений не внесено."
    exit 0
  fi
  RESTARTED=1
  PROXY_TOUCHED=1
  rollback
fi
declare -A PROXY_BEFORE=()

preflight
backup_shared
ensure_runtime
ensure_login
check_auth
ensure_pii

if [ "$DRY_RUN" != "1" ]; then
  for agent in "${AGENTS[@]}"; do PROXY_BEFORE[$agent]="$(proxy_unit_state "$agent")"; done
  mark_running || die "не записал отметку $MARKER — перевод не начат."
  MIDWAY=1
  # Обрыв SSH перевод не прерывает: он доходит до конца или откатывается сам.
  trap '' HUP PIPE
  trap 'warn "прервано"; rollback' INT TERM
  trap 'if [ "$MIDWAY" = "1" ]; then rollback; fi' EXIT
fi
stop_all        || rollback
archive_agents  || rollback
flip_swarm      || rollback
update_files    || rollback
snapshot_agents || rollback
pii_agents      || rollback
convert_all     || rollback
restart_all     || rollback
[ "$DRY_RUN" = "1" ] || rm -f "$MARKER"
MIDWAY=0
trap - INT TERM

if [ "$DRY_RUN" = "1" ]; then
  log "dry-run завершён — изменений не внесено."
  exit 0
fi

step "Готово: $SCOPE, $CURRENT → $TARGET"
log "диалоговая история не переносится — агенты стартовали свежими сессиями; память в core/ цела, вспомнят через recall."
log "бэкап: $BACKUP_DIR"
