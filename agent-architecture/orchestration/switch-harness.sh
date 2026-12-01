#!/usr/bin/env bash
# switch-harness.sh <claude|codex> — перевод ВСЕГО роя на другой харнес одной командой.
#
# Харнес (claude | codex) один на весь рой и хранится в shared/swarm.env. Установщик менять
# его у существующего роя отказывается — это «отдельная процедура». Вот она: команда сама
# делает всё, без ручных доп. настроек оператора:
#   1) бэкап воркспейсов и swarm.env (откат при сбое);
#   2) доустановка рантайма целевого харнеса, если его нет (бинарь CLI и окружение);
#   3) вход в целевую подписку, ВСТРОЕННЫЙ в команду (codex: codex login --device-auth;
#      claude: интерактивный /login) — пропускается, если уже залогинено;
#   4) для codex — общий сервис маскирования (прокси агентов — после шага 7);
#   5) пауза роя и остановка процессов текущим стоппером (отключённых оператором не трогаем);
#   6) конвертация каждого агента: идентичность CLAUDE.md⇄AGENTS.src.md, модель/MCP
#      settings.json+.mcp.json ⇄ .codex/config.toml — из той же «души» и памяти (core/,
#      channel.env, agent.env/bearer сохраняются как есть);
#   7) переключение swarm.env (harness_switch_swarm);
#   8) переподъём агентов на новый харнес (SIGHUP watchdog, без sudo) и проверка готовности;
#      при сбое — автоматический откат.
#
# Запускать ОТ ПОЛЬЗОВАТЕЛЯ АГЕНТОВ (у него лаборатория и swarm.env), не от root.
#
# Использование:
#   bash switch-harness.sh codex            # перевести рой на Codex (ChatGPT)
#   bash switch-harness.sh claude           # перевести рой на Claude Code
#   bash switch-harness.sh codex --dry-run  # показать план, ничего не меняя
#   bash switch-harness.sh codex --agent <id>  # перевести только одного агента; остальные
#                            не останавливаются, в swarm.env пишется HARNESS_AGENT_<ID>
#
# Переменные:
#   PRIMARY_MODEL=<модель>   модель для всех агентов после перехода (умолчание — дефолт
#                            целевого харнеса: sonnet для claude, gpt-6.2-sol для codex)
#   SKIP_LOGIN=1             не выполнять встроенный вход (если подписка уже готова)
#   SKIP_RUNTIME_INSTALL=1   не доустанавливать рантайм (если бинарь целевого харнеса уже есть)
#   SKIP_PII_PROXY=1         не поднимать pii-proxy (codex) — только если он уже настроен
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

log()  { printf '[switch-harness] %s\n' "$*"; }
step() { printf '\n[switch-harness] == %s ==\n' "$*"; }
warn() { printf '[switch-harness] ВНИМАНИЕ: %s\n' "$*" >&2; }
die()  { printf '[switch-harness] ОШИБКА: %s\n' "$*" >&2; exit 1; }

# ── Аргументы ─────────────────────────────────────────────────────
TARGET=""
DRY_RUN=0
ONLY_AGENT=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    claude|codex) TARGET="$1" ;;
    --dry-run)    DRY_RUN=1 ;;
    --agent)      ONLY_AGENT="${2:-}"; [ -n "$ONLY_AGENT" ] || die "--agent: не указан id агента"; shift ;;
    -h|--help)    sed -n '2,29p' "$0"; exit 0 ;;
    *)            die "неизвестный аргумент: $1 (ожидается: claude|codex [--agent <id>] [--dry-run])" ;;
  esac
  shift
done
[ -n "$TARGET" ] || die "не указан целевой харнес: claude или codex"
harness_is_known "$TARGET" || die "неизвестный харнес '$TARGET' (ожидается: $HARNESS_KNOWN)"

if [ "$(id -u)" -eq 0 ]; then
  die "запусти от пользователя агентов, не от root (swarm.env лежит в его лаборатории)."
fi

# ── Предполётная проверка ─────────────────────────────────────────
CURRENT="$(harness_current "$ONLY_AGENT")" || die "не удалось прочитать текущий харнес из swarm.env"
LAB="${CLAUDE_LAB:-$HOME/.claude-lab}"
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
log "модель после перехода: $MODEL"
[ "${SKIP_LOGIN:-0}" = "1" ] && log "встроенный вход: пропущен (SKIP_LOGIN=1)"
[ "$DRY_RUN" = "1" ] && log "режим: --dry-run (ничего не меняется)"

if [ "$CURRENT" = "$TARGET" ]; then
  log "$SCOPE уже на $TARGET — делать нечего."
  exit 0
fi

