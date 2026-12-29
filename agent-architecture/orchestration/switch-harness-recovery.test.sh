#!/usr/bin/env bash
# Тесты switch-harness.sh: откат и --recover не теряют ни файлов, ни памяти и не выдают
# незавершённый откат за удачный. Юниты, вход и прокси замоканы.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"          # orchestration
ROOT="$(cd "$HERE/.." && pwd)"                 # agent-architecture
SWITCH="$HERE/switch-harness.sh"
# shellcheck source=lib/switch-harness-fixture.sh
. "$HERE/lib/switch-harness-fixture.sh"
OUT="$TMP/out"
says() { grep -qF -- "$1" "$OUT" || { echo "  нет в выводе: $1" >&2; return 1; }; }
hides() { ! grep -qF -- "$1" "$OUT" || { echo "  лишнее в выводе: $1" >&2; return 1; }; }
sw() {   # <lab> <home> <SWITCH_UNITCTL> <аргументы…>
  CLAUDE_LAB="$1" HOME="$2" SKIP_LOGIN=1 SKIP_PII_PROXY=1 SKIP_RUNTIME_INSTALL=1 \
    SWITCH_UNITCTL="$3" PATH="$TMP/bin:$PATH" bash "$SWITCH" "${@:4}" >"$OUT" 2>&1 </dev/null
}
marker() { printf '%s/shared/harness-switch.running' "$1"; }
mkdir -p "$TMP/bin"
REAL_TAR="$(command -v tar)"
# Распаковка архива агента обрывается, пока лежит файл tar-broken.
cat > "$TMP/bin/tar" <<SH
#!/usr/bin/env bash
case "\$*" in
  *-xpzf*|*-xzf*) if [ -e "$TMP/tar-broken" ]; then exit 2; fi ;;
esac
exec "$REAL_TAR" "\$@"
SH
chmod +x "$TMP/bin/tar"
# unit <тело для restart> — подмена управления агентом; первый restart делает заданное.
unit() {
  rm -f "$TMP/unit.done"
  printf '#!/usr/bin/env bash\n[ "$1" = restart ] || exit 0\n[ ! -e "%s" ] || exit 0\ntouch "%s"\n%s\n' \
    "$TMP/unit.done" "$TMP/unit.done" "$1" > "$TMP/unit"
  chmod +x "$TMP/unit"
}

# 1. Плагин отстал и обновляется, в checkout перевода модулей нет: рабочая ссылка агента цела и
#    после перевода, и после отката.
read -r lab home <<<"$(real_lab 1)"
ws="$lab/$AG/.claude"; link="$ws/labops-tg-plugin/plugin/node_modules"
rm -f "$ws/labops-tg-plugin/plugin/package.json"
unit 'exit 1'
sw "$lab" "$home" "$TMP/unit" codex
check "обновление и откат: rc 1" eq "$?" "1"
check "обновление и откат: ссылка модулей прежняя" eq "$(readlink "$link")" "$TMP/modules"
sw "$lab" "$home" true codex
check "обновление плагина: rc 0" eq "$?" "0"
check "обновление плагина: файл вернулся" \
  eq "$([ -f "$ws/labops-tg-plugin/plugin/package.json" ] && echo y)" "y"
check "обновление плагина: ссылка модулей прежняя" eq "$(readlink "$link")" "$TMP/modules"

# 2. Архив при откате не распаковался: папка агента целая, вывод честный, --recover доделывает.
read -r lab home <<<"$(real_lab 2)"
ws="$lab/$AG/.claude"; count() { find "$ws" -type f ! -path '*/state/*' | wc -l; }
rm -f "$home/none"; sum="$(sha256sum < "$ws/CLAUDE.md")"
unit "touch '$TMP/tar-broken'; exit 1"
sw "$lab" "$home" "$TMP/unit" codex
check "архив не распаковался: rc 1" eq "$?" "1"
check "архив не распаковался: сказано прямо" says "откат НЕ ЗАВЕРШЁН"
check "архив не распаковался: не выдан за откат" hides "переход откатан"
check "архив не распаковался: личность на месте" eq "$(sha256sum < "$ws/CLAUDE.md")" "$sum"
check "архив не распаковался: память на месте" \
  eq "$(grep -c ФАКТ-ПАМЯТИ-SW-4242 "$ws/core/USER.md")" "1"
sw "$lab" "$home" true codex
check "после сбоя обычный запуск отказывает" eq "$?" "1"
check "после сбоя обычный запуск называет --recover" says "--recover"
rm -f "$TMP/tar-broken"
echo ПОСЛЕ-СБОЯ >> "$ws/core/passive/decisions.md"
sw "$lab" "$home" true --recover
check "--recover: rc 0" eq "$?" "0"
check "--recover: созданного переводом нет" \
  eq "$([ -e "$ws/AGENTS.md" ] || [ -e "$ws/AGENTS.src.md" ] && echo y || echo n)" "n"
