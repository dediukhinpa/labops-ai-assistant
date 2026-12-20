#!/usr/bin/env bash
#
# labops-agent-architecture — установщик.
#
# Ставит ПЕРВОГО агента — Developer (Разработчик) — end-to-end: воркспейс + второй
# мозг + Telegram + голос + автостарт, со встроенным скиллом create-agent, которым
# Developer дальше поднимает остальных агентов. В конце — self-test (gate).
#
# Ставит САМУ АРХИТЕКТУРУ: tmux/git/curl/jq/unzip, Claude Code (нативно, без
# Node.js), и клонирует (но НЕ устанавливает) соседние репозитории:
#   • labops-second-brain — общий мозг (для токена агента)
#   • labops-tg-plugin    — Telegram-канал (бот, голос)
# Каждый из соседних репозиториев ставится СВОИМ install.sh отдельной командой
# оператора — см. вывод скрипта после клонирования, либо README → Quickstart.
#
# Если запущен от root — сначала ставит системные пакеты (нужен root/sudo),
# затем предлагает создать отдельного непривилегированного пользователя
# (агенты работают с --dangerously-skip-permissions, под root это опасно) и
# продолжает остальную установку уже от его имени.
#
# Использование:
#   ./install.sh              # ОДНА команда: деплой + клонирование siblings + self-test +
#                             # авторизация Claude Code (реальный вход в браузере, если
#                             # ещё не входили) + создание Developer (интерактивно). Если
#                             # siblings ещё не установлены их собственными install.sh —
#                             # агент стартует в деградированном режиме, см. README → Quickstart.
#   ./install.sh --test-only  # только self-test
#   ./install.sh --proxy-only # ТОЛЬКО поставить прокси для Donut Browser (Squid) и выйти:
#                             # так прокси появляется до Claude, через него регистрируют аккаунт
#   ./install.sh --no-agent   # подготовить + склонировать siblings, но авторизацию и
#                             # агента не выполнять (для ручного/отложенного запуска:
#                             #  claude --dangerously-skip-permissions && bash skills/create-agent/new-agent.sh)
#
# Env overrides:
#   GITHUB_TOKEN=ghp_xxx      # нужен на чистом VPS для клонирования приватных labops-*
#   SKIP_SECOND_BRAIN=1       # не клонировать labops-second-brain
#   SKIP_TG_PLUGIN=1          # не клонировать labops-tg-plugin
#   SKIP_PII_PROXY=1          # НЕ ставить маскирование ПДн (pii-proxy): агент пойдёт в модель
#                             # напрямую, с громким предупреждением. По умолчанию - ставится.
#   SKIP_VOICE=1              # не ставить локальную расшифровку голоса (voice-transcriber)
#   SKIP_SKILL_TOOLS=1        # не ставить программы скиллов (LibreOffice, pandoc, Node.js,
#                             # библиотеки Python/Node, agent-browser + Chrome): скиллы документов
#                             # и браузера работать не будут
#   SKIP_OCR=1                # не ставить Tesseract: фото и PDF не маскируются, а вырезаются
#                             # из запросов к модели (по SKIP_PII_PROXY=1 тоже не ставится)
#   (HTTP-прокси Squid для Donut Browser при ОБЫЧНОЙ установке НЕ ставится — рою серверный
#                             # браузер-прокси не нужен. Поставить отдельно: install.sh --proxy-only.
#                             # Переменные того режима: LABOPS_PROXY_ALLOW_FROM=<IP> — пускать
#                             # только с этого адреса (иначе порт 3128 открыт наружу);
#                             # LABOPS_PROXY_REPLACE_CONF=1 — заменить чужой конфиг squid нашим
#                             # (старый сохраняется как *.labops-bak-*). Пароль случайный.)
#   SKIP_USER_SETUP=1         # не предлагать создание отдельного пользователя для агентов
#   PREFLIGHT_DONE=1          # пропустить проверку доступности внешних хостов
#   SKIP_SELFTEST=1           # не останавливать установку на self-test (осознанный обход
#                             # оператором; в режиме --test-only игнорируется)
#   SKIP_CLAUDE_LOGIN=1       # не входить в Claude Code при установке: агент создаётся, но к
#                             # модели не подключится, пока не выполните вход (см. итог установки)
#   HARNESS=claude|codex      # харнес роя без вопроса (первый вопрос установки). Один на весь
#                             # рой: все агенты на Claude Code или все на Codex (подписка ChatGPT)
#   SKIP_CODEX_LOGIN=1        # рой на Codex: не входить в ChatGPT при установке (войти позже)
#   AGENT_OS_USER=<имя>       # запуск от root: пользователь агентов без вопроса; его рой (swarm.env)
#                             # задаёт харнес повторной установки (иначе ищется по всем пользователям)
#
# Монорепо (обычно задаётся корневым ../install.sh — единой точкой входа):
#   TG_PLUGIN_DIR=<path>      # взять tg-plugin из локального дерева, НЕ клонировать
#   INSTALL_TG_LOCAL=1        # автоматически поставить локальный tg-plugin в этом прогоне

set -euo pipefail
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Правила sudoers и передача окружения, совместимые с sudo-rs (Ubuntu 26.04).
# shellcheck source=orchestration/lib/sudo-compat.sh
. "$REPO_DIR/orchestration/lib/sudo-compat.sh"
# Помощник порта 443 для прямого подключения сервисов и его правило sudo.
# shellcheck source=orchestration/lib/connect-port.sh
. "$REPO_DIR/orchestration/lib/connect-port.sh"

# Значки и цвета вывода — общие для всей установки, см. orchestration/lib/ui.sh.
# shellcheck source=orchestration/lib/ui.sh
. "$REPO_DIR/orchestration/lib/ui.sh"
# clear_foreign_modules: битая ссылка node_modules ломает bun install наглухо.
. "$REPO_DIR/orchestration/lib/plugin.sh"
# voice_install: сервис расшифровки голоса ставится, пока у установки есть root.
# shellcheck source=orchestration/lib/voice-install.sh
. "$REPO_DIR/orchestration/lib/voice-install.sh"
# proxy_install: Squid для Donut Browser — ставится ТОЛЬКО через `install.sh --proxy-only`.
# shellcheck source=orchestration/lib/proxy-install.sh
. "$REPO_DIR/orchestration/lib/proxy-install.sh"
# ocr_install: Tesseract для media-masker, ставится, пока у установки есть root.
# shellcheck source=orchestration/lib/ocr-install.sh
. "$REPO_DIR/orchestration/lib/ocr-install.sh"
# skill_tools_install: программы и библиотеки скиллов, ставятся, пока у установки есть root.
# shellcheck source=orchestration/lib/skill-tools-install.sh
. "$REPO_DIR/orchestration/lib/skill-tools-install.sh"
# Харнес роя (claude|codex), установка Codex закреплённой версии и общий вход роя в ChatGPT.
# shellcheck source=orchestration/lib/harness.sh
. "$REPO_DIR/orchestration/lib/harness.sh"
# shellcheck source=orchestration/lib/codex-watch.sh
. "$REPO_DIR/orchestration/lib/codex-watch.sh"
# shellcheck source=orchestration/lib/codex-install.sh
. "$REPO_DIR/orchestration/lib/codex-install.sh"

MODE="full"
[ "${1:-}" = "--test-only" ] && MODE="test"
[ "${1:-}" = "--no-agent" ] && MODE="prep"
[ "${1:-}" = "--proxy-only" ] && MODE="proxy"
# Неизвестный аргумент — ошибка, а не молчаливая полная установка (так было бы и с опечаткой,
# и с флагом удалённого режима).
case "${1:-}" in
  ""|--test-only|--no-agent|--proxy-only) ;;
  *) die "неизвестный аргумент: $1 (есть: --test-only, --no-agent, --proxy-only;" \
         "без аргумента — полная установка)" ;;
esac

echo "════════════════════════════════════════════"
echo "  labops-agent-architecture · установка"
echo "════════════════════════════════════════════"

command -v bash >/dev/null || die "нужен bash"

# ── Харнес роя — первый вопрос установки ──────────────────────────
# Один на весь рой (решение владельца 22.11.2026): все агенты на Claude Code или все на Codex
# по подписке ChatGPT. От ответа зависят проверка хостов, что ставится (claude или codex), вход
# и шаблоны агентов. Ответ уходит дальше через окружение (HARNESS доживает до перезапуска от
# пользователя агентов) и записывается в shared/swarm.env на шаге 3.
choose_harness() {
  local answer="" existing rc=0
  # HARNESS, пришедший из прогона от root как УМОЛЧАНИЕ (LABOPS_HARNESS_DEFAULTED=1, см. ниже), —
  # не выбор оператора: уже записанный в лаборатории харнес главнее. Иначе повтор установки с
  # NONINTERACTIVE=1 после --no-agent на codex переписывал swarm.env на claude.
  if [ -n "${HARNESS:-}" ] && [ "${LABOPS_HARNESS_DEFAULTED:-0}" = "1" ]; then
    existing="$(harness_read_swarm 2>/dev/null || true)"
    if [ -n "$existing" ]; then
      HARNESS="$existing"
      note "харнес роя уже выбран: $HARNESS ($(harness_swarm_env))"
    fi
    return 0
  fi
  if [ -n "${HARNESS:-}" ]; then
    harness_is_known "$HARNESS" || die "HARNESS=$HARNESS — ожидается: $HARNESS_KNOWN"
    note "харнес роя задан окружением: $HARNESS"
    return 0
  fi
  existing="$(harness_read_swarm 2>/dev/null || true)"
  # От root своей лаборатории нет: swarm.env лежит у пользователя агентов, под которого установка
  # перезапустится позже (шаг 2). Выбранный там харнес не переспрашиваем и не подменяем умолчанием.
  if [ -z "$existing" ] && [ "$(id -u)" -eq 0 ]; then
    existing="$(harness_read_swarm_agent_users)" || rc=$?
    if [ "$rc" -eq 2 ]; then
      existing=""
      if [ "${NONINTERACTIVE:-0}" = "1" ]; then
        die "у разных пользователей этой машины рои на разных харнесах — укажите нужный явно:" \
            "HARNESS=claude|codex (или AGENT_OS_USER=<пользователь агентов>)"
      fi
      warn "у разных пользователей этой машины рои на разных харнесах — выберите нужный"
    fi
  fi
  if [ -n "$existing" ]; then
    harness_is_known "$existing" || die "харнес '$existing' в swarm.env — ожидается: $HARNESS_KNOWN"
    HARNESS="$existing"
    note "харнес роя уже выбран: $HARNESS"
    return 0
  fi
  if [ "${NONINTERACTIVE:-0}" = "1" ]; then
    HARNESS="$HARNESS_DEFAULT"
    # Метка для прогона от пользователя агентов: это умолчание, а не выбор (см. начало функции).
    export LABOPS_HARNESS_DEFAULTED=1
    note "харнес роя по умолчанию: $HARNESS (другой — HARNESS=codex)"
    return 0
  fi
  echo "  Харнес — программа, в которой живут агенты. Выбирается один на весь рой:"
  echo "    claude — Claude Code по подписке Claude (Max/Pro)"
  echo "    codex  — Codex CLI по подписке ChatGPT"
  while :; do
    printf "${UI_INFO}[?]${UI_RESET} Харнес роя (claude / codex) [%s]: " "$HARNESS_DEFAULT"
    if ! read -r answer; then echo; answer=""; fi
    answer="$(printf '%s' "$answer" | tr -d '[:space:]' | tr '[:upper:]' '[:lower:]')"
    case "$answer" in
      "") HARNESS="$HARNESS_DEFAULT"; break ;;
      claude|codex) HARNESS="$answer"; break ;;
      *) warn "введите claude или codex (латиницей)" ;;
    esac
  done
  ok "харнес роя: $HARNESS"
}
if [ "$MODE" = "full" ] || [ "$MODE" = "prep" ]; then
  say "Харнес роя"
  choose_harness
