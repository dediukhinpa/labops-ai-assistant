#!/usr/bin/env bash
#
# new-agent.sh — end-to-end создание нового labops-агента.
#
# Доводит до РАБОЧЕГО агента: воркспейс (agent-template) + второй мозг (токен)
# + Telegram-канал (бот) + голос (локальный voice-transcriber) + автостарт (systemd/watchdog) + smoke.
#
# Используется скиллом create-agent (см. SKILL.md). Можно запускать и напрямую.
#
# Зависимости (репозитории labops):
#   • labops-second-brain   — общий мозг (для выдачи токена агенту)
#   • labops-tg-plugin      — Telegram-канал (бот, голос, реакции)
#
# Переменные (любую можно передать заранее — тогда без вопроса):
#   AGENT_NAME PRIMARY_MODEL LANGUAGE
#   NEW_AGENT_ID (служебный id латиницей, если из имени он не получается: «Игорь» → igor)
#   NEW_AGENT_ROLE (роль словами оператора, если он описал её при создании; иначе у агента
#     заготовка «роль не задана», и роль оператор присылает самому агенту)
#   USER_MD_SOURCE (чей core/USER.md взять; по умолчанию — первого агента роя)
#   MCP_HOST (default: 127.0.0.1, colocated) AGENT_SCOPES
#   SECOND_BRAIN_MEMORY_URL/_MEMORY_ROUTER_URL/_AGENT_ROUTER_URL/_TASKS_URL (override for remote/reverse-proxy)
#   TELEGRAM_BOT_TOKEN TELEGRAM_ALLOWED_USER_IDS
#   NEW_AGENT_BEARER (готовый Bearer нового агента; иначе выдаётся сам)
#   NONINTERACTIVE=1 (не задавать вопросов -- только значения по умолчанию)
#   ENABLE_VOICE(=1) AUTOSTART(=1)
#   SECOND_BRAIN_DIR (для авто-выдачи токена)  TG_PLUGIN_DIR  CLAUDE_LAB

set -euo pipefail

# This script is almost always run FROM INSIDE an existing agent's session
# (by design: the Developer agent scaffolds the rest). That parent session's
# environment carries the parent's OWN per-agent identity — leaked in via the
# shared tmux server's global env (AGENT_ID, TELEGRAM_WEBHOOK_PORT,
# TELEGRAM_EXPECTED_BOT_ID, workspace/state paths, bearer, ...). If we inherit
# any of those, the NEW agent silently gets the parent's values: e.g. an
# inherited TELEGRAM_WEBHOOK_PORT=6000 makes the port-dedup guards below no-op,
# so the new agent's channel collides with the parent's port. These are all
# per-agent and must be derived fresh here (or taken only from explicit CLI/env
# the operator set for THIS run) — never inherited from the parent session.
# Operator-supplied inputs (AGENT_NAME/TELEGRAM_BOT_TOKEN/
# TELEGRAM_ALLOWED_USER_IDS/PRIMARY_MODEL/...) are intentionally NOT in this list.
#
# AGENT_BEARER остаётся в списке: из родительской сессии он прилетает ЧУЖОЙ, и
# унаследовать его нельзя. Но и задать токен заранее было невозможно -- unset
# срабатывал раньше шага 2, из-за чего ветка «токен уже есть» была недостижима,
# а вместе со сломанной автовыдачей это не оставляло НИ ОДНОГО неинтерактивного
# способа отдать токен. Для явного ввода оператора заведено отдельное имя:
# NEW_AGENT_BEARER -- его из родителя прилететь не может.
unset AGENT_ID AGENT_WORKSPACE AGENT_BEARER \
      TELEGRAM_WEBHOOK_PORT TELEGRAM_EXPECTED_BOT_ID TELEGRAM_WEBHOOK_TOKEN \
      TELEGRAM_STATE_DIR TELEGRAM_WORKSPACE_ROOT \
      TELEGRAM_MEMORY_WORKSPACE TELEGRAM_MEMORY_AGENT_LABEL 2>/dev/null || true

SKILL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SKILL_DIR/../.." && pwd)"
LAB_DIR="${CLAUDE_LAB:-$HOME/.claude-lab}"
# The skill is COPIED into ~/.claude-lab/shared/skills (orchestration/lib/skills.sh),
# where ../../ is the lab, not the repo; the copy records the repo it came from
# in ../.labops-repo, so a clone outside ~/labops-ai-assistant is still found.
# And even when run from a checkout, the standalone labops-agent-architecture clone may lag a whole generation
# behind the labops-ai-assistant monorepo (the source of truth) — an agent
# scaffolded from it would silently miss current hooks/scripts. Resolution
# The runtime copy counts only when OUR installer registered it (the root-owned
# runtime.conf). labops-web-app keeps its client runtime at the very same path
# and may be a generation behind, so the bare directory is not proof.
_RT_CONF="${LABOPS_RUNTIME_CONF:-/etc/labops/runtime.conf}"
_RT_DIR="${LABOPS_RUNTIME_DIR:-/opt/labops/ai-assistant}"
RUNTIME_ARCH_CAND=""
[ -f "$_RT_CONF" ] && RUNTIME_ARCH_CAND="$_RT_DIR/agent-architecture"

# order: explicit AGENT_ARCH_DIR → registered runtime copy
# (labops-runtime-deploy) → repo the copy came from → monorepo →
# script-relative → standalone.
#
# The registered copy outranks the .labops-repo marker on purpose (review
# 2026-09-20): `sync-skills.sh`, run from a checkout after a git pull, rewrites
# that marker to the checkout — and the next agent would then be scaffolded
# from a clone that can be deleted or switched to another branch, with its unit
# pointing there too. That is exactly what the copy exists to prevent.
for cand in "${AGENT_ARCH_DIR:-}" \
            "$RUNTIME_ARCH_CAND" \
            "$(cat "$SKILL_DIR/../.labops-repo" 2>/dev/null || true)" \
            "$HOME/labops-ai-assistant/agent-architecture" \
            "$REPO_DIR" \
            "$HOME/labops-agent-architecture"; do
  if [ -n "$cand" ] && [ -d "$cand/agent-template" ]; then REPO_DIR="$cand"; break; fi
done
AGENT_TEMPLATE="$REPO_DIR/agent-template"
ORCH_DIR="$REPO_DIR/orchestration"
# provision_plugin — приватная копия плагина в воркспейс (не симлинк: общий
# canonical cwd ломает MCP у второго агента, см. lib/plugin.sh)
# shellcheck source=../../orchestration/lib/plugin.sh
. "$ORCH_DIR/lib/plugin.sh"
# Распознавание экранов сессии: smoke ниже отличает «канал ещё поднимается» от
# «сессия стоит на гейте и не поднимется никогда».
# shellcheck source=../../orchestration/lib/pane.sh
. "$ORCH_DIR/lib/pane.sh"
# shellcheck source=../../orchestration/lib/dangerous-mode.sh
. "$ORCH_DIR/lib/dangerous-mode.sh"
# shellcheck source=../../orchestration/lib/model-choice.sh
. "$ORCH_DIR/lib/model-choice.sh"
# shellcheck source=../../orchestration/lib/sudo-compat.sh
. "$ORCH_DIR/lib/sudo-compat.sh"
# shellcheck source=../../orchestration/lib/agent-inputs.sh
. "$ORCH_DIR/lib/agent-inputs.sh"
# shellcheck source=../../orchestration/lib/operator-profile.sh
. "$ORCH_DIR/lib/operator-profile.sh"
# shellcheck source=../../orchestration/lib/channel-display.sh
. "$ORCH_DIR/lib/channel-display.sh"
# Харнес роя (claude|codex) выбран первым вопросом install.sh и записан в shared/swarm.env;
# новый агент его наследует и о нём не спрашивает. Codex: вход в ChatGPT общий на рой.
# shellcheck source=../../orchestration/lib/harness.sh
. "$ORCH_DIR/lib/harness.sh"
# shellcheck source=../../orchestration/lib/codex-watch.sh
. "$ORCH_DIR/lib/codex-watch.sh"
# shellcheck source=../../orchestration/lib/codex-install.sh
. "$ORCH_DIR/lib/codex-install.sh"
# shellcheck source=../../orchestration/lib/pii.sh
. "$ORCH_DIR/lib/pii.sh"
HARNESS="$(harness_current)" || { echo "не прочитать харнес роя ($(harness_swarm_env))" >&2; exit 1; }
# Нативный claude ставится в ~/.local/bin, но PATH туда правится только в
# ~/.bashrc — при запуске не-login шеллом (sudo -u ... -H bash ...) это не
# подхватывается. Подмешиваем явно, чтобы claude находился и здесь, и в
# smoke-проверках (шаг 7) ниже.
export PATH="$HOME/.local/bin:$PATH"

