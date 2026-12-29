#!/usr/bin/env bash
#
# test.sh — self-test репозитория labops-agent-architecture.
# Прогоняется install.sh в конце установки как gate (всё должно быть зелёным).
#
# Проверяет: синтаксис всех bash-скриптов, компиляцию python, ОТСУТСТВИЕ секретов.

set -uo pipefail
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$REPO_DIR"

# Страховка изоляции от роя. Агенты гоняют этот гейт из своих tmux-панелей, где
# задана $TMUX, — а она перекрывает TMUX_TMPDIR, и любой тест с настоящим tmux
# попал бы в общий сервер живых агентов. Каждый такой тест сам заводит свой
# сервер (lib/tmux-test-isolation.sh); здесь снимаем $TMUX на случай, если
# кто-то это забудет, и уводим сервер по умолчанию во временный каталог.
unset TMUX TMUX_PANE
# Гейт проверяет код, а не окружение установки. install.sh экспортирует выбранный харнес
# (HARNESS=codex) и зовёт этот гейт как self-test: юнит-тесты, рассчитанные на рой по
# умолчанию, наследовали codex и падали (model-choice: «haiku: нет ошибки») — установка на
# Codex останавливалась на шаге 5. Тесты сценариев codex задают харнес сами.
unset HARNESS LABOPS_HARNESS_DEFAULTED
GATE_TMP="$(mktemp -d)"
export TMUX_TMPDIR="$GATE_TMP"
gate_cleanup() {
  # Сокет указан явно: гасим только свой сервер, что бы ни лежало в окружении.
  command tmux -S "$GATE_TMP/tmux-$(id -u)/default" kill-server 2>/dev/null
  rm -rf "$GATE_TMP"
}
trap gate_cleanup EXIT

G='\033[0;32m'; R='\033[0;31m'; Y='\033[1;33m'; N='\033[0m'
pass=0; fail=0
ok()  { printf "${G}✓${N} %s\n" "$*"; pass=$((pass+1)); }
bad() { printf "${R}✗${N} %s\n" "$*"; fail=$((fail+1)); }

# Сколько последних строк вывода упавшего теста показывать: и bash-тесты
# (fail "…" перед выходом), и unittest печатают причину в конце.
UNIT_TAIL="${UNIT_TAIL:-20}"

# Прогон вложенного юнит-теста. Вывод копится и печатается ТОЛЬКО при провале:
# зелёный прогон остаётся коротким, а красная строка сразу объясняет себя.
# Раньше тесты глушились в /dev/null, и оператор — часто на чужой машине, где
# причина в окружении, — видел голое "✗ имя теста" и должен был сам найти и
# перезапустить нужный файл, чтобы узнать хотя бы название сломавшегося случая.
unit() {   # <строка успеха> <строка провала> <команда...>
  local ok_msg="$1" bad_msg="$2"; shift 2
  local log rc=0
  log="$(mktemp "$GATE_TMP/unit.XXXXXX")"
  # Вывод — в ФАЙЛ, а не в "$(...)": подстановка команд читает канал до EOF, то
  # есть ждёт закрытия stdout ВСЕМИ потомками теста. Тест, оставивший после себя
  # фоновый процесс с унаследованным stdout, подвешивал бы весь self-test до
  # смерти этого процесса. Плюс </dev/null: тест не должен ждать ввода.
  "$@" >"$log" 2>&1 </dev/null || rc=$?
  if [ "$rc" -eq 0 ]; then
    ok "$ok_msg"
  else
    bad "$bad_msg"
    tail -n "$UNIT_TAIL" "$log" | sed 's/^/      /'
  fi
  rm -f "$log"
}

echo "── 1. Синтаксис bash-скриптов ──"
while IFS= read -r f; do
  if bash -n "$f" 2>/dev/null; then :; else bad "bash -n: $f"; fi
done < <(find . -name '*.sh' -not -path '*/node_modules/*')
[ "$fail" -eq 0 ] && ok "все bash-скрипты разбираются"

echo "── 2. Компиляция python ──"
if command -v python3 >/dev/null; then
  pyfail=0
  while IFS= read -r f; do
    python3 -m py_compile "$f" 2>/dev/null || { bad "py_compile: $f"; pyfail=1; }
  done < <(find . -name '*.py' -not -path '*/__pycache__/*')
  [ "$pyfail" -eq 0 ] && ok "все python-файлы компилируются"
else
  printf "${Y}⚠${N} python3 не найден — пропуск\n"
fi

echo "── 3. Нет секретов (бот-токены / реальные ID / Tailscale) ──"
if grep -rnE '[0-9]{8,}:AA[A-Za-z0-9_-]{20,}' . --include='*.sh' --include='*.md' --include='*.py' --include='*.template' --exclude=test.sh 2>/dev/null | grep -q .; then
  bad "найдены литералы Telegram бот-токенов!"
else
  ok "бот-токенов нет"
fi
# Личные ID/IP больше не хранятся в этом репо как литералы (вычищены из дерева и
# истории). Бот-токены ловит regex выше; персональные Telegram-id паттерном не
# отличить от обычных чисел без ложных срабатываний, поэтому отдельной проверки нет.

echo "── 3b. needrestart не перезапускает агентов ──"
# Конфиг — perl, его исполняет needrestart. Проверяем, что он грузится и правило ловит
# только юниты агентов (см. systemd/needrestart-labops.conf).
if command -v perl >/dev/null 2>&1; then
  if perl -e 'our %nrconf; do $ARGV[0]; die "load: $@" if $@; die "load: $!" unless %nrconf;
      my %rc = %{$nrconf{override_rc}};
      my $hit = sub { my $u = shift; for my $k (keys %rc) { return $rc{$k} if $u =~ $k } return 1 };
      exit(($hit->("claude-agent-elpablo.service") == 0 && $hit->("ssh.service") == 1
            && $hit->("claude-agent-.service") == 1) ? 0 : 1)' \
      ./systemd/needrestart-labops.conf 2>/dev/null; then
    ok "needrestart-labops.conf исключает только claude-agent-*.service"
  else
    bad "needrestart-labops.conf не грузится или исключает не те службы"
  fi
else
  ok "perl нет — проверка needrestart-labops.conf пропущена"
fi

echo "── 4. Модель и авторизация Claude Code учтены ──"
# 4a. settings.json реально задаёт модель (не только описательные доки)
if grep -q '"model"' agent-template/templates/settings.json.template; then
  ok "settings.json.template задаёт \"model\""
else
  bad "settings.json.template не задаёт \"model\" — агент стартует на дефолтной модели CLI"
fi
# 4a2. Весь трафик агента к модели идёт через pii-proxy, отчёты об ошибках CLI выключены (они
# идут мимо ANTHROPIC_BASE_URL), срок хранения транскриптов задан.
for key in ANTHROPIC_BASE_URL DISABLE_ERROR_REPORTING cleanupPeriodDays; do
  if grep -q "\"$key\"" agent-template/templates/settings.json.template; then
    ok "settings.json.template задаёт $key"
  else
    bad "settings.json.template не задаёт $key — данные могут уйти мимо pii-proxy / без срока хранения"
  fi
done
# 4a2b. Транскрипты бессрочные (решение владельца 05.11.26: память и контекст клиента не стираются).
# JSON не допускает комментариев, поэтому причина здесь. Значение 0 не используем: смысл 0 в CLI
# не подтверждён, а срок по умолчанию (30 дн.) рвёт контекст возобновляемых сессий собеседников.
TRANSCRIPT_KEEP_DAYS=36500
if grep -q "\"cleanupPeriodDays\": $TRANSCRIPT_KEEP_DAYS" agent-template/templates/settings.json.template; then
  ok "cleanupPeriodDays = $TRANSCRIPT_KEEP_DAYS (транскрипты бессрочны)"
else
  bad "cleanupPeriodDays != $TRANSCRIPT_KEEP_DAYS — CLI сотрёт транскрипты и контекст клиента"
fi
# 4a2c. Фильтр безопасности модели не ставит агента на паузу: CLI сам переключается на другую
# модель и отвечает (решение владельца 26.11.26). Без ключа берётся пользовательская настройка
# машины; у developer там стояло false — сессия почти три часа ждала выбора в окне, которого из
# Telegram не видно. Ключ в settings.json агента (--settings) перекрывает пользовательский.
if grep -q '"switchModelsOnFlag": true' agent-template/templates/settings.json.template; then
  ok "settings.json.template включает switchModelsOnFlag (пауза фильтра не глушит агента)"
else
  bad "settings.json.template не включает switchModelsOnFlag — фильтр поставит агента на паузу"
fi
# 4a3. DISABLE_TELEMETRY и CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC выключают у CLI загрузку
# флагов функций, и каналы (Telegram) не поднимаются: «Channels are not currently available»
# (проверено 05.11.26 на CLI 2.1.318, developer остался без связи). В шаблон их не возвращать.
for key in DISABLE_TELEMETRY CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC; do
  if grep -q "\"$key\"" agent-template/templates/settings.json.template; then
    bad "settings.json.template задаёт $key — агент останется без канала Telegram"
  else
    ok "settings.json.template не задаёт $key (ломает каналы)"
  fi
done
unit "pii.sh: порты / режим и гистерезис / session_stuck / геопроверка — юнит-тест зелёный" \
     "pii.sh: юнит-тест провален (orchestration/lib/pii.test.sh)" bash orchestration/lib/pii.test.sh
unit "pii-setup.sh: установка прокси агента и правка settings.json — юнит-тест зелёный" \
     "pii-setup.sh: юнит-тест провален (orchestration/pii-setup.test.sh)" \
     bash orchestration/pii-setup.test.sh
unit "pii_allowed_words.py: имена агентов в исключениях маскирования — юнит-тест зелёный" \
     "pii_allowed_words.py: юнит-тест провален (orchestration/lib/pii_allowed_words.test.py)" \
     python3 orchestration/lib/pii_allowed_words.test.py
# Решение владельца 23.11.2026: прокси молчит — агент работает напрямую с предупреждением в
# Telegram, а не стоит. Значит: start-agent выбирает режим по /health и не отказывает в старте,
# панель claude в режиме напрямую убирает ANTHROPIC_BASE_URL, драйвер codex получает файл режима,
# watchdog проверяет прокси каждый проход и переключает агента.
if grep -q 'pii-setup.sh" agent' skills/create-agent/new-agent.sh \
   && grep -q 'pii_mode_resolve_start' orchestration/start-agent.sh \
   && ! grep -q '\$HARNESS не запускаю' orchestration/start-agent.sh \
   && grep -q 'ANTHROPIC_BASE_URL' orchestration/session-exec.sh \
   && grep -q 'LABOPS_PII_MODE_FILE' orchestration/session-exec.sh \
   && grep -q 'pii_watch_cycle' orchestration/watchdog.sh \
   && ! grep -q 'pii_start_allowed' orchestration/watchdog.sh; then
  ok "pii-proxy: new-agent ставит его, без него агент стартует напрямую, watchdog переключает режим"
else
  bad "pii-proxy: start-agent / session-exec / watchdog нарушают «прокси молчит — напрямую»"
fi
# Работающий claude: переход напрямую — сразу, с прерыванием идущего хода и повтором последнего
# входящего; возврат через прокси — только из чистого простоя. Оба с меткой --continue и без
# счёта во флап рестартов; codex — записью режима, драйвер переключается сам.
if grep -q 'PII_SWITCH_IDLE_CYCLES" \] && pii_switch_due' orchestration/watchdog.sh \
   && grep -q 'pii_switch_claude "прокси упал посреди хода" interrupt' orchestration/watchdog.sh \
   && grep -q 'source "$SCRIPT_DIR/lib/pii-replay.sh"' orchestration/watchdog.sh \
   && grep -q ': > "$(pii_switch_continue_file "$AGENT")"' orchestration/lib/pii-replay.sh \
   && grep -q '($1)" noflap' orchestration/lib/pii-replay.sh \
   && grep -q 'pii_mode_set "$AGENT" "$PII_WANT"' orchestration/watchdog.sh; then
  ok "watchdog: прокси упал — прерывание хода и повтор; возврат в простое; --continue, без флапа"
else
  bad "watchdog: смена режима pii-proxy потеряет ход, разговор или поднимет флап-тревогу"
fi
unit "pii-replay.sh: прерывание хода, повтор входящего без задвоения — юнит-тест зелёный" \
     "pii-replay.sh: юнит-тест провален (orchestration/lib/pii-replay.test.sh)" \
     bash orchestration/lib/pii-replay.test.sh
unit "start-agent.sh: прокси молчит — старт напрямую и одно предупреждение — юнит-тест зелёный" \
     "start-agent.sh: юнит-тест провален (orchestration/start-agent.test.sh)" \
     bash orchestration/start-agent.test.sh
unit "watchdog: systemctl stop останавливает агента (маркер, ловушка SIGTERM) — юнит-тест зелёный" \
     "watchdog: после systemctl stop агент поднимается снова (orchestration/watchdog-stop.test.sh)" \
     bash orchestration/watchdog-stop.test.sh
unit "watchdog codex: разбор памяти в простое, один раз за период — юнит-тест зелёный" \
     "watchdog codex: разбор памяти в простое сломан (orchestration/watchdog-codex-idle.test.sh)" \
     bash orchestration/watchdog-codex-idle.test.sh
# 4b. create-agent flow спрашивает и пробрасывает PRIMARY_MODEL
if grep -qE '^ask +PRIMARY_MODEL' skills/create-agent/new-agent.sh \
   && grep -qE 'PRIMARY_MODEL="\$PRIMARY_MODEL"' skills/create-agent/new-agent.sh; then
  ok "new-agent.sh спрашивает и пробрасывает PRIMARY_MODEL"
else
  bad "new-agent.sh не спрашивает/не пробрасывает PRIMARY_MODEL в скаффолдер"
fi
# 4c. учтён шаг подключения модели (subscription login — реальный вход,
# ~/.claude/.credentials.json — НЕ claude setup-token/CLAUDE_CODE_OAUTH_TOKEN:
# та авторизует только headless claude -p, персистентная TUI-сессия агента
# (start-agent.sh) её не читает — см. install.sh для деталей)
if grep -qE '\.claude/\.credentials\.json' install.sh; then
  ok "учтён шаг авторизации Claude Code (интерактивный вход, credentials.json)"
else
  bad "нет шага подключения модели — TUI-сессия агента не достучится до модели"
fi
# 4d. headless claude -p / claude setup-token НЕ используются — весь Claude-трафик
# должен оставаться в подписке (SDK-credit billing rule), см. CLAUDE.md.
# Комментарии, которые объясняют этот запрет (и упоминают запрещённые команды
# как текст), не считаются — исключаем строки, где это первый непробельный
# символ после file:line: это "#".
HEADLESS_HITS="$(grep -rnE 'claude[[:space:]]+setup-token|claude[[:space:]].*[[:space:]]-p([[:space:]]|"|$)|claude[[:space:]]+--print' \
  install.sh skills/create-agent/new-agent.sh orchestration/*.sh 2>/dev/null \
  | grep -vE ':[0-9]+:[[:space:]]*#')"