else
  HARNESS="${HARNESS:-$(harness_current 2>/dev/null || echo "$HARNESS_DEFAULT")}"
fi
export HARNESS

# root не нуждается в sudo, а на голых серверах его вообще может не быть.
SUDO=""
if [ "$(id -u)" -ne 0 ]; then
  command -v sudo >/dev/null 2>&1 && SUDO="sudo"
fi

# Ставит системный пакет через доступный пакетный менеджер.
# Linux → apt-get (sudo, если не root). macOS → brew.
install_via_pkgmgr() {
  local pkg="$1"
  if command -v apt-get >/dev/null 2>&1; then
    step "устанавливаю $pkg (apt-get${SUDO:+, sudo})"
    $SUDO apt-get update -y
    $SUDO apt-get install -y "$pkg"
  elif command -v brew >/dev/null 2>&1; then
    step "устанавливаю $pkg (brew)"
    brew install "$pkg"
  else
    die "$pkg не найден и не найден ни apt-get, ни brew — установите $pkg вручную."
  fi
}

# grant_agent_autostart <пользователь> — узкий NOPASSWD sudo ТОЛЬКО на root-хелпер
# labops-agent-unit, который собирает и включает юнит claude-agent-<id>.service.
# Больше никаких sudo-прав пользователь не получает: сам агент внутри Claude Code
# работает без sudo (deny-правило в settings), это нужно только new-agent.sh для
# автостарта юнита без ручного вмешательства оператора.
#
# Правило — одна команда без аргументов: прежние три строки со звёздочкой
# в аргументах sudo-rs (Ubuntu 26.04) отвергает целиком, и автостарт молча
# не включался. Хелпер и шаблон юнита ставим root-копиями вне дома
# пользователя: иначе он правил бы то, что потом исполняется от root.
#
# Команды идут через $SUDO: от root он пуст, от обычного пользователя — sudo
# (один раз спросит пароль, как и установка пакетов). Раньше права выдавались
# только при запуске от root с отдельным пользователем, а README предлагает
# `bash install.sh` от обычного: там юнит не ставился никогда, агент не
# запускался, а установка всё равно писала «Developer создан» (17.09.2026, клиент).
# Возвращает 0, если права выданы.
install_needrestart_guard() {
  # needrestart после unattended-upgrades перезапускал claude-agent-* по разу на заход;
  # серия заходов загоняла юнит в start-limit-hit, и агент молчал (27.11.2026, сервер клиента).
  # Без needrestart на машине шаг пустой. Сбой не останавливает установку.
  local NR_SRC="$REPO_DIR/systemd/needrestart-labops.conf"
  local NR_DIR="/etc/needrestart/conf.d"
  [ -d "$NR_DIR" ] || return 0
  [ -f "$NR_SRC" ] || { warn "нет $NR_SRC — needrestart может перезапускать агентов"; return 0; }
  if $SUDO install -m 644 "$NR_SRC" "$NR_DIR/labops-agents.conf"; then
    echo "  needrestart: службы claude-agent-* не перезапускаются при обновлении пакетов"
  else
    warn "не удалось записать $NR_DIR/labops-agents.conf — needrestart может перезапускать агентов"
  fi
  return 0
}

# enable_agent_linger <пользователь> — свой user-менеджер systemd у пользователя агентов.
# Сервисы маскирования ПДн (pseudonymizer, media-masker, pii-proxy@<агент>) — user-юниты.
# У пользователя, которого создал установщик, нет ни SSH-сессии, ни linger: `systemctl --user`
# отвечал «Failed to connect to bus», pii-setup.sh host падал, и установка на Codex (без
# маскирования не ставится) останавливалась на шаге 5b. Сам себе linger он не включит: без
# polkit logind разрешает это только root. Linger же поднимает эти юниты после перезагрузки.
enable_agent_linger() {
  local user="$1"
  command -v loginctl >/dev/null 2>&1 || return 0
  loginctl show-user "$user" -p Linger 2>/dev/null | grep -qx 'Linger=yes' && return 0
  if $SUDO loginctl enable-linger "$user"; then
    echo "  linger: сервисы маскирования ПДн у $user работают без входа и после перезагрузки"
  else
    warn "linger для $user не включён — маскирование ПДн не поднимется после перезагрузки:"
    warn "  sudo loginctl enable-linger $user"
  fi
  return 0
}

grant_agent_autostart() {
  local AGENT_OS_USER="$1"
  local UNIT_HELPER_SRC="$REPO_DIR/orchestration/labops-agent-unit.sh"
  local UNIT_TMPL_SRC="$REPO_DIR/systemd/claude-agent.service.template"
  local RUNTIME_HELPER_SRC="$REPO_DIR/orchestration/labops-runtime-deploy.sh"
  local SUDOERS_FILE SUDOERS_TMP
  enable_agent_linger "$AGENT_OS_USER"
  if ! $SUDO sh -c 'command -v visudo' >/dev/null 2>&1; then
    warn "нет visudo — scoped sudo для автостарта не выдан, юнит придётся ставить вручную"
    return 1
  fi
  if [ ! -f "$UNIT_HELPER_SRC" ] || [ ! -f "$UNIT_TMPL_SRC" ] \
     || [ ! -f "$RUNTIME_HELPER_SRC" ]; then
    warn "нет $UNIT_HELPER_SRC, $UNIT_TMPL_SRC или $RUNTIME_HELPER_SRC"
    warn "scoped sudo для автостарта не выдан"
    return 1
  fi
  $SUDO install -d -m 755 "$(dirname "$LABOPS_UNIT_HELPER")" "$(dirname "$LABOPS_UNIT_TEMPLATE_ROOT")" || return 1
  $SUDO install -m 755 "$UNIT_HELPER_SRC" "$LABOPS_UNIT_HELPER" || return 1
  $SUDO install -m 644 "$UNIT_TMPL_SRC" "$LABOPS_UNIT_TEMPLATE_ROOT" || return 1
  $SUDO install -m 755 "$RUNTIME_HELPER_SRC" "$LABOPS_RUNTIME_HELPER" || return 1
  echo "  хелпер автостарта: $LABOPS_UNIT_HELPER"
  echo "  хелпер копии роя: $LABOPS_RUNTIME_HELPER"
  install_needrestart_guard

  SUDOERS_FILE="/etc/sudoers.d/labops-agent-systemd-$AGENT_OS_USER"
  SUDOERS_TMP="$(mktemp)"
  sudoers_agent_rules "$AGENT_OS_USER" > "$SUDOERS_TMP"
  if $SUDO visudo -cf "$SUDOERS_TMP" >/dev/null 2>&1; then
    # Перезаписывает и файл от прежних версий установщика — со старыми
    # wildcard-правилами, которые давали подложить в /etc/systemd любой юнит.
    $SUDO install -m 440 -o root -g root "$SUDOERS_TMP" "$SUDOERS_FILE" || { rm -f "$SUDOERS_TMP"; return 1; }
    rm -f "$SUDOERS_TMP"
    ok "scoped sudo для $AGENT_OS_USER: только $LABOPS_UNIT_HELPER и $LABOPS_RUNTIME_HELPER"
    return 0
  fi
  warn "sudoers-файл для $AGENT_OS_USER не прошёл проверку синтаксиса — автостарт юнита придётся включать вручную"
  $SUDO visudo -cf "$SUDOERS_TMP" 2>&1 | sed 's/^/    /' || true
  rm -f "$SUDOERS_TMP"
  return 1
}

# grant_connect_port <пользователь> — помощник порта 443 и правило sudo для прямого
# подключения сервисов. Отдельно от автостарта: нет права — агент подключает сервисы прежним
# путём (ChatGPT / claude.ai), ничего не ломается. Сбой не останавливает установку; итог
# проверяется по факту в самом конце (connect_port_final_notice). Выключатель —
# LABOPS_DIRECT_CONNECT=off. Возвращает 0, если право выдано или не нужно.
grant_connect_port() {
  local user="$1"
  if [ "${LABOPS_DIRECT_CONNECT:-on}" = "off" ]; then
    note "прямое подключение сервисов выключено (LABOPS_DIRECT_CONNECT=off)"
    return 0
  fi
  if connect_port_install "$user" "$REPO_DIR/orchestration/labops-connect-port"; then
    ok "порт 443 для прямого подключения сервисов: право выдано $user"
    return 0
  fi
  warn "право на порт 443 не выдано — сервисы будут подключаться прежним путём (ChatGPT / claude.ai)"
  return 1
}

# connect_port_is_root — установка идёт от root (отдельная функция, чтобы тест её подменял).
connect_port_is_root() {
  [ "$(id -u)" -eq 0 ]
}

# connect_port_granted_for <пользователь> — есть ли право у пользователя агентов. Из-под root
# собственная проверка ничего не значит (root проходит sudo всегда), поэтому проверяем от
# имени пользователя; нет пользователя или runuser — считаем, что права нет.
connect_port_granted_for() {
  local user="$1"
  [ -n "$user" ] && id "$user" >/dev/null 2>&1 || return 1
  command -v runuser >/dev/null 2>&1 || return 1
  [ -x "$CONNECT_PORT_HELPER" ] || return 1
  runuser -u "$user" -- sudo -k -n "$CONNECT_PORT_HELPER" check >/dev/null 2>&1
}

# connect_port_final_notice — итоговое предупреждение в САМОМ конце установки. Проверяет
# право по факту: на root-пути с отдельным пользователем install.sh перезапускается от него, и
# только тот прогон знает, работает ли у него sudo -n на помощника. Установка целиком от
# root (пользователь агентов известен или нет) право не выдавала: предупреждаем и там, с
# точной командой (R10). Печатает ничего, если право есть или прямое подключение выключено.
connect_port_final_notice() {
  [ "${LABOPS_DIRECT_CONNECT:-on}" = "off" ] && return 0
  [ "$MODE" = "full" ] || return 0
  local target
  if connect_port_is_root; then
    target="${AGENT_OS_USER:-}"
    connect_port_granted_for "$target" && return 0
    printf "  ${UI_WARN}Прямое подключение сервисов не включено: у пользователя агентов нет права на порт 443.${UI_RESET}\n"
    echo "  Агент продолжит подключать сервисы прежним путём (через ChatGPT / claude.ai)."
    echo "  Чтобы включить прямое подключение, выполните от администратора сервера:"
    printf "    ${UI_BOLD}sudo bash %s/orchestration/connect-port-setup.sh %s${UI_RESET}\n" \
      "$REPO_DIR" "${target:-<пользователь-агентов>}"
    return 0
  fi
  connect_port_granted && return 0
  printf "  ${UI_WARN}Прямое подключение сервисов не включено: у %s нет права на порт 443.${UI_RESET}\n" \
    "$(id -un)"
  echo "  Агент продолжит подключать сервисы прежним путём (через ChatGPT / claude.ai)."
  echo "  Чтобы включить прямое подключение, выполните от администратора сервера:"
  printf "    ${UI_BOLD}sudo bash %s/orchestration/connect-port-setup.sh %s${UI_RESET}\n" \
    "$REPO_DIR" "$(id -un)"
  return 0
}

