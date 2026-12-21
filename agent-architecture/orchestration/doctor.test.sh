#!/usr/bin/env bash
# doctor.test.sh — юнит-тест «одной кнопки» doctor.sh.
#
# Настоящих tmux/systemd/сети здесь нет: doctor должен давать оператору верный
# вердикт в состояниях, которые вручную не воспроизвести (просроченная подписка,
# зависший TUI, застрявшее сообщение). Поэтому окружение подменяется мок-командами
# в PATH, а состояние задаётся переменными MOCK_*.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DOCTOR="$HERE/doctor.sh"
TMP="$(mktemp -d)"
trap 'rm -rf -- "${TMP:?}"' EXIT
# Настоящий /etc/needrestart машины, где идёт тест, вердикт не трогает: по умолчанию
# needrestart «не установлен», сценарии защиты задают свой каталог.
export NEEDRESTART_CONF_DIR="$TMP/no-needrestart"

pass=0; fail=0
ok()  { echo "✓ $*"; pass=$((pass+1)); }
bad() { echo "✗ $*"; fail=$((fail+1)); }

# ── Моки ─────────────────────────────────────────────────────────────────────
MOCKS="$TMP/bin"
mkdir -p "$MOCKS"

cat > "$MOCKS/tmux" <<'EOF'
#!/usr/bin/env bash
# Состояние: MOCK_SESSION=1|0, MOCK_PANE=<текст>, MOCK_CURSOR_X=<колонка>.
case "$1" in
  has-session) [ "${MOCK_SESSION:-1}" = "1" ] ;;
  capture-pane)
    # После Enter экран сменяется на MOCK_PANE_AFTER_ENTER (если задан): так
    # тест видит, что ответ на вопрос действительно дошёл.
    if [ -n "${MOCK_PANE_AFTER_ENTER:-}" ] && grep -qx enter "${MOCK_KEYLOG:-/dev/null}" 2>/dev/null
    then printf '%s' "$MOCK_PANE_AFTER_ENTER"
    else printf '%s' "${MOCK_PANE:-}"; fi ;;
  display)      printf '%s' "${MOCK_CURSOR_X:-2}" ;;
  send-keys)
    # Фиксируем, ЧТО ушло в панель: Enter, стрелку и факт перепечатки (-l) —
    # чтобы тест отличал реальную досылку от «сделал вид» и видел лишние клавиши.
    for a in "$@"; do
      case "$a" in Enter) echo enter ;; Up) echo up ;; -l) echo typed ;; esac
    done >> "${MOCK_KEYLOG:-/dev/null}"
    exit 0 ;;
  *) exit 0 ;;
esac
EOF

cat > "$MOCKS/systemctl" <<'EOF'
#!/usr/bin/env bash
case "$1" in
  list-unit-files) [ "${MOCK_UNIT_INSTALLED:-1}" = "1" ] ;;
  is-active)       [ "${MOCK_UNIT_ACTIVE:-1}" = "1" ] ;;
  *) exit 0 ;;
esac
EOF

# Общая память «жива» — иначе каждый прогон тащил бы примечание про порты.
cat > "$MOCKS/curl" <<'EOF'
#!/usr/bin/env bash
# Последний аргумент — адрес; MOCK_CURL_LOG фиксирует, куда стучался doctor.
[ -n "${MOCK_CURL_LOG:-}" ] && printf '%s\n' "${!#}" >> "$MOCK_CURL_LOG"
# MOCK_CURL_BODY — тело ответа (например, /health прокси при мёртвом псевдонимизаторе); с
# «-o /dev/null» тело, как у настоящего curl, не печатается.
case " $* " in *" -o /dev/null "*) ;; *) printf '%s' "${MOCK_CURL_BODY:-}" ;; esac
exit "${MOCK_CURL_RC:-0}"
EOF

# Ни осиротевших процессов, ни поллеров.
cat > "$MOCKS/pgrep" <<'EOF'
#!/usr/bin/env bash
# MOCK_PGREP_PID — «найден драйвер Codex» с этим pid (несуществующий в /proc).
[ -n "${MOCK_PGREP_PID:-}" ] && { echo "$MOCK_PGREP_PID"; exit 0; }
exit 1
EOF

# Канал агента слушает свой порт. Без мока doctor спрашивал настоящий `ss`, и блок Codex был
# зелёным, только пока на машине жив агент на 127.0.0.1:6000: на чистой машине self-test
# установщика падал («канал не слушает порт 6000») и останавливал установку.
# MOCK_SS_PORT — какой порт «слушается» (по умолчанию 6000 — порт первого агента роя).
cat > "$MOCKS/ss" <<'EOF'
#!/usr/bin/env bash
printf 'State  Recv-Q Send-Q Local Address:Port Peer Address:Port\n'
printf 'LISTEN 0      511        127.0.0.1:%s      0.0.0.0:*\n' "${MOCK_SS_PORT:-6000}"
EOF