# say/ok/warn/die/step/note и ask_yn — общие для всей установки.
# shellcheck source=../../orchestration/lib/ui.sh
. "$ORCH_DIR/lib/ui.sh"
# NONINTERACTIVE=1 -- ни одного вопроса, только значения по умолчанию.
# И даже в обычном режиме EOF на stdin больше не фатален: `read` под set -e
# возвращал 1 на закрытом вводе и убивал установку ПОСЕРЕДИНЕ -- воркспейс уже
# создан, канала и юнита ещё нет. Теперь EOF просто означает «бери default».
# ASK_EOF=1 после вызова — ввода не было, взято значение по умолчанию.
ask()  { local __v="$1" __l="$2" __d="${3:-}" __i=""; ASK_EOF=0; if [ -n "${!__v:-}" ]; then return; fi
         if [ "${NONINTERACTIVE:-0}" = "1" ]; then
           printf -v "$__v" '%s' "$__d"
           printf "${UI_INFO}[=]${UI_RESET} %s: %s\n" "$__l" "${__d:-<пусто>}"
           return
         fi
         printf "${UI_INFO}[?]${UI_RESET} %s%s: " "$__l" "${__d:+ [$__d]}"; read -r __i || { __i=""; ASK_EOF=1; echo; }
         printf -v "$__v" '%s' "${__i:-$__d}"; }

# Backspace в терминале без iutf8 стирает один байт из двух у кириллической
# буквы, и в ответ уходит обрывок UTF-8 (так в модель агента попало
# "ы\xd1sonnet", 13.09.2026). iutf8 учит драйвер терминала стирать символ целиком.
if [ -t 0 ]; then stty iutf8 2>/dev/null || true; fi

echo "════════════════════════════════════════════"
echo "  labops · создание нового агента (end-to-end)"
echo "════════════════════════════════════════════"

# Что деградировало (агент создан, но часть функций недоступна) — печатаем в конце.
DEGRADED=()

# ── 0. Зависимости ──────────────────────────────────────────────
say "0. Проверка зависимостей"
[ -d "$AGENT_TEMPLATE" ] || die "agent-template не найден: $AGENT_TEMPLATE"
command -v curl >/dev/null || die "нужен curl"
command -v tmux >/dev/null || die "нужен tmux (рантайм агента живёт в tmux-сессии): apt-get install tmux"
command -v jq   >/dev/null || warn "jq не найден — smoke-проверки будут грубее"
# bun гоняет канал-сервер (bun ./src/server.ts) — без него агент создастся
# «зелёным», но канал молча не встанет (класс бага, пойманный на developer).
if ! command -v bun >/dev/null 2>&1 && [ ! -x "$HOME/.bun/bin/bun" ]; then
  DEGRADED+=("bun не найден — Telegram-канал не запустится: curl -fsSL https://bun.sh/install | bash, затем ln -s ~/.bun/bin/bun ~/.local/bin/bun")
  warn "bun не найден — канал агента не поднимется (см. итоговый DEGRADED-список)"
fi
if [ "$HARNESS" = "codex" ]; then
  # Рой на Codex: Claude Code, согласие на его режим без проверок и его вход не нужны.
  # Нужны codex (ставит install.sh, закреплённой версии) и общий вход роя в ChatGPT.
  ok "харнес роя: Codex"
  if ! pii_enabled; then
    die "агент на Codex без маскирования ПДн не ставится (SKIP_PII_PROXY=1): все запросы к модели идут через pii-proxy"
  fi
  if CODEX_FOUND="$(codex_bin)"; then
    ok "codex: $CODEX_FOUND"
    # Не отказ: агент может работать, но драйвер проверен только с закреплённой версией.
    if CODEX_GOT="$(codex_pinned_mismatch "$CODEX_FOUND")"; then
      warn "codex $CODEX_GOT, а закреплена $CODEX_PINNED_VERSION"
      DEGRADED+=("codex версии $CODEX_GOT вместо закреплённой $CODEX_PINNED_VERSION — драйвер с ней не проверен; поставьте закреплённую повторным запуском install.sh")
    fi
  else
    warn "codex не найден — агент не запустится"
    DEGRADED+=("codex не установлен — поставьте закреплённую версию повторным запуском install.sh")
  fi
  case "$(codex_auth_state_home "$(codex_shared_home)")" in
    chatgpt) ok "вход роя в ChatGPT есть ($(codex_shared_home))" ;;
    apikey)
      warn "Codex вошёл по API-ключу, а рой работает по подписке ChatGPT"
      DEGRADED+=("Codex вошёл по API-ключу вместо подписки ChatGPT — агент не запустится; $(codex_login_hint))") ;;
    none)
      warn "нет входа роя в ChatGPT — агент не запустится, пока не войдёте"
      DEGRADED+=("нет входа в ChatGPT — агент не подключится к модели; $(codex_login_hint)") ;;
    *) note "вход в ChatGPT проверить не удалось — проверьте позже: CODEX_HOME=$(codex_shared_home) codex login status" ;;
  esac
else
# Claude Code должен быть авторизован к модели (подписка Max/Pro).
# Без этого агент стартует под systemd, но не достучится до модели.
if command -v claude >/dev/null 2>&1; then
  ok "claude в PATH"
  echo "    Если агент ещё не авторизован — выполните разово (под пользователем агента):"
  echo "      claude --dangerously-skip-permissions        # войдите по ссылке в браузере, затем /exit"
else
  warn "claude не в PATH — поставьте: curl -fsSL https://claude.ai/install.sh | bash, затем 'claude --dangerously-skip-permissions'"
fi
# Режим без проверок. CLI спрашивает согласие на него при каждом старте сессии,
# пока оно не записано на машине (подробности и последствия —
# lib/dangerous-mode.sh). Записываем здесь, ДО старта сессии и без отдельного
# вопроса: решение владельца системы (12.09.2026). Основание — агент по
# устройству запускается только так (claude --dangerously-skip-permissions), это
# заложено в архитектуру и описано в README; отдельный вопрос ничего не решал —
# «нет» оставляло агента немым, а «да» было единственным рабочим ответом.
# Оператор видит строку ниже и может снять ключ в любой момент.
if dangerous_mode_accepted; then
  ok "режим без проверок уже подтверждён на этой машине"
elif dangerous_mode_record_consent; then
  ok "режим без проверок подтверждён для агентов этой машины ($DANGEROUS_MODE_SETTINGS)"
  echo "    Агент работает с --dangerously-skip-permissions: подтверждения перед"
  echo "    командами он не запрашивает. Отменить — уберите ключ"
  echo "    $DANGEROUS_MODE_KEY из $DANGEROUS_MODE_SETTINGS"
else
  warn "не удалось записать согласие в $DANGEROUS_MODE_SETTINGS"
  DEGRADED+=("согласие на режим без проверок не записалось — агент встанет на вопросе Bypass Permissions при старте: $(bypass_permissions_hint "labops-${AGENT_ID:-<агент>}")")
fi

# Персистентная tmux-сессия агента (start-agent.sh запускает "claude
# --dangerously-skip-permissions", БЕЗ -p) проверяет ~/.claude/.credentials.json
# и НЕ читает CLAUDE_CODE_OAUTH_TOKEN — подтверждено эмпирически. headless-путь
# (claude setup-token / claude -p) нигде в этой архитектуре не используется —
# все Claude-вызовы остаются в подписке. Файл на уровне $HOME (не на агента) —
# один вход на пользователя обслуживает всех его агентов, но здесь его не хватает.
if [ -f "$HOME/.claude/.credentials.json" ]; then
  ok "полноценная сессия Claude Code авторизована (\$HOME/.claude/.credentials.json)"
else
  warn "нет \$HOME/.claude/.credentials.json — tmux-сессия агента упрётся в экран логина"
  DEGRADED+=("нет полноценного входа в Claude Code (\$HOME/.claude/.credentials.json) — агент под systemd не подключится к модели; выполните разово: claude --dangerously-skip-permissions (войдите по ссылке, затем /exit)")
fi
fi

TG_PLUGIN_DIR="${TG_PLUGIN_DIR:-}"
# $REPO_DIR/../tg-plugin — соседний подпроект того же клона, где бы он ни лежал.
for cand in "$TG_PLUGIN_DIR" "$REPO_DIR/../tg-plugin" "$HOME/labops-ai-assistant/tg-plugin" "$HOME/labops-tg-plugin" "$LAB_DIR/shared/plugins/labops-tg-plugin" "$LAB_DIR/shared/plugins/labops-channel"; do
  [ -n "$cand" ] && [ -d "$cand/plugin" ] && TG_PLUGIN_DIR="$cand" && break
done
[ -n "$TG_PLUGIN_DIR" ] && ok "labops-tg-plugin: $TG_PLUGIN_DIR" || warn "labops-tg-plugin не найден — Telegram пропущу (задайте TG_PLUGIN_DIR)"
# Свежий клон плагина без node_modules — канал умирает молча при старте.
# Ставим зависимости здесь, а не надеемся, что кто-то уже сделал bun install.
# Битая ссылка node_modules из чужого $HOME даёт то же «нет каталога», но
# bun install её не переживает — убираем до проверки.
[ -n "$TG_PLUGIN_DIR" ] && clear_foreign_modules "$TG_PLUGIN_DIR/plugin"
if [ -n "$TG_PLUGIN_DIR" ] && [ ! -d "$TG_PLUGIN_DIR/plugin/node_modules" ]; then
  BUN_BIN="$(command -v bun || echo "$HOME/.bun/bin/bun")"
  if [ -x "$BUN_BIN" ]; then
    step "ставлю зависимости плагина (bun install в $TG_PLUGIN_DIR/plugin)"
    # Вывод сохраняем: прежний --silent прятал причину (нет сети, нет прав на
    # каталог), и оператор видел только «провалился».
    BUN_LOG="$(mktemp)"
    if ( cd "$TG_PLUGIN_DIR/plugin" && "$BUN_BIN" install ) >"$BUN_LOG" 2>&1; then
      ok "bun install: зависимости плагина установлены"
    else
      warn "bun install в $TG_PLUGIN_DIR/plugin не прошёл. Последние строки:"
      tail -n 15 "$BUN_LOG" | sed 's/^/      /'
      DEGRADED+=("bun install в $TG_PLUGIN_DIR/plugin провалился — канал не запустится (вывод: $BUN_LOG)")
    fi
  else
    DEGRADED+=("в $TG_PLUGIN_DIR/plugin нет node_modules, а bun недоступен — канал не запустится")
  fi