# run_voice_step <пользователь агентов> <его дом> — шаг «Голос». Выполняется один раз
# за установку: под root перед переходом на пользователя агентов (у того sudo нет),
# либо через sudo у обычного пользователя. Сбой не останавливает установку — без
# голоса работает текст, а повторный запуск install.sh шаг повторит.
run_voice_step() {
  export LABOPS_VOICE_DONE=1
  if [ "${SKIP_VOICE:-0}" = "1" ]; then
    note "голос пропущен (SKIP_VOICE=1) — голосовые расшифровываться не будут"
    return 0
  fi
  say "2c. Голос: локальная расшифровка"
  echo "  Голосовые расшифровывает сервис на этом сервере (faster-whisper): запись"
  echo "  никуда не отправляется. Модель ~0,5 ГБ скачивается один раз."
  voice_install "$1" "$2" \
    || warn "голос не настроен — текст работает; повторите установку, чтобы включить голос (пропустить: SKIP_VOICE=1)"
}

# run_proxy_step <пользователь> <его дом> — шаг «Прокси для Donut Browser».
# При ОБЫЧНОЙ установке (full/prep) прокси НЕ ставится: рою серверный браузер-прокси не нужен,
# он нужен только для Donut Browser на компьютере студента. Поставить его можно отдельной
# командой `bash install.sh --proxy-only` (блок ниже). Поэтому в обычном потоке шаг пустой.
run_proxy_step() {
  export LABOPS_PROXY_DONE=1
  return 0
}

# run_ocr_step — шаг «OCR для маскирования вложений». Шаг 5b (pii-setup.sh host) идёт уже
# от пользователя агентов без apt, поэтому Tesseract ставим здесь, пока есть root, — иначе
# media-masker не ставится и фото/PDF вырезаются из запросов (strip). Сбой не останавливает
# установку: текст маскируется и без OCR.
run_ocr_step() {
  export LABOPS_OCR_DONE=1
  if [ "${SKIP_PII_PROXY:-0}" = "1" ] || [ "${SKIP_OCR:-0}" = "1" ]; then
    note "Tesseract пропущен (SKIP_OCR/SKIP_PII_PROXY) — фото и PDF не будут маскироваться"
    return 0
  fi
  say "2e. OCR для маскирования вложений"
  echo "  Tesseract распознаёт текст на фото и в PDF, чтобы персональные данные на них"
  echo "  маскировались до отправки в модель. Без него вложения модели не передаются."
  ocr_install \
    || warn "Tesseract не поставлен — вложения будут вырезаться; повторите установку (пропустить: SKIP_OCR=1)"
}

# run_skill_tools_step <пользователь агентов> <его дом> — шаг «Инструменты скиллов». Агент
# сам их не доставит (sudo нет, pip в системный Python запрещён), поэтому ставим, пока есть
# root. Сбой не останавливает установку: агент работает, не работают отдельные скиллы.
run_skill_tools_step() {
  export LABOPS_SKILL_TOOLS_DONE=1
  if [ "${SKIP_SKILL_TOOLS:-0}" = "1" ]; then
    note "программы скиллов пропущены (SKIP_SKILL_TOOLS=1) — скиллы документов и браузера не заработают"
    return 0
  fi
  say "2e. Программы для скиллов"
  echo "  LibreOffice, pandoc, Node.js и библиотеки для скиллов документов (docx/pptx/xlsx/pdf),"
  echo "  agent-browser с Chrome для работы с сайтами. Около 2 ГБ, ставится один раз."
  skill_tools_install "$1" "$2" \
    || warn "часть программ скиллов не поставлена — см. выше; повторите установку (пропустить: SKIP_SKILL_TOOLS=1)"
}

# write_runtime_conf <владелец> <checkout монорепо> <лаборатория> — записать от
# root, из какого checkout хелпер labops-runtime-deploy собирает копию роя в
# $LABOPS_RUNTIME_DIR. Источник решает root, а не тот, кто зовёт хелпер через sudo.
write_runtime_conf() {
  local owner="$1" source="$2" lab="$3" tmp branch
  tmp="$(mktemp)"
  printf '# Автосоздано labops-agent-architecture/install.sh.\n' > "$tmp"
  printf '# Источник копии роя для %s.\n' "$LABOPS_RUNTIME_HELPER" >> "$tmp"
  printf 'SOURCE=%s\nOWNER=%s\nLAB=%s\n' "$source" "$owner" "$lab" >> "$tmp"
  # Хелпер по умолчанию собирает копию только с main, иначе переключённый на
  # фичу checkout молча уехал бы во весь рой. Если ставят с другой ветки —
  # запоминаем её здесь (решение root, не вызывающего) и говорим об этом.
  branch="$(git -C "$source" symbolic-ref --short -q HEAD 2>/dev/null || true)"
  if [ -n "$branch" ] && [ "$branch" != "main" ]; then
    printf 'BRANCH=%s\n' "$branch" >> "$tmp"
    warn "копия роя закреплена за веткой $branch — смените ветку и перезапустите install.sh, чтобы вернуться на main"
  fi
  if $SUDO install -d -m 755 "$(dirname "$LABOPS_RUNTIME_CONF")" \
     && $SUDO install -m 644 -o root -g root "$tmp" "$LABOPS_RUNTIME_CONF"; then
    rm -f "$tmp"
    ok "копия роя будет собираться из $source ($LABOPS_RUNTIME_CONF)"
    return 0
  fi
  rm -f "$tmp"
  warn "не записан $LABOPS_RUNTIME_CONF — агенты будут работать из checkout"
  return 1
}

# runtime_conf_source — SOURCE из записанных настроек копии (пусто, если нет).
runtime_conf_source() {
  { grep -E '^SOURCE=' "$LABOPS_RUNTIME_CONF" 2>/dev/null || true; } \
    | tail -n 1 | sed 's/^SOURCE=//'
}


# ── --proxy-only ──────────────────────────────────────────────────
# Прокси нужен ДО аккаунта Claude (через него аккаунт и регистрируют), поэтому его можно
# поставить отдельно, не начиная остальную установку: ни preflight, ни агента, ни Claude Code.
if [ "$MODE" = "proxy" ]; then
  say "Прокси для Donut Browser"
  echo "  Ставлю Squid: Donut Browser на вашем компьютере будет ходить в сеть через этот"
  echo "  сервер. Доступ — по логину и случайному паролю (покажу их в конце)."
  # Здесь сбой прокси — сбой всей команды: другого дела у режима нет.
  proxy_install "$(id -un)" "$HOME" || die "прокси не настроен — причина в сообщениях выше"
  # Студент ставит прокси один раз из обычного окна терминала и сразу переносит значения в
  # Donut Browser, поэтому показываем их тут, а не отправляем читать файл на сервере.
  proxy_show_credentials "$HOME"
  exit 0
fi

# ── 0. Доступность внешних хостов ─────────────────────────────────
# Проверяем связь ПЕРВЫМ делом, до любых изменений на машине. Установка тянет
# из сети бинарь Claude Code и клонирует репозитории; если хост режется с этой
# машины, лучше сказать об этом сразу, чем оборваться на середине, уже создав
# пользователя и разложив дерево. Разбор ответа (и почему 403 — не «нет сети»)
# живёт в orchestration/lib/preflight.sh.
if [ "$MODE" != "test" ] && [ "${PREFLIGHT_DONE:-0}" != "1" ]; then
  say "0. Доступность внешних хостов"
  # Проба ходит через curl, так что его может понадобиться поставить раньше
  # остальных пакетов.
  command -v curl >/dev/null 2>&1 || install_via_pkgmgr curl

  # shellcheck source=orchestration/lib/preflight.sh
  . "$REPO_DIR/orchestration/lib/preflight.sh"

  PF_BLOCKED=""; PF_UNREACHABLE=""
  probe_host() {   # <метка> <url> <critical|optional>
    local label="$1" url="$2" weight="$3" rc=0
    preflight_host "$url" || rc=$?
    if [ "$rc" -eq 0 ]; then
      ok "$label — доступен"
    elif [ "$rc" -eq 2 ]; then
      warn "$label — HTTP 403, адрес этой машины режется на стороне хоста"
      if [ "$weight" = "critical" ]; then PF_BLOCKED="$PF_BLOCKED
      • $label"; fi
    else
      warn "$label — соединения нет (DNS / сеть / TLS)"
      if [ "$weight" = "critical" ]; then PF_UNREACHABLE="$PF_UNREACHABLE
      • $label"; fi
    fi
    return 0
  }

  # claude.ai — только редирект, сам дистрибутив лежит на downloads.claude.ai.
  # Поэтому фронт помечен optional: при его 403 установка идёт в обход, напрямую
  # (см. шаг 3). Критичен именно downloads — без него ставить нечего.
  if [ "$HARNESS" = "codex" ]; then
    # Пакет codex лежит в релизах GitHub; весь рабочий трафик агента — бэкенд ChatGPT; вход
    # в подписку — auth.openai.com.
    probe_host "github.com — пакет Codex CLI" \
               "https://github.com/openai/codex/releases" critical
    probe_host "chatgpt.com — рантайм агента (бэкенд Codex)" \
               "https://chatgpt.com/backend-api/codex/responses" critical
    probe_host "auth.openai.com — вход в ChatGPT" \
               "https://auth.openai.com/codex/device" critical
  else
  if ! command -v claude >/dev/null 2>&1; then
    probe_host "downloads.claude.ai — дистрибутив Claude Code" \
               "https://downloads.claude.ai/claude-code-releases/latest" critical
    probe_host "claude.ai — штатный установщик" \
               "https://claude.ai/install.sh" optional
  fi
  # Сюда идёт весь рабочий трафик агента. Закрыт — установка бессмысленна.
  probe_host "api.anthropic.com — рантайм агента" \
             "https://api.anthropic.com/v1/messages" critical
  fi
  if [ "${SKIP_SECOND_BRAIN:-0}" != "1" ] || [ "${SKIP_TG_PLUGIN:-0}" != "1" ]; then
    probe_host "github.com — клонирование репозиториев" "https://github.com" critical
  fi

  # Веса модели голоса качаются с Hugging Face. Не критично: без них не работает
  # только голос, текстовый канал и агент ставятся как обычно.
  if [ "${SKIP_VOICE:-0}" != "1" ]; then
    probe_host "huggingface.co — модель расшифровки голоса" "https://huggingface.co" optional
  fi

  if [ -n "$PF_BLOCKED" ]; then
    die "недоступно с этой машины, HTTP 403:$PF_BLOCKED

    403 отдаём не мы, а сторона провайдера модели либо Cloudflare перед ним. Так
    отвечают на закрытый регион и на адрес датацентра с плохой репутацией. Повторный запуск, смена DNS и ожидание не помогут.
    Проверить вручную:
      curl -sSI -o /dev/null -w '%{http_code}\\n' <адрес>
    Выход — ставить на хост в поддерживаемом регионе либо пускать трафик агента
    через него. Продолжить вопреки проверке: PREFLIGHT_DONE=1 ./install.sh"
  fi
  if [ -n "$PF_UNREACHABLE" ]; then
    die "нет соединения с:$PF_UNREACHABLE

    Проверьте интернет, DNS и прокси на этой машине и повторите."
  fi

  # Понижение прав ниже перезапускает этот же скрипт от имени пользователя
  # агента — сеть у него та же, второй прогон пробы ничего не добавит.
  export PREFLIGHT_DONE=1
