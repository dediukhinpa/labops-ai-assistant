#!/usr/bin/env bash
set -euo pipefail

# Tests for reflect-nudge.sh: заявка для поллера, кулдаун, проверка «есть ли новое».
#
# Побудка дважды месяцами молчала и считалась рабочей: сперва из-за формы запроса к
# agent_router, потом из-за службы доставки, которой у клиентов нет. Поэтому здесь
# проверяется файл, который читает поллер, а его доставку -- task_poller.test.py.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NUDGE="$SCRIPT_DIR/reflect-nudge.sh"

pass=0; fail=0
ok() { if [ "$1" = "0" ]; then pass=$((pass+1)); else fail=$((fail+1)); echo "  FAIL: $2"; fi; }

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT

echo "== побудка не зависит от службы доставки =="
# Комментарии не считаем: там старый путь упомянут как объяснение.
if grep -vE '^[[:space:]]*#' "$NUDGE" | grep -qE 'mcp_tools_call|agent_router|curl'; then
    ok 1 "скрипт снова ходит в agent_router"
else
    ok 0 ""
fi

echo "== заявка появляется, выход 0 =="
WS="$TMP/.claude"; mkdir -p "$WS/core/active"
AGENT_WORKSPACE="$WS" AGENT_ID=nova bash "$NUDGE" --reason idle
ok $? "exit 0"
test -f "$WS/core/active/consolidate.request"; ok $? "marker written"
grep -q 'idle' "$WS/core/active/consolidate.request"; ok $? "marker records reason"

echo "== cooldown blocks a second immediate nudge =="
before=$(stat -c %y "$WS/core/active/consolidate.request")
AGENT_WORKSPACE="$WS" AGENT_ID=nova MEMORY_NUDGE_COOLDOWN=9999 \
    bash "$NUDGE" --reason idle
after=$(stat -c %y "$WS/core/active/consolidate.request")
[ "$before" = "$after" ] && ok 0 "cooldown suppressed 2nd marker" || ok 1 "cooldown suppressed 2nd marker"

echo "== кулдаун по умолчанию -- час, а не две минуты =="
# Каждая побудка -- ход живой сессии; дефолт 120 с дал бы несколько ходов в час.
grep -q 'MEMORY_NUDGE_COOLDOWN:-3600' "$NUDGE"; ok $? "дефолт 3600 с в коде"
WS3="$TMP/default-cd/.claude"; mkdir -p "$WS3/core/active" "$WS3/logs"
AGENT_WORKSPACE="$WS3" AGENT_ID=nova bash "$NUDGE" --reason idle
n1=$(stat -c %y "$WS3/core/active/consolidate.request")
AGENT_WORKSPACE="$WS3" AGENT_ID=nova bash "$NUDGE" --reason idle
n2=$(stat -c %y "$WS3/core/active/consolidate.request")
[ "$n1" = "$n2" ] && ok 0 "" || ok 1 "без переменной кулдаун не сработал"

echo "== повторная побудка обновляет заявку, а не копит строки =="
sleep 0.05
AGENT_WORKSPACE="$WS" MEMORY_NUDGE_COOLDOWN=0 bash "$NUDGE" --reason checkpoint
[ "$(stat -c %y "$WS/core/active/consolidate.request")" != "$after" ]; ok $? "время заявки обновлено"
[ "$(wc -l < "$WS/core/active/consolidate.request")" = 1 ]; ok $? "в заявке одна строка"

echo "== пропуск побудки, если в дневнике нет нового с прошлого разбора =="
# Разбор оставляет в дневнике запись о себе, и без этой проверки побудки шли
# цепочкой: каждая находила "новым" отчёт о предыдущей (rodriguez: 4 подряд).
# "Слать" заканчивается маркером consolidate.request, а
# "пропустить" его не трогает -- по маркеру и по логу видно, какая ветка сработала.
mk_ws() {  # mk_ws <имя> -> путь к .claude с пустым дневником
    local w="$TMP/$1/.claude"; mkdir -p "$w/core/active" "$w/core/passive" "$w/logs"
    printf '%s\n' "$w"
}
run_nudge() {  # run_nudge <ws>
    AGENT_WORKSPACE="$1" AGENT_ID=nova bash "$NUDGE" --reason idle
}
WM="2026-11-14T19:01:21Z"