if [ -n "$HEADLESS_HITS" ]; then
  bad "найден headless claude -p / claude setup-token — бьёт по отдельному SDK-credit биллингу:"
  echo "$HEADLESS_HITS" | sed 's/^/    /'
else
  ok "headless claude -p / claude setup-token нигде не используются"
fi

echo "── 5. Watchdog-алерты оператору (lib/notify.sh) ──"
unit "notify.sh: opt-in / троттлинг / non-fatal — юнит-тест зелёный" "notify.sh: юнит-тест провален (orchestration/lib/notify.test.sh)" bash orchestration/lib/notify.test.sh

echo "── 6. Мониторинг бэкенда (second_brain-monitor.sh) ──"
unit "second_brain-monitor.sh: переходы down/recovery + проба порта — юнит-тест зелёный" "second_brain-monitor.sh: юнит-тест провален (orchestration/second_brain-monitor.test.sh)" bash orchestration/second_brain-monitor.test.sh

echo "── 7. Heartbeat-хук живости (heartbeat-hook.sh) ──"
unit "heartbeat-hook.sh: атомарная запись / sdk-guard / advance — юнит-тест зелёный" "heartbeat-hook.sh: юнит-тест провален (agent-template/hooks/heartbeat-hook.test.sh)" bash agent-template/hooks/heartbeat-hook.test.sh

echo "── 7a. sdk-guard во всех хуках (защита от рекурсии) ──"
unit "session-start-hook.sh: хвост эпизодической памяти выдаётся в контекст — юнит-тест зелёный" "session-start-hook.sh: юнит-тест провален (agent-template/hooks/session-start-hook.test.sh)" bash agent-template/hooks/session-start-hook.test.sh
unit "sdk-guard: stop/session-start/precompact выходят без побочных эффектов — юнит-тест зелёный" "sdk-guard: юнит-тест провален (agent-template/hooks/sdk-guard.test.sh)" bash agent-template/hooks/sdk-guard.test.sh

unit "reply_guard.py: ответ без reply — напоминание, затем отправка через плагин — юнит-тест зелёный" \
     "reply_guard.py: юнит-тест провален (agent-template/scripts/reply_guard.test.py)" \
     python3 agent-template/scripts/reply_guard.test.py

# Хук Elicitation: вопрос MCP-сервера идёт в чат человека, фоновый ход и любой сбой - decline.
unit "elicitation_hook.py: чат по последнему сообщению, decline при ошибке — юнит-тест зелёный" \
     "elicitation_hook.py: юнит-тест провален (agent-template/scripts/elicitation_hook.test.py)" \
     python3 agent-template/scripts/elicitation_hook.test.py
if grep -q '"Elicitation"' agent-template/templates/settings.json.template \
   && grep -q 'elicitation-hook.sh' agent-template/install.sh \
   && grep -q 'elicitation_hook.py' agent-template/install.sh; then
  ok "Elicitation: хук подключён в settings.json.template и копируется install.sh"
else
  bad "Elicitation: хук не подключён (settings.json.template / agent-template/install.sh)"
fi

# Подключение внешних сервисов по ссылке: скилл connect-service, правило в шаблоне идентичности.
unit "connect_fallbacks.py: запасные способы, проверка текстов, просьба владельцу — юнит-тест зелёный" \
     "connect_fallbacks.py: юнит-тест провален (skills/connect-service/connect_fallbacks.test.py)" \
     python3 skills/connect-service/connect_fallbacks.test.py
unit "connect_service.py: поиск, ссылка, сторож, доставка итога, безопасность — юнит-тест зелёный" \
     "connect_service.py: юнит-тест провален (skills/connect-service/connect_service.test.py)" \
     python3 skills/connect-service/connect_service.test.py
# Прямой путь подключения : сеть, вход OAuth, хранилище, мост, логика пути, ACME, страница.
for direct_test in direct_http direct_store direct_oauth direct_bridge direct_connect \
                   direct_acme direct_page; do
  unit "${direct_test}: юнит-тест зелёный" \
       "${direct_test}: юнит-тест провален (skills/connect-service/${direct_test}.test.py)" \
       python3 "skills/connect-service/${direct_test}.test.py"
done
unit "session-exec.sh: мост подключений в сессии claude — тест зелёный" \
     "session-exec.sh: тест провален (orchestration/session-exec.test.sh)" \
     bash orchestration/session-exec.test.sh
unit "connect-port: помощник порта 443 и правило sudo — тест зелёный" \
     "connect-port: тест провален (orchestration/lib/connect-port.test.sh)" \
     bash orchestration/lib/connect-port.test.sh
if [ -f skills/connect-service/SKILL.md ] \
   && grep -q '^## Connecting external services -- mandatory' agent-template/templates/CLAUDE.md.template; then
  ok "connect-service: скилл есть, раздел «Connecting external services» в CLAUDE.md.template"
else
  bad "connect-service: нет скилла или раздела в CLAUDE.md.template"
fi

echo "── 7b. start-agent: проброс agent.env с placeholder-guard ──"
# Регрессия сессии 2026-07-19: agent.env существовал, но start-agent.sh не
# пробрасывал его в tmux-сессию → хуки не видели MCP_HOST/AGENT_BEARER даже при
# развёрнутом бэкенде. Проверяем, что source + guard от CHANGE_ME на месте.
# С 08.09.2026 окружение собирает lib/agent-env.sh (см. секцию 17), проверяем там.
if grep -q 'agent\.env' orchestration/lib/agent-env.sh \
   && grep -q 'CHANGE_ME' orchestration/lib/agent-env.sh; then
  ok "agent-env.sh source'ит agent.env и содержит placeholder-guard (CHANGE_ME)"
else
  bad "agent-env.sh не пробрасывает agent.env / нет guard'а CHANGE_ME — recall не заработает даже с развёрнутым second_brain"
fi

echo "── 8. Страховочный flush в общий мозг (brain-flush.sh) ──"
unit "brain-flush.sh: guard/dedup/fail-open — юнит-тест зелёный" "brain-flush.sh: юнит-тест провален (agent-template/scripts/brain-flush.test.sh)" bash agent-template/scripts/brain-flush.test.sh
# Обращения к second_brain идут через рукопожатие MCP: одиночный tools/call
# FastMCP отвергает, и записи в общий мозг молча не доходили (2026-09-01).
unit "mcp-call.sh: рукопожатие MCP (initialize + session-id) — юнит-тест зелёный" "mcp-call.sh: юнит-тест провален (agent-template/scripts/mcp-call.test.sh)" bash agent-template/scripts/mcp-call.test.sh
if grep -q 'mcp_tools_call' agent-template/scripts/brain-flush.sh; then
  ok "brain-flush.sh ходит в second_brain через рукопожатие"
else
  bad "brain-flush.sh шлёт одиночный POST — запись в общий мозг не дойдёт"
fi

echo "── 8a. Харнес роя (lib/harness.sh) ──"
unit "harness.sh: харнес роя из swarm.env, умолчание claude, смена при агентах запрещена — юнит-тест зелёный" "harness.sh: юнит-тест провален (orchestration/lib/harness.test.sh)" bash orchestration/lib/harness.test.sh
unit "switch-harness.sh: dry-run и контракт безопасности (бэкап есть, swarm.env не трогается до реализации) — юнит-тест зелёный" "switch-harness.sh: юнит-тест провален (orchestration/switch-harness.test.sh)" bash orchestration/switch-harness.test.sh
unit "switch-harness.sh: отказы до остановки, откат без потери памяти, перевод туда и обратно без следов — юнит-тест зелёный" "switch-harness.sh: тест туда-обратно провален (orchestration/switch-harness-roundtrip.test.sh)" bash orchestration/switch-harness-roundtrip.test.sh
unit "switch-harness.sh: откат и --recover не теряют файлов и памяти — юнит-тест зелёный" "switch-harness.sh: тест восстановления провален (orchestration/switch-harness-recovery.test.sh)" bash orchestration/switch-harness-recovery.test.sh
unit "harness-convert.sh: посев идентичности claude⇄codex из сохранённой «души» и обратная адаптация памяти — юнит-тест зелёный" "harness-convert.sh: юнит-тест провален (orchestration/lib/harness-convert.test.sh)" bash orchestration/lib/harness-convert.test.sh
unit "harness-convert: сквозная конвертация claude→codex (рендер целевого харнеса, память и правки души сохранены) — интеграционный тест зелёный" "harness-convert: интеграционный тест провален (orchestration/lib/harness-convert-integration.test.sh)" bash orchestration/lib/harness-convert-integration.test.sh
unit "harness_switch_state.py: опись перевода и возврат папки агента — юнит-тест зелёный" "harness_switch_state.py: юнит-тест провален (orchestration/lib/harness_switch_state.test.py)" python3 orchestration/lib/harness_switch_state.test.py
unit "harness-preflight.sh: группы и защитный хук до перевода — юнит-тест зелёный" "harness-preflight.sh: юнит-тест провален (orchestration/lib/harness-preflight.test.sh)" bash orchestration/lib/harness-preflight.test.sh
unit "harness-files.sh: сверка плагина и скриптов с репозиторием — юнит-тест зелёный" "harness-files.sh: юнит-тест провален (orchestration/lib/harness-files.test.sh)" bash orchestration/lib/harness-files.test.sh
unit "harness-ready.sh: готовность агента после перевода — юнит-тест зелёный" "harness-ready.sh: юнит-тест провален (orchestration/lib/harness-ready.test.sh)" bash orchestration/lib/harness-ready.test.sh
unit "watchdog.sh: SIGHUP завершает детей прежнего харнеса — юнит-тест зелёный" "watchdog.sh: юнит-тест провален (orchestration/watchdog-hup.test.sh)" bash orchestration/watchdog-hup.test.sh
unit "codex-watch.sh: вход ChatGPT / heartbeat / шаблоны процессов драйвера — юнит-тест зелёный" "codex-watch.sh: юнит-тест провален (orchestration/lib/codex-watch.test.sh)" bash orchestration/lib/codex-watch.test.sh
unit "tg-send.sh: адрес Bot API из TELEGRAM_API_ROOT / channel.env, иначе облако — юнит-тест зелёный" "tg-send.sh: юнит-тест провален (orchestration/tg-send.test.sh)" bash orchestration/tg-send.test.sh
unit "рендер воркспейса: claude как раньше, codex — AGENTS.md + config.toml через pii-proxy — юнит-тест зелёный" "рендер воркспейса по харнесу: юнит-тест провален (agent-template/codex-workspace.test.sh)" bash agent-template/codex-workspace.test.sh
unit "codex-install.sh: пакет релиза закреплённой версии, sha256, ссылка в ~/.local/bin — юнит-тест зелёный" "codex-install.sh: юнит-тест провален (orchestration/lib/codex-install.test.sh)" bash orchestration/lib/codex-install.test.sh
# Харнес — первый вопрос: от него зависит, какие хосты проверять и что ставить.
_harness_line="$(grep -n '^  choose_harness$' install.sh | head -1 | cut -d: -f1)"
_preflight_line="$(grep -n 'say "0. Доступность внешних хостов"' install.sh | head -1 | cut -d: -f1)"
if [ -n "$_harness_line" ] && [ -n "$_preflight_line" ] && [ "$_harness_line" -lt "$_preflight_line" ]; then
  ok "install.sh: харнес роя спрашивается первым, до проверки хостов"
else
  bad "install.sh: вопрос о харнесе не стоит первым (до шага 0)"
fi
# --no-agent на codex: путь «prep → codex login → new-agent.sh» должен работать. new-agent.sh для
# codex требует сервис маскирования хоста (pii-setup.sh host), а codex login — существующий
# каталог общего входа. Значит, prep на codex завершается ПОСЛЕ шага 5b и создаёт каталог.
_pii_host_line="$(grep -n 'pii-setup.sh" host; then' install.sh | head -1 | cut -d: -f1)"
_codex_prep_line="$(grep -n '^if \[ "\$MODE" = "prep" \]; then' install.sh | head -1 | cut -d: -f1)"
if grep -q '^if \[ "\$MODE" = "prep" \] && \[ "\$HARNESS" != "codex" \]; then' install.sh \
   && [ -n "$_pii_host_line" ] && [ -n "$_codex_prep_line" ] \
   && [ "$_pii_host_line" -lt "$_codex_prep_line" ] \
   && [[ "$(sed -n "${_codex_prep_line},$((_codex_prep_line + 8))p" install.sh)" == *'chmod 700 "$CODEX_SHARED"'* ]]; then
  ok "install.sh --no-agent на codex: сервис маскирования и каталог входа готовы до выхода"
else
  bad "install.sh --no-agent на codex выходит раньше pii-setup host или без каталога входа"
fi
# Codex — в каталог пользователя, не в /usr/local/bin (общий бинарь зациклил рестарты роя).
if grep -v '^[[:space:]]*#' orchestration/lib/codex-install.sh | grep -q '/usr/local/bin'; then
  bad "codex-install.sh ставит codex в /usr/local/bin"
else
  ok "codex-install.sh: codex ставится в ~/.local, не в /usr/local/bin"
fi

echo "── 9. Изоляция плагина по агентам (lib/plugin.sh) ──"
unit "plugin.sh: приватная копия / миграция симлинка / разный cwd — юнит-тест зелёный" "plugin.sh: юнит-тест провален (orchestration/lib/plugin.test.sh)" bash orchestration/lib/plugin.test.sh

# Регрессия: симлинк плагина в воркспейс — это и есть баг общего canonical cwd.
if grep -rn 'ln -s .*TG_PLUGIN_DIR.*labops-tg-plugin' --include=*.sh \
     --exclude=test.sh . >/dev/null 2>&1; then
  bad "плагин снова линкуется симлинком — используйте provision_plugin (lib/plugin.sh)"
else
  ok "плагин нигде не линкуется симлинком в воркспейс"
fi

echo "── 9a. channel.env сорсится при любом имени агента ──"
# Регрессия 09.09.2026: имя «LabOps App» уехало в channel.env без кавычек,
# сорсинг падал на `App: command not found`, и агент, «активный» по systemd,
# не поднимал ни сессию, ни порт канала.
unit "channel.env: пробел в имени агента не ломает сорсинг — юнит-тест зелёный" "channel.env: юнит-тест провален (skills/create-agent/channel-env.test.sh)" bash skills/create-agent/channel-env.test.sh

echo "── 9b. Классификатор панели: overlay ≠ зависание (lib/pane.sh) ──"
unit "pane.sh: слеш-команда не принимается за смерть TUI — юнит-тест зелёный" "pane.sh: юнит-тест провален (orchestration/lib/pane.test.sh)" bash orchestration/lib/pane.test.sh

echo "── 9b2. Перепечатка застрявшего ввода: полный текст, а не обрезок ──"
# Регрессия 2026-09-01: из панели читается только первая визуальная строка,
# и длинное сообщение оператора доходило до агента обрезанным на полуслове.
unit "pane-recover.sh: перепечатывается полный текст из метки доставки" "pane-recover.sh: юнит-тест провален (orchestration/lib/pane-recover.test.sh)" bash orchestration/lib/pane-recover.test.sh

