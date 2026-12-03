#!/usr/bin/env bash
#
# labops-tg-plugin — установщик.
# Идемпотентен: доустанавливает недостающие зависимости, ставит зависимости
# плагина, регистрирует хуки Claude Code и в конце ПРОГОНЯЕТ тесты репозитория.
# Установка считается успешной только при зелёных тестах.
#
# Использование:
#   ./install.sh            # полная установка + тесты
#   ./install.sh --no-tests # без финального прогона (не рекомендуется)

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_DIR="$REPO_DIR/plugin"
RUN_TESTS=1
[ "${1:-}" = "--no-tests" ] && RUN_TESTS=0

# Вид вывода — копия agent-architecture/orchestration/lib/ui.sh: плагин ставится
# и отдельно от монорепо, а в общей установке его строки идут вперемешку со
# строками архитектуры и должны выглядеть так же. test.sh сверяет копию.
# ui:begin — от этой метки до ui:end test.sh сверяет с tg-plugin/install.sh.
UI_SECTION='\033[1;36m'; UI_OK='\033[0;32m'; UI_WARN='\033[1;33m'; UI_ERR='\033[1;31m'
UI_INFO='\033[0;36m'; UI_BOLD='\033[1m'; UI_RESET='\033[0m'
say()  { printf "\n${UI_SECTION}▶ %s${UI_RESET}\n" "$*"; }
ok()   { printf "${UI_OK}✓ %s${UI_RESET}\n" "$*"; }
warn() { printf "${UI_WARN}⚠ %s${UI_RESET}\n" "$*"; }
die()  { printf "${UI_ERR}✗ %s${UI_RESET}\n" "$*" >&2; exit 1; }
step() { printf "${UI_INFO}→ %s${UI_RESET}\n" "$*"; }
note() { printf "${UI_INFO}ℹ %s${UI_RESET}\n" "$*"; }
err()  { printf "${UI_ERR}✗ %s${UI_RESET}\n" "$*" >&2; }
ask_text() { printf "${UI_INFO}[?]${UI_RESET} %s: " "$2"; read -r "$1" || true; }
# ui:end

# Накопитель degraded/пропущенных шагов — чтобы зелёный финал не скрыл дыры.
SKIPPED=()
skip() { warn "$*"; SKIPPED+=("$*"); }

# Режим запуска. LABOPS_AGENT_FLOW=1 ставит agent-architecture перед созданием
# агента: тогда channel.env и хуки настраивает new-agent.sh дальше, и пугать
# оператора "закройте пункты" НЕ нужно. Без флага — standalone-деплой, где эти
# шаги действительно на операторе.
AGENT_FLOW="${LABOPS_AGENT_FLOW:-0}"
# note() (из блока выше) — информационная строка, которая НЕ идёт в degraded-накопитель.

REQUIRED_CLAUDE="2.1.80"
# ver_ge A B → истина, если версия A >= версии B.
ver_ge() { [ "$(printf '%s\n%s\n' "$2" "$1" | sort -V | head -n1)" = "$2" ]; }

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

# ─── 1. Зависимости окружения (доустанавливаем при отсутствии) ───
say "Проверка окружения"

# bun-installer сам требует unzip — ставим заранее, иначе он падает с
# "unzip is required to install bun".
if ! command -v unzip >/dev/null 2>&1; then
  install_via_pkgmgr unzip
fi

if ! command -v bun >/dev/null 2>&1; then
  step "устанавливаю bun — на нём работает Telegram-канал"
  # Скачиваем в файл и запускаем отдельной командой, а НЕ конвейером
  # `curl -fsSL … | bash`. Под set -e + pipefail упавший curl ронял скрипт
  # молча прямо здесь: die строкой ниже уже не выполнялся, а вызывающий
  # agent-architecture/install.sh получал только код возврата и писал мягкое
  # «канал может быть недоступен». Оператор в итоге видел лишь «bun не найден»
  # у созданного агента и не мог узнать, что именно не получилось
  # (12.09.2026, установка у клиента).
  BUN_INSTALLER="$(mktemp)"
  if curl -fsSL --connect-timeout 7 --max-time 180 https://bun.sh/install -o "$BUN_INSTALLER"; then
    bash "$BUN_INSTALLER" || warn "установщик bun завершился с ошибкой"
  else
    warn "не удалось скачать https://bun.sh/install — проверьте сеть/DNS/прокси на этой машине"
  fi
  rm -f "$BUN_INSTALLER"
  export PATH="${BUN_INSTALL:-$HOME/.bun}/bin:$PATH"