fi

# ── 1. Параметры агента ─────────────────────────────────────────
say "1. Конфигурация агента"
# Без живого ввода (скилл create-agent из Bash-инструмента) — проверить ответы
# до того, как создано хоть что-то; см. lib/agent-inputs.sh.
require_unattended_inputs
ask AGENT_NAME  "Имя агента — как к нему обращаться (напр. Developer, Friday, Игорь)" "Developer"
valid_agent_name "$AGENT_NAME" || die "имя: до 40 символов, без | & \\ и переводов строк"
# Роль и характер не спрашиваем: оператор пишет их в личный CLAUDE.md агента по уроку
# курса 07-claude-md. Если он уже описал роль, создающий агент передаёт её в NEW_AGENT_ROLE.
# Имя — как назвал оператор, а служебный id (папка, юнит, порт) — латиницей: из латинского
# имени он выводится сам, для «Игорь» его называют в NEW_AGENT_ID. Раньше id выводился из
# имени всегда, и агенту давали латинское имя вместо того, что сказал оператор.
AGENT_ID="${NEW_AGENT_ID:-$(derive_agent_id "$AGENT_NAME")}"
[ -n "$AGENT_ID" ] || ask AGENT_ID "Служебный id латиницей — папка, юнит (напр. igor)" ""
valid_agent_id "$AGENT_ID" || die "id агента: только латиница/цифры/дефис, ≤31 (NEW_AGENT_ID=…)"
# Выше всё посчитано для харнеса роя. Агента со своим харнесом (switch-harness.sh --agent)
# пересоздание перевело бы на чужие конфиги — отказываем, пока ничего не изменено.
[ "$(harness_current "$AGENT_ID")" = "$HARNESS" ] \
  || die "у агента $AGENT_ID свой харнес: сначала верните его: switch-harness.sh $HARNESS --agent $AGENT_ID"
# Идемпотентность: не затираем уже существующего агента молча.
if [ -d "$LAB_DIR/$AGENT_ID/.claude" ] && [ "${REUSE_EXISTING:-0}" != "1" ]; then
  die "агент '$AGENT_ID' уже существует ($LAB_DIR/$AGENT_ID/.claude). Выберите другое имя, либо REUSE_EXISTING=1 чтобы донастроить поверх (существующие файлы не перезапишутся)."
fi
# Спрашиваем АЛИАС, а не версию. Алиас резолвит сам Claude Code при старте
# сессии и всегда даёт последнюю модель своего уровня, поэтому подсказку не
# нужно править с каждым релизом. Раньше здесь стояло «opus = Opus 4.8» —
# и устарело молча. Полное имя тоже принимается: им закрепляют конкретную
# версию, когда обновление модели нежелательно.
if [ "$HARNESS" = "codex" ]; then
  ask PRIMARY_MODEL  "Модель Codex — алиас линейки (astra / sol / terra) либо полный слаг для закрепления версии" "$MODEL_CHOICE_DEFAULT"
else
ask PRIMARY_MODEL    "Модель — алиас последней (fable / opus / sonnet) либо полное имя для закрепления версии" "sonnet"
fi
# Haiku не отвечает через reply канала — агент молчит в Telegram при зелёной
# установке. Спрашиваем подтверждение, см. lib/model-choice.sh.
confirm_primary_model
# Профиль оператора общий: у второго и следующих агентов USER.md копируется у первого,
# и язык из него не переспрашивается (см. lib/operator-profile.sh). Обращение не
# спрашивается вовсе: его пишет урок курса 08-user-md.
USER_MD_FROM="$(operator_profile_source "$LAB_DIR" "$AGENT_ID")"
if [ -n "$USER_MD_FROM" ]; then
  ok "профиль оператора (USER.md) возьму у первого агента: $USER_MD_FROM"
  [ -n "${LANGUAGE:-}" ] || LANGUAGE="$(operator_profile_language "$USER_MD_FROM")"
fi
ask LANGUAGE "Язык ответов" "Russian"
# Первый агент роя — разработчик (идентичность как всегда: код, git, деплой); следующих он
# заводит под роль оператора: её текст из NEW_AGENT_ROLE, а без него — «роль не задана».
if [ -n "$USER_MD_FROM" ]; then AGENT_PROFILE=custom; else AGENT_PROFILE=developer; fi
if [ -n "${NEW_AGENT_ROLE:-}" ]; then
  ok "роль со слов оператора запишу в идентичность агента"
elif [ "$AGENT_PROFILE" = "custom" ]; then
  note "роль не передана (NEW_AGENT_ROLE) — агент попросит оператора её описать"
fi
# Второй мозг всегда колоцирован на этом же VPS, без reverse proxy — прямые
# host:port URL на дефолтных портах, без вопроса. Переопределяется через
# MCP_HOST (другой хост) или напрямую SECOND_BRAIN_*_URL (напр. свой домен+proxy).
: "${MCP_HOST:=127.0.0.1}"
MCP_HOST="${MCP_HOST%/}"
: "${MCP_MEMORY_PORT:=5001}"
: "${MCP_MEMORY_ROUTER_PORT:=5002}"
: "${MCP_AGENT_ROUTER_PORT:=5000}"
: "${MCP_TASKS_PORT:=5003}"
: "${SECOND_BRAIN_MEMORY_URL:=http://${MCP_HOST}:${MCP_MEMORY_PORT}/mcp}"
: "${SECOND_BRAIN_MEMORY_ROUTER_URL:=http://${MCP_HOST}:${MCP_MEMORY_ROUTER_PORT}/mcp}"
: "${SECOND_BRAIN_AGENT_ROUTER_URL:=http://${MCP_HOST}:${MCP_AGENT_ROUTER_PORT}/mcp}"
: "${SECOND_BRAIN_TASKS_URL:=http://${MCP_HOST}:${MCP_TASKS_PORT}/mcp}"
# task-board -- доска задач (services/task_mcp/server.py::TASKS_WRITE_SCOPE);
# без него агент видит задачу, но не может её взять и закрыть.
# error-patterns -- CLAUDE.md.template прямо велит агенту писать
# «decisions/error-patterns to memory», а права на это не выдавалось никому:
# оба скоупа приходилось доливать вручную после установки.
# personal/projects/daily -- create_personal_note, create_project_note и
# append_daily_log входят в набор core, агент их видит, но без этих скоупов
# каждый вызов кончался отказом в доступе (решение оператора, 17.09.2026).
# external снят в second-brain миграцией 011: в наборе core туда не писал ни
# один инструмент.
: "${AGENT_SCOPES:=decisions,knowledge,inbox,error-patterns,task-board,personal,projects,daily}"

# ── 2. Токен второго мозга ──────────────────────────────────────
say "2. Токен во втором мозге"
# Валидируем в отдельную переменную и присваиваем результат ПОСЛЕ цикла —
# если SECOND_BRAIN_DIR пришёл предустановленным (напр. из install.sh,
# который экспортирует путь клонированного репо, не проверяя venv), а ни
# один кандидат не прошёл проверку, SECOND_BRAIN_DIR должен стать пустым,
# а не тихо остаться на невалидном значении.
_SB_FOUND=""
for cand in "${SECOND_BRAIN_DIR:-}" /opt/second_brain "$HOME/labops-second-brain"; do
  if [ -n "$cand" ] && [ -x "$cand/.venv/bin/python" ] && [ -f "$cand/scripts/issue-agent-token.py" ]; then
    _SB_FOUND="$cand"
    break
  fi
done
SECOND_BRAIN_DIR="$_SB_FOUND"
# Явно переданный оператором токен имеет приоритет над автовыдачей.
AGENT_BEARER="${NEW_AGENT_BEARER:-${AGENT_BEARER:-}}"

# issue-agent-token.py читает $SECOND_BRAIN_DIR/.env с доступом к БД, а он
# 0600 second_brain:second_brain. Агенты ходят под своим пользователем, поэтому
# ПРЯМОЙ вызов venv-питона падал с PermissionError -- канонический сценарий
# «Developer раскатывает остальных» упирался в это на втором шаге. Порядок
# теперь как в labops-second-brain/docs/setup.md: сперва sudo -u second_brain,
# и лишь потом прямой вызов (он сработает, если установку ведёт root/владелец).
# 20.09.2026: на сервере клиента ни один из этих путей не работал — правило
# sudo на issue-agent-token.py заводилось только руками, и новый агент
# поднимался с CHANGE_ME вместо токена, то есть без общей памяти. Теперь
# первым идёт root-хелпер, который ставит установщик мозга: он сам проверяет
# имя агента и скоупы, поэтому право на него узкое.
LABOPS_TOKEN_HELPER="${LABOPS_TOKEN_HELPER:-/usr/local/sbin/labops-issue-agent-token}"