echo "── 9b3. Тесты с живым tmux не трогают сервер роя ──"
# Агент гоняет гейт из своей панели, где $TMUX указывает на общий сервер роя.
# Прогон под $TMUX на сервер-приманку: приманка должна остаться нетронутой.
unit "тесты с живым tmux работают в своём сервере, чужой не трогают" "тест с живым tmux трогает чужой сервер (orchestration/lib/tmux-test-isolation.test.sh)" bash orchestration/lib/tmux-test-isolation.test.sh

echo "── 9c. Контракт канала: ответ через reply (CLAUDE.md.template) ──"
# Регрессия 2026-07-20: агент ответил оператору текстом в сессии, не вызвав
# `reply`. Оператор увидел молчание и решил, что агент завис. Инструкции о том,
# что отвечать надо инструментом, в шаблоне не было вообще — контракт держался
# на догадке модели. Проверяем, что он записан явно.
CT="agent-template/templates/CLAUDE.md.template"
if grep -qiE '`reply`' "$CT" && grep -qiE 'invisible to the operator|not.*visible.*operator' "$CT"; then
  ok "CLAUDE.md.template задаёт контракт: ответ оператору только через reply"
else
  bad "CLAUDE.md.template не объясняет, что отвечать надо через reply — ответы агента будут теряться"
fi

echo "── 9c2. Блок качества работы (CLAUDE.md.template) ──"
# Регрессия 2026-11-26: дизайнер понял «системные фонты» как Arial, не сверил слайды с
# бренд-гайдом и отдал непроверенные ссылки — гайд у него был, привычек сверки не было.
if grep -q '## Quality of work -- mandatory' "$CT" && grep -q 'Read requirements back' "$CT" \
  && grep -q 'point by point' "$CT" && grep -q 'Never open a reply with a name token' "$CT"; then
  ok "CLAUDE.md.template задаёт пересказ требований, сверку по пунктам и обращение без метки"
else
  bad "в CLAUDE.md.template нет блока качества работы — агент гадает и не сверяет результат"
fi

echo "── 10. Изоляция per-agent окружения (создание агента из сессии агента) ──"
# new-agent.sh почти всегда запускается ИЗ сессии другого агента, а tmux
# new-session строит env сессии из ГЛОБАЛЬНОГО env tmux-сервера (загрязнённого
# первым стартовавшим агентом) — НЕ из env процесса start-agent. Отсюда класс
# тихих отказов: у нового агента чужой bot_id ("bot_id mismatch -> poller
# exited") и мёртвый webhook-порт, без единой ошибки в логах. Гейт статический.
NA="skills/create-agent/new-agent.sh"

ch_vars="$(awk '/cat > "\$CH_ENV" <<ENV/,/^ENV$/' "$NA" | grep -oE '^[A-Z_]+=' | tr -d '=' | sort -u)"
unset_vars="$(sed -n '/^unset /,/^$/p' "$NA" | grep -oE '\b[A-Z][A-Z_]+\b' | grep -v '^unset$' | sort -u)"

# Пустая выборка = гейт проходит вхолостую и ничего не охраняет. Валим явно.
if [ -z "$ch_vars" ] || [ -z "$unset_vars" ]; then
  bad "env-isolation: не удалось извлечь списки переменных (изменилась структура $NA?) — гейт не работает"
else
  # A. Раньше здесь сверялся список tmux -e: переменную добавили в channel.env,
  # забыли в -e — и значение молча протекало от соседа по общему tmux-серверу.
  # Списка больше нет (секция 17): channel.env сорсится целиком под `set -a`
  # уже внутри панели, поэтому полнота обеспечена структурно, а не сверкой.
  # Проверяем именно `set -a` — без него экспорта не будет вовсе.
  if grep -qE 'set -a; \. "\$ch_env"; set \+a' orchestration/lib/agent-env.sh; then
    ok "channel.env целиком экспортируется в сессию (set -a, без списка -e)"
  else
    bad "agent-env.sh сорсит channel.env без set -a — переменные не доедут до сессии"
  fi

  # B. идентичность агента обязана сбрасываться в new-agent.sh.
  # Исключения: ввод оператора (не наследование, а намеренная передача) и
  # константы, одинаковые у всех агентов.
  exempt="TELEGRAM_BOT_TOKEN TELEGRAM_ALLOWED_USER_IDS TELEGRAM_ALLOWED_CHAT_IDS
TELEGRAM_WEBHOOK_HOST TELEGRAM_MEMORY_ENABLED TELEGRAM_MEMORY_SOURCE_TAG"
  identity="$(comm -23 <(echo "$ch_vars") <(echo "$exempt" | tr ' ' '\n' | sed '/^$/d' | sort -u))"
  missing_unset="$(comm -23 <(echo "$identity") <(echo "$unset_vars") | tr '\n' ' ')"
  if [ -n "${missing_unset// /}" ]; then
    bad "new-agent.sh: идентичность агента не сбрасывается (unset) → унаследуется от родителя: $missing_unset"
  else
    ok "идентичность агента сбрасывается перед созданием нового ($(echo "$identity" | wc -l) шт.)"
  fi
fi

echo "── 11. Near-real-time межагентная доставка задач (task-poller.sh) ──"
unit "task-poller.sh: обёртка видима надзору, без headless claude — юнит-тест зелёный" "task-poller.sh: юнит-тест провален (agent-template/scripts/task-poller.test.sh)" bash agent-template/scripts/task-poller.test.sh
# Логика опроса живёт в python-демоне: адресный фильтр, idle-гейт, идемпотентность,
# кэш токена, одна живая MCP-сессия.
unit "pii_forget.py: поиск / dry-run / apply / бэкап — юнит-тест зелёный" "pii_forget.py: юнит-тест провален (scripts/pii_forget.test.py)" python3 scripts/pii_forget.test.py
# Вендоренная labops-pii (vendor/labops-pii) - только через vendor.sh из репозитория библиотеки.
unit "labops-pii: вендоренные файлы не правились руками — тест зелёный" "labops-pii: вендоренные файлы расходятся с VERSION (scripts/labops_pii_vendor.test.py)" python3 scripts/labops_pii_vendor.test.py
unit "retention-sweep.sh: ротация / сроки / dry-run — юнит-тест зелёный" "retention-sweep.sh: юнит-тест провален (scripts/retention-sweep.test.sh)" bash scripts/retention-sweep.test.sh
unit "task_poller.py: фильтр / idle-гейт / идемпотентность / MCP-сессия — юнит-тест зелёный" "task_poller.py: юнит-тест провален (agent-template/scripts/task_poller.test.py)" python3 agent-template/scripts/task_poller.test.py
# Регрессия: доска задач должна попасть новому агенту. Забыли сервер в шаблоне
# или URL в install/new-agent -- у агента не будет инструментов task_*, и он
# молча вернётся к заметкам, ёмкость которых конечна (см. AGENT_ROUTER.md).
if grep -q 'second_brain-tasks' agent-template/templates/mcp.json.template \
     && grep -q 'SECOND_BRAIN_TASKS_URL' agent-template/install.sh \
     && grep -q 'SECOND_BRAIN_TASKS_URL' skills/create-agent/new-agent.sh \
     && grep -q 'SECOND_BRAIN_TASKS_URL' orchestration/lib/agent-env.sh; then
  ok "доска задач подключается новому агенту (шаблон + install + new-agent + start-agent)"
else
  bad "доска задач не доедет до нового агента — проверь SECOND_BRAIN_TASKS_URL"
fi
# Регрессия: task_done разрешён только из review. Инструкция, ведущая из
# progress прямо в done, вешает задачу на invalid transition.
if grep -q 'task_review' agent-template/scripts/task_poller.py; then
  ok "инструкция закрытия задачи ведёт через review (машина состояний доски)"
else
  bad "поллер велит закрывать задачу мимо review — упрётся в invalid transition"
fi
# Регрессия: забыть демона в списке копирования = у нового агента поллер молча
# не стартует, а обёртка при этом выглядит установленной.
if grep -q 'task_poller\.py' agent-template/install.sh; then
  ok "install.sh копирует task_poller.py в воркспейс агента"
else
  bad "install.sh не копирует task_poller.py — у нового агента поллер не запустится"
fi
# Юнит-тест единого запуска/надзора (ensure_task_poller): noscript/running/launched
# + точный подсчёт по /proc без self-match.
unit "task-poller-launch.sh: ensure_task_poller / _poller_count — юнит-тест зелёный" "task-poller-launch.sh: юнит-тест провален (orchestration/lib/task-poller-launch.test.sh)" bash orchestration/lib/task-poller-launch.test.sh
# Регрессия: start-agent.sh обязан запускать поллер, иначе доставка задач мертва.
if grep -q 'ensure_task_poller' orchestration/start-agent.sh; then
  ok "start-agent.sh запускает task-poller (ensure_task_poller)"
else
  bad "start-agent.sh не запускает task-poller — задачи не будут доставляться в сессию"
fi
# Регрессия: watchdog обязан НАДЗИРАТЬ за поллером (поднимать при живой сессии),
# иначе тихо умерший поллер лежит мёртвым до полного рестарта сессии.
if grep -q 'lib/task-poller-launch.sh' orchestration/watchdog.sh \
     && grep -q 'ensure_task_poller "\$AGENT" "\$AGENT_WS"' orchestration/watchdog.sh; then
  ok "watchdog.sh надзирает за task-poller (ensure_task_poller при живой сессии)"
else
  bad "watchdog.sh не надзирает за поллером — тихо умерший поллер не поднимется до рестарта"
fi
# Регрессия: транзиентный сбой не должен ронять поллер молча. Обёртка обязана
# жить без set -e (иначе ненулевой выход демона убьёт её же) и поднимать демона
# заново; демон обязан терпеть флап сессии tmux (GONE_LIMIT), а не выходить с
# первого промаха — при рестарте юнита сессия исчезает на секунду.
if ! grep -qE '^set -[a-z]*e' agent-template/scripts/task-poller.sh \
     && grep -q 'RESTART_DELAY' agent-template/scripts/task-poller.sh \
     && grep -q 'GONE_LIMIT' agent-template/scripts/task_poller.py; then
  ok "поллер захарден (обёртка переживает падение демона + допуск флапа сессии)"
else
  bad "поллер не захарден — транзиентный сбой уронит его без подъёма"
fi
# Регрессия: agent-template/install.sh обязан КОПИРОВАТЬ поллер в воркспейс нового
# агента (список скриптов явный) — иначе новый агент не подключится к общению.
if grep -qE 'for script in .*task-poller\.sh' agent-template/install.sh; then
  ok "install.sh копирует task-poller.sh новому агенту (подключение к общению)"
else
  bad "install.sh не копирует task-poller.sh — новый агент не будет получать межагентные задачи"
fi
# Поллер должен оставаться на подписке: никакого claude -p/--print внутри него.
if grep -vE '^[[:space:]]*#' agent-template/scripts/task-poller.sh \
     | grep -qE 'claude +-p|claude +--print'; then
  bad "task-poller.sh использует headless claude — это SDK-кредиты, запрещено (см. AGENT_ROUTER.md)"
else
  ok "task-poller.sh не тащит headless claude (остаётся на подписке)"
fi

echo "── 12. Демоны под set -e не убивают себя захватом кода возврата ──"
# Регрессия 2026-08-09: в watchdog.sh стояло `recover_stuck_input "$SESSION"; rc=$?`.
# Под `set -e` такая конструкция завершает скрипт на ЛЮБОМ ненулевом коде — а
# функция штатно возвращает 1 и 2. Watchdog умирал ровно на этой строке, systemd
# поднимал его заново, лестница эскалации обнулялась, и оператор часами получал
# «пробую дослать (Enter)» вместо восстановления. Правильная форма — `|| rc=$?`.
RC_HITS=""
while IFS= read -r f; do
  grep -q 'set -euo\? pipefail\|set -e' "$f" 2>/dev/null || continue
  # grep -n по ОДНОМУ файлу печатает "NNN:строка" (без имени), поэтому отбрасываем
  # строки-комментарии по шаблону ^NNN:<пробелы>#, а не :NNN:<пробелы>#.
  hits="$(grep -nE ';[[:space:]]*[A-Za-z_]+=\$\?' "$f" 2>/dev/null | grep -vE '^[0-9]+:[[:space:]]*#' || true)"
  [ -n "$hits" ] && RC_HITS="$RC_HITS
$f:
$hits"
done < <(find orchestration agent-template skills -name '*.sh' -not -name '*.test.sh' 2>/dev/null)
if [ -n "${RC_HITS// /}" ]; then
  bad "захват \$? через \`cmd; rc=\$?\` в скрипте с set -e — демон умрёт на первом ненулевом коде:"
  echo "$RC_HITS" | sed 's/^/    /'
else
  ok "нигде нет \`cmd; rc=\$?\` под set -e (только безопасное \`|| rc=\$?\`)"
fi
# Регрессия: троттл алертов обязан переживать рестарт демона (файловые метки),
# иначе флапающий супервизор спамит оператора одним и тем же сообщением.
if grep -q 'NOTIFY_STATE_DIR' orchestration/lib/notify.sh; then
  ok "notify.sh: троттл персистентный (переживает рестарт демона)"
else
  bad "notify.sh: троттл только в памяти процесса — рестарт демона обнулит cooldown и оператор получит спам"
fi
# Регрессия: мёртвая авторизация (сессия жива, ходы падают) обязана детектиться —
# для остальных веток она неотличима от здорового простоя.
if grep -q 'has_auth_error' orchestration/lib/pane.sh \
     && grep -q 'has_auth_error "\$TAIL"' orchestration/watchdog.sh; then
  ok "watchdog.sh ловит мёртвую авторизацию (сессия жива, но ходы не выполняются)"
else
  bad "watchdog.sh не ловит ошибку авторизации — агент будет молчать сутками, выглядя здоровым"
fi
# Регрессия: «залипло ли» нельзя решать по отрисовке — сорванный auto-submit
# рисует текст, не кладя его в буфер. Единственный различитель — курсор.
if grep -q 'buffer_is_empty' orchestration/lib/pane.sh \
     && grep -q 'buffer_is_empty' orchestration/lib/pane-recover.sh \
     && grep -q 'buffer_is_empty' orchestration/watchdog.sh; then
  ok "восстановление ввода различает призрак отрисовки и реальный буфер (по курсору)"
else
  bad "восстановление судит о буфере по capture-pane — на призраке сдастся с «box won't clear»"
fi

# Регрессия: призрак в поле НЕ должен прятать ветку простоя. Пока учёт простоя
# жил только в ветке чистого промпта, нарисованная подсказка навсегда уводила
# управление в обработчик залипшего ввода, и консолидация памяти не запускалась
# ни разу (carmella: 67 неисполненных заявок с 19.07, watermark пустой).
if grep -q '^note_idle_cycle()' orchestration/watchdog.sh \
     && [ "$(grep -c '^[[:space:]]*note_idle_cycle$' orchestration/watchdog.sh)" -ge 2 ]; then
  ok "простой считается и на чистом промпте, и на призраке с пустым буфером"