fi
command -v bun >/dev/null 2>&1 || die "Установка bun не удалась — канал без него не запустится. Поставьте вручную ПОД ПОЛЬЗОВАТЕЛЕМ АГЕНТА (сессия ищет bun в \$HOME/.bun/bin):
      curl -fsSL https://bun.sh/install -o /tmp/bun-install.sh && bash /tmp/bun-install.sh"
ok "bun $(bun --version)"

if ! command -v tmux >/dev/null 2>&1; then
  install_via_pkgmgr tmux
fi
command -v tmux >/dev/null 2>&1 || die "Установка tmux не удалась — установите вручную."
ok "tmux $(tmux -V 2>/dev/null | awk '{print $2}')"

# Харнес роя: claude (по умолчанию) или codex. Его выбирает установщик agent-architecture
# (передаёт HARNESS) и пишет в ~/.claude-lab/shared/swarm.env. В рое на Codex плагин —
# драйвер codex app-server: Claude Code и его хуки не нужны, codex ставит установщик роя.
PLUGIN_HARNESS="${HARNESS:-}"
SWARM_ENV="${CLAUDE_LAB:-$HOME/.claude-lab}/shared/swarm.env"
if [ -z "$PLUGIN_HARNESS" ] && [ -f "$SWARM_ENV" ]; then
  PLUGIN_HARNESS="$(sed -n 's/^[[:space:]]*HARNESS=//p' "$SWARM_ENV" | tail -n1 | tr -d "\"' ")"
fi
PLUGIN_HARNESS="${PLUGIN_HARNESS:-claude}"

if [ "$PLUGIN_HARNESS" = "codex" ]; then
  ok "харнес роя — Codex: Claude Code не нужен (плагин запускает codex app-server сам)"
else
if ! command -v claude >/dev/null 2>&1; then
  step "устанавливаю Claude Code"
  # Тот же приём и та же причина, что с bun выше: конвейер `curl … | bash` под
  # set -e + pipefail роняет скрипт молча, и заготовленное die не печатается.
  CLAUDE_INSTALLER="$(mktemp)"
  if curl -fsSL --connect-timeout 7 --max-time 180 https://claude.ai/install.sh -o "$CLAUDE_INSTALLER"; then
    bash "$CLAUDE_INSTALLER" || warn "установщик Claude Code завершился с ошибкой"
  else
    warn "не удалось скачать https://claude.ai/install.sh — фронт часто режется по региону, попробуйте прямой адрес: https://downloads.claude.ai/claude-code-releases/bootstrap.sh"
  fi
  rm -f "$CLAUDE_INSTALLER"
  export PATH="$HOME/.local/bin:$PATH"
fi
command -v claude >/dev/null 2>&1 || die "Установка Claude Code не удалась — установите вручную: https://docs.claude.com/en/docs/claude-code"

CLAUDE_VER="$(claude --version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -n1 || true)"
if [ -n "$CLAUDE_VER" ] && ! ver_ge "$CLAUDE_VER" "$REQUIRED_CLAUDE"; then
  warn "claude $CLAUDE_VER ниже требуемой v$REQUIRED_CLAUDE — пробую обновить (claude update)"
  claude update || true
  CLAUDE_VER="$(claude --version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -n1 || true)"
fi

if [ -z "$CLAUDE_VER" ]; then
  skip "не удалось определить версию claude (требуется ≥ v$REQUIRED_CLAUDE) — проверьте вручную"
elif ver_ge "$CLAUDE_VER" "$REQUIRED_CLAUDE"; then
  ok "claude $CLAUDE_VER (требуется ≥ v$REQUIRED_CLAUDE)"
else
  die "claude $CLAUDE_VER ниже требуемой v$REQUIRED_CLAUDE даже после попытки обновления. Обновите Claude Code вручную."
fi
fi

# ─── 2. Зависимости плагина ──────────────────────────────────────
say "Установка зависимостей плагина (bun install)"
# В воркспейсе агента node_modules — симлинк в общий checkout (абсолютный путь).
# Если дерево скопировали на другую машину или в другой $HOME, ссылка висит в
# никуда: bun install падает `ENOENT: could not open the "node_modules"
# directory`, сам её не убирает, и повторные запуски установки бесполезны
# (09.10.2026: у клиента ссылка вела в /home/labops чужой машины).
if [ -L "$PLUGIN_DIR/node_modules" ] && [ ! -d "$PLUGIN_DIR/node_modules" ]; then
  warn "node_modules — битая ссылка на $(readlink "$PLUGIN_DIR/node_modules") — убираю"
  rm -f "$PLUGIN_DIR/node_modules"