issue_token() {
  local err_file="$1"
  if [ -x "$LABOPS_TOKEN_HELPER" ]; then
    if [ "$(id -u)" -eq 0 ]; then
      "$LABOPS_TOKEN_HELPER" "$AGENT_ID" "$AGENT_SCOPES" 2>>"$err_file" | tail -1 && return 0
    elif sudo -n "$LABOPS_TOKEN_HELPER" "$AGENT_ID" "$AGENT_SCOPES" 2>>"$err_file" | tail -1; then
      return 0
    fi
  fi
  # Дальше — только если мозг лежит рядом и его каталог читается.
  [ -n "$SECOND_BRAIN_DIR" ] || return 1
  if sudo -n -u second_brain "$SECOND_BRAIN_DIR/.venv/bin/python" \
       "$SECOND_BRAIN_DIR/scripts/issue-agent-token.py" \
       --agent "$AGENT_ID" --scopes "$AGENT_SCOPES" 2>>"$err_file" | tail -1; then
    return 0
  fi
  "$SECOND_BRAIN_DIR/.venv/bin/python" "$SECOND_BRAIN_DIR/scripts/issue-agent-token.py" \
    --agent "$AGENT_ID" --scopes "$AGENT_SCOPES" 2>>"$err_file" | tail -1
}

if [ -z "${AGENT_BEARER:-}" ] && { [ -n "$SECOND_BRAIN_DIR" ] || [ -x "$LABOPS_TOKEN_HELPER" ]; }; then
  if [ -x "$LABOPS_TOKEN_HELPER" ]; then
    ok "Выдаю токен через $LABOPS_TOKEN_HELPER"
  else
    ok "Выдаю токен через $SECOND_BRAIN_DIR/scripts/issue-agent-token.py"
  fi
  _tok_err="$(mktemp)"
  AGENT_BEARER="$(issue_token "$_tok_err" || true)"
  if [ -z "${AGENT_BEARER:-}" ]; then
    # Настоящую причину раньше съедал 2>/dev/null, и оператор видел голое
    # «не удалось» без единой подсказки, куда смотреть.
    warn "не удалось выдать токен автоматически. Причина:"
    sed -e 's/^/      /' "$_tok_err" | tail -5
    if [ -x "$LABOPS_TOKEN_HELPER" ]; then
      warn "выдайте вручную: sudo $LABOPS_TOKEN_HELPER $AGENT_ID '$AGENT_SCOPES'"
    else
      warn "на хосте мозга поставьте хелпер (sudo bash scripts/install.sh) или выдайте вручную:"
      echo "        sudo -u second_brain $SECOND_BRAIN_DIR/.venv/bin/python \\"
      echo "        $SECOND_BRAIN_DIR/scripts/issue-agent-token.py --agent $AGENT_ID --scopes '$AGENT_SCOPES'"
    fi
    echo "      и передайте его сюда через NEW_AGENT_BEARER=<токен>"
    echo "      либо после выдачи: sudo bash ${SECOND_BRAIN_DIR:-/opt/second_brain}/scripts/connect-agents.sh"
    echo "      (он впишет токен и в agent.env, и в .mcp.json — одного agent.env не хватает)"
  fi
  rm -f "$_tok_err"
fi
if [ -z "${AGENT_BEARER:-}" ]; then
  if [ -n "$SECOND_BRAIN_DIR" ]; then
    # second_brain установлен локально, но автовыдача не сработала — токен
    # мог быть выдан вручную на другом хосте, есть смысл спросить.
    ask AGENT_BEARER "Bearer-токен агента (issue-agent-token.py на VPS мозга)" "CHANGE_ME"
  else
    # second_brain не найден вообще — это ожидаемо при первой установке
    # (second_brain по канону ставится третьим репозиторием). Не варн, не
    # DEGRADED — просто ставим плейсхолдер, это не "дыра", а штатный порядок.
    AGENT_BEARER="CHANGE_ME"
  fi
fi
if [ "$AGENT_BEARER" = "CHANGE_ME" ] && { [ -n "$SECOND_BRAIN_DIR" ] || [ -x "$LABOPS_TOKEN_HELPER" ]; }; then
  # А вот это уже нештатно: second_brain НАЙДЕН локально, но токен всё равно
  # не выдался (ни авто, ни вручную на вопрос) — стоит явно подсветить.
  if [ -x "$LABOPS_TOKEN_HELPER" ]; then
    _tok_cmd="sudo $LABOPS_TOKEN_HELPER $AGENT_ID '$AGENT_SCOPES'"
  else
    _tok_cmd="sudo -u second_brain $SECOND_BRAIN_DIR/.venv/bin/python $SECOND_BRAIN_DIR/scripts/issue-agent-token.py --agent $AGENT_ID --scopes '$AGENT_SCOPES'"
  fi
  # Токен лежит В ДВУХ местах: agent.env (его читают хуки через окружение) и
  # .mcp.json (его читает сама сессия). Правка только agent.env оставляет в
  # .mcp.json «Bearer CHANGE_ME», и агент продолжает получать 401 — именно на
  # это наступали после ручной выдачи токена. Поэтому советуем connect-agents.sh:
  # он правит оба файла, дописывает недостающие серверы и доливает скоупы.
  if [ -n "$SECOND_BRAIN_DIR" ] && [ -f "$SECOND_BRAIN_DIR/scripts/connect-agents.sh" ]; then
    _fix_cmd="sudo bash $SECOND_BRAIN_DIR/scripts/connect-agents.sh"
  else
    _fix_cmd="выдайте токен ($_tok_cmd) и впишите его И в $LAB_DIR/$AGENT_ID/.claude/agent.env (AGENT_BEARER=...), И в $LAB_DIR/$AGENT_ID/.claude/.mcp.json (Bearer ...)"
  fi
  DEGRADED+=("нет реального Bearer-токена — агент поднимется без общей памяти. Починить: $_fix_cmd, затем перезапустить сервис агента")
fi

# ── 3. Скаффолд воркспейса (agent-template, неинтерактивно) ──────
say "3. Скаффолд воркспейса"
# Копия профиля ДО шаблонов: fill_template пропускает существующий файл, и свежий
# шаблон USER.md не ложится поверх профиля первого агента.
if [ -n "$USER_MD_FROM" ]; then
  operator_profile_copy "$USER_MD_FROM" "$LAB_DIR/$AGENT_ID/.claude" \
    || warn "не удалось скопировать $USER_MD_FROM — у агента будет пустой шаблон USER.md"
fi
# Codex: адрес pii-proxy вписывается в config.toml при рендере, поэтому прокси агента
# поднимается ДО него (у Claude — после, правкой settings.json на шаге 3b).
if [ "$HARNESS" = "codex" ]; then
  say "3a. Маскирование ПДн (pii-proxy) — до рендера: его адрес нужен config.toml"
  CLAUDE_LAB="$LAB_DIR" bash "$ORCH_DIR/pii-setup.sh" agent "$AGENT_ID" \
    || die "pii-proxy агента не установлен — агент на Codex без него не ставится. Починить: bash $ORCH_DIR/pii-setup.sh host && CLAUDE_LAB=$LAB_DIR bash $ORCH_DIR/pii-setup.sh agent $AGENT_ID, затем повторить с REUSE_EXISTING=1"
  PII_PROXY_URL="http://127.0.0.1:$(CLAUDE_LAB="$LAB_DIR" pii_proxy_port "$AGENT_ID")"
  export PII_PROXY_URL
  ok "агент ходит в модель через pii-proxy: $PII_PROXY_URL"
fi
NONINTERACTIVE=1 AGENT_NAME="$AGENT_NAME" NEW_AGENT_ID="$AGENT_ID" LANGUAGE="$LANGUAGE" \
  AGENT_PROFILE="$AGENT_PROFILE" NEW_AGENT_ROLE="${NEW_AGENT_ROLE:-}" \
  PRIMARY_MODEL="$PRIMARY_MODEL" \
  MCP_HOST="$MCP_HOST" \
  SECOND_BRAIN_MEMORY_URL="$SECOND_BRAIN_MEMORY_URL" \
  SECOND_BRAIN_MEMORY_ROUTER_URL="$SECOND_BRAIN_MEMORY_ROUTER_URL" \
  SECOND_BRAIN_AGENT_ROUTER_URL="$SECOND_BRAIN_AGENT_ROUTER_URL" \
  SECOND_BRAIN_TASKS_URL="$SECOND_BRAIN_TASKS_URL" \
  AGENT_BEARER="$AGENT_BEARER" AGENT_SCOPES="$AGENT_SCOPES" \
  bash "$AGENT_TEMPLATE/install.sh"
WORKSPACE="$LAB_DIR/$AGENT_ID/.claude"
[ -d "$WORKSPACE" ] || die "воркспейс не создан: $WORKSPACE"
ok "воркспейс: $WORKSPACE"
if [ "$HARNESS" = "codex" ]; then
  if CLAUDE_LAB="$LAB_DIR" codex_link_shared_auth "$AGENT_ID"; then
    ok "вход в ChatGPT — общий вход роя ($(CLAUDE_LAB="$LAB_DIR" codex_shared_home))"
  else
    DEGRADED+=("не удалось связать вход агента с общим входом роя — агент не подключится к модели")
  fi
fi