fi

# ── 1. Системные пакеты (нужен root/sudo) ─────────────────────────
# Ставим ДО создания/переключения на отдельного пользователя ниже — после
# переключения sudo у него не будет (агенты работают без sudo, см. deny-
# правило Bash(sudo *) в settings.json.template), apt-get тогда уже не поставить.
say "1. Системные пакеты"
for c in git curl jq unzip; do
  command -v "$c" >/dev/null 2>&1 || install_via_pkgmgr "$c"
  command -v "$c" >/dev/null 2>&1 && ok "$c" || die "$c не удалось установить — установите вручную."
done

if ! command -v tmux >/dev/null 2>&1; then
  install_via_pkgmgr tmux
fi
command -v tmux >/dev/null 2>&1 || die "нужен tmux (рантайм агента живёт в tmux-сессии), автоустановка не удалась"
ok "tmux $(tmux -V 2>/dev/null | awk '{print $2}')"

# python3 + venv — нужны Python-листенеру tg-plugin (webhook/supervisor).
# ВАЖНО: venv на Debian/Ubuntu — ОТДЕЛЬНЫЙ пакет (python3-venv). Ставим его
# именно здесь, пока есть root: после смены пользователя sudo/apt уже
# недоступны, и tg-plugin/install.sh упирается в "ensurepip is not available".
command -v python3 >/dev/null 2>&1 || install_via_pkgmgr python3
if command -v python3 >/dev/null 2>&1; then
  if ! python3 -c 'import ensurepip, venv' >/dev/null 2>&1; then
    PYVER="$(python3 -c 'import sys;print(f"{sys.version_info.major}.{sys.version_info.minor}")' 2>/dev/null || true)"
    [ -n "$PYVER" ] && { install_via_pkgmgr "python${PYVER}-venv" || true; }
    python3 -c 'import ensurepip, venv' >/dev/null 2>&1 || install_via_pkgmgr "python3-venv" || true
  fi
  if python3 -c 'import ensurepip, venv' >/dev/null 2>&1; then
    ok "python3 + venv"
  else
    warn "python3 есть, но venv недоступен — Python-часть tg-plugin (webhook-listener) будет пропущена"
  fi
else
  warn "python3 не установлен — Python-часть tg-plugin будет пропущена"
fi

# ── 2. Отдельный пользователь для агентов ────────────────────────
# Агенты работают с claude --dangerously-skip-permissions (без подтверждений
# на каждое действие) — держать их под root опасно: любая ошибка агента
# бьёт по всей машине. Если install.sh запущен от root (типичный чистый
# VPS), предлагаем создать непривилегированного пользователя и продолжить
# установку уже от его имени — агент и его systemd-сервис будут жить под
# ним, без sudo.
if [ "$(id -u)" -eq 0 ] && [ "$MODE" != "test" ] && [ "${SKIP_USER_SETUP:-0}" != "1" ] \
   && command -v useradd >/dev/null 2>&1; then
  say "2. Пользователь для агентов"
  echo "  Сейчас install.sh запущен от root. Рекомендуется отдельный"
  echo "  непривилегированный пользователь — под ним будут жить агенты."
  CREATE_AGENT_USER=""
  ask_yn CREATE_AGENT_USER "Создать/использовать такого пользователя?" y
  if [ "$CREATE_AGENT_USER" = "y" ]; then
    # AGENT_OS_USER из окружения — тот же пользователь, по которому choose_harness искал уже
    # выбранный харнес; без него имя спрашивается, как раньше.
    AGENT_OS_USER="${AGENT_OS_USER:-}"
    while [ -z "$AGENT_OS_USER" ]; do
      printf "${UI_INFO}[?]${UI_RESET} %s: " "Имя пользователя для агентов"
      read -r AGENT_OS_USER || die "нет ввода — имя пользователя не задано"
      [ -z "$AGENT_OS_USER" ] && warn "имя не может быть пустым"
    done
    if id "$AGENT_OS_USER" >/dev/null 2>&1; then
      ok "пользователь $AGENT_OS_USER уже существует"
    else
      useradd -m -s /bin/bash "$AGENT_OS_USER" || die "не удалось создать пользователя $AGENT_OS_USER"
      ok "пользователь $AGENT_OS_USER создан"
      echo "  Задайте ему пароль (нужен вам для su/ssh-входа — самому агенту он не нужен):"
      passwd "$AGENT_OS_USER" || warn "пароль не задан — задайте позже: passwd $AGENT_OS_USER"
    fi

    grant_agent_autostart "$AGENT_OS_USER"
    grant_connect_port "$AGENT_OS_USER" || true
    # Под пользователем агентов sudo-пароля нет: второй раз право не выдаём, а итог
    # (есть ли оно) проверит последняя строка установки.
    export LABOPS_CONNECT_PORT_HANDLED=1
    # Под пользователем install.sh перезапустится и снова дойдёт до выдачи прав:
    # второй раз спрашивать не нужно, а sudo у нового пользователя нет вовсе.
    export LABOPS_AUTOSTART_GRANTED=1

    NEW_HOME="$(getent passwd "$AGENT_OS_USER" | cut -d: -f6)"

    # Нативный claude ставится в ~/.local/bin, но сам установщик правит PATH
    # только в ~/.bashrc — при интерактивном входе (su - / ssh) claude не
    # найдётся, пока это не сделано. Дописываем один раз, идемпотентно.
    BASHRC="$NEW_HOME/.bashrc"
    PATH_LINE='export PATH="$HOME/.local/bin:$PATH"'
    if ! grep -qsF '.local/bin' "$BASHRC"; then
      printf '\n# labops-agent-architecture: claude (нативный install) живёт тут\n%s\n' "$PATH_LINE" >> "$BASHRC"
      chown "$AGENT_OS_USER":"$AGENT_OS_USER" "$BASHRC"
      ok "PATH для ~/.local/bin дописан в $BASHRC"
    fi
    # Что именно переносить в дом нового пользователя. В МОНОРЕПО-режиме
    # (запуск через корневой install.sh) REPO_DIR = <monorepo>/agent-architecture,
    # а tg-plugin лежит рядом (<monorepo>/tg-plugin) и передан через TG_PLUGIN_DIR.
    # Копировать ТОЛЬКО agent-architecture недостаточно: TG_PLUGIN_DIR остался бы
    # указывать на исходное дерево (часто под /root, mode 700 — недоступно новому
    # пользователю), и tg-plugin "исчезал" → установщик пытался клонировать его
    # как приватный репо и падал с Permission denied. Поэтому переносим ВЕСЬ
    # корень монорепо и переуказываем TG_PLUGIN_DIR на копию.
    MONO_ROOT="$(cd "$REPO_DIR/.." && pwd)"
    if [ -n "${TG_PLUGIN_DIR:-}" ] && [ "$TG_PLUGIN_DIR" = "$MONO_ROOT/tg-plugin" ]; then
      SRC_ROOT="$MONO_ROOT"          # монорепо: переносим целиком
    else
      SRC_ROOT="$REPO_DIR"           # standalone: только agent-architecture
    fi
    DEST_ROOT="$NEW_HOME/$(basename "$SRC_ROOT")"
    # Путь к agent-architecture внутри перенесённого дерева (в монорепо это
    # DEST_ROOT/agent-architecture, в standalone — сам DEST_ROOT).
    REL="${REPO_DIR#"$SRC_ROOT"}"; REL="${REL#/}"
    DEST_REPO="$DEST_ROOT${REL:+/$REL}"
    if [ "$SRC_ROOT" != "$DEST_ROOT" ]; then
      # Пересинхронизируем код в копию под отдельным пользователем при
      # КАЖДОМ запуске — копируем во временную папку рядом и атомарно
      # подменяем ею DEST_ROOT. Раньше копия делалась только один раз
      # ("[ -d "$DEST_REPO/.git" ] || cp -a ..."): Ctrl+C посреди cp -a
      # оставлял битый .git прямо на месте, и повторные запуски install.sh
      # тихо исполняли эту повреждённую/устаревшую копию, полностью
      # игнорируя обновления в исходном дереве (git pull там ни на что не влиял).
      TMP_DEST="$(mktemp -d "$NEW_HOME/.$(basename "$SRC_ROOT").sync.XXXXXX")"
      trap 'rm -rf "$TMP_DEST"' EXIT
      cp -a "$SRC_ROOT/." "$TMP_DEST"
      rm -rf "$DEST_ROOT"
      mv "$TMP_DEST" "$DEST_ROOT"
      trap - EXIT
      chown -R "$AGENT_OS_USER":"$AGENT_OS_USER" "$DEST_ROOT"
    fi
    # Переуказываем tg-plugin на перенесённую копию (в монорепо-режиме).
    if [ "$SRC_ROOT" = "$MONO_ROOT" ] && [ -n "${TG_PLUGIN_DIR:-}" ]; then
      export TG_PLUGIN_DIR="$DEST_ROOT/tg-plugin"
    fi
    # Копию роя в /opt собирает хелпер из этого checkout — уже в доме пользователя.
    if [ "$SRC_ROOT" = "$MONO_ROOT" ]; then
      write_runtime_conf "$AGENT_OS_USER" "$DEST_ROOT" \
        "${CLAUDE_LAB:-$NEW_HOME/.claude-lab}" || true
    fi
    run_voice_step "$AGENT_OS_USER" "$NEW_HOME"
    run_proxy_step "$AGENT_OS_USER" "$NEW_HOME"
    run_ocr_step
    run_skill_tools_step "$AGENT_OS_USER" "$NEW_HOME"
    ok "продолжаю установку от имени $AGENT_OS_USER"
    # Флаги установщика (REUSE_EXISTING=1, SKIP_TG_PLUGIN, PREFLIGHT_DONE,
    # TG_PLUGIN_DIR, INSTALL_TG_LOCAL, ...) должны дойти до install.sh под
    # пользователем, а sudo по умолчанию окружение сбрасывает. Раньше тут был
    # sudo -E, но sudo-rs (Ubuntu 26.04) его игнорирует: установка под
    # пользователем заново гоняла preflight и не ставила локальный tg-plugin.
    # Передаём окружение файлом 600 во владении пользователя — одинаково для
    # sudo и sudo-rs, и значения токенов не попадают в argv. -H ставит HOME
    # пользователя; HOME/PATH/USER root в файл не пишутся.
    ENV_HANDOFF="$(mktemp "$NEW_HOME/.labops-install-env.XXXXXX")"
    env_handoff_write "$ENV_HANDOFF"
    chown "$AGENT_OS_USER":"$AGENT_OS_USER" "$ENV_HANDOFF"
    exec sudo -u "$AGENT_OS_USER" -H bash -c "$ENV_HANDOFF_LOADER" labops-install \
      "$ENV_HANDOFF" "$DEST_REPO/install.sh" "$@"
  else
    warn "продолжаю от root — НЕ рекомендуется для постоянной эксплуатации агентов"
  fi
