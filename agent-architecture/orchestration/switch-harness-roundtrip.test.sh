#!/usr/bin/env bash
# Тесты switch-harness.sh: отказы до остановки агента, откат без потери памяти, перевод туда и
# обратно без следов. Юниты, вход и прокси замоканы, агент установлен настоящим установщиком.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"          # orchestration
ROOT="$(cd "$HERE/.." && pwd)"                 # agent-architecture
SWITCH="$HERE/switch-harness.sh"
# shellcheck source=lib/switch-harness-fixture.sh
. "$HERE/lib/switch-harness-fixture.sh"
cat > "$TMP/unitctl-one" <<SH
#!/usr/bin/env bash
echo "\$1 \$2" >> "$TMP/unitctl-one.log"
SH
chmod +x "$TMP/unitctl-one"

# --- Проверки до начала: отказ не останавливает агента и ничего не меняет ---------------------
OUT="$TMP/out"
sw() {   # <lab> <home> <SWITCH_UNITCTL> <аргументы…>: вывод в $OUT, код — свой
  CLAUDE_LAB="$1" HOME="$2" SKIP_LOGIN=1 SKIP_PII_PROXY=1 SKIP_RUNTIME_INSTALL=1 \
    SWITCH_UNITCTL="$3" bash "$SWITCH" "${@:4}" >"$OUT" 2>&1 </dev/null
}
says() { grep -qF -- "$1" "$OUT" || { echo "  нет в выводе: $1" >&2; return 1; }; }
unitctl_log() { : > "$TMP/unitctl-one.log"; }
chan() {   # <lab> <строки channel.env…>
  mkdir -p "$1/shared/state/$AG/telegram"
  printf '%s\n' "${@:2}" > "$1/shared/state/$AG/telegram/channel.env"
}

# 18. Защитный хук без переноса — отказ до остановки. Группы названы ещё в dry-run.
read -r lab home <<<"$(real_lab 18)"
ws="$lab/$AG/.claude"
chan "$lab" 'TELEGRAM_MULTICHAT_ENABLED=true'
sw "$lab" "$home" true codex --dry-run
check "группы: dry-run -> rc 0" eq "$?" "0"
check "группы: dry-run называет агента" says "$AG: группы на Codex не принимаются"
hook='{"type":"command","command":"python3 ${HOME}/zz/my-guard.py --token=ZZSECRET"}'
jq --argjson h "$hook" '.hooks.PreToolUse += [{matcher:"*",hooks:[$h]}]' \
  "$ws/settings.json" > "$TMP/s.json" && cp "$TMP/s.json" "$ws/settings.json"
unitctl_log
sw "$lab" "$home" "$TMP/unitctl-one" codex
check "защитный хук: rc 1" eq "$?" "1"
check "защитный хук: назван" says "my-guard.py"
check "защитный хук: аргументы команды не выводятся" eq "$(grep -c ZZSECRET "$OUT")" "0"
check "защитный хук: агента не останавливали" eq "$(wc -l < "$TMP/unitctl-one.log")" "0"
check "защитный хук: swarm.env прежний" eq "$(harness_of "$lab")" "claude"
sw "$lab" "$home" true codex --dry-run
check "защитный хук: dry-run тоже отказывает" eq "$?" "1"
# Хук перенесён, но владелец его не подтвердил (терминала нет, флага нет) — тоже отказ.
cmd="python3 -I $home/zz/my-guard.py --token=ZZSECRET --codex"
chan "$lab" "CODEX_REQUIRED_HOOK=\"$cmd\""
mkdir -p "$lab/$AG/.codex"
jq -n --arg c "$cmd" '{hooks:{PreToolUse:[{matcher:"",hooks:[{type:"command",command:$c}]}]}}' \
  > "$lab/$AG/.codex/hooks.json"
sw "$lab" "$home" "$TMP/unitctl-one" codex
check "хук без подтверждения: rc 1" eq "$?" "1"
check "хук без подтверждения: сказано, что делать" says "--trust-hook"
check "хук без подтверждения: агента не останавливали" eq "$(wc -l < "$TMP/unitctl-one.log")" "0"

# 19. Своя правка в плагине — отказ с командой; --refresh-files приводит к репозиторию, прежнее
#     в бэкапе. Личный скрипт агента, которого в репозитории нет, не мешает и остаётся.
read -r lab home <<<"$(real_lab 19)"
ws="$lab/$AG/.claude"; plug="$ws/labops-tg-plugin/plugin/src/server.ts"
echo '// ZZ-OWN-EDIT' >> "$plug"; echo 'echo личный' > "$ws/scripts/zz-personal.sh"
unitctl_log
sw "$lab" "$home" "$TMP/unitctl-one" codex --agent "$AG"
check "своя правка плагина: rc 1" eq "$?" "1"
check "своя правка плагина: файл назван" says "labops-tg-plugin/plugin/src/server.ts"
check "своя правка плагина: точная команда" \
  says "switch-harness.sh codex --agent $AG --refresh-files"