# Токен → на ДИСК, всегда. install.sh пропускает уже существующие файлы
# (fill_template / agent.env), поэтому при REUSE_EXISTING=1 свежевыданный
# AGENT_BEARER оставался только в памяти: smoke проходил зелёным, а в
# .mcp.json/agent.env лежал CHANGE_ME — recall и MCP мозга молча не работали.
# Здесь досинхронизируем оба файла, если реальный токен туда не попал.
if [ -n "${AGENT_BEARER:-}" ] && [ "$AGENT_BEARER" != "CHANGE_ME" ]; then
  if [ -f "$WORKSPACE/agent.env" ] && ! grep -qF "$AGENT_BEARER" "$WORKSPACE/agent.env"; then
    cp -p "$WORKSPACE/agent.env" "$WORKSPACE/agent.env.bak-reissue"
    sed -i -E "s|^(export +)?AGENT_BEARER=.*|export AGENT_BEARER=\"$AGENT_BEARER\"|" "$WORKSPACE/agent.env"
    chmod 600 "$WORKSPACE/agent.env"
    ok "agent.env: обновлён AGENT_BEARER (бэкап agent.env.bak-reissue)"
  fi
  if [ -f "$WORKSPACE/.mcp.json" ] && ! grep -qF "$AGENT_BEARER" "$WORKSPACE/.mcp.json"; then
    cp -p "$WORKSPACE/.mcp.json" "$WORKSPACE/.mcp.json.bak-reissue"
    sed -i -E "s|(\"Authorization\"[[:space:]]*:[[:space:]]*\")Bearer [^\"]*|\\1Bearer $AGENT_BEARER|g" "$WORKSPACE/.mcp.json"
    chmod 600 "$WORKSPACE/.mcp.json"
    ok ".mcp.json: обновлён Bearer во всех серверах (бэкап .mcp.json.bak-reissue)"
  fi
fi

# ── 3b. Маскирование ПДн: свой pii-proxy агента ──────────────────
# По умолчанию ВКЛЮЧЕНО: ANTHROPIC_BASE_URL в settings.json указывает на локальный прокси
# агента (молчит прокси - агент работает напрямую с предупреждением, см. lib/pii.sh). Шаг
# стоит ДО автостарта (шаг 6), чтобы первый запуск агента уже шёл через прокси. Сбой не обрывает создание, но
# попадает в список «Что НЕ работает»: иначе агент молча ушёл бы в модель напрямую.
say "3b. Маскирование ПДн (pii-proxy)"
if [ "$HARNESS" = "codex" ]; then
  note "pii-proxy агента уже поднят на шаге 3a"
elif pii_enabled; then
  if CLAUDE_LAB="$LAB_DIR" bash "$ORCH_DIR/pii-setup.sh" agent "$AGENT_ID"; then
    ok "агент ходит в модель через pii-proxy"
  else
    DEGRADED+=("pii-proxy не установлен: агент пойдёт в модель НАПРЯМУЮ, ПДн не маскируются. Починить: bash $ORCH_DIR/pii-setup.sh host && CLAUDE_LAB=$LAB_DIR bash $ORCH_DIR/pii-setup.sh agent $AGENT_ID")
  fi
else
  warn "SKIP_PII_PROXY=1: маскирование ПДн ОТКЛЮЧЕНО - агент пойдёт в модель напрямую,"
  warn "персональные данные уйдут провайдеру немаскированными (152-ФЗ)."
  DEGRADED+=("маскирование ПДн отключено (SKIP_PII_PROXY=1): данные уходят в модель без псевдонимизации")
fi

# ── 4. Telegram-канал (бот) ─────────────────────────────────────
say "4. Telegram-канал"
if [ -n "$TG_PLUGIN_DIR" ]; then
  STATE_DIR="$LAB_DIR/shared/state/$AGENT_ID/telegram"
  CH_ENV="$STATE_DIR/channel.env"
  if [ -z "${TELEGRAM_BOT_TOKEN:-}" ] && grep -qs '^TELEGRAM_BOT_TOKEN=.\+' "$CH_ENV" 2>/dev/null; then
    # У этого агента уже есть рабочий channel.env (напр. REUSE_EXISTING=1
    # донастройка) — не переспрашиваем токен и не трогаем файл, чтобы не
    # сдвинуть webhook-порт (см. ниже) и не заставлять вводить токен заново.
    ok "Telegram: channel.env уже настроен ($CH_ENV) — переиспользую как есть"
    provision_plugin "$TG_PLUGIN_DIR" "$WORKSPACE" \
      && ok "плагин развёрнут в воркспейс (приватная копия)" \
      || warn "не удалось развернуть плагин в воркспейс"
  else
  if [ -z "${TELEGRAM_BOT_TOKEN:-}" ]; then
    echo "  Нужен отдельный Telegram-бот для этого агента. Если ещё нет:"
    echo "   1) В Telegram откройте @BotFather → /newbot → задайте имя и @username"
    echo "   2) Скопируйте выданный токен (вид 123456789:AAH... — это секрет)"
    echo "   3) Свой user_id узнайте у @userinfobot (число). Для групп chat_id"
    echo "      отрицательный и начинается с -100."
  fi
  ask TELEGRAM_BOT_TOKEN "Токен Telegram-бота (@BotFather → /newbot)" ""
  if [ -n "${TELEGRAM_BOT_TOKEN:-}" ]; then
    # Валидация формата: опечатка в user_id (нецифра/пробел) раньше проходила
    # молча — бот игнорировал оператора без единого предупреждения (кейс
    # developer: 24546645 вместо 124546645 не поймать, но мусор — поймаем).
    # Пустой allowlist больше не принимается: раньше это была строка в сводке,
    # а бот тем временем отвечал всем (см. lib/agent-inputs.sh).
    while :; do
      ask TELEGRAM_ALLOWED_USER_IDS "Ваш Telegram user_id (у @userinfobot)" ""
      valid_allowlist "${TELEGRAM_ALLOWED_USER_IDS:-}" && break
      if [ -z "${TELEGRAM_ALLOWED_USER_IDS:-}" ]; then
        warn "без user_id бот будет отвечать всем, кто его найдёт, а агент выполняет команды на сервере"
      else
        warn "user_id '$TELEGRAM_ALLOWED_USER_IDS' не похож на id (цифры через запятую, для групп с -100)"
      fi
      if [ "$ASK_EOF" = "1" ] || ! input_is_live; then
        die "задайте TELEGRAM_ALLOWED_USER_IDS и запустите снова (REUSE_EXISTING=1 — донастроить созданное)"
      fi
      TELEGRAM_ALLOWED_USER_IDS=""
    done
    BOT_ID="${TELEGRAM_BOT_TOKEN%%:*}"
    # Уникальный webhook-порт: если у ЭТОГО агента уже был channel.env (напр.
    # обновление токена при REUSE_EXISTING=1) — берём его же порт, а не ищем
    # новый (иначе порт агента "уезжает" при каждой донастройке). Иначе —
    # первый свободный от 6000 — и по channel.env роя, и по слушающим портам хоста
    # (pick_webhook_port в lib/agent-inputs.sh).
    if [ -z "${TELEGRAM_WEBHOOK_PORT:-}" ]; then
      TELEGRAM_WEBHOOK_PORT="$(grep -oP '^TELEGRAM_WEBHOOK_PORT=\K[0-9]+' "$CH_ENV" 2>/dev/null || true)"
    fi
    if [ -z "${TELEGRAM_WEBHOOK_PORT:-}" ]; then
      TELEGRAM_WEBHOOK_PORT="$(pick_webhook_port "$LAB_DIR")" \
        || die "нет свободного webhook-порта в диапазоне ${WEBHOOK_PORT_BASE}+${WEBHOOK_PORT_SPAN}"
    fi
    mkdir -p "$STATE_DIR"
    umask 077
    # Имя агента задаёт человек, и пробел в нём («LabOps App») превращал строку
    # channel.env в команду: сорсинг падал с «App: command not found», сессия не
    # поднималась вообще, канал не занимал порт (замер 09.09.2026). Кавычим
    # ТОЛЬКО это значение: остальные — идентификаторы, пути и порт, пробелов в
    # них нет, а сам порт читается отсюда регуляркой `=\K[0-9]+` (см. выше) и
    # сравнивается по `=<порт>$` при поиске свободного — кавычки сломали бы обе.
    AGENT_NAME_QUOTED="'$(printf '%s' "$AGENT_NAME" | sed "s/'/'\\\\''/g")'"
    cat > "$CH_ENV" <<ENV