fi

# ── 2b. Автозапуск агента для обычного пользователя ──────────────
# Установка идёт не от root (как в README: `bash install.sh`). Юнит systemd
# ставит только root, поэтому права на хелпер автостарта выдаём сейчас, пока
# оператор рядом и может ввести пароль sudo. Без них агент не переживёт
# перезагрузку и не поднимется сам после сбоя.
if [ "$(id -u)" -ne 0 ] && [ "$MODE" = "full" ] && [ "${AUTOSTART:-1}" = "1" ] \
   && [ "${LABOPS_AUTOSTART_GRANTED:-0}" != "1" ] && command -v systemctl >/dev/null 2>&1; then
  # -k: не засчитывать пароль, введённый минуту назад для apt, — нужно именно
  # постоянное правило, иначе new-agent.sh упрётся в истёкший кэш sudo.
  if [ -x "$LABOPS_UNIT_HELPER" ] && sudo -k -n -l "$LABOPS_UNIT_HELPER" >/dev/null 2>&1 \
     && [ -x "$LABOPS_RUNTIME_HELPER" ] && sudo -k -n -l "$LABOPS_RUNTIME_HELPER" >/dev/null 2>&1 \
     && { [ ! -d "$REPO_DIR/../tg-plugin" ] \
          || [ "$(runtime_conf_source)" = "$(cd "$REPO_DIR/.." && pwd)" ]; }; then
    : # права и источник копии уже записаны прежней установкой
  elif [ -z "$SUDO" ]; then
    warn "нет sudo — автозапуск агента не настроить: юнит systemd ставит только root. Агент будет запущен, но не переживёт перезагрузку"
  else
    say "2b. Автозапуск агента"
    echo "  Чтобы агент поднимался сам после перезагрузки и сбоев, ему нужен юнит"
    echo "  systemd. Ставит его только root, поэтому выдаём пользователю $(id -un)"
    echo "  право без пароля ровно на два скрипта: $LABOPS_UNIT_HELPER"
    echo "  и $LABOPS_RUNTIME_HELPER — он обновляет копию роя в $LABOPS_RUNTIME_DIR,"
    echo "  из которой работают агенты (так удалённый checkout их не остановит)."
    GRANT_AUTOSTART="${GRANT_AUTOSTART:-}"
    ask_yn GRANT_AUTOSTART "Настроить автозапуск (sudo спросит пароль один раз)?" y
    if [ "$GRANT_AUTOSTART" = "y" ]; then
      grant_agent_autostart "$(id -un)" \
        || warn "права на автозапуск не выданы — агент будет запущен, но не переживёт перезагрузку"
      if [ -d "$REPO_DIR/../tg-plugin" ]; then
        write_runtime_conf "$(id -un)" "$(cd "$REPO_DIR/.." && pwd)" \
          "${CLAUDE_LAB:-$HOME/.claude-lab}" || true
      fi
    else
      note "автозапуск не настроен — агент будет запущен, но не переживёт перезагрузку"
    fi
  fi
fi

# ── 2b2. Порт 443 для прямого подключения сервисов ───────────────
# Установка не от root: помощник и правило sudo ставим сейчас, пока оператор рядом и может
# ввести пароль sudo. На root-пути это уже сделано выше (до перезапуска от пользователя
# агентов). Право проверяется по факту; нет sudo или отказ — сервисы подключаются прежним
# путём, установка продолжается.
if [ "$(id -u)" -ne 0 ] && [ "$MODE" = "full" ] && [ "${LABOPS_DIRECT_CONNECT:-on}" != "off" ] \
   && [ "${LABOPS_CONNECT_PORT_HANDLED:-0}" != "1" ]; then
  if connect_port_granted && cmp -s "$REPO_DIR/orchestration/labops-connect-port" \
       "$CONNECT_PORT_HELPER"; then
    : # помощник той же версии и право уже есть
  elif [ -z "$SUDO" ]; then
    warn "нет sudo — порт 443 для прямого подключения сервисов не настроить"
  else
    say "2b2. Порт 443 для прямого подключения сервисов"
    echo "  Чтобы человек подключал сервисы одной ссылкой (без ChatGPT / claude.ai), агенту нужно"
    echo "  открывать порт 443 на короткое время. Ставим помощника $CONNECT_PORT_HELPER и даём"
    echo "  пользователю $(id -un) право без пароля ровно на него (он только отдаёт сокет)."
    grant_connect_port "$(id -un)" || true
  fi
fi

# ── 2c. Голос ─────────────────────────────────────────────────────
# Под root с отдельным пользователем шаг уже выполнен выше (LABOPS_VOICE_DONE
# пришёл с окружением). Здесь — установка от root без отдельного пользователя и
# от обычного пользователя с sudo.
if [ "$MODE" != "test" ] && [ "${LABOPS_VOICE_DONE:-0}" != "1" ]; then
  if [ "$(id -u)" -eq 0 ] || [ -n "$SUDO" ]; then
    run_voice_step "$(id -un)" "$HOME"
  else
    warn "нет sudo — сервис голоса не поставить (нужен root); текст работает"
  fi
fi

# ── 2d. Прокси для Donut Browser ──────────────────────────────────
# Под root с отдельным пользователем шаг уже выполнен выше (LABOPS_PROXY_DONE пришёл с
# окружением). Здесь — установка от root без отдельного пользователя и от обычного с sudo.
if [ "$MODE" != "test" ] && [ "${LABOPS_PROXY_DONE:-0}" != "1" ]; then
  run_proxy_step "$(id -un)" "$HOME"
fi

# ── 2e. OCR для маскирования вложений ─────────────────────────────
# Под root с отдельным пользователем шаг уже выполнен выше (LABOPS_OCR_DONE пришёл с
# окружением). Здесь — установка от root без отдельного пользователя и от обычного с sudo.
if [ "$MODE" != "test" ] && [ "${LABOPS_OCR_DONE:-0}" != "1" ]; then
  if [ "$(id -u)" -eq 0 ] || [ -n "$SUDO" ]; then
    run_ocr_step
  else
    warn "нет sudo — Tesseract не поставить (нужен root); фото и PDF не будут маскироваться"
  fi
fi

# ── 2e. Программы для скиллов ─────────────────────────────────────
# Под root с отдельным пользователем шаг уже выполнен выше (LABOPS_SKILL_TOOLS_DONE пришёл с
# окружением). Здесь — установка от root без отдельного пользователя и от обычного с sudo.
if [ "$MODE" != "test" ] && [ "${LABOPS_SKILL_TOOLS_DONE:-0}" != "1" ]; then
  if [ "$(id -u)" -eq 0 ] || [ -n "$SUDO" ]; then
    run_skill_tools_step "$(id -un)" "$HOME"
  else
    warn "нет sudo — программы скиллов не поставить (нужен root); скиллы документов и браузера не заработают"
  fi
fi

LAB_DIR="${CLAUDE_LAB:-$HOME/.claude-lab}"

# ── 3. Claude Code (или Codex) и остальное окружение ─────────────
if [ "$HARNESS" = "codex" ]; then say "3. Codex и окружение"; else say "3. Claude Code и окружение"; fi
# Выбор харнеса записывается здесь: шаг 3 идёт уже от пользователя агентов, а swarm.env
# лежит в его лаборатории. Если рой уже работает на другом харнесе, установка останавливается:
# смена харнеса у существующего роя установщиком не делается.
harness_set_swarm "$HARNESS" || die "харнес роя не записан — см. сообщение выше"
# Нативный установщик claude.ai кладёт бинарник в ~/.local/bin и правит PATH
# только в ~/.bashrc — а install.sh запускается не-login шеллом (sudo -u ... -H
# bash install.sh), rc-файлы не подгружаются. Подмешиваем каталог в PATH ЗАРАНЕЕ,
# иначе уже стоящий claude не находится и install.sh на каждом запуске зря
# дёргает curl | bash (сам установщик идемпотентен и просто ничего не ставит
# повторно, но это лишняя сетевая операция и шумное предупреждение).
export PATH="$HOME/.local/bin:$PATH"

# Скачиваем установочный скрипт в файл и запускаем отдельной командой, а НЕ
# конвейером `curl -fsSL … | bash`. Конвейер под `set -e` + `pipefail` обрывал
# установку молча: curl -f отдаёт 22, конвейер падает, и die двумя строками
# ниже уже не выполняется — оператор видел только `curl: (22)` и внезапный
# конец. Функция объявлена на верхнем уровне: ею ставятся и claude, и bun, а
# раньше она жила внутри ветки «claude не найден» — на машине с уже стоящим
# claude её просто не существовало.
fetch_and_run() {   # <url> → 0 успех, 1 не скачалось, 2 скрипт упал
  local url="$1" tmp rc=0
  tmp="$(mktemp)"
  if ! curl -fsSL --connect-timeout 7 --max-time 180 "$url" -o "$tmp"; then
    rm -f "$tmp"; return 1
  fi
  bash "$tmp" || rc=2
  rm -f "$tmp"
  return "$rc"
}

if [ "$HARNESS" = "codex" ]; then
  # Codex закреплённой версии: драйвер агента опирается на протокол app-server этой версии.
  step "ставлю Codex CLI $CODEX_PINNED_VERSION (пакет релиза openai/codex, проверка sha256)"
  CODEX_INSTALLED="$(codex_install_pinned)" || die "установка Codex CLI не удалась — причина выше.
    Повторите ./install.sh; если github.com с этой машины недоступен, нужен другой маршрут."
  ok "codex $(codex_version_of "$CODEX_INSTALLED") — $CODEX_INSTALLED"
  echo "    Модель подключается через подписку ChatGPT — вход будет запрошен ниже, перед созданием агента."
elif ! command -v claude >/dev/null 2>&1; then
  # Скачиваем в файл и запускаем отдельной командой, а НЕ конвейером
  # `curl -fsSL … | bash`. Конвейер под `set -e` + `pipefail` обрывал установку
  # молча: curl -f отдаёт 22, конвейер падает, и die двумя строками ниже уже не
  # выполняется — оператор видел только `curl: (22)` и внезапный конец.
  step "устанавливаю Claude Code (нативный бинарь, без Node.js)"
  if ! fetch_and_run "https://claude.ai/install.sh"; then
    # claude.ai — это только редирект; версия, манифест и сам бинарь (с проверкой
    # SHA256 внутри bootstrap) лежат на downloads.claude.ai, за другой
    # инфраструктурой. Cloudflare режет именно фронт, поэтому прямой адрес часто
    # жив — случай 08.09.2026: claude.ai отдавал 403, downloads — 200.
    warn "claude.ai недоступен — пробую напрямую downloads.claude.ai"
    fetch_and_run "https://downloads.claude.ai/claude-code-releases/bootstrap.sh" || true
  fi