fi
( cd "$PLUGIN_DIR" && bun install )
# Хелпер копии роя (labops-runtime-deploy) отказывает, если bun.lock новее node_modules, а
# bun 1.4 пишет bun.lock после node_modules — отмечаем, что модули сверены с lock-файлом.
touch "$PLUGIN_DIR/node_modules"
ok "зависимости установлены"

# ─── 3. Хуки Claude Code ─────────────────────────────────────────
say "Регистрация хуков Claude Code"
if [ "$PLUGIN_HARNESS" = "codex" ]; then
  note "рой на Codex: статус и прогресс идут из событий codex app-server, хуки Claude Code не нужны"
elif [ -x "$PLUGIN_DIR/scripts/install-hooks.sh" ]; then
  # install-hooks.sh требует --settings/--chat-id/--webhook-url, которых на
  # этапе установки ещё нет (channel.env не заполнен), поэтому провал здесь
  # ожидаем — НЕ печатаем ложное "зарегистрированы". Прежний текст обещал, что
  # эти хуки поставит agent-template: это неправда, в его settings.json только
  # heartbeat и память. Без них живёт лишь карточка прогресса (Думает / 🔧
  # инструмент), статус «Печатает…» приходит из самого плагина и работает.
  if ( cd "$PLUGIN_DIR" && ./scripts/install-hooks.sh >/dev/null 2>&1 ); then
    ok "хуки зарегистрированы"
  elif [ "$AGENT_FLOW" = "1" ]; then
    note "карточка прогресса по tool-call'ам — отдельный ручной шаг (plugin/docs/progress-reporter-setup.md); статус «Печатает…» в чате работает и без неё"
  else
    skip "хуки сейчас не зарегистрированы (install-hooks.sh требует --settings/--chat-id/--webhook-url). Для standalone-деплоя запустите скрипт вручную с этими аргументами после настройки channel.env (docs/06)"
  fi
else
  skip "scripts/install-hooks.sh не найден или не исполняемый — хуки НЕ зарегистрированы"
fi

# ─── 4. Конфиг ───────────────────────────────────────────────────
say "Конфигурация"
if [ "$AGENT_FLOW" = "1" ]; then
  note "channel.env создаст new-agent.sh при создании агента (per-agent, в ~/.claude-lab/shared/state/<agent>/telegram/) — вручную здесь ничего делать не нужно"
else
  echo "  Скопируйте examples/channel.env.example → /etc/labops-plugin/<agent>/channel.env"
  echo "  и заполните TELEGRAM_BOT_TOKEN / allowlist / workspace (см. README → Переменные окружения,"
  echo "  пошагово — docs/telegram-setup.md)."
fi

# Best-effort валидация channel.env: если знаем путь — проверяем наличие токена,
# но НЕ печатаем его значение. Путь можно задать через CHANNEL_ENV=...
CHANNEL_ENV_CANDIDATES=()
[ -n "${CHANNEL_ENV:-}" ] && CHANNEL_ENV_CANDIDATES+=("$CHANNEL_ENV")
[ -n "${AGENT_ID:-}" ] && CHANNEL_ENV_CANDIDATES+=("/etc/labops-plugin/$AGENT_ID/channel.env")

FOUND_ENV=""
for c in "${CHANNEL_ENV_CANDIDATES[@]:-}"; do
  [ -n "$c" ] && [ -f "$c" ] && { FOUND_ENV="$c"; break; }
done

if [ -n "$FOUND_ENV" ]; then
  if grep -Eq '^[[:space:]]*TELEGRAM_BOT_TOKEN=[^[:space:]].+' "$FOUND_ENV"; then
    ok "channel.env найден и TELEGRAM_BOT_TOKEN задан ($FOUND_ENV)"
  else
    die "channel.env найден ($FOUND_ENV), но TELEGRAM_BOT_TOKEN не задан — заполните перед запуском."
  fi
elif [ "$AGENT_FLOW" = "1" ]; then
  note "channel.env ещё нет — его создаст new-agent.sh при создании агента (ожидаемо в агентском флоу)"