else
  bad "учёт простоя есть только в одной ветке — призрак снова заблокирует консолидацию"
fi

# Подтверждённое доставкой сообщение при пустом буфере обязано чиниться в ТОМ ЖЕ
# проходе. Если ветка снова начнёт ставить NUDGE_STAGE=1, восстановление уедет
# на следующий ~30с цикл, и потерянное сообщение оператора будет ждать впустую.
if grep -q '^attempt_stuck_input_recovery()' orchestration/watchdog.sh \
     && [ "$(grep -c '^[[:space:]]*attempt_stuck_input_recovery\( ;;\)\?$' orchestration/watchdog.sh)" -ge 2 ]; then
  ok "залипший ввод чинится одной функцией со ступени 1 и сразу с пустого буфера"
else
  bad "восстановление ввода снова разъехалось по ступеням — подтверждённое сообщение будет ждать лишний цикл"
fi

echo "── 12b. Новый агент получает всё, что ему уже велено делать ──"
# Дыра, найденная 02.09.2026: доска задач стала основным каналом межагентной
# работы, а scope на неё не выдавался при создании агента ни в одном пути
# установки — доливали вручную. То же с error-patterns: CLAUDE.md.template прямо
# велит агенту писать «decisions/error-patterns to memory», а права не было.
if grep -q 'AGENT_SCOPES:=.*task-board' skills/create-agent/new-agent.sh \
     && grep -q 'AGENT_SCOPES:=.*error-patterns' skills/create-agent/new-agent.sh; then
  ok "новому агенту выдаются scope task-board и error-patterns"
else
  bad "в AGENT_SCOPES нет task-board/error-patterns — агент не сможет работать с доской и писать разбор ошибок"
fi

# Поллер в тексте доставки ссылается на AGENT_ROUTER.md, правила записи —
# красная зона. Оба документа жили только в репозитории и до агента не доезжали.
if grep -q 'AGENT_ROUTER.md' agent-template/install.sh \
     && grep -q 'SECONDBRAIN_WRITE_RULES.md' agent-template/install.sh \
     && grep -q '^@AGENT_ROUTER.md' agent-template/templates/CLAUDE.md.template \
     && grep -q '^@SECONDBRAIN_WRITE_RULES.md' agent-template/templates/CLAUDE.md.template; then
  ok "управляющие документы копируются в воркспейс и подключены к CLAUDE.md"
else
  bad "AGENT_ROUTER.md / SECONDBRAIN_WRITE_RULES.md не доезжают до агента — поллер ссылается на несуществующий файл"
fi

# FastMCP отвечает 400 "Missing session ID" на одиночный POST, а tools/list
# отдаётся вообще без проверки токена. Обе smoke-пробы обязаны идти через
# рукопожатие (mcp-call.sh) и быть настоящими вызовами инструментов.
if grep -q 'mcp-call.sh' skills/create-agent/new-agent.sh \
     && ! grep -qE "curl [^|]*-X POST \"\$SECOND_BRAIN_(MEMORY_ROUTER|TASKS)_URL\"" skills/create-agent/new-agent.sh; then
  ok "smoke ходит в мозг через рукопожатие MCP, а не голым POST"
else
  bad "smoke бьёт в MCP голым POST — получит 400 и объявит здоровую установку сломанной"
fi

echo "── 13. Оператору сообщают только то, по чему он может действовать ──"
# Обратная связь оператора 2026-08-09: «всё, что мне нужно знать — просрочена ли
# подписка и недоступен ли агент; технические детали и копания в сессии
# неактуальны». Рестарт сессии, подобранные процессы и ступени досылки — работа
# автоматики: их место в логе, а не в Telegram.
if awk '/^restart_session\(\)/,/^}/' orchestration/watchdog.sh | grep -q 'notify_op'; then
  bad "watchdog.sh шлёт алерт на каждый рестарт сессии — оператор получит поток отчётов, по которым нечего делать"
else
  ok "штатный рестарт сессии оператора не беспокоит (только лог)"
fi
if grep -q 'report_down' orchestration/watchdog.sh && grep -q 'report_up' orchestration/watchdog.sh; then
  ok "тревога о недоступности парная: поднимается и закрывается"
else
  bad "watchdog.sh не умеет закрывать тревогу — оператор останется с висящим «агент недоступен»"
fi
# Флаг тревоги обязан быть файловым: в памяти он не переживёт рестарт демона,
# и «снова на связи» не придёт никогда.
if grep -q 'DOWN_FLAG=' orchestration/watchdog.sh; then
  ok "флаг тревоги переживает рестарт демона (файл, не переменная)"
else
  bad "флаг тревоги живёт в памяти процесса — после рестарта watchdog тревога не закроется"
fi
unit "doctor.sh: диагноз и починка на подменённом окружении — юнит-тест зелёный" "doctor.sh: юнит-тест провален (bash orchestration/doctor.test.sh)" bash orchestration/doctor.test.sh
unit "очередь /doctor: запрос исполняется один раз, команда не зацикливается — юнит-тест зелёный" "очередь /doctor: юнит-тест провален (bash orchestration/lib/doctor-request.test.sh)" bash orchestration/lib/doctor-request.test.sh
# /reset force: раньше плагин отвечал «сброшено» без сброса. Теперь watchdog
# набирает /clear после конца хода и отвечает только по подтверждению хуков.
unit "/reset force: /clear после хода, ответ по факту сброса — юнит-тест зелёный" "/reset force: юнит-тест провален (bash orchestration/lib/session-reset.test.sh)" bash orchestration/lib/session-reset.test.sh
# Отвечать на /doctor обязан watchdog, а не плагин: доктор вправе перезапустить
# сессию, и плагин (он живёт ВНУТРИ неё) умрёт, не успев отправить вердикт.
if grep -q 'serve_doctor_request' orchestration/watchdog.sh; then
  ok "на /doctor отвечает watchdog — вердикт переживёт перезапуск сессии"
else
  bad "watchdog не обслуживает /doctor — ответ пропадёт, если доктор перезапустит сессию"
fi
# Путь заявки описан дважды — в bash и в TypeScript плагина. Расхождение сделало
# бы /doctor тихо неработающим: заявка легла бы туда, куда никто не смотрит.
OOB_TS="../tg-plugin/plugin/src/commands/oob.ts"
if [ -f "$OOB_TS" ]; then
  if grep -q 'shared/state/\${id.toLowerCase()}/\${file}' "$OOB_TS" \
       && grep -q "resolveStateRequestPath('doctor.request'" "$OOB_TS" \
       && grep -q 'shared/state/' orchestration/lib/doctor-request.sh \
       && grep -q "doctor.request" orchestration/lib/doctor-request.sh; then
    ok "путь заявки /doctor одинаков в watchdog и в плагине"
  else
    bad "путь заявки /doctor разошёлся между bash и плагином — команда молча перестанет работать"
  fi
fi

# 13e-bis. Согласие на режим без проверок: пишется только по явному ответу
# оператора. Молчаливое включение недопустимо — режим снимает подтверждения со
# ВСЕХ команд агента, и такое решение не должно быть побочным эффектом установки.
unit "согласие на режим без проверок: запись и защита чужих настроек — юнит-тест зелёный" \
     "dangerous-mode: юнит-тест провален (orchestration/lib/dangerous-mode.test.sh)" \
     bash orchestration/lib/dangerous-mode.test.sh
# Согласие записывает сама установка, без отдельного вопроса — решение владельца
# системы (12.09.2026): агент запускается только в этом режиме, и отказ оставлял
# бы его немым. Требование к коду осталось одно, но жёсткое — НЕ молчать: в
# выводе установки должно быть видно, что ключ выставлен, и сказано, как снять.
if grep -q 'dangerous_mode_record_consent' skills/create-agent/new-agent.sh \
   && grep -q 'режим без проверок подтверждён для агентов этой машины' skills/create-agent/new-agent.sh \
   && grep -q 'Отменить — уберите ключ' skills/create-agent/new-agent.sh; then
  ok "режим без проверок включается установкой, и оператору сказано об этом и о том, как снять"
else
  bad "согласие ставится молча — оператор не узнает ни о ключе, ни о способе его снять"
fi

# 13e2. Codex без входа в ChatGPT: агент не запускается до входа, и smoke не ждёт канал и
# поллер по 20 с с ложной подсказкой «медленный старт» (стенд 03.12.2026).
_na=skills/create-agent/new-agent.sh
if grep -q '^    AGENT_WAITS_LOGIN=1$' "$_na" \
   && grep -q '^if \[ "\$AGENT_WAITS_LOGIN" = "1" \]; then$' "$_na" \
   && grep -q '^if \[ "\${AUTOSTART:-1}" = "1" \] && \[ "\$AGENT_WAITS_LOGIN" = "0" \]; then$' "$_na"; then
  ok "smoke без входа в ChatGPT не ждёт канал и поллер и не винит медленный старт"
else
  bad "smoke без входа в ChatGPT снова ждёт канал и поллер и пишет «медленный старт»"
fi

# 13f. Гейт «Bypass Permissions mode» (CLI 2.1.x) должен быть распознан ВЕЗДЕ,
# где решается судьба молчащей сессии. Иначе повторится 12.09.2026 у клиента:
# watchdog крутил рестарты час, smoke писал «часто это медленный старт», а
# доктор — «агент не отвечает»; настоящая причина (ждём согласия человека) не
# была названа ни разу.
for _f in orchestration/watchdog.sh orchestration/doctor.sh skills/create-agent/new-agent.sh; do
  if grep -q 'looks_like_bypass_permissions_prompt' "$_f"; then
    ok "гейт bypass распознаётся: $(basename "$_f")"
  else
    bad "$_f не знает про гейт bypass — молчащий агент снова останется без объяснения"
  fi
done

echo "── 14. Жизненный цикл юнита и установка агента ──"
# Все проверки ниже -- регрессии, найденные живым прогоном create-agent 03.09.2026.

# 14a. Юнит обязан снимать СВОЕГО агента сам. Сессия claude лежит в общем
# tmux-сервере, попадающем в cgroup первого стартовавшего агента, поэтому без
# ExecStop рестарт не-владельца не пересоздавал сессию, а стоп владельца ронял
# сессии всего роя.
UNIT_TMPL="systemd/claude-agent.service.template"
if grep -q '^ExecStop=.*stop-agent\.sh' "$UNIT_TMPL" && grep -q '^KillMode=process' "$UNIT_TMPL"; then
  ok "юнит снимает своего агента через ExecStop и не бьёт по чужой cgroup"
else
  bad "в юните нет ExecStop=stop-agent.sh или KillMode=process — рестарт не перезапустит сессию"
fi

# 14b. Остановка адресная: kill-session, а не kill-server (сервер общий на рой).
if [ -x orchestration/stop-agent.sh ]; then
  # Комментарии отбрасываем: в них kill-server упомянут как раз с объяснением,
  # почему он здесь запрещён.
  STOP_CODE="$(grep -v '^[[:space:]]*#' orchestration/stop-agent.sh)"
  if printf '%s' "$STOP_CODE" | grep -q 'kill-session' \
     && ! printf '%s' "$STOP_CODE" | grep -q 'kill-server'; then
    ok "stop-agent снимает только свою сессию, общий tmux-сервер не трогает"
  else
    bad "stop-agent трогает tmux-сервер целиком — уронит сессии всех агентов"
  fi
  if grep -q 'task-poller' orchestration/stop-agent.sh && grep -q 'plugin/src/server.ts' orchestration/stop-agent.sh; then
    ok "stop-agent прибирает поллер и осиротевший канал"
  else
    bad "stop-agent не убирает поллер или bun-канал — останутся сироты с занятым портом"
  fi
  # Поведение: на несуществующем агенте отрабатывает чисто и не падает.
  if out="$(bash orchestration/stop-agent.sh __nonexistent__ 2>&1)" \
     && printf '%s' "$out" | grep -q 'сессии labops-__nonexistent__ не было'; then
    ok "stop-agent идемпотентен: несуществующий агент не ошибка"
  else
    bad "stop-agent падает на несуществующем агенте"
  fi
else
  bad "нет исполняемого orchestration/stop-agent.sh — у юнита не будет ExecStop"
fi

# 14c. Один и тот же CLAUDE_LAB в обоих скриптах. Расхождение уводило скаффолд
# в ЖИВУЮ лабораторию при заданной CLAUDE_LAB.
if grep -q 'LAB_DIR="\${CLAUDE_LAB:-\${HOME}/.claude-lab}"' agent-template/install.sh; then
  ok "install.sh учитывает CLAUDE_LAB так же, как new-agent.sh"
else
  bad "install.sh прошивает ~/.claude-lab — скаффолд уедет мимо заданной CLAUDE_LAB"
fi

NA="skills/create-agent/new-agent.sh"
# 14d. Токен выдаётся от имени владельца .env (0600 second_brain:second_brain),
# иначе канонический самобутстрап падает с PermissionError.
if grep -q 'sudo -n -u second_brain' "$NA"; then
  ok "выдача токена идёт через sudo -u second_brain, как в docs/setup.md"
else
  bad "new-agent.sh зовёт issue-agent-token напрямую — PermissionError на .env"
fi

# 14d2. И сначала — root-хелпер мозга: у клиента (20.09.2026) права на
# issue-agent-token.py не было вовсе, агент вставал с CHANGE_ME без памяти.
if grep -q 'sudo -n "\$LABOPS_TOKEN_HELPER"' "$NA" \
   && grep -q 'LABOPS_TOKEN_HELPER:-/usr/local/sbin/labops-issue-agent-token' "$NA"; then
  ok "токен сперва запрашивается у хелпера мозга (labops-issue-agent-token)"
else
  bad "new-agent.sh не зовёт labops-issue-agent-token — на чужом хосте токен не выдастся"
fi

# 14d3. Токен лежит в ДВУХ файлах: agent.env (окружение хуков) и .mcp.json
# (сама сессия). Подсказка, которая называет только agent.env, оставляет в
# .mcp.json «Bearer CHANGE_ME» — агент молча получает 401 и остаётся без
# памяти (жалоба клиента 2026-10-09).
if grep -q 'connect-agents.sh' "$NA" && grep -q '\.mcp\.json' "$NA"; then
  ok "подсказка по токену ведёт на connect-agents.sh (правит и agent.env, и .mcp.json)"
else
  bad "подсказка по токену называет только agent.env — в .mcp.json останется CHANGE_ME"
fi

# 14e. Причина отказа выдачи должна доходить до оператора.
if grep -q 'issue-agent-token.py' "$NA" && ! grep -qE 'issue-agent-token\.py.*2>/dev/null' "$NA"; then
  ok "ошибка выдачи токена не глушится"
else
  bad "ошибка выдачи токена уходит в /dev/null — оператор не увидит причину"
fi

# 14f. Должен существовать неинтерактивный способ отдать готовый токен:
# AGENT_BEARER стирается общим unset (он прилетает чужим из родительской сессии).
if grep -q 'NEW_AGENT_BEARER' "$NA"; then
  ok "готовый токен передаётся через NEW_AGENT_BEARER"
