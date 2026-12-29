#!/usr/bin/env bash
# lib/codex-watch.sh — проверки агента на харнесе Codex для watchdog и start-agent.
#
# У Codex в tmux-сессии агента работает не TUI, а плагин-драйвер (bun src/server.ts в режиме
# LABOPS_HARNESS=codex), который сам держит codex app-server. Экран разбирать не нужно:
#   * жив ли агент — процесс драйвера и его webhook-порт;
#   * не завис ли — heartbeat: в простое драйвер пишет его раз в минуту по таймеру, а во
#     время хода — на событиях своей нити, пока ждёт ответа человека и пока у хода есть
#     незавершённый элемент (команда, MCP-вызов, рассуждение). Старый heartbeat при живом
#     процессе = завис драйвер или ход. Молчащий ход драйвер прерывает сам (без элементов —
#     LABOPS_CODEX_TURN_STALL_SEC, 180 с; с незавершённым элементом —
#     LABOPS_CODEX_ITEM_STALL_SEC, 1800 с) и, если не вышло, завершается с ошибкой;
#   * есть ли вход — `codex login status` с CODEX_HOME агента: нужен вход через ChatGPT
#     (подписка), API-ключ не подходит.
#
# Функции без побочных эффектов, кроме чтения; решения принимает watchdog.

# Каталог CODEX_HOME агента.
codex_home_of() {   # <agent>
  printf '%s/%s/.codex' "${CLAUDE_LAB:-$HOME/.claude-lab}" "$1"
}

# Общий вход роя в ChatGPT: один `codex login` на всех агентов. В CODEX_HOME каждого агента
# auth.json и оба файла блокировки — ссылки сюда. Проверено на codex 0.171.0: обновлённый
# токен пишется сквозь ссылку, перед обновлением codex перечитывает файл с диска, а общие
# lock-файлы не дают двум агентам обновлять токен одновременно.
CODEX_SHARED_AUTH_FILES="auth.json auth.json.lock auth.lock"
codex_shared_home() {
  printf '%s/shared/codex' "${CLAUDE_LAB:-$HOME/.claude-lab}"
}

# Путь к бинарю codex: CODEX_BIN, закреплённая копия установщика, ~/.local/bin/codex, PATH.
# Копия раньше ссылки: ~/.local/bin/codex может быть чужой и другой версии.
codex_bin() {
  local pinned self="${BASH_SOURCE[0]}"
  if [ -n "${CODEX_BIN:-}" ] && [ -x "$CODEX_BIN" ]; then printf '%s\n' "$CODEX_BIN"; return 0; fi
  # Версию знает только установщик; подключаем лениво, как agents.sh в codex_state_root.
  # shellcheck source=codex-install.sh
  command -v codex_install_root >/dev/null 2>&1 \
    || . "${self%/*}/codex-install.sh"   # без dirname: PATH может быть урезан
  pinned="$(codex_install_root)/$CODEX_PINNED_VERSION/bin/codex"
  if [ -x "$pinned" ]; then printf '%s\n' "$pinned"; return 0; fi
  if [ -x "$HOME/.local/bin/codex" ]; then printf '%s\n' "$HOME/.local/bin/codex"; return 0; fi
  command -v codex 2>/dev/null || return 1
}

# Шаблон командной строки драйвера агента (для pgrep/pkill).
codex_driver_pattern() {   # <agent>
  printf '%s/%s/\\.claude/.*/plugin/src/server\\.ts' "${CLAUDE_LAB:-$HOME/.claude-lab}" "$1"
}

# PID драйвера агента или пусто.
codex_driver_pid() {   # <agent>
  pgrep -f "$(codex_driver_pattern "$1")" 2>/dev/null | head -1
}

# Сколько ждать, пока драйвер сам выйдет после SIGTERM/SIGHUP: перед выходом он сбрасывает
# память в общий мозг (brain-flush), его дедлайн остановки — 30 с (SHUTDOWN_DEADLINE_MS в
# плагине), плюс запас. Переопределяется CODEX_STOP_WAIT (как в start-agent.sh).
CODEX_STOP_WAIT_DEFAULT_SEC=35