TELEGRAM_BOT_TOKEN=$TELEGRAM_BOT_TOKEN
TELEGRAM_EXPECTED_BOT_ID=$BOT_ID
TELEGRAM_ALLOWED_USER_IDS=${TELEGRAM_ALLOWED_USER_IDS:-}
TELEGRAM_ALLOWED_CHAT_IDS=${TELEGRAM_ALLOWED_USER_IDS:-}
TELEGRAM_WORKSPACE_ROOT=$WORKSPACE
AGENT_ID=$AGENT_ID
TELEGRAM_STATE_DIR=$STATE_DIR
TELEGRAM_WEBHOOK_HOST=127.0.0.1
TELEGRAM_WEBHOOK_PORT=${TELEGRAM_WEBHOOK_PORT:-6000}
TELEGRAM_MEMORY_ENABLED=true
TELEGRAM_MEMORY_WORKSPACE=$WORKSPACE
TELEGRAM_MEMORY_AGENT_LABEL=$AGENT_NAME_QUOTED
TELEGRAM_MEMORY_SOURCE_TAG=tg
ENV
    chmod 600 "$CH_ENV"
    ok "channel.env: $CH_ENV (chmod 600)"
    # привязать плагин в воркспейс (расположение важно — см. docs tg-plugin)
    provision_plugin "$TG_PLUGIN_DIR" "$WORKSPACE" \
      && ok "плагин развёрнут в воркспейс (приватная копия)" \
      || warn "не удалось развернуть плагин в воркспейс"
  else
    warn "токен бота не задан — Telegram пропущен (агент пока без чата)"
    DEGRADED+=("Telegram не настроен (нет токена) — агент текстовый только локально, в чат не пишет")
  fi
  fi

  # Внутренний HTTP-эндпойнт плагина (/hooks/agent) — то, чем agent-to-agent
  # задачи (second_brain webhook) кладутся прямо в уже запущенную сессию, без
  # спавна отдельного claude-процесса (см. webhook-listener в labops-tg-plugin).
  # Выключен по умолчанию (config.webhook.enabled=false, только через
  # config.json — ENV его не переключает) и требует TELEGRAM_WEBHOOK_TOKEN —
  # ни то, ни другое channel.env выше не пишет. Добавляем отдельно и
  # идемпотентно: не трогаем уже сгенерированный токен при повторном запуске
  # (REUSE_EXISTING=1), работает и для уже настроенного, и для свежего agent.env.
  if [ -f "$CH_ENV" ]; then
    if ! grep -qs '^TELEGRAM_WEBHOOK_TOKEN=.\+' "$CH_ENV"; then
      WEBHOOK_TOKEN_VAL="$(openssl rand -hex 32 2>/dev/null \
        || python3 -c 'import secrets; print(secrets.token_hex(32))' 2>/dev/null \
        || od -An -tx1 -N32 /dev/urandom | tr -d ' \n')"
      umask 077
      printf 'TELEGRAM_WEBHOOK_TOKEN=%s\n' "$WEBHOOK_TOKEN_VAL" >> "$CH_ENV"
      ok "TELEGRAM_WEBHOOK_TOKEN сгенерирован и добавлен в $CH_ENV"
    fi
    # webhook-listener (labops-tg-plugin, отдельный Python-процесс) читает
    # секрет как плоский файл (та же схема, что WEBHOOK_BEARER_FILE и т.п.),
    # не парсит channel.env — дублируем значение туда же, идемпотентно.
    WEBHOOK_TOKEN_FILE="$STATE_DIR/webhook-token"
    if [ ! -f "$WEBHOOK_TOKEN_FILE" ]; then
      umask 077
      grep -oP '^TELEGRAM_WEBHOOK_TOKEN=\K.+' "$CH_ENV" > "$WEBHOOK_TOKEN_FILE"
      chmod 600 "$WEBHOOK_TOKEN_FILE"
      ok "webhook-token (плоский файл для webhook-listener): $WEBHOOK_TOKEN_FILE"
    fi
    CONFIG_JSON="$STATE_DIR/config.json"
    # Ещё и status.suppress_typing_bubble=false. Плагин по умолчанию прячет
    # бабл «Печатает…» и ждёт, что вместо него карточку прогресса нарисуют
    # хуки Claude Code, шлющие события в /hooks/agent. В агентском флоу этих
    # хуков нет: settings.json воркспейса держит только heartbeat и память, а
    # install-hooks.sh — ручной шаг (tg-plugin/plugin/docs/progress-reporter-setup.md).
    # Без явного false у свежего агента в чате не появляется НИКАКОГО статуса,
    # пока он думает. Явный true оператора не трогаем (`//=`).
    if [ ! -f "$CONFIG_JSON" ]; then
      umask 077
      printf '{"webhook": {"enabled": true}, "status": {"suppress_typing_bubble": false}}\n' > "$CONFIG_JSON"
      ok "config.json: webhook.enabled=true, статус «Печатает…» включён ($CONFIG_JSON)"
    elif command -v jq >/dev/null 2>&1; then
      TMP_CFG="$(mktemp)"
      if jq '.webhook.enabled = true | .status.suppress_typing_bubble //= false' \
           "$CONFIG_JSON" > "$TMP_CFG" 2>/dev/null; then
        if cmp -s "$TMP_CFG" "$CONFIG_JSON"; then
          rm -f "$TMP_CFG"
        else
          mv "$TMP_CFG" "$CONFIG_JSON"
          chmod 600 "$CONFIG_JSON"
          ok "config.json обновлён: webhook.enabled=true, статус «Печатает…» включён ($CONFIG_JSON)"
        fi
      else
        rm -f "$TMP_CFG"
        warn "не удалось обновить $CONFIG_JSON через jq — проверьте вручную webhook.enabled=true и status.suppress_typing_bubble=false"
      fi
    else
      warn "config.json уже существует и jq недоступен — проверьте вручную, что webhook.enabled=true и status.suppress_typing_bubble=false в $CONFIG_JSON"
    fi
    # Что видно в чате во время работы (плашка активности, прогресс, зеркало задач) — как
    # у первого агента роя: выключенная оператором плашка не возвращается у новых агентов.
    # Явно заданное в config.json этого агента не трогаем (см. lib/channel-display.sh).
    if DISPLAY_TAKEN="$(channel_display_inherit "$(channel_display_source "$LAB_DIR" "$AGENT_ID")" "$CONFIG_JSON")"; then
      [ -z "$DISPLAY_TAKEN" ] || ok "config.json: показ в чате как у первого агента — $DISPLAY_TAKEN"
    else
      warn "не удалось перенести настройки показа в $CONFIG_JSON — плашка активности по умолчанию"
    fi
  fi
else
  warn "tg-plugin недоступен — пропускаю Telegram"
  DEGRADED+=("labops-tg-plugin не установлен — у агента НЕТ Telegram-чата; поставьте репозиторий и перезапустите этот шаг")
fi

# ── 5. Голос (local-voice) ──────────────────────────────────────
# Расшифровка идёт ЛОКАЛЬНО (сервис voice-transcriber на 127.0.0.1): голос может
# содержать ПДн, во внешние сервисы он не уходит. Здесь только токен сервиса.
say "5. Голос"
ENABLE_VOICE="${ENABLE_VOICE:-1}"
if [ "$ENABLE_VOICE" = "1" ]; then
  VOICE_FILE="$LAB_DIR/shared/secrets/voice-transcriber-token"
  if [ -f "$VOICE_FILE" ] || [ -n "${VOICE_TRANSCRIBER_TOKEN:-}" ]; then
    ok "local-voice: токен найден — голосовые будут расшифровываться локально"
  else
    # Токен не спрашиваем: его кладёт install.sh, когда ставит сервис голоса (шаг
    # «Голос», lib/voice-install.sh). Нет токена — сервис не поставлен, и взять токен
    # оператору неоткуда; вопрос только оставлял голос выключенным.
    warn "нет токена сервиса голоса — голос подключится позже, текст работает сразу"
    DEGRADED+=("голос выключен: сервис расшифровки не поставлен — перезапустите установку (шаг «Голос»), токен ляжет в $VOICE_FILE сам; текст работает")
  fi
fi