# ── Бэкап (всегда, даже при недоделанных шагах ниже) ──────────────
TS="$(date +%Y%m%d-%H%M%S)"
BACKUP_DIR="$LAB/shared/backups/harness-switch-$CURRENT-to-$TARGET-$TS"
backup_all() {
  step "Бэкап → $BACKUP_DIR"
  if [ "$DRY_RUN" = "1" ]; then
    log "· (план) бэкап swarm.env, shared/codex и воркспейсов ${AGENTS[*]}"
    return 0
  fi
  mkdir -p "$BACKUP_DIR"
  chmod 700 "$BACKUP_DIR"
  # swarm.env и общий вход codex.
  [ -f "$LAB/shared/swarm.env" ] && cp -a "$LAB/shared/swarm.env" "$BACKUP_DIR/"
  [ -d "$LAB/shared/codex" ] && cp -a "$LAB/shared/codex" "$BACKUP_DIR/shared-codex" 2>/dev/null || true
  # Воркспейсы агентов: харнес-специфичные конфиги и идентичность. node_modules не тащим.
  local a
  for a in "${AGENTS[@]}"; do
    [ -d "$LAB/$a" ] || continue
    tar -C "$LAB" \
      --exclude='*/node_modules' --exclude='*/.git' \
      -czf "$BACKUP_DIR/$a.tgz" \
      "$a/.claude" "$a/.codex" 2>/dev/null || tar -C "$LAB" \
        --exclude='*/node_modules' --exclude='*/.git' \
        -czf "$BACKUP_DIR/$a.tgz" "$a/.claude" 2>/dev/null || true
  done
  log "бэкап готов ($(find "$BACKUP_DIR" -type f | wc -l) файлов)"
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
  tmux new-session -d -s "$sess" "claude --dangerously-skip-permissions" 2>/dev/null || return 1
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
    [ "$(codex_auth_state_home "$home" 2>/dev/null)" = chatgpt ] || die "после входа codex состояние не 'chatgpt'"
  else
    if creds_valid; then log "claude: уже залогинен — вход не нужен"; return 0; fi
    login_claude_interactive || die "вход claude не удался (нет валидного токена)"
  fi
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

# ── Шаг 5: пред-посев идентичности (безопасно, до точки невозврата) ──
# Создаёт файл идентичности целевого харнеса из существующей «души». Инертен до флипа, поэтому
# делаем ДО остановки/флипа: если вход/pii/рантайм упадут — рой не тронут, бэкап на месте.
preseed_all() {
  step "Пред-посев идентичности из «души» ($TARGET)"
  if [ "$DRY_RUN" = "1" ]; then
    log "· (план) создать идентичность $TARGET из существующей, сохранив ручные правки побайтно"
    return 0
  fi
  local a ws
  for a in "${AGENTS[@]}"; do
    ws="$LAB/$a/.claude"
    [ -d "$ws" ] || { warn "$a: нет воркспейса — пропуск"; continue; }
    harness_preseed_identity "$ws" "$TARGET" "$a" || die "$a: посев идентичности не удался"
  done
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
agent_ready() {  # <agent>: поднялась ли tmux-сессия агента
  [ -n "${SWITCH_UNITCTL:-}" ] && return 0            # в тестах юниты замоканы
  local a="$1" i=0 max="${SWITCH_READY_WAIT:-60}"
  while [ "$i" -lt "$max" ]; do
    tmux has-session -t "=labops-$a" 2>/dev/null && return 0
    sleep 2; i=$((i + 2))
  done
  return 1
}

# ── Точка невозврата: стоп → флип → конвертация → рестарт ──────────
stop_all() {
  step "Пауза роя и остановка агентов ($CURRENT)"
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
# pii_agents — прокси каждого агента. После флипа (харнес уже codex) и до конвертации: порт из
# env-файла прокси попадает в config.toml. Отключённому агенту прокси настраиваем, но не держим
# запущенным: при включении агента его поднимет start-agent.sh (pii_proxy_revive).
pii_agents() {
  [ "$TARGET" = codex ] || return 0
  step "pii-proxy агентов"
  [ "$DRY_RUN" = "1" ] && { log "· (план) pii-setup.sh agent <id> для каждого агента"; return 0; }
  if [ "${SKIP_PII_PROXY:-0}" = "1" ]; then log "pii-proxy: пропущен (SKIP_PII_PROXY=1)"; return 0; fi
  local a
  for a in "${AGENTS[@]}"; do
    bash "$HERE/pii-setup.sh" agent "$a" || { warn "$a: pii-proxy не настроен"; return 1; }
  done
  for a in "${DISABLED[@]}"; do
    pii_unit_ctl disable --now "labops-pii-proxy@$a.service" >/dev/null 2>&1 || true
  done
  return 0
}
convert_all() {
  step "Конвертация воркспейсов → $TARGET (модель: $MODEL)"
  [ "$DRY_RUN" = "1" ] && { log "· (план) рендер конфигов $TARGET поверх воркспейсов (память сохраняется)"; return 0; }
  local a ws
  for a in "${AGENTS[@]}"; do
    ws="$LAB/$a/.claude"
    [ -d "$ws" ] || continue
    harness_render_agent "$a" "$TARGET" "$MODEL" >/dev/null || { warn "$a: рендер конфигов $TARGET не удался"; return 1; }
    if [ "$TARGET" = codex ]; then
      # Вход ChatGPT один на рой, у агента — ссылки на него (как в new-agent.sh): без них
      # start-agent.sh отказывает «Codex не вошёл в ChatGPT», хотя вход роя выполнен.
      codex_link_shared_auth "$a" || { warn "$a: общий вход ChatGPT не привязан"; return 1; }
    fi
    if [ "$TARGET" = claude ]; then
      harness_reverse_adapt_core "$ws" "$a" || warn "$a: обратная адаптация доков памяти не удалась"
    fi
  done
  return 0
}
restart_all() {
  step "Переподъём агентов на новый харнес и проверка готовности"
  [ "$DRY_RUN" = "1" ] && { log "· (план) SIGHUP watchdog каждого агента (exec → новый харнес) + ожидание готовности"; return 0; }
  local a
  for a in "${RUNNING[@]}"; do
    agent_ctl restart "$a" || { warn "$a: переподъём агента не удался"; return 1; }
  done
  for a in "${RUNNING[@]}"; do
    agent_ready "$a" || { warn "$a: агент не поднялся за ${SWITCH_READY_WAIT:-60}s"; return 1; }
  done
  return 0
}
# restore_agent <agent> — вернуть папки агента из бэкапа. В архив не входят node_modules (в том
# числе симлинк node_modules плагина) и .git, поэтому текущую папку не удаляем, а откладываем и
# переносим из неё ровно то, чего нет в архиве. Иначе после отката плагин канала не стартовал
# бы, а git-история в рабочей папке пропадала. Отложенная копия остаётся в бэкапе.
restore_agent() {
  local a="$1" aside="$BACKUP_DIR/replaced-$1" part path
  mkdir -p "$aside" || return 1
  for part in .claude .codex; do
    [ -e "$LAB/$a/$part" ] || continue
    mv "$LAB/$a/$part" "$aside/$part" || return 1
  done
  tar -C "$LAB" -xzf "$BACKUP_DIR/$a.tgz" || return 1
  while IFS= read -r -d '' path; do
    [ -e "$LAB/$a/$path" ] || [ -L "$LAB/$a/$path" ] && continue
    mkdir -p "$LAB/$a/$(dirname "$path")" && mv "$aside/$path" "$LAB/$a/$path" || return 1
  done < <(cd "$aside" && find . \( -name node_modules -o -name .git \) -prune -print0)
  return 0
}

# restore_proxy <agent> — прокси после отката: env-файл вернулся из бэкапа, но запущенный
# процесс держит настройки codex. Env-файла в бэкапе не было — юнит создан этим переходом.
restore_proxy() {
  local unit="labops-pii-proxy@$1.service"
  if [ -s "$(pii_proxy_env_file "$1")" ]; then
    pii_unit_ctl try-restart "$unit" >/dev/null 2>&1 || true
  else
    pii_unit_ctl disable --now "$unit" >/dev/null 2>&1 || true
  fi
}
rollback() {
  warn "СБОЙ перехода — откат из бэкапа $BACKUP_DIR"
  local a
  flip_to "$CURRENT" 2>/dev/null || true
  [ -f "$BACKUP_DIR/swarm.env" ] && cp -a "$BACKUP_DIR/swarm.env" "$LAB/shared/swarm.env"
  for a in "${AGENTS[@]}"; do
    if [ -f "$BACKUP_DIR/$a.tgz" ]; then
      restore_agent "$a" \
        || warn "$a: восстановление не удалось, прежняя папка — $BACKUP_DIR/replaced-$a"
    fi
    if [ "$TARGET" = codex ] && [ "${SKIP_PII_PROXY:-0}" != "1" ]; then restore_proxy "$a"; fi
  done
  for a in "${RUNNING[@]}"; do agent_ctl restart "$a" 2>/dev/null || true; done
  die "переход откатан к $CURRENT. Бэкап сохранён: $BACKUP_DIR"
}

# ── Конвейер перехода ─────────────────────────────────────────────
# Порядок важен: всё до флипа обратимо (при сбое просто die, рой не тронут, бэкап на месте);
# начиная со стопа — точка невозврата, любой сбой запускает автоматический откат.
backup_all
ensure_runtime
ensure_login
ensure_pii
preseed_all

stop_all    || rollback
flip_swarm  || rollback
pii_agents  || rollback
convert_all || rollback
restart_all || rollback

if [ "$DRY_RUN" = "1" ]; then
  log "dry-run завершён — изменений не внесено."
  exit 0
fi

step "Готово: $SCOPE, $CURRENT → $TARGET (модель: $MODEL)"
log "диалоговая история не переносится — агенты стартовали свежими сессиями; память в core/ цела, вспомнят через recall."
log "бэкап для отката: $BACKUP_DIR"