# codex_stop_driver <agent> [webhook-port] — штатно остановить драйвер: SIGTERM, ожидание
# brain-flush, и только потом SIGKILL; затем добить app-server агента по порту.
# Печатает none | graceful | killed.
codex_stop_driver() {
  local agent="$1" port="${2:-}" wait="${CODEX_STOP_WAIT:-$CODEX_STOP_WAIT_DEFAULT_SEC}" i result
  if [ -z "$(codex_driver_pid "$agent")" ]; then
    result=none
  else
    pkill -TERM -f "$(codex_driver_pattern "$agent")" 2>/dev/null || true
    for ((i = 0; i < wait; i++)); do
      [ -z "$(codex_driver_pid "$agent")" ] && break
      sleep 1
    done
    if [ -z "$(codex_driver_pid "$agent")" ]; then
      result=graceful
    else
      pkill -9 -f "$(codex_driver_pattern "$agent")" 2>/dev/null || true
      result=killed
    fi
  fi
  if [ -n "$port" ]; then
    pkill -9 -f "$(codex_appserver_pattern "$port")" 2>/dev/null || true
  fi
  printf '%s\n' "$result"
}

# Шаблон app-server агента: его отличает адрес MCP канала с портом агента.
codex_appserver_pattern() {   # <webhook-port>
  printf 'codex.*app-server.*127\\.0\\.0\\.1:%s/mcp' "$1"
}

# codex_auth_state <agent> — печатает chatgpt | apikey | none | unknown.
#   chatgpt — вход по подписке (то, что нужно);
#   apikey  — вход по ключу API (не наш режим: оплата не из подписки);
#   none    — входа нет;
#   unknown — codex не найден или ответил непонятно (не повод тревожить оператора).
codex_auth_state() {
  codex_auth_state_home "$(codex_home_of "$1")"
}

# codex_auth_state_home <codex-home> — то же для произвольного CODEX_HOME (общий вход роя).
codex_auth_state_home() {
  local bin out
  bin="$(codex_bin)" || { echo unknown; return 0; }
  out="$(CODEX_HOME="$1" timeout 20 "$bin" login status 2>&1)" || true
  case "$out" in
    *"Logged in using ChatGPT"*) echo chatgpt ;;
    *"API key"*|*"api key"*) echo apikey ;;
    *"Not logged in"*) echo none ;;
    # Таймаут (код 124), падение или непонятный ответ — это НЕ «не вошёл»: прежде ненулевой код
    # без текста считался none, и зависший `login status` поднимал тревогу оператору и рестарт
    # здорового агента. Явное «Not logged in» выше — единственный признак отсутствия входа.
    *) echo unknown ;;
  esac
  return 0
}

# Текст оператору, когда входа нет: что сделать руками (код подтверждения — в браузере).
# Вход общий на рой, поэтому и команда одна для любого агента.
codex_login_hint() {   # [agent] — не используется, оставлен для единообразия вызовов
  printf 'войдите в ChatGPT (один вход на весь рой): CODEX_HOME=%s codex login --device-auth' "$(codex_shared_home)"
}

# codex_link_shared_auth <agent> — сделать вход агента ссылками на общий вход роя.
# Свой auth.json агента (вошли раньше вручную) переносится в общий, если общего ещё нет, иначе
# откладывается в auth.json.bak-<время>: два разных входа в одном рое не нужны.
codex_link_shared_auth() {
  local home shared f stamp
  home="$(codex_home_of "$1")"
  shared="$(codex_shared_home)"
  mkdir -p "$home" "$shared" || return 1
  chmod 700 "$shared" 2>/dev/null || true
  stamp="$(date +%Y%m%d%H%M%S)"
  for f in $CODEX_SHARED_AUTH_FILES; do
    if [ -f "$home/$f" ] && [ ! -L "$home/$f" ]; then
      if [ "$f" = "auth.json" ] && [ ! -e "$shared/$f" ]; then
        mv "$home/$f" "$shared/$f" || return 1
      else
        mv "$home/$f" "$home/$f.bak-$stamp" || return 1
      fi
    fi
    if [ "$f" != "auth.json" ] && [ ! -e "$shared/$f" ]; then
      ( umask 077; : > "$shared/$f" ) || return 1
    fi
    ln -sfn "$shared/$f" "$home/$f" || return 1
  done
  [ ! -e "$shared/auth.json" ] || chmod 600 "$shared/auth.json"
  return 0
}