# ── 6. Автостарт (systemd + watchdog) ───────────────────────────
say "6. Автостарт"
AUTOSTART="${AUTOSTART:-1}"
UNIT_TMPL="$REPO_DIR/systemd/claude-agent.service.template"
if [ "$AUTOSTART" = "1" ] && [ -f "$UNIT_TMPL" ]; then
  UNIT="/tmp/claude-agent-$AGENT_ID.service"
  sed -e "s|__AGENT__|$AGENT_ID|g" -e "s|__USER__|$(id -un)|g" \
      -e "s|__ORCH__|$ORCH_DIR|g" -e "s|__LAB__|$LAB_DIR|g" "$UNIT_TMPL" > "$UNIT"
  mkdir -p "$LAB_DIR/$AGENT_ID/logs"
  # Автостарт через узкий NOPASSWD sudo, выданный install.sh. Два варианта:
  #  1. хелпер labops-agent-unit (текущий install.sh) — сам собирает юнит от root
  #     из своей копии шаблона; единственный вариант, который принимает sudo-rs
  #     (Ubuntu 26.04);
  #  2. прежние три команды cp + systemctl daemon-reload/enable --now — хосты
  #     22.04/24.04, где sudoers выдан старым install.sh и не переустанавливался.
  # "sudo -n true" как проверка не годится — "true" не входит в разрешённые
  # команды, поэтому пробуем реальные вызовы.
  UNIT_OK=0
  UNIT_ERR=""
  if command -v systemctl >/dev/null 2>&1; then
    if [ -x "$LABOPS_UNIT_HELPER" ] \
       && UNIT_ERR="$(sudo -n "$LABOPS_UNIT_HELPER" "$AGENT_ID" "$ORCH_DIR" "$LAB_DIR" 2>&1)"; then
      UNIT_OK=1
    elif sudo -n cp "$UNIT" "/etc/systemd/system/claude-agent-$AGENT_ID.service" 2>/dev/null \
       && sudo -n systemctl daemon-reload 2>/dev/null \
       && sudo -n systemctl enable --now "claude-agent-$AGENT_ID.service" 2>/dev/null; then
      UNIT_OK=1
    fi
  fi
  if [ "$UNIT_OK" = "1" ]; then
    ok "юнит claude-agent-$AGENT_ID активен"
  else
    [ -n "$UNIT_ERR" ] && printf '%s\n' "$UNIT_ERR" | sed 's/^/    /'
    if [ -x "$LABOPS_UNIT_HELPER" ]; then
      UNIT_FIX="sudo $LABOPS_UNIT_HELPER $AGENT_ID $ORCH_DIR $LAB_DIR"
    else
      UNIT_FIX="sudo cp $UNIT /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable --now claude-agent-$AGENT_ID"
    fi
    warn "нет scoped sudo для systemd claude-agent-* (или нет systemctl) — юнит не установлен. Установите вручную:"
    echo "    $UNIT_FIX"
    # Без юнита сессию не запускал никто: установка заканчивалась, а бот молчал,
    # потому что getUpdates никто не опрашивал (клиент, 16.09.2026). Поднимаем
    # сессию сразу — агент отвечает до перезагрузки, пока оператор ставит юнит.
    if tmux has-session -t "=labops-$AGENT_ID" 2>/dev/null; then
      note "сессия labops-$AGENT_ID уже запущена"
    elif CLAUDE_LAB="$LAB_DIR" bash "$ORCH_DIR/start-agent.sh" "$AGENT_ID" \
           >> "$LAB_DIR/$AGENT_ID/logs/start-agent.log" 2>&1; then
      ok "сессия labops-$AGENT_ID запущена без systemd"
    else
      warn "сессия не запустилась — лог: $LAB_DIR/$AGENT_ID/logs/start-agent.log"
      DEGRADED+=("сессия агента не запущена — агент не отвечает; запустите: bash $ORCH_DIR/start-agent.sh $AGENT_ID (лог: $LAB_DIR/$AGENT_ID/logs/start-agent.log)")
    fi
    DEGRADED+=("автостарт не включён — агент работает до перезагрузки или первого сбоя, потом замолчит; включите: $UNIT_FIX")
  fi
elif ! [ -f "$UNIT_TMPL" ]; then
  warn "шаблон юнита не найден ($UNIT_TMPL) — автостарт пропущен"
  DEGRADED+=("автостарт пропущен: нет $UNIT_TMPL")
else
  note "автостарт пропущен (AUTOSTART=0)"
fi

# ── 6.5. Живая сессия должна перечитать конфиг ──────────────────
# ЗАЧЕМ: claude читает .mcp.json/settings.json ОДИН раз, при старте сессии.
# При донастройке существующего агента (REUSE_EXISTING=1, довыдача токена)
# файлы обновлялись, сессия оставалась старой -- и smoke печатал «полностью
# рабочий», проверяя токен ИЗ ПАМЯТИ, а не тот, с которым реально работает
# агент. Проверено на живом хосте 03.09.2026: агент молча ходил в мозг с
# CHANGE_ME. `systemctl restart` тут не помощник -- сессия лежит в общем
# tmux-сервере вне cgroup юнита; снимаем сессию, watchdog поднимет заново.
SESSION="labops-$AGENT_ID"
if tmux has-session -t "=$SESSION" 2>/dev/null; then
  # Панель агента — первое окно, верхняя левая (см. шапку lib/pane.sh): по
  # текущему окну возраст считался бы по второму окну оператора, если оно есть.
  _pane_pid="$(tmux display -p -t "=$SESSION:^.{top-left}" '#{pane_pid}' 2>/dev/null)"
  _sess_age="$(ps -o etimes= -p "${_pane_pid:-0}" 2>/dev/null | tr -d ' ')"
  _stale=0
  for f in "$WORKSPACE/.mcp.json" "$WORKSPACE/settings.json" "$WORKSPACE/CLAUDE.md" \
           "$LAB_DIR/$AGENT_ID/.codex/config.toml" "$WORKSPACE/AGENTS.md"; do
    [ -f "$f" ] || continue
    _file_age=$(( $(date +%s) - $(stat -c %Y "$f") ))
    # Файл моложе сессии => сессия его не видела.
    if [ -n "${_sess_age:-}" ] && [ "$_file_age" -lt "$_sess_age" ]; then _stale=1; fi
  done
  if [ "$_stale" = "1" ]; then
    say "6.5. Перечитывание конфига живой сессией"
    tmux kill-session -t "=$SESSION" 2>/dev/null || true
    _w=0
    while [ "$_w" -lt 90 ]; do
      sleep 5; _w=$((_w + 5))
      tmux has-session -t "=$SESSION" 2>/dev/null && break
    done
    if tmux has-session -t "=$SESSION" 2>/dev/null; then
      ok "сессия пересоздана за ${_w}с -- конфиг перечитан"
      sleep 15
    else
      warn "сессия не вернулась за ${_w}с"
      DEGRADED+=("сессия агента не поднялась после обновления конфига -- проверьте systemctl status claude-agent-$AGENT_ID")
    fi
  fi
fi

# ── 7. Smoke-тест ───────────────────────────────────────────────
say "7. Smoke-тест"
# ЗАЧЕМ ХЕЛПЕР: FastMCP не принимает одиночный POST -- без initialize и
# mcp-session-id любой вызов возвращает 400 "Missing session ID". Проверка 7a
# била голым POST и потому писала «мозг недоступен» на полностью ЗДОРОВОЙ
# установке (проверено на живом хосте 02.09.2026: memory_router отвечает 400 на
# такой запрос). Тот же баг чинили 01.09.2026 в хуках агента -- там завели
# mcp-call.sh, но smoke на него не перевели. Заодно хелпер закрывает сессию
# через DELETE: брошенная течёт ~56 КБ.
# shellcheck source=/dev/null
. "$AGENT_TEMPLATE/scripts/mcp-call.sh"

# tools/list отдаётся БЕЗ проверки токена (это метаданные), поэтому им нельзя
# отличить рабочий Bearer от битого -- проверено на живом хосте: с мусорным
# токеном список приходит как ни в чём не бывало. Бьём настоящим вызовом:
# recent() требует и токен, и право читать scope. Берём первый из выданных,
# чтобы проба не разъехалась, если оператор переопределил AGENT_SCOPES.
SECOND_BRAIN_PROBE_SCOPE="${SECOND_BRAIN_PROBE_SCOPE:-${AGENT_SCOPES%%,*}}"

FAIL=0
# Codex без входа в ChatGPT: start-agent.sh сессию не запускает (ни канала, ни поллера доски),
# а watchdog сам поднимет агента после входа. Ждать их по 20 с и писать «часто это медленный
# старт» — ложный след и минута тишины: причина одна, и она уже названа (вход отложен).
AGENT_WAITS_LOGIN=0
# 7a. второй мозг отвечает — только если у нас есть настоящий токен. Без него
# (AGENT_BEARER=CHANGE_ME) запрос гарантированно провалится: либо second_brain
# ещё не установлен (штатно, см. шаг 2 — там уже ничего лишнего не пишем),
# либо найден, но токен не выдался (уже отмечено в DEGRADED). Тут — тихо
# пропускаем, без повторного предупреждения.
if [ "$AGENT_BEARER" = "CHANGE_ME" ]; then
  :
elif mcp_tools_call "$SECOND_BRAIN_MEMORY_ROUTER_URL" "$AGENT_BEARER" \
        "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"tools/call\",\"params\":{\"name\":\"recent\",\"arguments\":{\"scope\":\"${SECOND_BRAIN_PROBE_SCOPE}\",\"limit\":1}}}" \
        2>/dev/null | grep -q '"isError":false'; then
  ok "second_brain memory_router отвечает"
else
  warn "second_brain memory_router недоступен на $SECOND_BRAIN_MEMORY_ROUTER_URL (проверьте токен/хост)"; FAIL=1
fi
# 7b. Telegram-бот валиден
if [ -n "${TELEGRAM_BOT_TOKEN:-}" ]; then
  if curl -fsS "https://api.telegram.org/bot$TELEGRAM_BOT_TOKEN/getMe" 2>/dev/null | grep -q '"ok":true'; then
    ok "Telegram getMe: токен рабочий"
  else
    warn "Telegram getMe не прошёл — проверьте токен"; FAIL=1
  fi
fi
# 7c. сессия поднимается
if [ "${AUTOSTART:-1}" = "1" ] && command -v systemctl >/dev/null; then
  systemctl is-active --quiet "claude-agent-$AGENT_ID.service" && ok "сервис активен" || { warn "сервис не active"; FAIL=1; }
fi
# 7c-bis. Сессия не должна быть СТАРШЕ своего .mcp.json. Разница между «токен
# верный» и «агент верный»: остальные пробы бьют токеном из памяти скрипта, а
# живая сессия могла стартовать до того, как этот токен лёг в файл.
if tmux has-session -t "=labops-$AGENT_ID" 2>/dev/null && [ -f "$WORKSPACE/.mcp.json" ]; then
  _pp="$(tmux display -p -t "=labops-$AGENT_ID:^.{top-left}" '#{pane_pid}' 2>/dev/null)"
  _sa="$(ps -o etimes= -p "${_pp:-0}" 2>/dev/null | tr -d ' ')"
  _fa=$(( $(date +%s) - $(stat -c %Y "$WORKSPACE/.mcp.json") ))
  if [ -n "${_sa:-}" ] && [ "$_fa" -lt "$_sa" ]; then
    warn "сессия стартовала РАНЬШЕ последней правки .mcp.json — агент работает со старым конфигом"; FAIL=1
  else
    ok "сессия не старше конфига — .mcp.json прочитан текущей сессией"
  fi