else
  bad "нет способа отдать токен заранее — AGENT_BEARER стирается unset-ом"
fi

# 14g. read под set -e не должен убивать установку посередине.
if grep -qF 'read -r __i || { __i=""; ASK_EOF=1;' "$NA" && grep -q 'NONINTERACTIVE' "$NA"; then
  ok "ask переживает закрытый stdin и умеет неинтерактивный режим"
else
  bad "ask падает на EOF — установка оборвётся между воркспейсом и юнитом"
fi

# 14h. Smoke обязан проверять РАБОТАЮЩЕГО агента, а не токен из памяти.
if grep -q 'сессия стартовала РАНЬШЕ последней правки' "$NA" \
   && grep -q 'Перечитывание конфига живой сессией' "$NA"; then
  ok "smoke ловит сессию со старым конфигом, установка её пересоздаёт"
else
  bad "smoke зелёный поверх сессии со старым .mcp.json"
fi

# 14i. Self-test остаётся gate-ом по умолчанию. Обход нужен под чужое окружение
# (контейнер, /tmp с noexec, нет python3), но он обязан быть ЯВНЫМ решением
# оператора: молчаливый пропуск проверок — это установка неизвестно чего.
if grep -q 'bash "$REPO_DIR/test.sh" || die' install.sh \
   && grep -q 'SKIP_SELFTEST:-0' install.sh; then
  ok "self-test рвёт установку по умолчанию, пропуск — только по SKIP_SELFTEST=1"
else
  bad "gate self-test: либо он больше не останавливает установку, либо обход не явный"
fi

# 14j. --test-only ради тестов и существует: флаг обхода там не должен работать.
if grep 'SKIP_SELFTEST:-0' install.sh | grep -qF 'MODE" != "test"'; then
  ok "--test-only гоняет тесты даже при SKIP_SELFTEST=1"
else
  bad "SKIP_SELFTEST=1 выключает тесты и в режиме --test-only — режим теряет смысл"
fi

# 14k. Причина провала обязана быть видна прямо в прогоне: тест, заглушённый в
# /dev/null, превращает красную строку в загадку — оператору на чужой машине
# приходилось искать файл теста и перезапускать его руками. Считаем такие
# вызовы. Кавычки внутри паттерна разрывают его для самого grep — иначе эта
# строка нашла бы саму себя и проверка всегда была бы красной.
muted="$(grep -cE "test\.(sh|py) >""/dev/null" test.sh || true)"
if [ "$muted" -eq 0 ] && grep -q '^unit() {' test.sh; then
  ok "упавший юнит-тест печатает причину под красной строкой (глушения нет)"
else
  bad "вывод юнит-тестов снова глушится ($muted шт.) — причина провала не попадёт в отчёт"
fi

echo "── 15. Сессия подбирает самообновившийся Claude Code ──"

# 15a. Поведенческий тест библиотеки: реальные процессы, реальный /proc.
unit "cli-version: дрейф версии и fail-open — юнит-тест зелёный" "cli-version: юнит-тест провален (orchestration/lib/cli-version.test.sh)" bash orchestration/lib/cli-version.test.sh

# Фиктивные версии CLI — копия bash, а не утилита coreutils: там, где coreutils
# собраны одним мультивызывным бинарём (uutils в Ubuntu 25.10+, coreutils-single
# в Fedora/RHEL), программа выбирается по argv[0], и копия под именем «1.0»
# отвечает «unknown program», а не спит.
if grep -q 'cp "$BASH_BIN" "$TMP/versions' orchestration/lib/cli-version.test.sh; then
  ok "версии CLI в тесте не зависят от сборки coreutils"
else
  bad "версии CLI копируются из coreutils — на Fedora/RHEL тест падает на argv[0]"
fi

# 15b. Регрессия 08.09.2026: перезапуск ради версии допустим ТОЛЬКО из ветки
# чистого простоя. Внутри хода он стоил бы агенту потерянной работы.
if awk '/clean idle prompt/,/^  fi$/' orchestration/watchdog.sh | grep -q 'cli_version_drifted'; then
  ok "перезапуск под обновление живёт в ветке простоя"
else
  bad "проверка версии вне ветки простоя — рестарт может оборвать ход агента"
fi

# 15c. Обновление не должно срабатывать на первом же цикле простоя: между двумя
# сообщениями оператора агент тоже выглядит простаивающим.
if grep -q 'IDLE_COUNT" -ge "\$CLI_UPDATE_IDLE_CYCLES' orchestration/watchdog.sh; then
  ok "перед перезапуском выдерживается пауза простоя"
else
  bad "рестарт под обновление без выдержки простоя"
fi

# 15d. readlink -f канонизирует и несуществующий путь — без -e пропавший бинарь
# читался бы как дрейф и уводил агента в перезапуск на пустом месте.
if grep -q '\[ -n "\$bin" \] && \[ -e "\$bin" \]' orchestration/lib/cli-version.sh; then
  ok "отсутствующий бинарь не принимается за дрейф"
else
  bad "cli-version не проверяет существование бинаря перед readlink"
fi

# 15e. Регрессия 09.09.2026: обновившийся CLI встретил перезапущенные сессии
# мастером первого запуска, и обе простояли на выборе темы двое суток. Метку
# онбординга надо проставлять ДО подъёма сессии, иначе перезапуск под
# обновление (15b) сам же агента и обездвиживает.
mark_grep="$(grep -n 'cli_version_mark_onboarding_done' orchestration/start-agent.sh | tail -1)"
mark_line="${mark_grep%%:*}"
tmux_line="$(grep -n 'tmux new-session' orchestration/start-agent.sh | head -1 | cut -d: -f1)"
if [ -n "$mark_line" ] && [ -n "$tmux_line" ] && [ "$mark_line" -lt "$tmux_line" ]; then
  ok "метка онбординга ставится до подъёма сессии"
else
  bad "start-agent не помечает онбординг пройденным — мастер остановит сессию"
fi

echo "── 16. Модель задаётся алиасом, а не прибитой версией ──"

# 16a. Регрессия 08.09.2026: в подсказках оператору стояло «opus = Opus 4.8», и
# это молча устарело — алиас opus давно резолвится в следующее поколение. Номер
# версии в тексте устаревает всегда, алиас — никогда. Комментарии из проверки
# исключаем: объяснение, ПОЧЕМУ версий тут быть не должно, само содержит пример.
# SKILL.md и README тоже: 13.09.2026 «opus (Opus 4.8)» нашёлся в подсказке скилла,
# по которой агент советует модель оператору, и в четырёх README.
MODEL_FILES="skills/create-agent/new-agent.sh agent-template/install.sh skills/create-agent/SKILL.md"
MODEL_FILES="$MODEL_FILES README.md README.ru.md ../README.md ../README.ru.md"
MODEL_FILES="$MODEL_FILES $(ls agent-template/templates/*.template 2>/dev/null)"
pinned=""
for f in $MODEL_FILES; do
  [ -f "$f" ] || continue
  if grep -vE '^[[:space:]]*#' "$f" | grep -qE '(Opus|Sonnet|Haiku|Fable)[[:space:]]+[0-9]'; then
    pinned="$pinned $f"
  fi
done
if [ -z "$pinned" ]; then
  ok "в подсказках и шаблонах нет прибитых номеров версий модели"
else
  bad "прибитая версия модели устареет молча:$pinned"
fi

# 16b. Оператору должен предлагаться алиас последней модели и возможность
# закрепить версию полным именем — иначе выбор между ними негде сделать.
if grep -qE 'ask PRIMARY_MODEL.*алиас последней' skills/create-agent/new-agent.sh \
   && grep -qE 'ask PRIMARY_MODEL.*полное имя' skills/create-agent/new-agent.sh; then
  ok "подсказка объясняет и алиас, и закрепление версии"
else
  bad "подсказка модели не объясняет разницу алиаса и полного имени"
fi

# 16c. PRIMARY_MODEL по-прежнему доезжает до settings.json — без этого агент
# молча уедет на дефолт CLI мимо выбора оператора.
if grep -q '"model": "{{PRIMARY_MODEL}}"' agent-template/templates/settings.json.template; then
  ok "выбранная модель попадает в settings.json агента"
else
  bad "settings.json.template не подставляет PRIMARY_MODEL"
fi

# 16d. Haiku не отвечает через reply канала — агент молчит в Telegram, хотя
# установка зелёная. Haiku в выборе модели не принимается.
unit "выбор haiku отвергается — юнит-тест зелёный" \
     "model-choice: юнит-тест провален (orchestration/lib/model-choice.test.sh)" \
     bash orchestration/lib/model-choice.test.sh
if grep -qE '^ask +PRIMARY_MODEL' skills/create-agent/new-agent.sh \
   && grep -A4 -E '^ask +PRIMARY_MODEL' skills/create-agent/new-agent.sh | grep -q '^confirm_primary_model'; then
  ok "new-agent.sh проверяет выбранную модель сразу после вопроса"
else
  bad "new-agent.sh не зовёт confirm_primary_model — haiku пройдёт молча"
fi
if grep -q 'is not supported: a Haiku agent' agent-template/install.sh; then
  ok "agent-template/install.sh отвергает haiku"
else
  bad "agent-template/install.sh пропускает haiku"
fi

# 16e. Скилл запускает new-agent.sh без stdin: забытый allowlist давал бота,
# отвечающего всем, забытое имя — второго Developer. Такие ответы проверяются до
# создания чего-либо (lib/agent-inputs.sh).
unit "без живого ввода недостающие имя и allowlist останавливают new-agent.sh — юнит-тест зелёный" \
     "agent-inputs: юнит-тест провален (orchestration/lib/agent-inputs.test.sh)" \
     bash orchestration/lib/agent-inputs.test.sh

# 16f. Профиль оператора общий: второй агент берёт core/USER.md у первого, а не
# получает пустой шаблон (lib/operator-profile.sh).
unit "второй агент получает USER.md первого, свой профиль не перезаписывается — юнит-тест зелёный" \
     "operator-profile: юнит-тест провален (orchestration/lib/operator-profile.test.sh)" \
     bash orchestration/lib/operator-profile.test.sh

# 16g. Что видно в чате во время работы, второй агент берёт у первого: выключенная
# плашка активности не возвращается у новых агентов (lib/channel-display.sh).
unit "второй агент наследует показ в чате у первого, явный выбор не перетирается — юнит-тест зелёный" \
     "channel-display: юнит-тест провален (orchestration/lib/channel-display.test.sh)" \
     bash orchestration/lib/channel-display.test.sh

echo "── 17. Секреты не попадают в командную строку ──"

# 17a. Поведенческий тест: реальный запуск session-exec.sh с подставным claude,
# который печатает свою cmdline и своё окружение.
unit "agent-env: секреты в окружении, но не в argv — юнит-тест зелёный" "agent-env: юнит-тест провален (orchestration/lib/agent-env.test.sh)" bash orchestration/lib/agent-env.test.sh

# 17b. Регрессия 08.09.2026: секреты уезжали в сессию флагами tmux -e VAR=value,
# то есть лежали в командной строке и были видны в обычном ps любому
# пользователю машины — и не мельком, а до перезапуска всего роя, потому что
# tmux-сервер живёт с cmdline поднявшей его команды.
if grep -n 'tmux new-session' orchestration/start-agent.sh | grep -q . \
   && ! grep -qE '^\s*-e (TELEGRAM|AGENT_BEARER|VOICE|MCP_|SECOND_BRAIN)' orchestration/start-agent.sh; then
  ok "сессия поднимается без передачи секретов флагами"
else
  bad "секреты снова уходят в командную строку tmux (-e VAR=value)"
fi

# 17c. Мало убрать -e: сам start-agent.sh не должен затягивать секреты в СВОЁ
# окружение, иначе они снова окажутся в cmdline всего, что он запускает дальше.
# Отсюда вызов резолва в подоболочке — только ради кода возврата.
if grep -q 'if ! ( resolve_agent_env "\$AGENT" >/dev/null ); then' orchestration/start-agent.sh; then
  ok "start-agent проверяет окружение, не втягивая его в себя"
else
  bad "start-agent резолвит секреты в собственное окружение"
fi

# 17d. Панель обязана СТАТЬ claude: без exec pane_pid укажет на обёртку, и мимо
# промахнутся детектор дрейфа версии и снятие агента.
if grep -qE '^exec "\$CLAUDE_BIN"' orchestration/session-exec.sh; then
  ok "обёртка панели делает exec в claude"
else
  bad "session-exec.sh не делает exec — pane_pid укажет на bash"
fi

# 17e. Пробуждение из глубокого сна (PR 7 плана тарифов labops-web-app,
# deploy/provision_queue.py: write_deep_sleep_marker): метка на диске
# отличает «усыплён» от «упал», и панель добавляет --continue, только когда
# метка была.
unit "deep-sleep-continue.sh: метка --continue берётся и потребляется — юнит-тест зелёный" "deep-sleep-continue.sh: юнит-тест провален (orchestration/lib/deep-sleep-continue.test.sh)" bash orchestration/lib/deep-sleep-continue.test.sh

if grep -q 'RESUME_ARGS\[@\]' orchestration/session-exec.sh; then
  ok "панель добавляет --continue после глубокого сна, не при обычном старте"
else
  bad "session-exec.sh не подключает deep-sleep-continue — --continue никогда не добавится"
fi

# 17f. Инструменты общей памяти должны быть В САМОЙ сессии. .mcp.json, который
# claude находит сам, лежит в CWD панели (каталог плагина) и содержит только
# канал; файл воркспейса с second_brain-* не находился никогда — у клиента
# 22.09.2026 агенты двое суток работали без recall и доски задач, а фоновые
# хуки ходили в мозг мимо сессии через curl и маскировали это.
if grep -q 'MCP_ARGS=(--mcp-config "\$AGENT_WORKSPACE/.mcp.json")' orchestration/session-exec.sh \
   && grep -qF '${MCP_ARGS[@]+"${MCP_ARGS[@]}"}' orchestration/session-exec.sh \
   && ! grep -qE '^[[:space:]]*--strict-mcp-config' orchestration/session-exec.sh; then
  ok "панель подключает .mcp.json воркспейса, не вытесняя канал"
else
  bad "session-exec.sh не передаёт --mcp-config — в сессии не будет second_brain"
fi

echo "── 18. Предполётная проверка доступности хостов ──"

# 18a. Классификация ответа хоста (403 ≠ нет связи) — на подставном curl.
unit "preflight: разбор кодов ответа — юнит-тест зелёный" "preflight: юнит-тест провален (orchestration/lib/preflight.test.sh)" bash orchestration/lib/preflight.test.sh

# 18b. Поведение самого install.sh: реальный запуск с закрытым хостом должен
# останавливать установку на шаге 0, до пакетов и создания пользователя.
unit "install.sh останавливается на закрытом хосте — юнит-тест зелёный" "preflight в install.sh: юнит-тест провален (install-preflight.test.sh)" bash install-preflight.test.sh