# codex_auth_check_due <проход> <раз-в-N-проходов> — пора ли проверять вход в ChatGPT: на первом
# проходе (номера с 1) и далее каждые N. Прежнее `cycle % N == 1` при N=1 не выполнялось никогда
# (остаток всегда 0), и WATCHDOG_CODEX_AUTH_CHECK_CYCLES=1 отключал проверку вместо «каждый
# проход». N < 1 считаем за 1.
codex_auth_check_due() {
  local cycle="$1" every="$2"
  case "$every" in ''|*[!0-9]*) every=1 ;; esac
  if [ "$every" -lt 1 ]; then every=1; fi
  [ $(( (cycle - 1) % every )) -eq 0 ]
}

# codex_heartbeat_stale <heartbeat-file> <max-age-sec> — heartbeat старше предела или нет.
codex_heartbeat_stale() {
  local hb now
  [ -f "$1" ] || return 0
  hb="$(cat "$1" 2>/dev/null || echo '')"
  case "$hb" in ''|*[!0-9]*) return 0 ;; esac
  now="$(date +%s)"
  [ "$((now - hb))" -gt "$2" ]
}

# codex_state_root <agent> — каталог состояния плагина (statePaths.root), где драйвер держит
# codex-queue.json. Порядок тот же, что у resolve_agent_env: channel.env главнее окружения,
# без обоих — shared/state/<agent>/telegram.
codex_state_root() {
  local dir
  # Ростер подтягиваем только здесь: install.sh подключает этот файл до нулевого шага, и
  # подключение не должно требовать других библиотек.
  # shellcheck source=agents.sh
  command -v agent_channel_var >/dev/null 2>&1 || . "$(dirname "${BASH_SOURCE[0]}")/agents.sh"
  dir="$(agent_channel_var "$1" TELEGRAM_STATE_DIR 2>/dev/null || true)"
  dir="${dir:-${TELEGRAM_STATE_DIR:-${CLAUDE_LAB:-$HOME/.claude-lab}/shared/state/$1/telegram}}"
  printf '%s\n' "$dir"
}

# codex_episodic_stamp <workspace> — отметка дневника «время:размер». Дневник пишет stop-hook в
# конце каждого хода, поэтому новая отметка = был новый ход. Нет дневника — код 1.
codex_episodic_stamp() {
  stat -c '%Y:%s' "$1/core/active/episodic.md" 2>/dev/null
}

# codex_agent_idle <agent> <workspace> <минут> — 0, если агент простаивает: в очереди драйвера
# нет ни ждущих входов, ни входа идущего хода, в папке-очереди нет задач, а дневник не менялся
# не меньше заданного числа минут. Нет дневника — разбирать нечего, простоя нет. Идущий тихий
# (фоновый) ход в codex-queue.json не виден — это допустимо.
codex_agent_idle() {
  local agent="$1" ws="$2" minutes="$3" task stamp
  [ ! -e "$(codex_state_root "$agent")/codex-queue.json" ] || return 1
  # Маска не берёт имена с точкой (недописанные файлы) и не заходит в failed/.
  for task in "$ws/state/codex-inbox"/*.json; do
    [ ! -f "$task" ] || return 1
  done
  stamp="$(codex_episodic_stamp "$ws")" || return 1
  [ $(( $(date +%s) - ${stamp%%:*} )) -ge $(( minutes * 60 )) ]
}