fi
# 7d. полноценная сессия (то, что реально запускает start-agent.sh) авторизована.
# Никакого claude -p здесь: headless-вызовы бьют по отдельному SDK-credit
# биллингу вне подписки, поэтому automation их не использует нигде — см.
# комментарий в шаге 0.
if [ "$HARNESS" = "codex" ]; then
  if [ "$(CLAUDE_LAB="$LAB_DIR" codex_auth_state "$AGENT_ID")" = "chatgpt" ]; then
    ok "Codex агента вошёл в ChatGPT (общий вход роя)"
  else
    warn "у Codex агента нет входа в ChatGPT — агент не подключится к модели"; FAIL=1
    AGENT_WAITS_LOGIN=1
  fi
elif [ -f "$HOME/.claude/.credentials.json" ]; then
  ok "сессия авторизована (\$HOME/.claude/.credentials.json) — tmux-агент подключится к модели"
else
  warn "нет \$HOME/.claude/.credentials.json — tmux-сессия агента не подключится к модели"; FAIL=1
fi
# 7e. плагин (сам работающий claude-процесс) реально поднял внутренний
# /hooks/agent — чисто сетевая проверка, без единого вызова claude.
if [ "$AGENT_WAITS_LOGIN" = "1" ]; then
  note "канал Telegram и поллер доски поднимутся после входа в ChatGPT — watchdog запустит агента сам"
elif [ -n "${TELEGRAM_WEBHOOK_PORT:-}" ]; then
  # Канал (bun-сервер) claude спавнит через MCP уже ПОСЛЕ старта сессии —
  # к моменту smoke он может ещё не подняться (загрузка claude, MCP-handshake).
  # Поэтому не бьём один раз, а поллим ~20с; иначе получаем ложный degraded на
  # медленном старте (реально канал встаёт секундами позже).
  HEALTH_OK=0
  for _i in $(seq 1 20); do
    if curl -fsS "http://127.0.0.1:${TELEGRAM_WEBHOOK_PORT}/health" >/dev/null 2>&1; then
      HEALTH_OK=1; break
    fi
    sleep 1
  done
  if [ "$HEALTH_OK" = "1" ]; then
    ok "плагин слушает /hooks/agent на :${TELEGRAM_WEBHOOK_PORT} (agent-to-agent доставка готова)"
  else
    # Прежде чем списывать молчание на медленный старт, смотрим экран сессии.
    # Пока на нём гейт «Bypass Permissions mode», claude не доходит до промпта:
    # канал не поднимется НИКОГДА, ждать бессмысленно — нужен оператор. Клиент
    # 12.09.2026 получил здесь «часто это медленный старт» и час искал причину.
    PANE_NOW="$(tmux capture-pane -pt "=labops-${AGENT_ID}:^.{top-left}" -S -12 2>/dev/null || true)"
    if looks_like_bypass_permissions_prompt "$PANE_NOW"; then
      warn "канал не поднимется, пока сессия стоит на подтверждении режима без проверок"
      DEGRADED+=("$(bypass_permissions_hint "labops-${AGENT_ID}")")
    else
      warn "плагин не ответил на :${TELEGRAM_WEBHOOK_PORT}/health за ~20с — agent-to-agent webhook пока недоступен. Часто это медленный старт: проверьте позже (curl :${TELEGRAM_WEBHOOK_PORT}/health) или логи tmux-сессии labops-${AGENT_ID}"
    fi
    FAIL=1
  fi
fi
# 7f. доска отвечает И выданный scope на ней ДЕЙСТВУЕТ.
# Берём task_claim на заведомо несуществующей задаче: проверка write-scope в
# task_mcp стоит ПЕРВОЙ строкой обработчика, до всякого обращения к БД, поэтому
# без scope придёт "lacks write scope", а со scope -- пустой результат и
# isError:false. Ничего не создаётся и не меняется. task_list для этого не
# годится: это чтение, гейт scope его не касается.
if [ "$AGENT_BEARER" = "CHANGE_ME" ]; then
  :
elif mcp_tools_call "$SECOND_BRAIN_TASKS_URL" "$AGENT_BEARER" \
        '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"task_claim","arguments":{"task_id":999999999}}}' \
        2>/dev/null | grep -q '"isError":false'; then
  ok "доска задач отвечает и scope task-board действует"
else
  warn "доска недоступна на $SECOND_BRAIN_TASKS_URL или у агента нет scope task-board — задачи от других агентов не дойдут (выдать: --scopes '\''$AGENT_SCOPES'\'')"; FAIL=1
fi
# 7g. поллер доски поднялся. Он живёт отдельным процессом (обёртка + демон) и
# именно он доставляет задачи в сессию: без него доска работает, а агент о
# задачах не узнаёт.
if [ "${AUTOSTART:-1}" = "1" ] && [ "$AGENT_WAITS_LOGIN" = "0" ]; then
  POLLER_OK=0
  for _i in $(seq 1 20); do
    if pgrep -f "$LAB_DIR/$AGENT_ID/.claude/scripts/task_poller.py" >/dev/null 2>&1; then
      POLLER_OK=1; break
    fi
    sleep 1
  done
  if [ "$POLLER_OK" = "1" ]; then
    ok "поллер доски работает — задачи будут доставляться в сессию"
  else
    warn "поллер доски не поднялся за ~20с — агент не увидит задачи с доски (логи: $LAB_DIR/$AGENT_ID/.claude/logs/task-poller.log)"; FAIL=1
  fi
fi

# Гейт «Bypass Permissions mode» ждёт ЧЕЛОВЕКА: согласие на режим без проверок —
# решение оператора за его же клавиатурой, автоматика его не подставляет. Пока
# вопрос на экране, сессия не доходит до промпта: канал мёртв, агент нем, а
# watchdog видит «не отвечает». Поэтому не заканчиваем установку молча —
# показываем, что нажать, и предлагаем подключиться прямо отсюда. Подтверждается
# один раз на машину: дальше CLI хранит ответ в пользовательских настройках.
PANE_FINAL="$(tmux capture-pane -pt "=labops-${AGENT_ID}:^.{top-left}" -S -12 2>/dev/null || true)"
if looks_like_bypass_permissions_prompt "$PANE_FINAL"; then
  echo
  printf "${UI_WARN}⚠ Сессия агента ждёт вашего подтверждения (Bypass Permissions mode).${UI_RESET}\n"
  echo "  Claude Code просит согласие на режим без проверок — тот самый, в котором"
  echo "  агент и работает. Подтвердить может только человек, один раз на эту машину."
  echo "  В сессии: стрелка вниз на «Yes, I accept» → Enter → затем Ctrl-b и d (отключиться)."
  ATTACH_NOW=""
  ask_yn ATTACH_NOW "Подключиться к сессии агента сейчас?" y
  case "$ATTACH_NOW" in
    n) DEGRADED+=("$(bypass_permissions_hint "labops-${AGENT_ID}")") ;;
    *)     tmux attach -t "=labops-${AGENT_ID}" \
             || DEGRADED+=("$(bypass_permissions_hint "labops-${AGENT_ID}")") ;;
  esac
fi

echo
if [ "$FAIL" = "0" ] && [ "${#DEGRADED[@]}" -eq 0 ]; then
  printf "${UI_OK}✓ Агент '%s' (%s) готов и полностью рабочий. Напишите ему в Telegram.${UI_RESET}\n" "$AGENT_NAME" "$AGENT_ID"
elif [ "$FAIL" = "0" ]; then
  printf "${UI_WARN}⚠ Агент '%s' (%s) создан, но НЕ всё включено:${UI_RESET}\n" "$AGENT_NAME" "$AGENT_ID"
else
  printf "${UI_WARN}⚠ Агент '%s' создан, но часть smoke-проверок не прошла — см. предупреждения выше.${UI_RESET}\n" "$AGENT_NAME"
fi
# Явно перечисляем, что деградировало — чтобы «зелёная» установка не скрыла дыры.
if [ "${#DEGRADED[@]}" -gt 0 ]; then
  printf "${UI_WARN}   Что НЕ работает / не настроено:${UI_RESET}\n"
  for d in "${DEGRADED[@]}"; do printf "     • %s\n" "$d"; done
fi
printf "   Воркспейс: ${UI_BOLD}%s${UI_RESET}\n" "$WORKSPACE"
printf "   Перезапуск сессии вручную:\n     ${UI_BOLD}bash %s/start-agent.sh %s${UI_RESET}\n" "$ORCH_DIR" "$AGENT_ID"
# Итог для install.sh: по нему он решает, звать ли оператора писать агенту.
if [ -n "${NEW_AGENT_STATUS_FILE:-}" ]; then
  if [ "$FAIL" = "0" ] && [ "${#DEGRADED[@]}" -eq 0 ]; then
    echo ok > "$NEW_AGENT_STATUS_FILE"
  else
    echo degraded > "$NEW_AGENT_STATUS_FILE"
  fi
fi