check "--recover: память после сбоя цела" \
  eq "$(grep -c ПОСЛЕ-СБОЯ "$ws/core/passive/decisions.md")" "1"
check "--recover: ссылка модулей цела" \
  eq "$(readlink "$ws/labops-tg-plugin/plugin/node_modules")" "$TMP/modules"
check "--recover: отметки нет" eq "$([ -e "$(marker "$lab")" ] && echo y || echo n)" "n"

# 3. Агент успел поработать на Codex и записал память, затем откат: запись не теряется.
read -r lab home <<<"$(real_lab 3)"
ws="$lab/$AG/.claude"
unit "sleep 0.1; echo НА-CODEX >> '$ws/core/passive/decisions.md'
echo НА-CODEX >> '$ws/core/USER.md'; exit 1"
sw "$lab" "$home" "$TMP/unit" codex
check "память нового харнеса: rc 1" eq "$?" "1"
check "память нового харнеса: запись возвращена" \
  eq "$(grep -c НА-CODEX "$ws/core/passive/decisions.md")" "1"
check "память нового харнеса: сказано о ней" says "сохранена память, записанная на codex"
check "приспособленный файл — прежний" eq "$(grep -c НА-CODEX "$ws/core/USER.md")" "0"
check "приспособленный файл — новая версия рядом" \
  eq "$(cat "$ws"/core/USER.codex-*.md | grep -c НА-CODEX)" "1"

# 4. kill -9 посреди перевода: следующий запуск не говорит «делать нечего», --recover возвращает.
read -r lab home <<<"$(real_lab 4)"
ws="$lab/$AG/.claude"
unit 'kill -9 "$PPID"'
sw "$lab" "$home" "$TMP/unit" codex
check "kill -9: перевод оборван" eq "$(harness_of "$lab")" "codex"
sw "$lab" "$home" true codex
check "kill -9: повторный запуск отказывает" eq "$?" "1"
check "kill -9: назван --recover" says "--recover"
lab_sum() { (cd "$lab" && find . -type f -print0 | sort -z | xargs -0 sha256sum | sha256sum); }
before="$(lab_sum)"; : > "$TMP/unit.log"
printf '#!/usr/bin/env bash\necho "$1" >> "%s"\n' "$TMP/unit.log" > "$TMP/unit-log"
chmod +x "$TMP/unit-log"
sw "$lab" "$home" "$TMP/unit-log" --recover --dry-run
check "--recover --dry-run: rc 0" eq "$?" "0"
check "--recover --dry-run: план назван" says "вернуть на claude"
check "--recover --dry-run: агента не трогали" eq "$(wc -l < "$TMP/unit.log")" "0"
check "--recover --dry-run: файлы прежние" eq "$(lab_sum)" "$before"
sw "$lab" "$home" true --recover --agent "$AG"
check "--recover с --agent: отказ" eq "$?" "1"
# Пока замок держит другой процесс, ни перевод, ни восстановление, ни план не начинаются.
exec {held}>> "$lab/shared/harness-switch.lock"; flock -n "$held"
for args in "--recover" "codex" "codex --dry-run"; do
  # shellcheck disable=SC2086
  sw "$lab" "$home" "$TMP/unit-log" $args {held}>&-
  check "замок занят ($args): rc 1" eq "$?" "1"
  check "замок занят ($args): причина" says "уже идёт"
done
check "замок занят: агента не трогали" eq "$(wc -l < "$TMP/unit.log")" "0"
exec {held}>&-
sw "$lab" "$home" true --recover
check "kill -9: --recover -> rc 0" eq "$?" "0"
check "kill -9: харнес возвращён" eq "$(harness_of "$lab")" "claude"
check "kill -9: файлов codex нет" eq "$([ -e "$ws/AGENTS.src.md" ] && echo y || echo n)" "n"
sw "$lab" "$home" true --recover
check "--recover без оборванного перевода: rc 0" eq "$?" "0"

# 5. Модулей нет ни у агента, ни в checkout: отказ до остановки. Удачный перевод отметки не оставляет.
read -r lab home <<<"$(real_lab 5)"
ws="$lab/$AG/.claude"
sw "$lab" "$home" true codex
check "удачный перевод: отметки нет" eq "$([ -e "$(marker "$lab")" ] && echo y || echo n)" "n"
sw "$lab" "$home" true claude
if [ ! -d "$REPO/tg-plugin/plugin/node_modules/" ]; then
  rm -f "$ws/labops-tg-plugin/plugin/node_modules"
  sw "$lab" "$home" true codex
  check "нет модулей: rc 1" eq "$?" "1"
  check "нет модулей: причина названа" says "нет node_modules"
  check "нет модулей: харнес прежний" eq "$(harness_of "$lab")" "claude"
fi

echo "switch-harness-recovery.test.sh: $PASS ok, $FAIL fail"
[ "$FAIL" -eq 0 ]