# Голос ставит сам install.sh: сервис, веса, токен агентам; повтор не меняет токен
# (lib/voice-install.sh). Раньше new-agent.sh спрашивал токен, которого у клиента не было.
unit "install.sh ставит сервис голоса и раздаёт токен, повтор его не меняет — юнит-тест зелёный" \
     "voice-install: юнит-тест провален (orchestration/lib/voice-install.test.sh)" \
     bash orchestration/lib/voice-install.test.sh

# Прокси для Donut Browser (Squid): конфиг только с паролем, случайный пароль мимо argv и
# вывода, повтор не меняет пароль, чужой конфиг сохраняется (lib/proxy-install.sh).
unit "install.sh ставит Squid для Donut Browser, пароль не светится, повтор его не меняет — юнит-тест зелёный" \
     "proxy-install: юнит-тест провален (orchestration/lib/proxy-install.test.sh)" \
     bash orchestration/lib/proxy-install.test.sh
# Tesseract для media-masker ставится, пока у install.sh есть root: шаг 5b идёт от пользователя
# агентов без apt, и раньше фото/PDF молча вырезались из запросов (lib/ocr-install.sh).
unit "install.sh ставит Tesseract (rus+eng), повтор apt не трогает — юнит-тест зелёный" \
     "ocr-install: юнит-тест провален (orchestration/lib/ocr-install.test.sh)" \
     bash orchestration/lib/ocr-install.test.sh
# Шаг OCR должен идти до перехода на пользователя агентов — после него apt недоступен.
_ocr_line="$(grep -n '^    run_ocr_step$' install.sh | head -n1 | cut -d: -f1)"
_exec_line="$(grep -n 'exec sudo -u "\$AGENT_OS_USER"' install.sh | head -n1 | cut -d: -f1)"
if [ -n "$_ocr_line" ] && [ -n "$_exec_line" ] && [ "$_ocr_line" -lt "$_exec_line" ]; then
  ok "Tesseract ставится до перехода на пользователя агентов (строка $_ocr_line < $_exec_line)"
else
  bad "run_ocr_step не вызывается на этапе root до exec sudo -u — apt там уже недоступен"
fi
# Программы скиллов ставятся, пока есть root (lib/skill-tools-install.sh): агент сам их не
# доставит — sudo у него нет, pip в системный Python запрещён (PEP 668).
unit "install.sh ставит программы и библиотеки скиллов, agent-browser по sha256 — юнит-тест зелёный" \
     "skill-tools-install: юнит-тест провален (orchestration/lib/skill-tools-install.test.sh)" \
     bash orchestration/lib/skill-tools-install.test.sh
_st_line="$(grep -n '^    run_skill_tools_step "\$AGENT_OS_USER"' install.sh | head -n1 | cut -d: -f1)"
if [ -n "$_st_line" ] && [ -n "$_exec_line" ] && [ "$_st_line" -lt "$_exec_line" ]; then
  ok "программы скиллов ставятся до перехода на пользователя агентов (строка $_st_line < $_exec_line)"
else
  bad "run_skill_tools_step не вызывается на этапе root до exec sudo -u — apt там уже недоступен"
fi
# Неизвестный аргумент (опечатка, флаг удалённого режима --openai-adapter) обязан остановить
# install.sh до любых действий, а не уйти в полную установку.
_unk_rc=0
_unk_out="$(bash install.sh --no-such-flag </dev/null 2>&1)" || _unk_rc=$?
if [ "$_unk_rc" -ne 0 ] && printf '%s' "$_unk_out" | grep -q 'неизвестный аргумент'; then
  ok "install.sh отвергает неизвестный аргумент до начала установки"
else
  bad "install.sh принял неизвестный аргумент (rc=$_unk_rc) — ушёл бы в полную установку"
fi

# Тест гоняет НАСТОЯЩИЙ install.sh, поэтому обязан быть глух к флагам в шелле
# оператора: с PREFLIGHT_DONE=1 в окружении он винил установщик в том, чего тот
# не делал.
if grep -q 'env -u PREFLIGHT_DONE' install-preflight.test.sh; then
  ok "тест preflight не наследует флаги установщика из окружения оператора"
else
  bad "install-preflight.test.sh наследует PREFLIGHT_DONE — даст ложный провал"
fi

# 18c. Регрессия 08.09.2026: `curl -fsSL … | bash` под set -e + pipefail обрывал
# установку молча — curl отдавал 22, конвейер падал, и die с объяснением уже не
# выполнялся. Оператор видел только «curl: (22)» и внезапный конец.
# Комментарии исключаем: объяснение, ПОЧЕМУ конвейера тут быть не должно, само
# содержит его пример — ровно та же ловушка, что в проверках 14b и 16a.
if grep -vE '^[[:space:]]*#' install.sh | grep -qE 'curl [^|]*\| *bash'; then
  bad "установка Claude Code снова идёт конвейером — ошибка проглотится молча"
else
  ok "claude ставится без конвейера curl|bash — код ошибки не теряется"
fi

# 18c-bis. bun ставит САМ архитектурный установщик. Раньше его ставил только
# tg-plugin/install.sh, а тот вызывается лишь при INSTALL_TG_LOCAL=1: если вызов
# не состоялся или упал, установка писала warn и шла дальше — агент получался
# «зелёным», но немым, потому что канал без bun не стартует (12.09.2026, у
# клиента bun не оказалось вовсе). Ставить надо ПОД пользователем агента:
# сессия ищет bun в "$HOME/.bun/bin" (orchestration/start-agent.sh), и bun,
# поставленный root, ей не виден.
if grep -q 'fetch_and_run "https://bun.sh/install"' install.sh; then
  ok "install.sh ставит bun сам — канал не зависит от того, дошло ли до tg-plugin"
else
  bad "bun ставится только в tg-plugin/install.sh — при сбое его вызова агент останется немым"
fi
# Функция скачивания нужна обоим установкам, поэтому объявлена на верхнем
# уровне: внутри ветки «claude не найден» её не существовало на машине, где
# claude уже стоял, и установка bun падала бы на command not found.
fr_def="$(grep -n '^fetch_and_run() {' install.sh | head -1 | cut -d: -f1)"
fr_use="$(grep -n 'fetch_and_run "' install.sh | head -1 | cut -d: -f1)"
if [ -n "$fr_def" ] && [ -n "$fr_use" ] && [ "$fr_def" -lt "$fr_use" ]; then
  ok "загрузчик установочных скриптов объявлен до вызовов (строка $fr_def < $fr_use)"
else
  bad "fetch_and_run объявлен после вызова или вложен в ветку (def=$fr_def use=$fr_use)"
fi

# 18c-ter. Сбой установки канала обязан быть ВИДЕН. Раньше вызов
# tg-plugin/install.sh прикрывался мягким «может быть недоступен», его вывод
# исчезал, и оператор узнавал о беде только по «bun не найден» у готового
# агента — без единого намёка, что именно упало (12.09.2026, у клиента).
if grep -q 'tail -n 20 "$TG_LOG"' install.sh; then
  ok "при сбое установки канала показывается её вывод, а не только факт сбоя"
else
  bad "сбой установки tg-plugin снова немой — причину придётся искать вручную"
fi

# 18c-quater. Канал обязан ставиться и при ПРЯМОМ запуске этого установщика
# (bash agent-architecture/install.sh), а не только через корневой install.sh
# монорепо: INSTALL_TG_LOCAL тогда не выставлен, и прежний код лишь писал
# «ещё не установлен» — агент поднимался немым, а оператор видел причину лишь
# на сборке копии роя, как «нет node_modules» (09.10.2026, у клиента).
if grep -q 'INSTALL_TG_LOCAL=1' install.sh \
   && grep -qF '[ "$TG" = "$TG_SIBLING" ]' install.sh; then
  ok "канал ставится и при прямом запуске install.sh архитектуры"
else
  bad "без INSTALL_TG_LOCAL канал снова пропускается молча"
fi
# Бит исполнения теряется в zip/tarball с GitHub, поэтому проверяем -f и зовём
# через bash: прежние -x и ./install.sh уводили установку в warn на ровном месте.
if grep -qF '[ -x "$TG/install.sh" ]' install.sh \
   || grep -qF 'LABOPS_AGENT_FLOW=1 ./install.sh' install.sh; then
  bad "установка канала снова зависит от бита исполнения tg-plugin/install.sh"
else
  ok "установщик канала зовётся через bash — бит исполнения не нужен"
fi

# 18c-quinquies. Зависимости плагина перед копией роя ставятся с ВИДИМЫМ выводом.
# Раньше здесь было `bun install --silent … || true`: при сбое модулей не
# появлялось, и хелпер копии отказывал сообщением «нет tg-plugin/plugin/
# node_modules» — без причины, по которой их нет.
if grep -qF 'bun install --silent ) || true' install.sh; then
  bad "сбой bun install перед копией роя снова проглатывается"
elif grep -q 'tail -n 15 "$BUN_LOG"' install.sh; then
  ok "сбой установки зависимостей плагина показывает свой вывод"
else
  bad "не видно, что вывод bun install сохраняется и показывается"
fi
# bun 1.4 пишет bun.lock после node_modules, а хелпер копии сравнивает их mtime: без отметки
# после успешного bun install копия роя не собиралась ни на одной новой установке.
if grep -q '^        touch "\$TG/plugin/node_modules"$' install.sh \
   && grep -q '^touch "\$PLUGIN_DIR/node_modules"$' ../tg-plugin/install.sh; then
  ok "после bun install модули отмечены свежее bun.lock — хелпер копии их принимает"
else
  bad "после bun install node_modules не отмечен — bun.lock новее, копия роя не соберётся"
fi
# Тот же разбор у new-agent.sh: он ставит зависимости для уже готового дерева.
if grep -qF 'install --silent )' skills/create-agent/new-agent.sh; then
  bad "new-agent.sh снова ставит зависимости плагина молча"
else
  ok "new-agent.sh показывает причину, если зависимости плагина не встали"
fi

TG_INSTALL_PRE="../tg-plugin/install.sh"
# 18c-sexies. Битая ссылка node_modules (дерево скопировали с другой машины или
# из воркспейса агента, где node_modules — симлинк в общий checkout) роняет
# bun install с `ENOENT: could not open the "node_modules" directory`, и сам bun
# её не убирает: повторные запуски установки бесполезны, пока ссылку не снять
# руками (09.10.2026, у клиента ссылка вела в /home/labops чужой машины).
if grep -q 'clear_foreign_modules' orchestration/lib/plugin.sh \
   && grep -q 'clear_foreign_modules' install.sh \
   && grep -q 'clear_foreign_modules' skills/create-agent/new-agent.sh; then
  ok "битая ссылка node_modules снимается до установки зависимостей"
else
  bad "нет чистки битой ссылки node_modules — bun install снова встанет насмерть"
fi
if grep -qF '[ -L "$SOURCE/$PLUGIN_MODULES" ]' orchestration/labops-runtime-deploy.sh; then
  ok "копия роя не собирается со ссылкой вместо node_modules"
else
  bad "ссылка node_modules уедет в /opt — рой станет зависеть от \$HOME пользователя"
fi
if [ -f "$TG_INSTALL_PRE" ] && grep -q 'битая ссылка' "$TG_INSTALL_PRE"; then
  ok "tg-plugin сам снимает битую ссылку node_modules (ставится и отдельно)"
elif [ -f "$TG_INSTALL_PRE" ]; then
  bad "tg-plugin/install.sh не чинит битую ссылку node_modules"
fi

# И тот же запрет конвейера, что для claude, — но у соседа: bun там ставился
# через `curl … | bash`, а под set -e + pipefail это роняет скрипт молча.
TG_INSTALL="$TG_INSTALL_PRE"
if [ -f "$TG_INSTALL" ]; then
  if grep -vE '^[[:space:]]*#' "$TG_INSTALL" | grep -qE 'curl [^|]*\| *bash'; then
    bad "tg-plugin ставит bun конвейером curl|bash — ошибка снова проглотится молча"
  else
    ok "tg-plugin ставит bun без конвейера curl|bash"
  fi
else
  printf "${Y}⚠${N} ../tg-plugin не найден — проверка установщика канала пропущена\n"
fi

# 18d. claude.ai — только редирект; дистрибутив лежит на downloads.claude.ai за
# другой инфраструктурой. Обход должен остаться, иначе 403 на фронте снова
# заблокирует установку целиком.
if grep -q 'downloads.claude.ai/claude-code-releases/bootstrap.sh' install.sh; then
  ok "при недоступном claude.ai есть прямой обход на downloads.claude.ai"
else
  bad "нет обхода мимо claude.ai — 403 на фронте снова остановит установку"
fi

echo "── 19. Контекст агента без нашего бренда ──"

# 19a. Регрессия 08.09.2026: описания скиллов грузятся в системный промпт агента
# при каждой сессии, и в них стояло «an labops agent». У клиента на свежей
# установке агент называл себя нашим продуктом. Технические идентификаторы
# (labops-channel, имена репозиториев в путях) под запрет НЕ попадают — их
# переименование ломает канал и ссылки.
brand=""
for f in skills/*/SKILL.md; do
  [ -f "$f" ] || continue
  # Именно frontmatter между «---»: description бывает многострочным, а тело
  # файла проверять нельзя — там законные пути к репозиториям.
  if awk 'NR==1 && /^---/ {f=1; next} f && /^---/ {exit} f' "$f" \
     | grep -i 'labops' | grep -qv 'labops-channel'; then
    brand="$brand $f"
  fi
done
if [ -z "$brand" ]; then
  ok "в описаниях скиллов нет упоминаний продукта"
else
  bad "бренд просочился в системный промпт агента через описание скилла:$brand"
fi

# 19b. Регрессия 21.12.2026: перенос длинной строки description сломал YAML заголовка навыка
# (строки продолжения без отступа). Загрузчик навыков разбирает заголовок как YAML: навык
# с битым заголовком агент может не увидеть вовсе. Без PyYAML - проверка отступов.
# meeting-summarizer: «output: protocol» в description - строгий YAML его не принимает (было до
# 21.12, не исправлено: отдельное решение владельца); пока предупреждение, а не провал.
FM_KNOWN_BAD=" skills/meeting-summarizer/SKILL.md "
fm_bad=""
fm_known=""
for f in skills/*/SKILL.md; do
  [ -f "$f" ] || continue
  if ! python3 - "$f" <<'PY'
import sys
text = open(sys.argv[1], encoding="utf-8").read()
if not text.startswith("---\n"):
    sys.exit(1)
head = text.split("---\n", 2)[1]
try:
    import yaml
except ImportError:
    lines = head.splitlines()
    sys.exit(0 if all(l.startswith((" ", "\t")) or ":" in l.split(" ", 1)[0] or not l
                      for l in lines) else 1)
try:
    data = yaml.safe_load(head)
except yaml.YAMLError:
    sys.exit(1)
ok = isinstance(data, dict) and all(isinstance(data.get(k), str) and data[k]
                                    for k in ("name", "description"))