# 1. нет записей новее отметки -> пропуск
W1="$(mk_ws skip-none)"; printf '%s' "$WM" > "$W1/core/passive/.consolidated-at"
printf '### 2026-11-14 17:57 [stop-hook] {fact}\n\nстарая запись\n' > "$W1/core/active/episodic.md"
run_nudge "$W1"; ok $? "exit 0 при пропуске"
grep -q "skip: nothing new since $WM" "$W1/logs/hooks.log"; ok $? "пропуск записан в лог с отметкой"
test ! -e "$W1/core/active/consolidate.request"; ok $? "при пропуске маркер не падает"
test ! -e "$W1/core/active/.last-nudge"; ok $? "при пропуске стамп кулдауна не обновляется"

# 2. есть новая обычная запись -> шлём (без токена -- файловый маркер)
W2="$(mk_ws send-new)"; printf '%s' "$WM" > "$W2/core/passive/.consolidated-at"
printf '### 2026-11-14 19:30 [stop-hook] {decision}\n\nРешили выкатить сайт в пятницу\n' \
    > "$W2/core/active/episodic.md"
run_nudge "$W2"
test -f "$W2/core/active/consolidate.request"; ok $? "новая обычная запись -> побудка идёт"
test -f "$W2/core/active/.last-nudge"; ok $? "при отправке стамп кулдауна обновлён"

# 3. новые только записи-разборы -> пропуск (метка и старый свободный текст)
W3="$(mk_ws skip-maint)"; printf '%s' "$WM" > "$W3/core/passive/.consolidated-at"
{
    printf '### 2026-11-14 17:57 [stop-hook] {fact}\n\nобычная старая запись\n\n'
    printf '### 2026-11-14 19:05 [stop-hook] {fact}\n\n[maintenance] consolidation done\n\n'
    printf '### 2026-11-14 19:40 [stop-hook] {fact}\n\nКонсолидацию памяти выполнила: одна запись\n\n'
    printf '### 2026-11-14 20:12 [stop-hook] {fact}\n\nЧетвёртый разбор памяти подряд, нового нет\n'
} > "$W3/core/active/episodic.md"
run_nudge "$W3"
grep -q 'skip: nothing new' "$W3/logs/hooks.log"; ok $? "только записи-разборы -> пропуск"
test ! -e "$W3/core/active/consolidate.request"; ok $? "записи-разборы: маркер не падает"

# 3b. разбор + настоящая запись после него -> шлём
printf '### 2026-11-14 20:30 [stop-hook] {fact}\n\nДиана попросила новый баннер\n' \
    >> "$W3/core/active/episodic.md"
run_nudge "$W3"
test -f "$W3/core/active/consolidate.request"; ok $? "после разбора появилась настоящая запись -> шлём"

# 4. нет отметки -> всё новое, шлём
W4="$(mk_ws no-watermark)"
printf '### 2026-11-14 17:57 [stop-hook] {fact}\n\nстарая запись\n' > "$W4/core/active/episodic.md"
run_nudge "$W4"
test -f "$W4/core/active/consolidate.request"; ok $? "нет отметки -> побудка идёт"

# 5. битая отметка -> fail-open, причина в логе
W5="$(mk_ws bad-watermark)"; printf 'вчера вечером' > "$W5/core/passive/.consolidated-at"
printf '### 2026-11-14 17:57 [stop-hook] {fact}\n\nстарая запись\n' > "$W5/core/active/episodic.md"
run_nudge "$W5"
test -f "$W5/core/active/consolidate.request"; ok $? "битая отметка -> fail-open, побудка идёт"
grep -q 'unparseable watermark' "$W5/logs/hooks.log"; ok $? "причина fail-open записана в лог"

# 6. режим проверки без побочных эффектов
W6="$(mk_ws check-mode)"; printf '%s' "$WM" > "$W6/core/passive/.consolidated-at"
printf '### 2026-11-14 17:57 [stop-hook] {fact}\n\nстарая запись\n' > "$W6/core/active/episodic.md"
OUT6="$(AGENT_WORKSPACE="$W6" AGENT_ID=nova MEMORY_NUDGE_CHECK=1 bash "$NUDGE" --reason idle)"
[ "$OUT6" = "skip: $WM" ]; ok $? "MEMORY_NUDGE_CHECK печатает решение: $OUT6"
test ! -e "$W6/logs/hooks.log" -a ! -e "$W6/core/active/.last-nudge"; ok $? "CHECK без побочных эффектов"

echo ""
echo "reflect-nudge.test.sh: $pass passed, $fail failed"
[ "$fail" -eq 0 ]