check "своя правка плагина: агента не останавливали" eq "$(wc -l < "$TMP/unitctl-one.log")" "0"
sw "$lab" "$home" true codex --agent "$AG" --refresh-files
check "--refresh-files: rc 0" eq "$?" "0"
check "--refresh-files: плагин как в репозитории" cmp "$plug" "$REPO/tg-plugin/plugin/src/server.ts"
saved="$(tar -xzOf "$lab"/shared/backups/*/"$AG.tgz" \
  "$AG/.claude/labops-tg-plugin/plugin/src/server.ts" | tail -n 1)"
check "--refresh-files: прежнее в бэкапе" eq "$saved" "// ZZ-OWN-EDIT"
check "личный скрипт на месте" eq "$(cat "$ws/scripts/zz-personal.sh")" "echo личный"

# 20. Агент без плагина канала: на codex запускать нечего — отказ до остановки.
read -r lab home <<<"$(real_lab 20 noplugin)"
unitctl_log
sw "$lab" "$home" "$TMP/unitctl-one" codex
check "нет плагина: rc 1" eq "$?" "1"
check "нет плагина: агента не останавливали" eq "$(wc -l < "$TMP/unitctl-one.log")" "0"

# --- Откат ------------------------------------------------------------------------------------
# 21. Память, записанная до остановки (вход в подписку длится минуты), откат не теряет. Рабочие
#     папки в архив не входят, но после отката на месте.
read -r lab home <<<"$(real_lab 21)"
ws="$lab/$AG/.claude"; mkdir -p "$ws/chats/work"; echo big > "$ws/chats/work/data"
chmod 666 "$ws/core/USER.md"   # права шире umask: распаковка без -p их урезала бы
cat > "$TMP/unitctl-late" <<SH
#!/usr/bin/env bash
# Первая остановка дописывает память, как это делает хук Stop; запуск всегда неудачен.
if [ "\$1" = stop ] && [ ! -e "$TMP/late" ]; then touch "$TMP/late"; echo ZZ-LATE >> "$ws/core/USER.md"; fi
[ "\$1" = stop ]
SH
chmod +x "$TMP/unitctl-late"
sw "$lab" "$home" "$TMP/unitctl-late" codex
check "сбой запуска: rc 1" eq "$?" "1"
check "сбой запуска: не поднялся и на прежнем — сказано прямо" says "НЕ РАБОТАЮТ: $AG"
check "память, записанная при остановке, цела" eq "$(grep -c ZZ-LATE "$ws/core/USER.md")" "1"
check "права файла после отката прежние" eq "$(stat -c %a "$ws/core/USER.md")" "666"
check "рабочая папка на месте" eq "$(cat "$ws/chats/work/data")" "big"
check "рабочей папки нет в архиве" \
  eq "$(tar -tzf "$lab"/shared/backups/*/"$AG.tgz" | grep -c '/.claude/chats/')" "0"

# 22. Прерывание посреди перевода — откат, а не агент с чужими файлами.
read -r lab home <<<"$(real_lab 22)"
cat > "$TMP/unitctl-kill" <<SH
#!/usr/bin/env bash
if [ "\$1" = restart ] && [ ! -e "$TMP/killed" ]; then touch "$TMP/killed"; kill -TERM "\$PPID"; fi
exit 0
SH
chmod +x "$TMP/unitctl-kill"
sw "$lab" "$home" "$TMP/unitctl-kill" codex
check "прерывание: rc 1" eq "$?" "1"
check "прерывание: swarm.env возвращён" eq "$(harness_of "$lab")" "claude"
check "прерывание: конфига codex нет" \
  eq "$([ -e "$lab/$AG/.codex/config.toml" ] && echo y || echo n)" "n"

# --- Туда и обратно ---------------------------------------------------------------------------
# systemctl с памятью: enabled/active юнита прокси — файлы.
cat > "$TMP/unit-mem" <<SH
#!/usr/bin/env bash
U="$TMP/unit"; echo "\$*" >> "\$U.log"; a="\$2"
case "\$*" in *pii-proxy@*) ;; *) exit 0 ;; esac
case "\$a" in
  is-enabled) [ -e "\$U.enabled" ] ;;
  is-active) [ -e "\$U.active" ] ;;
  enable) touch "\$U.enabled"; [ "\$3" != --now ] || touch "\$U.active" ;;
  disable) rm -f "\$U.enabled"; [ "\$3" != --now ] || rm -f "\$U.active" ;;
  restart) [ ! -e "\$U.restart-fails" ] && touch "\$U.active" ;;
  start) touch "\$U.active" ;;
  stop) rm -f "\$U.active" ;;