sys.exit(0 if ok else 1)
PY
  then
    case "$FM_KNOWN_BAD" in
      *" $f "*) fm_known="$fm_known $f" ;;
      *) fm_bad="$fm_bad $f" ;;
    esac
  fi
done
if [ -n "$fm_known" ]; then
  printf "  предупреждение: заголовок не строгий YAML (известно):%s\n" "$fm_known"
fi
if [ -z "$fm_bad" ]; then
  ok "заголовки скиллов (frontmatter) разбираются: name и description на месте"
else
  bad "заголовок скилла не разбирается как YAML:$fm_bad"
fi

echo "── 20. Шаблоны не обещают агенту несуществующих скиллов ──"

# 20a. Регрессия 09.09.2026: в глобальном CLAUDE.md, в rules.md и в TOOLS.md
# агента как ОБЯЗАТЕЛЬНЫЕ значились скиллы набора superpowers. Установщик его
# никогда не ставил, в маркетплейсе его нет. Агент читал жёсткое предписание,
# которое не мог исполнить: либо тратил ход на неудачный вызов, либо молча
# игнорировал правило — а вместе с ним обесценивал и соседние правила из того
# же блока «mandatory». Из 10 «базовых скиллов» в TOOLS.md существовали два.
#
# Гейт: каждое имя, названное скиллом в шаблонах, обязано быть каталогом в skills/.
named="$(
  # таблица скиллов в TOOLS.md — жирным в строках таблицы
  grep -hE '^\|' agent-template/templates/tools.md.template 2>/dev/null \
    | grep -oE '\*\*[a-z][a-z0-9_-]*\*\*' | tr -d '*'
  # таблицы скиллов в документации — в обратных кавычках, только строки таблиц внутри
  # разделов о скиллах. Шаблоны гейт держал, а README и AGENT-LAWS нет: там жили
  # twitter, perplexity-research, gws и ещё полдюжины скиллов, которых в комплекте
  # не было никогда. Флаг, а не sed-диапазон: соседний заголовок тоже может
  # начинаться с той же буквы, и диапазон уезжает в чужой раздел.
  # Имя берётся только из колонки, чей заголовок — «Skill»/«скилл»: в описаниях стоят
  # команды в обратных кавычках (`agent-tidy`, `egress-web`), и гейт, бравший любое `слово`
  # строки, принимал их за скиллы — с 30.11 self-test падал на каждой новой установке.
  # Колонка ищется по заголовку (строка перед разделителем |---|), а не «первая»: в
  # AGENT-LAWS скилл во второй колонке. Колонка живёт до конца раздела — строки таблицы
  # после пустой строки тоже проверяются. Литералы вместо [Сс]: mawk (awk по умолчанию в
  # Ubuntu) сравнивает байты, а не буквы.
  awk 'function flush() { if (prev != "" && col) { split(prev, c, "|"); print c[col] }; prev = "" }
       FNR == 1 { flush(); f = 0; col = 0 }
       /^## (Skills in this bundle|Bundled skills|Скиллы в комплекте|Скиллы)$/ {
         flush(); f = 1; col = 0; next }
       /^## / { flush(); f = 0; col = 0; next }
       f && /^\|[ :|-]*$/ {
         n = split(prev, c, "|"); col = 0; prev = ""
         for (i = 1; i <= n; i++) if (c[i] ~ /Skill|skill|Скилл|скилл/) { col = i; break }
         next }
       f && /^\|/ { flush(); prev = $0; next }
       { flush() }
       END { flush() }' \
      skills/README.md README.md README.ru.md agent-template/docs/AGENT-LAWS.md 2>/dev/null \
    | grep -oE '`[a-z][a-z0-9_-]*`' | tr -d '`'
)"
if [ -z "$named" ]; then
  bad "не удалось извлечь имена скиллов из шаблонов — гейт проходит вхолостую"
else
  ghost=""
  for sk in $(printf '%s\n' "$named" | sort -u); do
    [ -d "skills/$sk" ] || ghost="$ghost $sk"
  done
  if [ -z "$ghost" ]; then
    ok "все скиллы из шаблонов существуют ($(printf '%s\n' "$named" | sort -u | wc -l) шт.)"
  else
    bad "шаблон обещает агенту скиллы, которых нет в skills/:$ghost"
  fi
fi

# 20b. Отдельно — ссылка на внешний плагин вида «набор:скилл». Такая форма
# требует установленного плагина, а установщик плагины не ставит вовсе.
if grep -rlE '[a-z][a-z0-9_-]*:[a-z][a-z0-9-]+' agent-template/templates/*.template 2>/dev/null \
   | xargs -r grep -hoE '\b(superpowers|obra)[:][a-z-]+' 2>/dev/null | grep -q .; then
  bad "шаблоны снова ссылаются на скиллы внешнего плагина, который не устанавливается"
else
  ok "нет ссылок на скиллы неустановленных плагинов"
fi

echo "── 21. Шаблоны: одно правило — одно место ──"
# Общие правила агентов живут только в глобальном ~/.claude/CLAUDE.md, поэтому
# install.sh не вправе молча пропустить его, если у пользователя уже есть свой.
unit "общие правила агентов не теряются при своём ~/.claude/CLAUDE.md" "install.sh теряет общие правила агентов (agent-template/install-global-rules.test.sh)" bash agent-template/install-global-rules.test.sh
unit "идентичность нового агента: имя от оператора, роль из интервью, без роли — «не задана»" "идентичность нового агента рендерится неверно (agent-template/identity-role.test.sh)" bash agent-template/identity-role.test.sh

# Дословные повторы между шаблонами. Одни и те же правила лежали в двух-трёх файлах
# сразу — 9 принципов в глобальном и агентском CLAUDE.md, git и безопасность в
# глобальном и rules.md, зоны в CLAUDE.md и rules.md — и копии уже разошлись:
# зелёная зона одного файла разрешала деплой, красная зона другого его запрещала.
# Гейт ловит только дословный повтор строки; перефразированный дубль он не увидит.
dups="$(
  for f in agent-template/templates/*.md.template; do
    sed -E 's/^[[:space:]]*([-*|]|[0-9]+\.)[[:space:]]*//; s/[*`_|]//g; s/[[:space:]]+/ /g; s/^ //; s/ $//' "$f" \
      | tr '[:upper:]' '[:lower:]' \
      | awk -v f="$(basename "$f" .template)" 'length($0) >= 25 && $0 !~ /^[- ]+$/ { print f "\t" $0 }'
  done | awk -F'\t' '{ n[$2]++; w[$2] = w[$2] " " $1 } END { for (k in n) if (n[k] > 1) print w[k] " :: " k }'
)"
if [ -z "$dups" ]; then
  ok "в шаблонах нет дословно повторённых правил"
else
  bad "одно и то же правило лежит в нескольких шаблонах:"
  printf '%s\n' "$dups" | sed -n '1,5s/^/      /p'
fi

# Раскладка правил по файлам — та же, что в курсе «Своя ИИ-команда» (занятия 6–7):
# язык оператора только в USER.md, зоны — в личном CLAUDE.md, rules.md копит правила,
# заработанные на ошибках. Разойдётся шаблон с уроком — клиент по курсу будет искать
# правило не в том файле, где оно лежит.
T=agent-template/templates
if grep -q '{{LANGUAGE}}' "$T/USER.md.template" \
   && ! grep -q '{{LANGUAGE}}' "$T/global-CLAUDE.md.template" "$T/CLAUDE.md.template" "$T/rules.md.template" \
   && grep -q '^\*\*Green zone' "$T/CLAUDE.md.template" \
   && grep -q '^\*\*Red zone' "$T/CLAUDE.md.template" \
   && ! grep -qiE 'green zone|red zone' "$T/rules.md.template"; then
  ok "раскладка правил совпадает с курсом: язык — USER.md, зоны — CLAUDE.md"
else
  bad "шаблоны разошлись с курсом: язык должен жить в USER.md, зоны — в личном CLAUDE.md"
fi