else
  skip "channel.env не найден/не проверен — создайте его и задайте TELEGRAM_BOT_TOKEN (CHANNEL_ENV=/path для проверки)"
fi

# ─── 5. Тесты (обязательный финальный шаг) ───────────────────────
if [ "$RUN_TESTS" -eq 1 ]; then
  say "Прогон тестов репозитория"

  echo "— TypeScript/Bun —"
  ( cd "$PLUGIN_DIR" && bun test ) || die "bun test провалился — установка НЕ подтверждена."
  ok "bun test зелёный"

  echo "— Python (supervisor/webhook/доки) —"
  if ! command -v python3 >/dev/null 2>&1; then
    install_via_pkgmgr python3
  fi
  if command -v python3 >/dev/null 2>&1; then
    VENV="$REPO_DIR/.venv"
    # python3 -m venv нуждается в пакете python3-venv (на Debian/Ubuntu его нет
    # по умолчанию → "ensurepip is not available"). В штатном флоу его ставит
    # agent-architecture/install.sh под root заранее; здесь — запасная попытка
    # (сработает только если у пользователя есть sudo на apt).
    if [ ! -d "$VENV" ] && ! python3 -m venv "$VENV" 2>/dev/null; then
      PYVER="$(python3 -c 'import sys;print(f"{sys.version_info.major}.{sys.version_info.minor}")' 2>/dev/null || true)"
      [ -n "$PYVER" ] && { install_via_pkgmgr "python${PYVER}-venv" || true; }
      python3 -c 'import ensurepip, venv' >/dev/null 2>&1 || install_via_pkgmgr "python3-venv" || true
      python3 -m venv "$VENV" 2>/dev/null || true
    fi
    if [ -d "$VENV" ] && [ -x "$VENV/bin/python" ]; then
      "$VENV/bin/pip" install -q --upgrade pip >/dev/null 2>&1 || true
      "$VENV/bin/pip" install -q pytest >/dev/null 2>&1
      [ -f "$REPO_DIR/webhook-listener/requirements.txt" ] && \
        "$VENV/bin/pip" install -q -r "$REPO_DIR/webhook-listener/requirements.txt" >/dev/null 2>&1 || true
      ( cd "$REPO_DIR" && "$VENV/bin/python" -m pytest tests/ -q ) || die "pytest провалился — установка НЕ подтверждена."
      ok "pytest зелёный"
    else
      # venv создать не удалось (нет python3-venv и нет прав доставить его).
      # Это ОПЦИОНАЛЬНЫЙ Python-листенер, не роняем всю установку канала.
      skip "python venv не создан (нет пакета python3-venv) — Python-часть (webhook/supervisor) пропущена; поставьте: sudo apt install python3-venv"
    fi
  else
    skip "python3 не найден и не удалось установить — python-тесты (supervisor/webhook/доки) НЕ прогнаны"
  fi
else
  skip "тесты пропущены (--no-tests) — установка НЕ подтверждена тестами"
fi

# ─── 6. Финальный статус (degraded-шаги видны явно) ──────────────
if [ "${#SKIPPED[@]}" -gt 0 ]; then
  printf "\n${UI_WARN}⚠ Установка ЗАВЕРШЕНА, но с пропущенными/degraded шагами:${UI_RESET}\n"
  for s in "${SKIPPED[@]}"; do printf '   • %s\n' "$s"; done
  if [ "$AGENT_FLOW" = "1" ]; then
    printf "${UI_INFO}  Это агентский флоу — часть конфигурации канала завершит new-agent.sh дальше.${UI_RESET}\n"
  else
    printf "${UI_WARN}  Зелёный финал НЕ означает полностью рабочий сетап — закройте пункты выше.${UI_RESET}\n"
  fi
else
  printf "\n${UI_OK}✓ Установка подтверждена: все проверки и тесты прошли, ничего не пропущено.${UI_RESET}\n"
fi

if [ "$AGENT_FLOW" = "1" ]; then
  note "агентский флоу: установщик архитектуры продолжит и создаст агента (new-agent.sh) — размещение плагина и автостарт делаются там, вручную ничего не нужно"
else
cat <<'NEXT'

Дальше (standalone-деплой):
  • docs/02-where-to-place-plugin.md — куда класть плагин (критично)
  • docs/03-installation-linux.md / -macos.md — автостарт (systemd/launchd)
  • README.md → Связанные репозитории — second-brain и agent-architecture
NEXT
fi