# Заглушка старта агента: MOCK_START_RC задаёт успех/провал.
cat > "$TMP/start-agent.sh" <<'EOF'
#!/usr/bin/env bash
echo started >> "${MOCK_STARTLOG:-/dev/null}"
exit "${MOCK_START_RC:-0}"
EOF

chmod +x "$MOCKS"/* "$TMP/start-agent.sh"

# ── Учётные данные ───────────────────────────────────────────────────────────
mk_creds() {   # <refreshTokenExpiresAt в мс, или "none">
  local f="$TMP/creds-$1.json"
  if [ "$1" = "none" ]; then
    printf '{"claudeAiOauth":{"subscriptionType":"max"}}' > "$f"
  else
    printf '{"claudeAiOauth":{"subscriptionType":"max","refreshTokenExpiresAt":%s}}' "$1" > "$f"
  fi
  printf '%s' "$f"
}
FUTURE="$(( ($(date +%s) + 86400) * 1000 ))"
PAST="$(( ($(date +%s) - 86400) * 1000 ))"
CREDS_OK="$(mk_creds "$FUTURE")"
CREDS_DEAD="$(mk_creds "$PAST")"

# ── Панели ───────────────────────────────────────────────────────────────────
IDLE='────────────────────
❯
  ⏵⏵ bypass permissions on (shift+tab to cycle)'

STUCK='────────────────────
❯ проверь второй мозг
  ⏵⏵ bypass permissions on (shift+tab to cycle)'

AUTH_DEAD='● Your organization has disabled Claude subscription access for Claude Code ·
✻ Cogitated for 0s
────────────────────
❯
  ⏵⏵ bypass permissions on'

DEAD_TUI=''

# Вопрос о каналах разработки — хвост панели labops-app 10.09.2026.
DEV_Q=' Channels: server:labops-channel

 ❯ 1. I am using this for local development
   2. Exit

 Enter to confirm · Esc to cancel'
DEV_Q_EXIT=' Channels: server:labops-channel

   1. I am using this for local development
 ❯ 2. Exit

 Enter to confirm · Esc to cancel'

# Паузы ответа на вопрос о каналах обнулены: мок перерисовывает экран мгновенно.
DEV_WAITS="DOCTOR_DEV_CHANNELS_WAIT=0 DEV_CHANNELS_SETTLE=0"

# run <описание переменных окружения через env> — печатает вывод, возвращает код.
run() {
  # shellcheck disable=SC2086  # DEV_WAITS — список присваиваний для env
  PATH="$MOCKS:$PATH" \
  CLAUDE_LAB="$TMP/lab" \
  DOCTOR_START_SCRIPT="$TMP/start-agent.sh" \
  RECOVER_SETTLE=0 RECOVER_SUBMIT_DELAY=0 \
  "$@" $DEV_WAITS bash "$DOCTOR" developer 2>&1
}

expect() {   # <описание> <ожидаемый код> <подстрока> -- <env...>
  local desc="$1" want_rc="$2" want_txt="$3"; shift 3
  [ "${1:-}" = "--" ] && shift
  local out rc=0
  out="$(run "$@")" || rc=$?
  if [ "$rc" -ne "$want_rc" ]; then
    bad "$desc — код $rc, ожидался $want_rc"; echo "    $out"; return
  fi
  if ! printf '%s' "$out" | grep -qF "$want_txt"; then
    bad "$desc — нет «$want_txt»"; echo "    $out"; return
  fi
  ok "$desc"
}

# ── Сценарии ─────────────────────────────────────────────────────────────────

expect "здоровый агент: «всё в порядке»" 0 "всё в порядке" -- \
  env CLAUDE_CREDENTIALS_FILE="$CREDS_OK" MOCK_PANE="$IDLE"

expect "просроченный вход: вердикт про подписку" 1 "подписка Claude недействительна" -- \
  env CLAUDE_CREDENTIALS_FILE="$CREDS_DEAD" MOCK_PANE="$IDLE"

expect "нет файла входа: зовём войти заново" 1 "нет входа в Claude Code" -- \
  env CLAUDE_CREDENTIALS_FILE="$TMP/absent.json" MOCK_PANE="$IDLE"

expect "срок входа не читается — не выдумываем поломку" 0 "всё в порядке" -- \
  env CLAUDE_CREDENTIALS_FILE="$(mk_creds none)" MOCK_PANE="$IDLE"

expect "ошибка доступа в панели — вердикт, а не рестарт" 1 "не проходит вход Claude" -- \
  env CLAUDE_CREDENTIALS_FILE="$CREDS_OK" MOCK_PANE="$AUTH_DEAD"

expect "служба остановлена — нужен root" 1 "служба агента остановлена" -- \
  env CLAUDE_CREDENTIALS_FILE="$CREDS_OK" MOCK_PANE="$IDLE" MOCK_UNIT_ACTIVE=0

expect "агента нет, без --fix только диагноз" 1 "агент не запущен" -- \
  env CLAUDE_CREDENTIALS_FILE="$CREDS_OK" MOCK_SESSION=0

# ── Защита от needrestart ────────────────────────────────────────────────────
# Серверы, поставленные до install_needrestart_guard, защиты не получили: doctor обязан это
# сказать (агент при этом на связи — предупреждение, а не поломка) и дать готовую команду.
NR_DIR="$TMP/needrestart/conf.d"
mkdir -p "$NR_DIR"

expect "needrestart без защиты: предупреждение с командой, агент на связи" 0 \
  "$NR_DIR/labops-agents.conf" -- \
  env CLAUDE_CREDENTIALS_FILE="$CREDS_OK" MOCK_PANE="$IDLE" NEEDRESTART_CONF_DIR="$NR_DIR"

touch "$NR_DIR/labops-agents.conf"
out="$(run env CLAUDE_CREDENTIALS_FILE="$CREDS_OK" MOCK_PANE="$IDLE" NEEDRESTART_CONF_DIR="$NR_DIR")" \
  && rc=0 || rc=$?
if [ "$rc" -eq 0 ] && ! printf '%s' "$out" | grep -qF "автообновления"; then
  ok "needrestart с защитой: молчим"
else
  bad "needrestart с защитой: лишнее предупреждение (код $rc)"; echo "    $out"
fi

mkdir -p "$TMP/needrestart-empty"
out="$(run env CLAUDE_CREDENTIALS_FILE="$CREDS_OK" MOCK_PANE="$IDLE" MOCK_UNIT_INSTALLED=0 \
  NEEDRESTART_CONF_DIR="$TMP/needrestart-empty")" && rc=0 || rc=$?
if ! printf '%s' "$out" | grep -qF "автообновления"; then
  ok "нет системного юнита агента: про needrestart не говорим"
else
  bad "нет юнита, а doctor требует защиту от needrestart"; echo "    $out"
fi

# ── --fix действительно чинит ────────────────────────────────────────────────
fix_run() {
  # shellcheck disable=SC2086  # DEV_WAITS — список присваиваний для env
  PATH="$MOCKS:$PATH" \
  CLAUDE_LAB="$TMP/lab" \
  DOCTOR_START_SCRIPT="$TMP/start-agent.sh" \
  RECOVER_SETTLE=0 RECOVER_SUBMIT_DELAY=0 \
  "$@" $DEV_WAITS bash "$DOCTOR" developer --fix 2>&1
}

out="$(fix_run env CLAUDE_CREDENTIALS_FILE="$CREDS_OK" MOCK_SESSION=0 \
  MOCK_STARTLOG="$TMP/start1.log")" && rc=0 || rc=$?
if [ "$rc" -eq 0 ] && printf '%s' "$out" | grep -qF "запустил агента заново" && [ -s "$TMP/start1.log" ]; then
  ok "--fix поднимает остановленного агента"
else
  bad "--fix не поднял агента (код $rc)"; echo "    $out"
fi

# Застрявшее сообщение: курсор в колонке 2 — текст только НАРИСОВАН, буфера нет.
# Правильное лечение — перепечатать и отправить (Enter должен уйти).
out="$(fix_run env CLAUDE_CREDENTIALS_FILE="$CREDS_OK" MOCK_PANE="$STUCK" \
  MOCK_CURSOR_X=2 MOCK_KEYLOG="$TMP/keys.log")" && rc=0 || rc=$?
if [ "$rc" -eq 0 ] && printf '%s' "$out" | grep -qF "дослал застрявшее сообщение" && [ -s "$TMP/keys.log" ]; then
  ok "--fix досылает застрявшее сообщение"
else
  bad "--fix не дослал застрявшее сообщение (код $rc)"; echo "    $out"
fi

# Тот же случай без --fix: чинить нельзя, но сказать оператору обязаны.
expect "застрявшее сообщение видно и без --fix" 1 "сообщение застряло" -- \
  env CLAUDE_CREDENTIALS_FILE="$CREDS_OK" MOCK_PANE="$STUCK" MOCK_CURSOR_X=2

# ── Вопрос о каналах разработки ──────────────────────────────────────────────
# Экран вопроса проходит и has_prompt, и is_stuck_input: до фикса --fix принимал
# его за застрявшее сообщение и перепечатывал строку меню с Enter — а на
# «2. Exit» такой Enter закрыл бы claude.
# keys <лог> — что ушло в панель, одной строкой (для сообщения о провале).
keys() { tr '\n' ' ' < "$1"; }

: > "$TMP/dev1.log"
out="$(run env CLAUDE_CREDENTIALS_FILE="$CREDS_OK" MOCK_PANE="$DEV_Q" \
  MOCK_KEYLOG="$TMP/dev1.log")" && rc=0 || rc=$?
if [ "$rc" -eq 1 ] && printf '%s' "$out" | grep -qF "стартовый вопрос" \
   && [ ! -s "$TMP/dev1.log" ]; then
  ok "вопрос о каналах без --fix: понятная причина и ни одной клавиши"
else
  bad "вопрос о каналах без --fix (код $rc, клавиши: $(keys "$TMP/dev1.log"))"
  echo "    $out"
fi

: > "$TMP/dev2.log"
out="$(fix_run env CLAUDE_CREDENTIALS_FILE="$CREDS_OK" MOCK_PANE="$DEV_Q" \
  MOCK_PANE_AFTER_ENTER="$IDLE" MOCK_KEYLOG="$TMP/dev2.log")" && rc=0 || rc=$?
if [ "$rc" -eq 0 ] && printf '%s' "$out" | grep -qF "подтвердил стартовый вопрос" \
   && [ "$(cat "$TMP/dev2.log")" = enter ]; then
  ok "--fix отвечает на вопрос одним Enter, без перепечатки меню"
else
  bad "--fix на вопросе о каналах (код $rc, клавиши: $(keys "$TMP/dev2.log"))"
  echo "    $out"
fi

# Enter ушёл, а вопрос остался — «починил» писать нельзя.
: > "$TMP/dev3.log"
out="$(fix_run env CLAUDE_CREDENTIALS_FILE="$CREDS_OK" MOCK_PANE="$DEV_Q" \
  MOCK_KEYLOG="$TMP/dev3.log")" && rc=0 || rc=$?
if [ "$rc" -eq 1 ] && printf '%s' "$out" | grep -qF "не принимает ответ" \
   && ! grep -q typed "$TMP/dev3.log"; then
  ok "--fix: неушедший вопрос — вердикт оператору, не «починил»"
else
  bad "--fix на неуходящем вопросе (код $rc, клавиши: $(keys "$TMP/dev3.log"))"
  echo "    $out"
fi

# Выбран «2. Exit»: Enter в этот экран закрыл бы claude — он не должен уйти.
: > "$TMP/dev4.log"
out="$(fix_run env CLAUDE_CREDENTIALS_FILE="$CREDS_OK" MOCK_PANE="$DEV_Q_EXIT" \
  MOCK_KEYLOG="$TMP/dev4.log")" && rc=0 || rc=$?
if [ "$rc" -eq 1 ] && ! grep -qE 'enter|typed' "$TMP/dev4.log"; then
  ok "--fix: на выбранном «2. Exit» Enter не нажат"
else
  bad "--fix нажал Enter на «2. Exit» (код $rc, клавиши: $(keys "$TMP/dev4.log"))"
  echo "    $out"
fi

# Мёртвый TUI: промпта нет даже после Escape → рестарт как последнее средство.
out="$(fix_run env CLAUDE_CREDENTIALS_FILE="$CREDS_OK" MOCK_PANE="$DEAD_TUI" \
  MOCK_STARTLOG="$TMP/start2.log")" && rc=0 || rc=$?
if [ "$rc" -eq 0 ] && printf '%s' "$out" | grep -qF "перезапустил зависшего агента" && [ -s "$TMP/start2.log" ]; then
  ok "--fix перезапускает зависший TUI"
else
  bad "--fix не перезапустил зависший TUI (код $rc)"; echo "    $out"
fi

# Здоровая панель рестарта НЕ заслуживает: рестарт стирает переписку агента.
out="$(fix_run env CLAUDE_CREDENTIALS_FILE="$CREDS_OK" MOCK_PANE="$IDLE" \
  MOCK_STARTLOG="$TMP/start3.log")" && rc=0 || rc=$?
if [ "$rc" -eq 0 ] && [ ! -s "$TMP/start3.log" ]; then
  ok "--fix не трогает здорового агента"
else
  bad "--fix зря перезапустил здорового агента"; echo "    $out"
fi

# ── Маскирование ПДн: прокси молчит — предупреждение, а не поломка ─────────
# Решение владельца 23.11.2026: без pii-proxy агент работает напрямую. Доктор не ставит
# вердикт «сломано», но говорит об этом всегда — и в Telegram (--quiet) тоже.
PII_WS="$TMP/lab/developer/.claude"
mkdir -p "$PII_WS/state"
printf '{"env":{"ANTHROPIC_BASE_URL":"http://127.0.0.1:6399"}}' > "$PII_WS/settings.json"
quiet_run() {
  PATH="$MOCKS:$PATH" CLAUDE_LAB="$TMP/lab" DOCTOR_START_SCRIPT="$TMP/start-agent.sh" \
    "$@" bash "$DOCTOR" developer --quiet 2>&1
}
out="$(quiet_run env CLAUDE_CREDENTIALS_FILE="$CREDS_OK" MOCK_PANE="$IDLE" MOCK_CURL_RC=7)" \
  && rc=0 || rc=$?
if [ "$rc" -eq 0 ] && printf '%s' "$out" | grep -qF "работает напрямую" \
   && printf '%s' "$out" | grep -qF "без маскирования"; then
  ok "прокси молчит: предупреждение о режиме напрямую, вердикт «на связи»"
else
  bad "прокси молчит: нет предупреждения или вердикт «сломано» (код $rc)"; echo "    $out"
fi
# Прокси жив, псевдонимизатор нет (/health 503 с "pseudonymizer":"down"): предупреждение
# называет сервис, а не прокси.
out="$(quiet_run env CLAUDE_CREDENTIALS_FILE="$CREDS_OK" MOCK_PANE="$IDLE" MOCK_CURL_RC=22 \
  MOCK_CURL_BODY='{"status":"degraded","pseudonymizer":"down"}')" && rc=0 || rc=$?
if [ "$rc" -eq 0 ] && printf '%s' "$out" | grep -qF "сервис псевдонимизации недоступен" \
   && printf '%s' "$out" | grep -qF "без маскирования"; then
  ok "псевдонимизатор мёртв: предупреждение называет сервис, вердикт «на связи»"
else
  bad "псевдонимизатор мёртв: причина не названа (код $rc)"; echo "    $out"
fi
printf 'direct\n' > "$PII_WS/state/pii-mode"
out="$(quiet_run env CLAUDE_CREDENTIALS_FILE="$CREDS_OK" MOCK_PANE="$IDLE")" && rc=0 || rc=$?
if [ "$rc" -eq 0 ] && printf '%s' "$out" | grep -qF "вернётся через прокси сам"; then
  ok "прокси ожил, агент ещё напрямую: сказано, что вернётся сам"
else
  bad "прокси ожил при режиме напрямую: нет пояснения (код $rc)"; echo "    $out"
fi
rm -f "$PII_WS/state/pii-mode"
out="$(quiet_run env CLAUDE_CREDENTIALS_FILE="$CREDS_OK" MOCK_PANE="$IDLE")" && rc=0 || rc=$?
if [ "$rc" -eq 0 ] && ! printf '%s' "$out" | grep -qF "pii-proxy"; then
  ok "прокси жив: в Telegram-вердикте ничего нового"
else
  bad "прокси жив, а вердикт изменился (код $rc)"; echo "    $out"
fi
out="$(run env CLAUDE_CREDENTIALS_FILE="$CREDS_OK" MOCK_PANE="$IDLE")"
if printf '%s' "$out" | grep -qF "режим ПДн: через pii-proxy"; then
  ok "подробный вывод показывает текущий режим"
else
  bad "подробный вывод не показывает режим ПДн"; echo "    $out"
fi
rm -f "$PII_WS/settings.json"

# ── Адреса общей памяти — из настроек агента, а не зашитые 5001/5002 ───────────
BRAIN_WS="$TMP/lab/developer/.claude"
mkdir -p "$BRAIN_WS"
CURL_LOG="$TMP/curl.log"
: > "$CURL_LOG"
out="$(run env CLAUDE_CREDENTIALS_FILE="$CREDS_OK" MOCK_PANE="$IDLE" MOCK_CURL_RC=7 \
  MOCK_CURL_LOG="$CURL_LOG")"
if grep -qx "http://127.0.0.1:5001/mcp" "$CURL_LOG" && grep -qx "http://127.0.0.1:5002/mcp" "$CURL_LOG" \
  && printf '%s' "$out" | grep -qF "порты 5001,5002"; then
  ok "без настроек агента — прежние порты 5001/5002"
else
  bad "без настроек агента порты не прежние"; echo "    $out"; cat "$CURL_LOG"
fi
cat > "$BRAIN_WS/.mcp.json" <<'JSON'
{"mcpServers": {
  "second_brain-memory": {"type": "http", "url": "http://127.0.0.1:25001/mcp"},
  "second_brain-memory_router": {"type": "http", "url": "http://127.0.0.1:25002/mcp"}
}}
JSON
: > "$CURL_LOG"
out="$(run env CLAUDE_CREDENTIALS_FILE="$CREDS_OK" MOCK_PANE="$IDLE" MOCK_CURL_RC=7 \
  MOCK_CURL_LOG="$CURL_LOG")"
if grep -qx "http://127.0.0.1:25001/mcp" "$CURL_LOG" && ! grep -q ":500[12]/" "$CURL_LOG" \
  && printf '%s' "$out" | grep -qF "порты 25001,25002"; then
  ok "порты мозга берутся из .mcp.json агента"
else
  bad "порты мозга не из .mcp.json"; echo "    $out"; cat "$CURL_LOG"
fi
rm -f "$BRAIN_WS/.mcp.json"
printf 'export SECOND_BRAIN_MEMORY_URL="http://127.0.0.1:26001/mcp"\n' > "$BRAIN_WS/agent.env"
: > "$CURL_LOG"
run env CLAUDE_CREDENTIALS_FILE="$CREDS_OK" MOCK_PANE="$IDLE" MOCK_CURL_LOG="$CURL_LOG" >/dev/null
if grep -qx "http://127.0.0.1:26001/mcp" "$CURL_LOG" && grep -qx "http://127.0.0.1:5002/mcp" "$CURL_LOG"; then
  ok "agent.env — запасной источник; чего нет, то по умолчанию"
else
  bad "agent.env не учтён"; cat "$CURL_LOG"
fi
rm -f "$BRAIN_WS/agent.env"

# ── Разбор памяти: судим по итогу, а не по отправленной побудке ────────────────
mkdir -p "$BRAIN_WS/core/active" "$BRAIN_WS/core/passive" "$BRAIN_WS/scripts"
cp "$(dirname "$DOCTOR")/../agent-template/scripts/reflect-nudge.sh" "$BRAIN_WS/scripts/"
diary() { printf '### %s [stop-hook] {fact}\nзапись\n' "$(date -u -d "$1" '+%Y-%m-%d %H:%M')" > "$BRAIN_WS/core/active/episodic.md"; }
STALE_MSG="разбор памяти не проходит"
has_stale() { run env CLAUDE_CREDENTIALS_FILE="$CREDS_OK" MOCK_PANE="$IDLE" | grep -qF "$STALE_MSG"; }
diary "5 days ago"
if has_stale; then ok "разбора не было ни разу, запись старая — предупреждение"; else bad "нет предупреждения о застрявшем разборе"; fi
if [ ! -e "$BRAIN_WS/core/active/consolidate.request" ]; then ok "проверка не шлёт побудку"; else bad "doctor послал побудку"; fi
date -u -d "1 day ago" +%Y-%m-%dT%H:%M:%SZ > "$BRAIN_WS/core/passive/.consolidated-at"
if has_stale; then bad "ворчит, хотя всё разобрано"; else ok "всё разобрано — молчим"; fi
date -u -d "9 days ago" +%Y-%m-%dT%H:%M:%SZ > "$BRAIN_WS/core/passive/.consolidated-at"
if has_stale; then ok "разборы прекратились — предупреждение"; else bad "не видит прекратившихся разборов"; fi
diary "1 hour ago"
if has_stale; then bad "ворчит на свежую запись"; else ok "свежая запись ждёт разбора — молчим"; fi
rm -rf "${BRAIN_WS:?}/core" "${BRAIN_WS:?}/scripts"

# ── Codex: размер AGENTS.md против project_doc_max_bytes ──────────────────────
# Codex молча обрезает AGENTS.md сверх предела; сборка пишет state/agents-md-size.json,
# doctor превращает его в вердикт: выше порога — предупреждение, выше предела — поломка.
CODEX_LAB="$TMP/codexlab"
CODEX_WS="$CODEX_LAB/developer/.claude"
mkdir -p "$CODEX_LAB/shared" "$CODEX_WS/state"
printf 'HARNESS=codex\n' > "$CODEX_LAB/shared/swarm.env"
cat > "$TMP/codex" <<'EOF'
#!/usr/bin/env bash
echo "Logged in using ChatGPT"
EOF
chmod +x "$TMP/codex"
codex_run() {   # <env...> — вывод doctor для здорового по остальным признакам агента Codex
  date +%s > "$CODEX_WS/state/heartbeat"
  PATH="$MOCKS:$PATH" CLAUDE_LAB="$CODEX_LAB" CODEX_BIN="$TMP/codex" \
    DOCTOR_START_SCRIPT="$TMP/start-agent.sh" MOCK_PGREP_PID=999999 \
    "$@" bash "$DOCTOR" developer --quiet 2>&1
}
write_size_status() {   # <байт> <предел>
  printf '{"bytes": %s, "limit": %s, "warn_fraction": 0.75, "level": "x", "sources": [%s]}\n' \
    "$1" "$2" '{"path": "core/decisions.md", "bytes": 900}, {"path": "core/preferences.md", "bytes": 50}' \
    > "$CODEX_WS/state/agents-md-size.json"
}

unlink "$CODEX_WS/state/agents-md-size.json" 2>/dev/null || true
out="$(codex_run env)" && rc=0 || rc=$?
if [ "$rc" -eq 0 ] && printf '%s' "$out" | grep -qF "всё в порядке"; then
  ok "codex: статуса размера нет — здоров (базовый сценарий работает)"
else
  bad "codex: базовый сценарий не здоров (код $rc)"; echo "    $out"
fi

# Порт канала проверяется по-настоящему: мок ss не делает проверку холостой.
out="$(codex_run env MOCK_SS_PORT=6099)" && rc=0 || rc=$?
if [ "$rc" -eq 1 ] && printf '%s' "$out" | grep -qF "канал не слушает порт 6000"; then
  ok "codex: канал не слушает свой порт — поломка"
else
  bad "codex: молчит о канале, который не слушает порт (код $rc)"; echo "    $out"
fi

write_size_status 500 1000
out="$(codex_run env)" && rc=0 || rc=$?
if [ "$rc" -eq 0 ] && ! printf '%s' "$out" | grep -qF "AGENTS.md"; then
  ok "codex: размер ниже порога — молчим"
else
  bad "codex: размер ниже порога, а доктор ворчит (код $rc)"; echo "    $out"
fi

write_size_status 800 1000
out="$(codex_run env)" && rc=0 || rc=$?
if [ "$rc" -eq 0 ] && printf '%s' "$out" | grep -qF "близок к пределу" \
   && printf '%s' "$out" | grep -qF "decisions.md" && printf '%s' "$out" | grep -qF "800 из 1000"; then
  ok "codex: выше порога — предупреждение с источниками, вердикт «на связи»"
else
  bad "codex: выше порога нет предупреждения или вердикт «сломано» (код $rc)"; echo "    $out"
fi

write_size_status 1001 1000
out="$(codex_run env)" && rc=0 || rc=$?
if [ "$rc" -eq 1 ] && printf '%s' "$out" | grep -qF "больше предела" \
   && printf '%s' "$out" | grep -qF "сократить или консолидировать decisions.md / preferences.md"; then
  ok "codex: выше предела — поломка с подсказкой сократить decisions.md / preferences.md"
else
  bad "codex: выше предела нет поломки или подсказки (код $rc)"; echo "    $out"
fi

printf 'мусор\n' > "$CODEX_WS/state/agents-md-size.json"
out="$(codex_run env)" && rc=0 || rc=$?
if [ "$rc" -eq 0 ] && ! printf '%s' "$out" | grep -qF "AGENTS.md"; then
  ok "codex: нечитаемый статус размера — не выдумываем поломку"
else
  bad "codex: нечитаемый статус размера вызвал вердикт (код $rc)"; echo "    $out"
fi

# На claude проверка размера не участвует (рой на claude, статуса Codex там нет и быть не должно).
out="$(run env CLAUDE_CREDENTIALS_FILE="$CREDS_OK" MOCK_PANE="$IDLE")" && rc=0 || rc=$?
if [ "$rc" -eq 0 ] && ! printf '%s' "$out" | grep -qF "AGENTS.md"; then
  ok "claude: проверка размера AGENTS.md не включается"
else
  bad "claude: появилась проверка AGENTS.md (код $rc)"; echo "    $out"
fi

# ── Прямые подключения сервисов (R11) ────────────────────────────────────────
# Статус даёт connect_service.py direct-status (подставной скрипт ниже). Нет права — это
# предупреждение с точной командой, а не поломка: код возврата прежний.
DC_DIR="$TMP/lab/developer/.claude/skills/connect-service/scripts"
DC_SCRIPT="$DC_DIR/connect_service.py"
mkdir -p "$DC_DIR"
dc_stub() {   # <тело python-скрипта>
  printf '%s\n' "$1" > "$DC_SCRIPT"
}
dc_json() {   # <json> — скрипт печатает его при direct-status
  dc_stub "import sys
if sys.argv[1:] != ['direct-status']: sys.exit(2)
print(r'''$1''')"
}
dc_run() { run env CLAUDE_CREDENTIALS_FILE="$CREDS_OK" MOCK_PANE="$IDLE" "$@"; }

dc_json '{"enabled":true,"right":"missing","bridge":false,"connections":[]}'
out="$(dc_run)" && rc=0 || rc=$?
if [ "$rc" -eq 0 ] && printf '%s' "$out" | grep -qF "sudo bash $HERE/connect-port-setup.sh " \
   && printf '%s' "$out" | grep -qF "прежним путём" && printf '%s' "$out" | grep -qF "не поломка"; then
  ok "direct: нет права — предупреждение с командой, код 0"
else
  bad "direct: нет права (код $rc)"; echo "    $out"
fi

dc_json '{"enabled":true,"right":"ok","bridge":true,"connections":[
{"key":"SECRETKEY123","name":"Notion","state":"active","shared":false},
{"key":"k2","name":"Linear","state":"expired","shared":true}]}'
out="$(dc_run)" && rc=0 || rc=$?
if [ "$rc" -eq 0 ] \
   && printf '%s' "$out" | grep -qF "Linear: вход истёк, попросите агента прислать новую ссылку" \
   && printf '%s' "$out" | grep -qF "Notion" && ! printf '%s' "$out" | grep -qF "SECRETKEY123" \
   && ! printf '%s' "$out" | grep -qF "sudo bash"; then
  ok "direct: истёкшее — предупреждение, активное — заметка, ключ не выводится"
else
  bad "direct: истёкшее/активное (код $rc)"; echo "    $out"
fi

LONG="$(printf 'x%.0s' $(seq 1 200))"
dc_json '{"enabled":true,"right":"ok","bridge":true,"connections":[
{"name":"Evil\u001b[31m\u0007Name'"$LONG"'","state":"active","shared":false}]}'
out="$(dc_run)" && rc=0 || rc=$?
if [ "$rc" -eq 0 ] && printf '%s' "$out" | grep -qF "Evil" \
   && ! printf '%s' "$out" | grep -q $'\033' && ! printf '%s' "$out" | grep -q $'\a' \
   && ! printf '%s' "$out" | grep -qE 'x{80}'; then
  ok "direct: имя очищено от управляющих символов и ограничено"
else
  bad "direct: имя не очищено (код $rc)"; echo "    $out"
fi

dc_json '{"enabled":false,"right":"missing","bridge":false,"connections":[]}'
out="$(dc_run)" && rc=0 || rc=$?
if [ "$rc" -eq 0 ] && ! printf '%s' "$out" | grep -qF "sudo bash"; then
  ok "direct: выключено — без предупреждения про право"
else
  bad "direct: выключено, а предупреждение есть (код $rc)"; echo "    $out"
fi

dc_stub 'print("не json {")'
out="$(dc_run)" && rc=0 || rc=$?
if [ "$rc" -eq 0 ] && printf '%s' "$out" | grep -qF "не разобран"; then
  ok "direct: битый JSON — заметка, без падения"
else
  bad "direct: битый JSON (код $rc)"; echo "    $out"
fi

dc_stub 'import sys; sys.exit(2)'
out="$(dc_run)" && rc=0 || rc=$?
if [ "$rc" -eq 0 ] && printf '%s' "$out" | grep -qF "статус недоступен"; then
  ok "direct: старый скрипт без команды — заметка, без падения"
else
  bad "direct: старый скрипт (код $rc)"; echo "    $out"
fi

dc_stub 'import time; time.sleep(30)'
start="$(date +%s)"
out="$(dc_run DIRECT_STATUS_TIMEOUT=1)" && rc=0 || rc=$?
if [ "$rc" -eq 0 ] && [ $(( $(date +%s) - start )) -lt 15 ] \
   && printf '%s' "$out" | grep -qF "статус недоступен"; then
  ok "direct: предел времени — заметка, без зависания"
else
  bad "direct: предел времени (код $rc)"; echo "    $out"
fi

rm -rf -- "${TMP:?}/lab/developer/.claude/skills"
out="$(dc_run)" && rc=0 || rc=$?
if [ "$rc" -eq 0 ] && printf '%s' "$out" | grep -qF "навык не установлен"; then
  ok "direct: нет скрипта — заметка, без падения"
else
  bad "direct: нет скрипта (код $rc)"; echo "    $out"
fi

# ── Форма вывода ─────────────────────────────────────────────────────────────
# Вердикт читает человек в Telegram: короткий, без внутренней кухни.
out="$(run env CLAUDE_CREDENTIALS_FILE="$CREDS_OK" MOCK_PANE="$IDLE")"
lines="$(printf '%s\n' "$out" | grep -c . || true)"
if [ "$lines" -lt 2 ]; then bad "вердикт пуст — проверка формы ничего не проверила"; fi
if [ "$lines" -le 4 ]; then ok "вердикт короткий ($lines строк)"; else bad "вердикт разросся: $lines строк"; fi
if printf '%s' "$out" | grep -qE 'tmux|systemctl|heartbeat|pgrep|bun'; then
  bad "в вердикте протекла внутренняя кухня"
else
  ok "в вердикте нет внутренней кухни"
fi

echo
echo "passed: $pass, failed: $fail"
[ "$fail" -eq 0 ]