fi
if [ "$HARNESS" = "codex" ]; then
  :
elif command -v claude >/dev/null 2>&1; then
  ok "claude найден"
  echo "    Модель подключается через подписку (Max/Pro) — авторизация будет запрошена ниже, перед созданием агента, если ещё не входили."
else
  die "установка Claude Code не удалась.
    Проверьте, доходит ли эта машина до источника дистрибутива:
      curl -sSI -o /dev/null -w '%{http_code}\\n' https://downloads.claude.ai/claude-code-releases/latest
    403 значит, что адрес режется на стороне Anthropic/Cloudflare (закрытый
    регион или репутация адреса датацентра) — нужен другой хост или маршрут.
    Иначе поставьте вручную:
      curl -fsSL https://downloads.claude.ai/claude-code-releases/bootstrap.sh -o /tmp/bs.sh && bash /tmp/bs.sh"
fi

# bun гоняет Telegram-канал агента (bun src/server.ts). Ставим ЗДЕСЬ, а не
# полагаемся на tg-plugin/install.sh: тот вызывается лишь при INSTALL_TG_LOCAL=1
# и, если его вызов не состоялся или упал, установка просто пишет warn и идёт
# дальше — агент получается «зелёным», но немым (12.09.2026 у клиента: канал не
# поднялся, а bun не оказалось вовсе). Ставим уже ПОД пользователем агента:
# сессия ищет bun в "$HOME/.bun/bin" (orchestration/start-agent.sh), и bun,
# поставленный root, ей не виден. Установщик bun требует unzip — он уже стоит
# системным пакетом (шаг 1).
if ! command -v bun >/dev/null 2>&1 && [ ! -x "$HOME/.bun/bin/bun" ]; then
  step "устанавливаю bun — на нём работает Telegram-канал"
  # Тот же приём, что и с claude: скачиваем в файл и запускаем отдельной
  # командой. Конвейер `curl … | bash` под set -e + pipefail терял бы код
  # ошибки curl и обрывал установку молча.
  fetch_and_run "https://bun.sh/install" || true
fi
export PATH="$HOME/.bun/bin:$PATH"
if command -v bun >/dev/null 2>&1; then
  ok "bun $(bun --version 2>/dev/null)"
else
  warn "bun поставить не удалось — Telegram-канал будет недоступен, поставьте вручную под пользователем агента:
      curl -fsSL https://bun.sh/install -o /tmp/bun-install.sh && bash /tmp/bun-install.sh"
fi

if command -v systemctl >/dev/null 2>&1; then ok "systemd найден"; else
  warn "systemd (systemctl) не найден — автозапуск недоступен (Linux+systemd обязателен для сервиса)."
  warn "на macOS/без systemd агент можно запускать вручную, но не как службу."
fi
command -v python3 >/dev/null 2>&1 && ok "python3" || warn "python3 не найден (часть шагов деградирует)"

# ── 4. Клонирование соседних репозиториев (если их ещё нет) ──────
# GITHUB_TOKEN нужен только для приватного labops-second-brain на чистой
# машине без gh и без настроенного SSH-ключа. Токен передаётся через -c
# http.extraHeader только для ЭТОГО вызова git — не пишется в .git/config
# и не оседает на диске.
say "4. Клонирование соседних репозиториев"
clone_repo() {
  local name="$1" url="$2" dest="$3"
  if [ -d "$dest/.git" ]; then
    ok "$name уже на месте: $dest"
    return 0
  fi
  say "Клонирую $name → $dest"
  local err_log; err_log="$(mktemp)"
  if git clone --depth=1 "$url" "$dest" 2>"$err_log"; then
    ok "$name склонирован"
    rm -f "$err_log"
    return 0
  fi

  # Классифицируем причину по тексту ошибки git — НЕ сваливаем всё на
  # "приватный репо / нет токена". Ошибки прав/пути (напр. клон в /root,
  # недоступный после смены пользователя) и сетевые сбои требуют совсем
  # других действий, чем отсутствие токена.
  local errs; errs="$(cat "$err_log")"
  case "$errs" in
    *"Permission denied"*|*"could not create"*|*"unable to create"*|*"Read-only file system"*|*"No space left"*)
      cat "$err_log" >&2
      die "$name: клонирование не удалось из-за ПРАВ/ФС на пути назначения ($dest), а не из-за доступа к репозиторию.
    Частая причина — исходное дерево лежит под /root (mode 700) и недоступно пользователю агента.
    Клонируйте/запускайте установку НЕ из /root (напр. /opt или домашний каталог оператора)." ;;
    *"Could not resolve host"*|*"Failed to connect"*|*"Connection refused"*|*"Connection timed out"*|*"timed out"*)
      cat "$err_log" >&2
      die "$name: сетевая ошибка при клонировании ($url) — проверьте интернет/DNS/прокси на этой машине и повторите." ;;
  esac

  # Иначе это похоже на проблему доступа к репозиторию (приватный / нет прав).
  if [ -n "${GITHUB_TOKEN:-}" ]; then
    warn "$name недоступен анонимно (приватный?) — пробую с GITHUB_TOKEN"
    local auth_header
    auth_header="Authorization: basic $(printf 'x-access-token:%s' "$GITHUB_TOKEN" | base64 -w0)"
    if git -c http.extraHeader="$auth_header" clone --depth=1 "$url" "$dest" 2>"$err_log"; then
      ok "$name склонирован (по GITHUB_TOKEN)"
    else
      cat "$err_log" >&2
      die "$name: клонирование не удалось даже с GITHUB_TOKEN — проверьте, что токен выпущен для аккаунта-владельца репозитория и имеет право Contents:Read на $name."
    fi
  else
    cat "$err_log" >&2
    die "$name недоступен анонимно (репозиторий приватный?) и GITHUB_TOKEN не задан.
    На чистом сервере без gh/SSH экспортируйте токен и перезапустите:
      GITHUB_TOKEN=ghp_xxx ./install.sh
    Либо склонируйте вручную и перезапустите install.sh:
      git clone $url $dest"
  fi
  rm -f "$err_log"
}

if [ "$MODE" != "test" ]; then

SB="${SECOND_BRAIN_DIR:-$HOME/labops-second-brain}"
if [ "${SKIP_SECOND_BRAIN:-0}" != "1" ]; then
  clone_repo "labops-second-brain" "https://github.com/dediukhinpa/labops-second-brain.git" "$SB"
else
  warn "labops-second-brain пропущен (SKIP_SECOND_BRAIN=1) — токен агента придётся ввести вручную"
  SB=""
fi

# Сосед по монорепо -- источник истины. install.sh лежит в
# labops-ai-assistant/agent-architecture/, значит tg-plugin ему брат: ../tg-plugin.
# Раньше сюда смотрели, только если оператор ЯВНО задал TG_PLUGIN_DIR, иначе шёл
# клон отдельного репозитория labops-tg-plugin -- он ещё жив, поэтому установка
# не падала, а тихо ставила устаревший плагин мимо монорепо.
TG_SIBLING="$(cd "$REPO_DIR/.." 2>/dev/null && pwd || true)/tg-plugin"
if [ "${SKIP_TG_PLUGIN:-0}" = "1" ]; then
  warn "tg-plugin пропущен (SKIP_TG_PLUGIN=1) — Telegram-канал будет пропущен"
  TG=""
elif [ -n "${TG_PLUGIN_DIR:-}" ] && [ -d "$TG_PLUGIN_DIR" ]; then
  TG="$TG_PLUGIN_DIR"
  ok "tg-plugin взят по TG_PLUGIN_DIR: $TG"
elif [ -d "$TG_SIBLING" ]; then
  TG="$TG_SIBLING"
  ok "tg-plugin взят из монорепо: $TG"
else
  TG="${TG_PLUGIN_DIR:-$HOME/labops-tg-plugin}"
  warn "tg-plugin не найден рядом в монорепо — клонирую отдельный репозиторий (устаревший источник)"
  clone_repo "labops-tg-plugin" "https://github.com/dediukhinpa/labops-tg-plugin.git" "$TG"
fi

fi  # [ "$MODE" != "test" ]