# Файлы памяти — только те, что кто-то ведёт и читает. LEARNINGS.md и MEMORY.md за два
# месяца не тронул ни один живой агент, working-set.md собирался на каждом старте, но
# в контекст не попадал, а handoff.md импортировался пустой шапкой: его не писал никто.
# Вернётся ссылка на них — агенту снова пообещают файл, которого
# никто не ведёт. Комментарии в скриптах не считаем: там объясняется, почему их убрали.
mem_refs="$(
  { grep -nE 'LEARNINGS\.md|core/MEMORY\.md|working-set|handoff\.md' "$T"/* skills/*/SKILL.md 2>/dev/null
    grep -nE 'LEARNINGS\.md|core/MEMORY\.md|working-set|handoff\.md' agent-template/install.sh \
        agent-template/hooks/*.sh agent-template/scripts/*.sh 2>/dev/null \
      | grep -vE '^[^:]+:[0-9]+:[[:space:]]*#'
  } || true
)"
if [ -z "$mem_refs" ]; then
  ok "шаблоны и скрипты не ссылаются на убранные LEARNINGS.md / MEMORY.md / working-set / handoff.md"
else
  bad "вернулась ссылка на убранный файл памяти:"
  printf '%s\n' "$mem_refs" | sed -n '1,5s/^/      /p'
fi

# Скрипты оркестрации, которые удалили 2026-09-16: все были завязаны на /home/agent,
# ни один не запускался, а README описывал их как работающие (ночной цикл, демоны
# реакций, рассылка аудита vault). Упоминание в документации — снова обещание того,
# чего нет.
dead_refs="$(grep -rnE 'night-learnings|reaction-daemon|set-message-reaction|handle-incoming-messages|agent-boot-sequence|reflect-error-pattern|vault-audit|heartbeat-all|second_brain-heartbeat' \
    README.md README.ru.md agent-template skills orchestration 2>/dev/null \
  | grep -vE '^[^:]+:[0-9]+:[[:space:]]*#' || true)"
if [ -z "$dead_refs" ]; then
  ok "документация не ссылается на удалённые скрипты оркестрации"
else
  bad "вернулась ссылка на удалённый скрипт оркестрации:"
  printf '%s\n' "$dead_refs" | sed -n '1,5s/^/      /p'
fi

# preferences.md импортирован в CLAUDE.md — значит, установщик обязан его создать,
# иначе у свежего агента импорт указывает в пустоту.
if grep -q '^@core/passive/preferences.md' "$T/CLAUDE.md.template" \
   && grep -q 'preferences.md.template' agent-template/install.sh; then
  ok "preferences.md в контексте агента и создаётся при установке"
else
  bad "preferences.md: импорт в CLAUDE.md и создание в install.sh должны идти парой"
fi

# Уборка стареет выводы, но не пожелания владельца — почему, см. шапку decay-sweep.sh.
unit "decay-sweep: стареют выводы, preferences.md не трогается" "decay-sweep: юнит-тест провален (agent-template/scripts/decay-sweep.test.sh)" bash agent-template/scripts/decay-sweep.test.sh

echo "── 22. Цели tmux только точные ──"
# Без «=» tmux ищет сессию по НАЧАЛУ имени, если точной нет. 10.09.2026 watchdog
# labops-app принял сессию labops-app-124546645 за свою и не поднял агента, а
# stop-agent.sh снял бы чужую сессию. А «=имя:» — ТЕКУЩЕЕ окно: откройся в
# сессии агента второе окно, клавиши ушли бы в него. Сессия — «=имя», панель —
# «=имя:^.{top-left}».
# Прежний grep узнавал одну форму записи и молчал на остальных (без кавычек,
# -t"$S", tmux -L, "$TMUX_BIN", перенос строки, -pJt, Python, TypeScript).
# scripts/check_tmux_targets.py разбирает вызов целиком — bash, Python и
# TypeScript, здесь и в ../tg-plugin. Тесты не проверяются: они нарочно пишут
# неточные формы и работают в своём tmux-сервере (секция 9b3).
unit "страж целей tmux ловит все неточные формы и пропускает точные — юнит-тест зелёный" "страж целей tmux: юнит-тест провален (scripts/check_tmux_targets.test.py)" python3 scripts/check_tmux_targets.test.py
if tmux_report="$(python3 scripts/check_tmux_targets.py 2>&1)"; then
  ok "tmux: все цели точные (=имя / =имя:^.{top-left})"
else
  bad "tmux: неточная цель промахнётся в чужую сессию или в чужое окно:"
  printf '%s\n' "$tmux_report" | tail -n "$UNIT_TAIL" | sed 's/^/      /'
fi

echo "── 23. Установка работает и с sudo, и с sudo-rs (Ubuntu 26.04) ──"
# 12.09.2026, чистая Ubuntu 26.04: sudo-rs отверг sudoers со звёздочками в
# аргументах команд, автостарт не включился, и агент после зелёной установки
# ни разу не поднялся; заодно sudo -E был проигнорирован, и флаги установщика не
# дошли до прогона под агент-пользователем.
unit "sudo-compat: правила без звёздочек, окружение переживает передачу — юнит-тест зелёный" \
     "sudo-compat: юнит-тест провален (orchestration/lib/sudo-compat.test.sh)" \
     bash orchestration/lib/sudo-compat.test.sh
unit "labops-agent-unit: юнит из шаблона, опасные аргументы отвергаются — юнит-тест зелёный" \
     "labops-agent-unit: юнит-тест провален (orchestration/labops-agent-unit.test.sh)" \
     bash orchestration/labops-agent-unit.test.sh

# 23a. sudo -E не должен вернуться ни в один скрипт: sudo-rs его молча игнорирует.
if grep -rnE 'sudo +(-[a-zA-Z]*E|--preserve-env( |$))' --include='*.sh' --exclude=test.sh \
     --exclude='*.test.sh' . ../install.sh 2>/dev/null | grep -v '^\S*:[0-9]*: *#' | grep -q .; then
  bad "sudo -E в скриптах установки — sudo-rs (Ubuntu 26.04) его игнорирует"
else
  ok "окружение под агент-пользователя передаётся без sudo -E"
fi

# 23b. install.sh выдаёт права через sudoers_agent_rules, а не своим текстом
# со звёздочками; хелпер и шаблон ставятся root-копиями.
if grep -q 'sudoers_agent_rules "$AGENT_OS_USER"' install.sh \
   && ! grep -qE 'NOPASSWD:.*\*' install.sh \
   && grep -q 'install -m 755 "$UNIT_HELPER_SRC" "$LABOPS_UNIT_HELPER"' install.sh \
   && grep -q 'install -m 644 "$UNIT_TMPL_SRC" "$LABOPS_UNIT_TEMPLATE_ROOT"' install.sh; then
  ok "install.sh: sudoers на один хелпер, хелпер и шаблон — root-копии"
else
  bad "install.sh: sudoers не через sudoers_agent_rules или хелпер не ставится root-копией"
fi

# 23c. new-agent.sh сначала зовёт хелпер, а при отказе — прежние три команды:
# хосты 22.04/24.04 со sudoers от старого install.sh должны включать автостарт как раньше.
if grep -q 'sudo -n "$LABOPS_UNIT_HELPER" "$AGENT_ID" "$ORCH_DIR" "$LAB_DIR"' skills/create-agent/new-agent.sh \
   && grep -q 'sudo -n cp "$UNIT" "/etc/systemd/system/claude-agent-$AGENT_ID.service"' skills/create-agent/new-agent.sh; then
  ok "new-agent.sh: автостарт через хелпер с запасным путём для старых sudoers"
else
  bad "new-agent.sh: нет вызова хелпера или пропал запасной путь для хостов со старым sudoers"
fi

# 23d. Установка от обычного пользователя (как в README) тоже выдаёт право на
# автостарт: раньше оно выдавалось только при запуске от root, и у клиента
# 16.09.2026 юнит не встал, а агент молчал.
if grep -q 'grant_agent_autostart "$(id -un)"' install.sh \
   && grep -q 'grant_agent_autostart "$AGENT_OS_USER"' install.sh \
   && grep -q 'export LABOPS_AUTOSTART_GRANTED=1' install.sh; then
  ok "install.sh: право на автостарт выдаётся и при установке без root"
else
  bad "install.sh: право на автостарт выдаётся только при запуске от root"
fi

# 23d2. Пользователю агентов — linger (user-менеджер systemd): без него pii-setup.sh host
# падал на «Failed to connect to bus», и установка на Codex останавливалась на шаге 5b.
_gaa="$(sed -n '/^grant_agent_autostart() {/,/^}/p' install.sh)"
if printf '%s' "$_gaa" | grep -q '^  enable_agent_linger "\$AGENT_OS_USER"$' \
   && grep -q '\$SUDO loginctl enable-linger "\$user"' install.sh \
   && sed -n '/^cmd_host() {/,/^}/p' orchestration/pii-setup.sh | grep -q '^  require_user_manager$' \
   && sed -n '/^cmd_agent() {/,/^}/p' orchestration/pii-setup.sh | grep -q '^  require_user_manager$'; then
  ok "linger пользователю агентов, pii-setup проверяет user-менеджер до установки юнитов"
else
  bad "нет linger для пользователя агентов или pii-setup ставит юниты без user-менеджера"
fi

# 23e. Без юнита агент всё равно запускается, а установка не зовёт писать ему,
# если что-то не включилось.
if grep -q 'bash "$ORCH_DIR/start-agent.sh" "$AGENT_ID"' skills/create-agent/new-agent.sh \
   && grep -q 'NEW_AGENT_STATUS_FILE' skills/create-agent/new-agent.sh \
   && grep -q '\[ "$NEW_AGENT_STATUS" = "ok" \]' install.sh; then
  ok "без юнита сессия запускается, итог установки зависит от статуса агента"
else
  bad "без юнита сессия не запускается или install.sh обещает рабочего агента вслепую"
fi

echo "── 24. Единый вид вывода установки ──"
# 13.09.2026, отзыв с чистого сервера: на плановой доустановке пакетов установка
# сыпала жёлтыми ⚠ («unzip не найден — устанавливаю»), значки и цвета у
# install.sh, new-agent.sh, agent-template и tg-plugin различались, а вопрос о
# пользователе был единственным «[Y/n]» среди «[?] …».
unit "ui.sh: значки и вопрос да/нет — юнит-тест зелёный" \
     "ui.sh: юнит-тест провален (orchestration/lib/ui.test.sh)" \
     bash orchestration/lib/ui.test.sh

# 24a. tg-plugin ставится и отдельно, поэтому держит копию блока — она не должна разойтись.
UI_BLOCK="$(sed -n '/^# ui:begin/,/^# ui:end/p' orchestration/lib/ui.sh)"
ui_drift=""
for f in ../tg-plugin/install.sh ../tg-plugin/uninstall.sh; do
  [ -f "$f" ] || continue
  [ "$(sed -n '/^# ui:begin/,/^# ui:end/p' "$f")" = "$UI_BLOCK" ] || ui_drift+=" $f"
done
if [ -n "$UI_BLOCK" ] && [ -z "$ui_drift" ]; then
  ok "tg-plugin: вид вывода совпадает с orchestration/lib/ui.sh"
else
  bad "копия ui-блока разошлась с orchestration/lib/ui.sh:$ui_drift"
fi

# 24b. В установщиках нет своих цветов, ✅, «[Y/n]» и ⚠ на плановой доустановке.
UI_FILES="install.sh skills/create-agent/new-agent.sh agent-template/install.sh
  orchestration/lib/model-choice.sh ../install.sh ../tg-plugin/install.sh ../tg-plugin/uninstall.sh"
# shellcheck disable=SC2086
ui_bad="$(grep -nHE "^[A-Z]+='\\033|✅|\[Y/n\]|\[y/N\]|\(y/n\)|read -r?p |warn \"[^\"]*(не найден|нет[^\"]*) — (устанавливаю|ставлю|выполняю)" \
  $UI_FILES 2>/dev/null | grep -vE '^[^:]+:[0-9]+: *#' || true)"
if [ -z "$ui_bad" ]; then
  ok "установщики пишут через общие say/ok/warn/step/note и ask_yn"
else
  bad "в установщиках остался свой вид вывода:"
  printf '%s\n' "$ui_bad" | sed 's/^/      /'
fi

echo "── 25. Статус агента виден в Telegram ──"

# 25a. Регрессия 16.09.2026: у клиента после install.sh developer не показывал
# «Печатает…». Плагин прячет этот бабл (suppress_typing_bubble=true) и ждёт,
# что карточку прогресса нарисуют хуки Claude Code в /hooks/agent, а их в
# агентском флоу никто не ставит — в чате не оставалось ничего. config.json,
# который пишет new-agent.sh, обязан гасить подавление в обеих ветках: и когда
# файла ещё нет, и когда он уже есть.
NA="skills/create-agent/new-agent.sh"
if grep -q '"status": {"suppress_typing_bubble": false}' "$NA" \
   && grep -q 'suppress_typing_bubble //= false' "$NA"; then
  ok "new-agent.sh включает агенту статус «Печатает…» в config.json"
else
  bad "new-agent.sh не включает status.suppress_typing_bubble=false — свежий агент молчит в Telegram"
fi

# 25b. Установщик плагина раньше обещал, что хуки «ставит agent-template при
# создании агента». В его settings.json только heartbeat и память — обещание
# было ложным и прятало причину пропавшего статуса.
if grep -q 'их ставит agent-template при создании агента' ../tg-plugin/install.sh; then
  bad "tg-plugin/install.sh снова обещает хуки от agent-template — их там нет"
else
  ok "tg-plugin/install.sh не выдаёт ненастроенные хуки за настроенные"
fi

# 25c. Поведение самого плагина (что бабл действительно уходит) закреплено
# юнит-тестом на стороне tg-plugin — он обязан существовать.
if [ -f ../tg-plugin/plugin/tests/status/typing-visibility.test.ts ]; then
  ok "tg-plugin: юнит-тест видимости статуса на месте"
else
  bad "пропал tg-plugin/plugin/tests/status/typing-visibility.test.ts"
fi

echo "── 26. Скиллы агентов — копия, а не ссылка в репозиторий ──"
# 17.09.2026: skills/ агентов был симлинком на agent-architecture/skills —
# удалённый или перенесённый клон уносил скиллы у всех агентов разом.
unit "skills.sh: копия в shared/skills, перевод ссылок — юнит-тест зелёный" \
     "skills.sh: юнит-тест провален (orchestration/lib/skills.test.sh)" \
     bash orchestration/lib/skills.test.sh
unit "skills-external.sh: внешние скиллы по манифесту с SHA — юнит-тест зелёный" \
     "skills-external.sh: юнит-тест провален (orchestration/lib/skills-external.test.sh)" \
     bash orchestration/lib/skills-external.test.sh
unit "skill-creator-guard: вставка/срабатывание без claude/идемпотентность — юнит-тест зелёный" \
     "skill-creator-guard: юнит-тест провален (orchestration/lib/skill-creator-guard.test.sh)" \
     bash orchestration/lib/skill-creator-guard.test.sh
# Внешний скилл исполняется агентом без подтверждений, поэтому «плавающие» ссылки
# (ветка вместо коммита) в манифесте недопустимы.
if grep -vE '^[[:space:]]*(#|$)' skills/external-skills.manifest \
     | awk '{ if ($3 !~ /^[0-9a-f]{40}$/) bad=1 } END { exit bad }'; then
  ok "external-skills.manifest: каждый скилл закреплён 40-значным SHA коммита"
else
  bad "external-skills.manifest: есть строка без SHA коммита"
fi
if grep -q 'sync_shared_skills "\$SHARED_SKILLS_SRC" "\$LAB_DIR"' agent-template/install.sh \
   && ! grep -qE 'ln -s +"\$SHARED_SKILLS_SRC"' agent-template/install.sh \
   && ! grep -qE 'ln -s +"\$REPO_DIR/skills' install.sh; then
  ok "установщики ссылаются на общую копию скиллов, а не на репозиторий"
else
  bad "установщик снова ссылается на skills/ в репозитории"
fi

# Находки 4 и 5 ревью 2026-09-20: общая папка одна на всех агентов, а
# создание агента шло из источника, который выбрал поиск, — скиллы всего роя
# откатывались из устаревшего клона. И ссылку skills/, направленную
# оператором в свой каталог, сбрасывал каждый деплой копии роя.
if grep -q 'sync_shared_skills "\$REPO_DIR/skills" "\$LAB_DIR" 1' orchestration/sync-skills.sh \
   && grep -q 'SKILLS_KEEP_MARK=".labops-keep-skills"' orchestration/lib/skills.sh \
   && grep -q 'return 3' orchestration/lib/skills.sh; then
  ok "чужой источник не перезаписывает общие скиллы, метка оператора держится"
else
  bad "создание агента снова перезаписывает общие скиллы всему рою"
fi

echo "── 27. Агенты работают из копии роя в /opt, а не из checkout ──"
# 17.09.2026: watchdog, шаблон агента и плагин брались из checkout оператора —
# удалённый или переключённый на другую ветку клон ронял живых агентов.
# Под root этот тест запускать нельзя: хелпер намеренно игнорирует подмену
# путей через окружение (иначе вызывающий подсунул бы свой источник кода), и от
# root он пересобрал бы НАСТОЯЩУЮ копию в /opt из текущего HEAD, да ещё
# перелинковал скиллы живым агентам. А на хосте без /etc/labops/runtime.conf
# просто упал бы и остановил установку на self-test (ревью 2026-09-20).
if [ "$(id -u)" -eq 0 ]; then
  note "labops-runtime-deploy: юнит-тест пропущен под root (деплой задел бы живую копию)"
else
  unit "labops-runtime-deploy: копия из git HEAD, замена целиком — юнит-тест зелёный" \
       "labops-runtime-deploy: юнит-тест провален (orchestration/labops-runtime-deploy.test.sh)" \
       bash orchestration/labops-runtime-deploy.test.sh
fi
# Вызов write_runtime_conf без определения уже проходил гейт: 001ed48 удалил функцию,
# а проверка ниже искала только вызов, и установка падала на «command not found».
if grep -qE '^write_runtime_conf\(\) \{' install.sh \
   && grep -qE '^runtime_conf_source\(\) \{' install.sh; then
  ok "install.sh: write_runtime_conf и runtime_conf_source определены"
else
  bad "install.sh зовёт write_runtime_conf/runtime_conf_source, но не определяет их"
fi
if grep -q 'install -m 755 "\$RUNTIME_HELPER_SRC" "\$LABOPS_RUNTIME_HELPER"' install.sh \
   && grep -q 'write_runtime_conf "\$AGENT_OS_USER" "\$DEST_ROOT"' install.sh \
   && grep -q 'bash "\$RUNTIME_ARCH/skills/create-agent/new-agent.sh"' install.sh \
   && grep -q 'RUNTIME_ARCH_CAND="\$_RT_DIR/agent-architecture"' skills/create-agent/new-agent.sh; then
  ok "install.sh ставит хелпер копии и создаёт агента из копии роя"
else
  bad "install.sh/new-agent.sh не используют копию роя в /opt"
fi
# Находка 2: копия в /opt должна искаться РАНЬШЕ метки .labops-repo — иначе
# sync-skills.sh из клона переводил следующего агента обратно на клон.
if python3 - <<'PYCHK'
import re, sys
block = re.search(r"^for cand in(.*?)^done", open("skills/create-agent/new-agent.sh").read(),
                  re.S | re.M).group(1)
src = open("skills/create-agent/new-agent.sh").read()
# И копия учитывается только зарегистрированной: по тому же пути лежит
# клиентская копия labops-web-app, и она может быть старше.
gated = 'RUNTIME_ARCH_CAND="$_RT_DIR/agent-architecture"' in src and '_RT_CONF' in src
opt = block.index("$RUNTIME_ARCH_CAND")
mark = block.index(".labops-repo")
sys.exit(0 if opt < mark and gated else 1)
PYCHK
then
  ok "new-agent ищет копию роя раньше метки репозитория"
else
  bad "new-agent снова предпочитает метку .labops-repo копии в /opt"
fi

# Находка 3: копия собирается только с рабочей ветки (ключ BRANCH — у root).
if grep -q 'BRANCH_NOW" != "\$BRANCH_WANT' orchestration/labops-runtime-deploy.sh \
   && grep -q 'DEFAULT_BRANCH="main"' orchestration/labops-runtime-deploy.sh; then
  ok "деплой копии отказывает с чужой ветки"
else
  bad "деплой копии соберёт рой с любой ветки checkout"
fi

# Находка 6: устаревшие node_modules не уезжают в копию молча.
if grep -q 'bun.lock" "\$PLUGIN_DIR/bun.lockb' orchestration/labops-runtime-deploy.sh \
   && grep -q 'TG_DEPS_STALE' install.sh; then
  ok "деплой сверяет зависимости плагина с lock-файлом"
else
  bad "деплой копии не замечает устаревшие node_modules плагина"
fi

# Мелочь из ревью: подмена каталога без зазора, когда ядро умеет обмен.
if grep -q 'RENAME_EXCHANGE' orchestration/labops-runtime-deploy.sh \
   && grep -qF 'trap '"'"'rm -rf "$STAGE"; [ -e "$TARGET" ]' orchestration/labops-runtime-deploy.sh; then
  ok "копия подменяется обменом каталогов, с восстановлением на откате"
else
  bad "подмена копии оставляет зазор без каталога и без восстановления"
fi

# Источник копии задаёт только root: у хелпера нет аргумента пути.
if ! grep -qE 'LABOPS_RUNTIME_(CONF|DIR).*\$\{?1' orchestration/labops-runtime-deploy.sh \
   && grep -q 'if \[ "\$(id -u)" -ne 0 \]; then' orchestration/labops-runtime-deploy.sh; then
  ok "labops-runtime-deploy: от root источник не подменяется окружением"
else
  bad "labops-runtime-deploy: источник копии может задать вызывающий"
fi

echo
if [ "$fail" -eq 0 ]; then
  printf "${G}✓ self-test пройден (%d проверок).${N}\n" "$pass"; exit 0
else
  printf "${R}✗ self-test провален: %d ошибок.${N}\n" "$fail"; exit 1
fi