esac
SH
chmod +x "$TMP/unit-mem"
round() {   # <lab> <home> <харнес> <SWITCH_UNITCTL>
  CLAUDE_LAB="$1" HOME="$2" SKIP_LOGIN=1 SKIP_RUNTIME_INSTALL=1 SWITCH_UNITCTL="$4" \
    PII_RUNTIME_DIR="$2/rt" PII_CONFIG_DIR="$2/cfg" PII_UNIT_DIR="$2/units" PII_SKIP_BUILD=1 \
    PII_SYSTEMCTL="$TMP/unit-mem" PII_TESSERACT_CMD="$TMP/none" \
    bash "$SWITCH" "$3" >"$OUT" 2>&1 </dev/null
}
tree() {   # <папка>: типы, права, ссылки и суммы всего, кроме state и logs
  (cd "$1" || exit 1
   find . \( -path ./state -o -path ./logs \) -prune -o -printf '%y %m %p %l\n' | sort
   find . \( -path ./state -o -path ./logs \) -prune -o -type f -print0 | sort -z | xargs -0 sha256sum)
}
upstream_of() { sed -n 's/^PII_PROXY_UPSTREAM=//p' "$1/$AG/.claude/secrets/pii-proxy.env"; }

# 23. Прокси был и работал: после возврата снова смотрит на Claude, файлы прежние побайтно. Дважды.
read -r lab home <<<"$(real_lab 23)"
ws="$lab/$AG/.claude"; mkdir -p "$ws/secrets"; chmod 700 "$ws/secrets"
printf 'PII_PROXY_PORT=6377\nPII_PROXY_UPSTREAM=https://api.anthropic.com\n' \
  > "$ws/secrets/pii-proxy.env"
chmod 600 "$ws/secrets/pii-proxy.env"
touch "$TMP/unit.enabled" "$TMP/unit.active"
tree "$ws" > "$TMP/tree.a"
for n in 1 2; do
  round "$lab" "$home" codex true
  check "круг $n: на codex -> rc 0" eq "$?" "0"
  check "круг $n: прокси на ChatGPT" eq "$(upstream_of "$lab")" "https://chatgpt.com"
  : > "$TMP/unit.log"
  round "$lab" "$home" claude true
  check "круг $n: на claude -> rc 0" eq "$?" "0"
  check "круг $n: прокси на Claude" eq "$(upstream_of "$lab")" "https://api.anthropic.com"
  check "круг $n: процесс прокси перезапущен" \
    eq "$(grep -c -- 'restart labops-pii-proxy@' "$TMP/unit.log")" "1"
  tree "$ws" > "$TMP/tree.b"
  check "круг $n: папка агента прежняя побайтно" diff "$TMP/tree.a" "$TMP/tree.b"
  check "круг $n: config.toml отложен" \
    eq "$([ -e "$lab/$AG/.codex/config.toml" ] && echo y || echo n)" "n"
done

# 24. Нестандартный адрес прокси не трогаем ни туда, ни обратно.
sed -i 's|^PII_PROXY_UPSTREAM=.*|PII_PROXY_UPSTREAM=https://gw.example|' "$ws/secrets/pii-proxy.env"
round "$lab" "$home" codex true; round "$lab" "$home" claude true
check "нестандартный адрес прежний" eq "$(upstream_of "$lab")" "https://gw.example"

# 25. Сбой возврата: откат на codex возвращает и адрес прокси, и config.toml.
sed -i 's|^PII_PROXY_UPSTREAM=.*|PII_PROXY_UPSTREAM=https://api.anthropic.com|' \
  "$ws/secrets/pii-proxy.env"
round "$lab" "$home" codex true
round "$lab" "$home" claude false
check "сбой возврата: rc 1" eq "$?" "1"
check "сбой возврата: прокси снова на ChatGPT" eq "$(upstream_of "$lab")" "https://chatgpt.com"
check "сбой возврата: config.toml на месте" \
  eq "$([ -f "$lab/$AG/.codex/config.toml" ] && echo y)" "y"
check "сбой возврата: харнес прежний" eq "$(harness_of "$lab")" "codex"

# 25а. Прокси не перезапустился и держит прежний адрес: это сбой, а не «Готово».
round "$lab" "$home" claude true
touch "$TMP/unit.restart-fails"
round "$lab" "$home" codex true
check "прокси не перезапущен: rc 1" eq "$?" "1"
check "прокси не перезапущен: адрес в файле прежний" \
  eq "$(upstream_of "$lab")" "https://api.anthropic.com"
check "прокси не перезапущен: харнес прежний" eq "$(harness_of "$lab")" "claude"
rm -f "$TMP/unit.restart-fails"

# 26. Прокси у агента не было: после возврата нет ни env-файла, ни включённого юнита.
rm -f "$TMP/unit.enabled" "$TMP/unit.active"
read -r lab home <<<"$(real_lab 26)"
ws="$lab/$AG/.claude"; tree "$ws" > "$TMP/tree.a"
round "$lab" "$home" codex true
check "без прокси: на codex юнит работает" eq "$([ -e "$TMP/unit.active" ] && echo y)" "y"
round "$lab" "$home" claude true
check "без прокси: юнит выключен" \
  eq "$(ls "$TMP/unit.enabled" "$TMP/unit.active" 2>/dev/null | wc -l)" "0"
tree "$ws" > "$TMP/tree.b"
check "без прокси: папка агента прежняя побайтно" diff "$TMP/tree.a" "$TMP/tree.b"

echo "switch-harness-roundtrip.test.sh: $PASS ok, $FAIL fail"
[ "$FAIL" -eq 0 ]