# скрипты должны быть исполняемыми
chmod +x "$REPO_DIR"/test.sh "$REPO_DIR"/orchestration/*.sh "$REPO_DIR"/skills/create-agent/*.sh \
         "$REPO_DIR"/agent-template/install.sh 2>/dev/null || true

# ── 5. Self-test (gate) ──────────────────────────────────────────
# Часть проверок — юнит-тесты компонентов: они поднимают настоящие процессы,
# свои tmux-серверы и исполняют файлы из временного каталога. На чужой машине
# (контейнер с урезанным /proc, /tmp с noexec, отсутствующий python3) такой
# тест падает по причинам, не связанным с работоспособностью роя, — а установка
# при этом намертво останавливалась перед созданием первого агента, и обойти
# это оператор мог только правкой установщика. Поэтому gate остаётся включённым
# по умолчанию, но у оператора есть явный обход. В режиме --test-only флаг
# игнорируется: прогон тестов и есть весь смысл этого режима.
say "5. Self-test репозитория"
if [ "${SKIP_SELFTEST:-0}" = "1" ] && [ "$MODE" != "test" ]; then
  warn "self-test пропущен (SKIP_SELFTEST=1) — целостность репозитория не проверена"
else
  bash "$REPO_DIR/test.sh" || die "self-test провален — установка остановлена.
    Разберите красные строки выше: их вывод глушится, прогоните упавшую проверку
    отдельно (напр. bash orchestration/lib/preflight.test.sh) — она печатает причину.
    Если проверки падают из-за окружения, а не кода, и вы принимаете риск:
      SKIP_SELFTEST=1 ./install.sh"
fi

[ "$MODE" = "test" ] && { ok "только self-test — готово."; exit 0; }

# ── 6. Первый агент — Developer ──────────────────────────────────
# Подготовка без агента (--no-agent) на claude заканчивается здесь, как и раньше. На codex — после
# шага 5b: new-agent.sh для codex ставит pii-proxy агента, а тот требует сервис маскирования хоста
# (pii-setup.sh host); без него путь «prep → codex login → new-agent.sh» упирался в «нет токена
# сервиса». Завершение prep для codex — ниже, после 5b.
if [ "$MODE" = "prep" ] && [ "$HARNESS" != "codex" ]; then
  say "Подготовка завершена (--no-agent). Чтобы создать первого агента:"
  echo "    claude --dangerously-skip-permissions   # один раз, войдите в браузере, затем /exit"
  echo "    bash skills/create-agent/new-agent.sh"
  exit 0
fi

# ── 5b. Маскирование ПДн перед моделью ───────────────────────────
# Один pseudonymizer на хост; pii-proxy на агента ставит new-agent.sh. По умолчанию ВКЛЮЧЕНО:
# агент, установленный из репо, не должен ходить в модель в обход маскирования. Отключение -
# только явно (SKIP_PII_PROXY=1) и с громким предупреждением.
# shellcheck source=orchestration/lib/pii.sh
. "$REPO_DIR/orchestration/lib/pii.sh"
say "5b. Маскирование персональных данных (pii-proxy)"
pii_geo_check
if [ "$HARNESS" = "codex" ] && ! pii_enabled; then
  die "рой на Codex без маскирования ПДн не ставится (решение владельца): уберите SKIP_PII_PROXY=1"
fi
if pii_enabled; then
  # PII_SRC_DIR: new-agent.sh запускается из копии роя в /opt, где pii-* нет, - код берём отсюда.
  if [ -d "$REPO_DIR/../pii-proxy" ] && [ -d "$REPO_DIR/../vendor/labops-pii" ]; then
    export PII_SRC_DIR="$(cd "$REPO_DIR/.." && pwd)"
  fi
  if ! bash "$REPO_DIR/orchestration/pii-setup.sh" host; then
    [ "$HARNESS" != "codex" ] || die "сервис маскирования НЕ установлен, а агент на Codex без него не ставится.
    Повторить: bash $REPO_DIR/orchestration/pii-setup.sh host, затем ./install.sh"
    warn "сервис маскирования НЕ установлен - агент будет создан БЕЗ маскирования ПДн."
    warn "Повторить: bash $REPO_DIR/orchestration/pii-setup.sh host  (или SKIP_PII_PROXY=1 осознанно)"
  fi
else
  warn "SKIP_PII_PROXY=1: маскирование ПДн ОТКЛЮЧЕНО. Агент пойдёт в модель напрямую,"
  warn "персональные данные уйдут провайдеру немаскированными (152-ФЗ)."
fi

# Подготовка без агента на codex: сервис маскирования уже стоит (выше), осталось создать каталог
# общего входа роя — `codex login` с CODEX_HOME на несуществующий каталог не работает, а раньше его
# создавал только шаг 6, до которого prep не доходит.
if [ "$MODE" = "prep" ]; then
  CODEX_SHARED="$(codex_shared_home)"
  mkdir -p "$CODEX_SHARED" && chmod 700 "$CODEX_SHARED"
  ok "каталог общего входа роя в ChatGPT: $CODEX_SHARED (700)"
  say "Подготовка завершена (--no-agent). Чтобы создать первого агента:"
  echo "    CODEX_HOME=$CODEX_SHARED $(codex_bin || echo codex) login --device-auth   # один раз на рой"
  echo "    bash $REPO_DIR/skills/create-agent/new-agent.sh"
  exit 0
fi

say "6. Первый агент — Developer (Разработчик)"
echo "  Developer — кодер и «прораб»: он же дальше поднимает остальных агентов"
echo "  своим скиллом create-agent. Сейчас проведём его настройку."
echo

# Авторизация Claude Code — нужна ДО создания агента (иначе агент не достучится
# до модели). Все агенты этого пользователя запускаются как персистентная TUI-
# сессия (orchestration/start-agent.sh: "claude --dangerously-skip-permissions",
# БЕЗ -p) — а не headless. TUI-сессия проверяет ТОЛЬКО ~/.claude/.credentials.json
# и не читает CLAUDE_CODE_OAUTH_TOKEN вообще (подтверждено эмпирически: с
# валидным токеном в окружении "claude -p" отвечает, а голый "claude
# --dangerously-skip-permissions" всё равно показывает экран логина). Поэтому
# headless-путь ("claude setup-token" + CLAUDE_CODE_OAUTH_TOKEN) не используется
# нигде в этой архитектуре — единственная авторизация ниже. Файл — на уровне
# $HOME, не на уровне агента: все агенты этого пользователя используют одну и
# ту же сессию, входить нужно один раз на пользователя, не на агента.
# Проверяет не просто наличие файла, а что в нём реально лежит непустой
# accessToken — claude может создать файл раньше, чем допишет в него токен
# (или оставить пустой {} при прерванном логине), простой "-f" это не ловит.
creds_valid() {
  local f="$HOME/.claude/.credentials.json"
  [ -s "$f" ] || return 1
  local token
  token="$(jq -r '.claudeAiOauth.accessToken // empty' "$f" 2>/dev/null)" || return 1
  [ -n "$token" ]
}

# Вход можно отложить: SKIP_CLAUDE_LOGIN=1 или «s» на приглашении ниже. Раньше установка
# без входа обрывалась намертво — а у оператора бывает, что браузера под рукой нет или
# подписку подключат позже. new-agent.sh без входа не падает: агент создаётся и
# помечается degraded, войти можно потом одной командой (печатаем её в итоге).
CLAUDE_LOGIN_SKIPPED=0
CODEX_LOGIN_SKIPPED=0
if [ "$HARNESS" = "codex" ]; then
  # Один вход на весь рой: в общий каталог, у каждого агента — ссылки на него (см.
  # lib/codex-watch.sh, codex_link_shared_auth). Вход по коду: codex печатает ссылку и код,
  # оператор вводит код в браузере на любом устройстве — браузер на сервере не нужен.
  CODEX_SHARED="$(codex_shared_home)"
  mkdir -p "$CODEX_SHARED" && chmod 700 "$CODEX_SHARED"
  CODEX_AUTH_NOW="$(codex_auth_state_home "$CODEX_SHARED")"
  if [ "$CODEX_AUTH_NOW" = "chatgpt" ]; then
    ok "Codex уже вошёл в ChatGPT ($CODEX_SHARED)"
  elif [ "${SKIP_CODEX_LOGIN:-0}" = "1" ]; then
    CODEX_LOGIN_SKIPPED=1
    warn "вход в ChatGPT пропущен (SKIP_CODEX_LOGIN=1) — агент не подключится к модели до входа"
  else
    say "Вход в ChatGPT (подписка, один вход на весь рой)"
    [ "$CODEX_AUTH_NOW" != "apikey" ] || warn "сейчас Codex вошёл по API-ключу — рой работает по подписке, войдите через ChatGPT"
    echo "  Codex покажет ссылку и код. Откройте ссылку на любом устройстве, войдите в"
    echo "  аккаунт ChatGPT, подписку которого будет использовать рой, и введите код."
    echo "  Войти позже: введите s — установка продолжится без входа."
    printf "${UI_INFO}[?]${UI_RESET} %s" "Enter — войти сейчас, s — пропустить: "
    LOGIN_CHOICE=""
    read -r LOGIN_CHOICE || LOGIN_CHOICE="s"
    case "$LOGIN_CHOICE" in
      s|S|ы|Ы)
        CODEX_LOGIN_SKIPPED=1
        warn "вход отложен — агент будет создан, но к модели не подключится до входа" ;;
      *)
        CODEX_HOME="$CODEX_SHARED" "$(codex_bin || echo codex)" login --device-auth \
          || warn "codex login завершился с ошибкой"
        if [ "$(codex_auth_state_home "$CODEX_SHARED")" = "chatgpt" ]; then
          ok "Codex вошёл в ChatGPT ($CODEX_SHARED)"
        else
          die "вход не завершён — перезапустите ./install.sh, когда будете готовы войти, или продолжите без входа: SKIP_CODEX_LOGIN=1 ./install.sh"
        fi ;;
    esac
  fi
elif creds_valid; then
  ok "Claude Code уже авторизован (\$HOME/.claude/.credentials.json)"
elif [ "${SKIP_CLAUDE_LOGIN:-0}" = "1" ]; then
  CLAUDE_LOGIN_SKIPPED=1
  warn "вход в Claude Code пропущен (SKIP_CLAUDE_LOGIN=1) — агент не подключится к модели до входа"
else
  say "Вход в Claude Code (подписка Max/Pro)"
  echo "  Сейчас подключу вас к сессии логина в этом же терминале."
  echo "  Экран логина сам не появляется: сначала claude спросит про"
  echo "  доверие папке (Yes, I trust this folder) и сразу откроет"
  echo "  обычный рабочий интерфейс — внизу будет мелкая надпись"
  echo "  'Not logged in · Run /login'. Наберите там команду /login и"
  echo "  нажмите Enter — вот тогда появится ссылка для входа в браузере."
  echo "  Как только вход завершится, установщик сам это обнаружит и"
  echo "  закроет сессию — руками жать /exit не нужно."
  echo "  Войти позже: введите s — установка продолжится без входа."
  printf "${UI_INFO}[?]${UI_RESET} %s" "Enter — войти сейчас, s — пропустить: "
  LOGIN_CHOICE=""
  # Без терминала (stdin закрыт) read падает — считаем это отказом от входа, а не ошибкой.
  read -r LOGIN_CHOICE || LOGIN_CHOICE="s"
  case "$LOGIN_CHOICE" in
    s|S|ы|Ы)
      CLAUDE_LOGIN_SKIPPED=1
      warn "вход отложен — агент будет создан, но к модели не подключится до входа"
      ;;
  esac
fi

if [ "$HARNESS" != "codex" ] && [ "$CLAUDE_LOGIN_SKIPPED" = "0" ] && ! creds_valid; then
  LOGIN_SESSION="installer-login-$$"
  tmux new-session -d -s "$LOGIN_SESSION" \
    "claude --dangerously-skip-permissions; sleep 2"

  # Фоновый вотчер: параллельно с тем, что пользователь сидит внутри
  # tmux attach (см. ниже), следит за появлением валидного токена и сам
  # завершает сессию логина — пользователю не нужен второй терминал.
  (
    LOGIN_TIMEOUT=300
    LOGIN_WAITED=0
    while ! creds_valid; do
      if ! tmux has-session -t "=$LOGIN_SESSION" 2>/dev/null; then
        exit 0
      fi
      if [ "$LOGIN_WAITED" -ge "$LOGIN_TIMEOUT" ]; then
        exit 0
      fi
      sleep 3
      LOGIN_WAITED=$((LOGIN_WAITED + 3))
    done
    tmux send-keys -t "=$LOGIN_SESSION:^.{top-left}" "/exit" Enter
    sleep 2
    tmux kill-session -t "=$LOGIN_SESSION" 2>/dev/null || true
  ) &
  LOGIN_WATCHER_PID=$!

  tmux attach -t "=$LOGIN_SESSION" 2>/dev/null || true
  wait "$LOGIN_WATCHER_PID" 2>/dev/null || true

  if creds_valid; then
    tmux kill-session -t "=$LOGIN_SESSION" 2>/dev/null || true
    ok "Claude Code авторизован (\$HOME/.claude/.credentials.json)"
  else
    die "вход не завершён (валидный accessToken в \$HOME/.claude/.credentials.json так и не появился) — перезапустите ./install.sh, когда будете готовы войти, или продолжите без входа: SKIP_CLAUDE_LOGIN=1 ./install.sh"
  fi
fi

# Канал ставим и тогда, когда install.sh архитектуры запустили напрямую, а не
# через корневой install.sh монорепо: INSTALL_TG_LOCAL в этом случае не выставлен,
# и прежний код лишь писал «ещё не установлен». Агент поднимался немым, а
# оператор узнавал об этом много позже — по «нет node_modules» на сборке копии
# роя, без единого намёка на причину (09.10.2026, установка у клиента).
# Ссылка node_modules из чужого $HOME (дерево скопировали с другой машины)
# роняет bun install с ENOENT и сама не исчезает — убираем до всех проверок.
[ -n "$TG" ] && [ -d "$TG/plugin" ] && clear_foreign_modules "$TG/plugin"
if [ "${INSTALL_TG_LOCAL:-0}" != "1" ] && [ -n "$TG" ] && [ "$TG" = "$TG_SIBLING" ] \
   && [ -f "$TG/install.sh" ]; then
  INSTALL_TG_LOCAL=1
  note "tg-plugin — сосед по монорепо, ставлю его в этом же прогоне"
fi
if [ -n "$TG" ] && [ ! -d "$TG/plugin/node_modules" ]; then
  # -f, а не -x: архив с GitHub (zip/tarball) теряет бит исполнения, и прежнее
  # условие уводило установку в warn на ровном месте.
  if [ "${INSTALL_TG_LOCAL:-0}" = "1" ] && [ -f "$TG/install.sh" ]; then
    # Монорепо (общий install.sh): ставим Telegram-канал автоматически,
    # в контексте того же (не-root) пользователя, до создания агента.
    say "Установка Telegram-канала (labops-tg-plugin)"
    # LABOPS_AGENT_FLOW=1 сообщает tg-plugin, что дальше будет new-agent.sh —
    # он сам создаст channel.env и подтянет хуки из settings.json воркспейса.
    # Без этого сигнала tg-plugin считает установку standalone и пугает
    # оператора "закройте пункты", хотя в агентском флоу они закрываются сами.
    # Вывод установщика канала СОХРАНЯЕМ и при сбое показываем. Раньше здесь
    # был только мягкий warn: установщик плагина падал (например, на скачивании
    # bun), причина исчезала вместе с его выводом, а оператор узнавал о беде
    # много позже — по «bun не найден» у созданного агента, без единого намёка,
    # что именно не получилось (12.09.2026, установка у клиента).
    TG_LOG="$(mktemp)"
    if ( cd "$TG" && LABOPS_AGENT_FLOW=1 bash ./install.sh ) 2>&1 | tee "$TG_LOG"; then
      :
    else
      warn "установка labops-tg-plugin завершилась с ошибкой — Telegram-канал будет недоступен. Последние строки её вывода:"
      tail -n 20 "$TG_LOG" | sed 's/^/      /'
      warn "полный вывод: $TG_LOG"
    fi
  else
    if [ ! -f "$TG/install.sh" ]; then
      warn "в $TG нет install.sh — дерево плагина неполное, перекачайте репозиторий"
    else
      warn "labops-tg-plugin ещё не установлен ($TG) — Telegram-канал будет недоступен, пока не выполните: bash $TG/install.sh"
    fi
  fi
fi
# second-brain по канону ставится ОТДЕЛЬНЫМ вторым шагом ПОСЛЕ архитектуры,
# поэтому его отсутствие здесь — норма, а не degraded. И токен потом выдаётся
# НЕ вручную: scripts/connect-agents.sh (в его install.sh) сам подключит агента.
# Печатаем спокойную инфо-строку, а не warn.
[ -n "$SB" ] && [ ! -x "$SB/.venv/bin/python" ] && \
  note "labops-second-brain пока не развёрнут — это нормально: он ставится вторым шагом (sudo bash $SB/scripts/install.sh), и его установщик сам выдаст токен агенту (connect-agents.sh). До этого recall у агента выключен."
export AGENT_NAME="${AGENT_NAME:-Developer}"
[ -n "$SB" ] && export SECOND_BRAIN_DIR="$SB"
[ -n "$TG" ] && export TG_PLUGIN_DIR="$TG"

# ── Копия роя в /opt ────────────────────────────────────────────
# Агенты работают из копии $LABOPS_RUNTIME_DIR, а не из этого checkout: его
# можно удалить, перенести или переключить на другую ветку, не уронив агентов.
# Копию собирает root-хелпер из checkout, записанного в $LABOPS_RUNTIME_CONF.
# Без хелпера (нет sudo, standalone-клон) — как раньше, из checkout.
RUNTIME_ARCH="$REPO_DIR"
MONO_ROOT_NOW="$(cd "$REPO_DIR/.." && pwd)"
RUNTIME_FALLBACK_HINT="агенты работают из $MONO_ROOT_NOW; не удаляйте и не переносите его"
if [ "$MODE" = "full" ] && [ -n "$TG" ] && [ "$TG" = "$MONO_ROOT_NOW/tg-plugin" ]; then
  say "Копия роя в $LABOPS_RUNTIME_DIR"
  # Копия только читается, поэтому зависимости плагина ставим в checkout до неё.
  # Не только когда их нет совсем: после git pull с новой зависимостью lock
  # новее node_modules, и хелпер копии откажется деплоить устаревшие модули.
  TG_DEPS_STALE=0
  clear_foreign_modules "$TG/plugin"
  [ -d "$TG/plugin/node_modules" ] || TG_DEPS_STALE=1
  for _lock in "$TG/plugin/bun.lock" "$TG/plugin/bun.lockb"; do
    [ -f "$_lock" ] && [ "$_lock" -nt "$TG/plugin/node_modules" ] && TG_DEPS_STALE=1
  done
  # Сбой bun install раньше глотался (`--silent ... || true`), и дальше хелпер
  # копии отказывался собирать рой сообщением «нет tg-plugin/plugin/node_modules»
  # — без причины, по которой модулей нет. Вывод сохраняем и показываем.
  if [ "$TG_DEPS_STALE" = "1" ]; then
    if command -v bun >/dev/null 2>&1; then
      step "ставлю зависимости плагина (bun install в $TG/plugin)"
      BUN_LOG="$(mktemp)"
      if ( cd "$TG/plugin" && bun install ) >"$BUN_LOG" 2>&1; then
        # Хелпер копии сверяет mtime: bun.lock новее node_modules — «модули устарели». bun 1.4
        # пишет bun.lock (он не в git — его создаёт сам bun install) ПОСЛЕ node_modules, и
        # на каждой новой установке копия роя не собиралась сразу после успешного bun install.
        # Модули только что сверены с lock-файлом — так и отмечаем.
        touch "$TG/plugin/node_modules"
        ok "зависимости плагина установлены"
      else
        warn "bun install в $TG/plugin не прошёл — Telegram-канал не запустится, а копия роя не соберётся. Последние строки:"
        tail -n 15 "$BUN_LOG" | sed 's/^/      /'
        warn "полный вывод: $BUN_LOG"
      fi
    else
      warn "в $TG/plugin нет node_modules, а bun недоступен — поставьте bun под пользователем агента и повторите: bash $TG/install.sh"
    fi
  fi
  if [ ! -x "$LABOPS_RUNTIME_HELPER" ]; then
    warn "нет $LABOPS_RUNTIME_HELPER — $RUNTIME_FALLBACK_HINT"
  elif [ "$(runtime_conf_source)" != "$MONO_ROOT_NOW" ]; then
    warn "копия роя собирается из $(runtime_conf_source), а не отсюда"
    warn "перезапустите install.sh с sudo, чтобы сменить источник"
    warn "$RUNTIME_FALLBACK_HINT"
  elif { [ "$(id -u)" -eq 0 ] && "$LABOPS_RUNTIME_HELPER"; } \
       || { [ "$(id -u)" -ne 0 ] && sudo -n "$LABOPS_RUNTIME_HELPER"; }; then
    RUNTIME_ARCH="$LABOPS_RUNTIME_DIR/agent-architecture"
    TG="$LABOPS_RUNTIME_DIR/tg-plugin"
    export TG_PLUGIN_DIR="$TG"
    export AGENT_ARCH_DIR="$RUNTIME_ARCH"
    ok "агенты работают из $LABOPS_RUNTIME_DIR"
  else
    warn "копия роя не собрана — $RUNTIME_FALLBACK_HINT"
  fi
fi

# new-agent.sh пишет в этот файл итог: ok или degraded. По нему решаем, что
# сказать в конце, — иначе «Developer создан, напишите ему» печаталось и тогда,
# когда агент так и не запустился.
NEW_AGENT_STATUS_FILE="$(mktemp)"
export NEW_AGENT_STATUS_FILE
bash "$RUNTIME_ARCH/skills/create-agent/new-agent.sh"
NEW_AGENT_STATUS="$(cat "$NEW_AGENT_STATUS_FILE" 2>/dev/null || true)"
rm -f "$NEW_AGENT_STATUS_FILE"

# Скилл create-agent у Developer берётся из общей копии скиллов, которую
# agent-template/install.sh кладёт в $LAB_DIR/shared/skills.
# id первого агента — тот же, что выбрал new-agent.sh: NEW_AGENT_ID для нелатинского имени.
DEV_WS="$LAB_DIR/${NEW_AGENT_ID:-$(echo "$AGENT_NAME" | tr '[:upper:]' '[:lower:]' | tr ' ' '-')}/.claude"
if [ -d "$DEV_WS" ] && [ ! -f "$DEV_WS/skills/create-agent/SKILL.md" ]; then
  warn "у Developer нет скилла create-agent — выполните:"
  warn "  bash $RUNTIME_ARCH/orchestration/sync-skills.sh"
fi

say "Готово."
if [ "$NEW_AGENT_STATUS" = "ok" ]; then
  printf "  ${UI_OK}Developer создан и запущен.${UI_RESET} Напишите ему в Telegram.\n"
else
  printf "  ${UI_WARN}Developer создан, но не всё включено — см. список «Что НЕ работает» выше.${UI_RESET}\n"
  echo "  Пока эти пункты не закрыты, агент может не отвечать в Telegram."
fi
if [ "$CODEX_LOGIN_SKIPPED" = "1" ] \
   && [ "$(codex_auth_state_home "$(codex_shared_home)")" != "chatgpt" ]; then
  printf "  ${UI_WARN}Вход в ChatGPT отложен — агенты не ответят, пока вы не войдёте (один раз на рой):${UI_RESET}\n"
  printf "    ${UI_BOLD}CODEX_HOME=%s codex login --device-auth${UI_RESET}\n" "$(codex_shared_home)"
  echo "  Агент поднимется сам: watchdog следит за входом."
fi
if [ "$CLAUDE_LOGIN_SKIPPED" = "1" ] && ! creds_valid; then
  printf "  ${UI_WARN}Вход в Claude Code отложен — агент не ответит, пока вы не войдёте:${UI_RESET}\n"
  printf "    ${UI_BOLD}claude --dangerously-skip-permissions${UI_RESET}   # /login, вход по ссылке, затем /exit\n"
  echo "  и затем перезапустите сессию агента командой ниже."
fi
echo "  Перезапустить сессию агента вручную:"
printf "    ${UI_BOLD}bash %s/orchestration/start-agent.sh %s${UI_RESET}\n" \
  "$RUNTIME_ARCH" "$(basename "$(dirname "$DEV_WS")")"
echo "  Чтобы добавить следующего агента — попросите Developer «Создай нового агента»"
echo "  (он применит скилл create-agent) или запустите:"
printf "    ${UI_BOLD}bash %s/shared/skills/create-agent/new-agent.sh${UI_RESET}\n" "$LAB_DIR"
if [ "$RUNTIME_ARCH" != "$REPO_DIR" ]; then
  echo "  Обновить агентов после git pull в $MONO_ROOT_NOW:"
  printf "    ${UI_BOLD}sudo %s${UI_RESET}\n" "$LABOPS_RUNTIME_HELPER"
fi
connect_port_final_notice
