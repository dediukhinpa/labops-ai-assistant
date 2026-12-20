#!/usr/bin/env bash
# Тест установки помощника порта 443: определение пользователя, правило sudoers,
# атомарная установка, отказ при испорченном visudo, аргументы самого помощника.
# Гоняется не от root: пути подменены LABOPS_CONNECT_PORT_*, которые библиотека
# принимает только вне root (от root они игнорируются — иначе тест писал бы в /usr/local).
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ORCH="$(cd "$HERE/.." && pwd)"
SRC_HELPER="$ORCH/labops-connect-port"
# TMP — только из mktemp -d (не из окружения и не из аргумента); сбой mktemp завершает тест.
TMP="$(mktemp -d)" || exit 1
trap 'rm -rf -- "${TMP:?}"' EXIT

fail() { echo "FAIL: $1"; exit 1; }

[ "$(id -u)" -ne 0 ] || { echo "connect-port: пропуск — тест не гоняется от root"; exit 0; }
[ -f "$SRC_HELPER" ] || fail "нет $SRC_HELPER"

# Подмена путей ДО подключения библиотеки (она читает их при загрузке).
export LABOPS_CONNECT_PORT_HELPER="$TMP/sbin/labops-connect-port"
export LABOPS_CONNECT_PORT_SUDOERS_DIR="$TMP/sudoers.d"
mkdir -p "$TMP/sudoers.d" "$TMP/bin"
# Подставной visudo: «исправный» всегда принимает, «испорченный» всегда отвергает.
printf '#!/bin/sh\nexit 0\n' > "$TMP/bin/visudo-ok"
printf '#!/bin/sh\necho "syntax error" >&2\nexit 1\n' > "$TMP/bin/visudo-bad"
chmod +x "$TMP/bin/visudo-ok" "$TMP/bin/visudo-bad"
export LABOPS_CONNECT_PORT_VISUDO="$TMP/bin/visudo-ok"

# shellcheck source=connect-port.sh
. "$HERE/connect-port.sh"
SUDO=""

AGENT_A="daemon"; AGENT_B="nobody"

# ── 1. Определение пользователя (R10) ────────────────────────────
EMPTY="$TMP/empty"; ONE="$TMP/one"; TWO="$TMP/two"; STALE="$TMP/stale"
mkdir -p "$EMPTY" "$ONE" "$TWO" "$STALE"
touch "$ONE/labops-agent-systemd-$AGENT_A" "$ONE/README"
touch "$TWO/labops-agent-systemd-$AGENT_A" "$TWO/labops-agent-systemd-$AGENT_B"
touch "$STALE/labops-agent-systemd-no-such-user-x" "$STALE/labops-agent-systemd-root"

# check_user <что> <ожидание или -> <явный> <запустивший> <каталог>
check_user() {
  local got
  got="$(connect_port_resolve_user "$3" "$4" "$5")" || got="-"
  [ "$got" = "$2" ] || fail "$1: ожидали «$2», получили «$got»"
}
check_user "чистый root, рой один"            "$AGENT_A" ""         ""         "$ONE"
check_user "sudo от root"                     "$AGENT_A" ""         "root"     "$ONE"
check_user "явный важнее найденного"          "$AGENT_B" "$AGENT_B" ""         "$ONE"
check_user "sudo от админа, агенты другие"    "$AGENT_A" ""         "$AGENT_B" "$ONE"
check_user "роя ещё нет, запуск через sudo"   "-"        ""         "$AGENT_B" "$EMPTY"
check_user "роя нет, явный аргумент работает" "$AGENT_B" "$AGENT_B" "$AGENT_A" "$EMPTY"
check_user "роя нет, sudo от админа"          "-"        ""         "$AGENT_A" "$EMPTY"
check_user "роёв два, запустил один из них"   "$AGENT_B" ""         "$AGENT_B" "$TWO"
check_user "роёв два, чистый root"            "-"        ""         ""         "$TWO"
check_user "роя нет, чистый root"             "-"        ""         ""         "$EMPTY"
check_user "удалённый и root не в счёт"       "-"        ""         ""         "$STALE"

# ── 2. Правило: одна строка, без звёздочек и аргументов ──────────
rule="$(connect_port_rule "$AGENT_A")"
[ "$(printf '%s\n' "$rule" | grep -vc '^#')" -eq 1 ] || fail "правило не из одной строки: $rule"
printf '%s\n' "$rule" | grep -v '^#' | grep -q '\*' && fail "в правиле звёздочка: $rule"
printf '%s\n' "$rule" | grep -qx "$AGENT_A ALL=(root) NOPASSWD: $CONNECT_PORT_HELPER" \
  || fail "правило не на помощника: $rule"
REAL_VISUDO="$(command -v visudo || true)"
if [ -n "$REAL_VISUDO" ]; then
  printf '%s\n' "$rule" > "$TMP/rule"
  "$REAL_VISUDO" -cf "$TMP/rule" >/dev/null 2>&1 || fail "настоящий visudo не принял правило"
fi

# ── 3. Установка ─────────────────────────────────────────────────
RULE_FILE="$CONNECT_PORT_SUDOERS_DIR/labops-connect-port-$AGENT_A"
connect_port_install "$AGENT_A" "$SRC_HELPER" >"$TMP/out" 2>&1 \
  || fail "установка упала: $(cat "$TMP/out")"
[ -x "$CONNECT_PORT_HELPER" ] || fail "помощник не установлен"
[ "$(stat -c %a "$CONNECT_PORT_HELPER")" = "755" ] || fail "права помощника не 755"
cmp -s "$SRC_HELPER" "$CONNECT_PORT_HELPER" || fail "помощник отличается от источника"
[ "$(stat -c %a "$RULE_FILE")" = "440" ] || fail "права правила не 440"
cmp -s <(connect_port_rule "$AGENT_A") "$RULE_FILE" || fail "содержимое правила не то"
ls -A "$TMP/sudoers.d" "$TMP/sbin" | grep -q '^\.labops-connect-port\.new' \
  && fail "остались временные файлы"

# Повторный запуск: те же файлы, без ошибок.
connect_port_install "$AGENT_A" "$SRC_HELPER" >"$TMP/out" 2>&1 || fail "повтор упал"
[ "$(ls "$TMP/sudoers.d" | grep -c '^labops-connect-port-')" -eq 1 ] || fail "повтор размножил файлы"

# Второй пользователь: свой отдельный файл, первый не тронут.
connect_port_install "$AGENT_B" "$SRC_HELPER" >/dev/null 2>&1 || fail "второй пользователь"
[ -f "$CONNECT_PORT_SUDOERS_DIR/labops-connect-port-$AGENT_B" ] || fail "нет файла второго"
[ -f "$RULE_FILE" ] || fail "файл первого пропал"

# Готовые каталоги не меняют права (С5): sudoers.d 0750 и каталог помощника 0700 остаются.
reset_dirs_modes() {
  rm -rf -- "${TMP:?}/sbin" "${TMP:?}/sudoers.d"
  mkdir -p -- "${TMP:?}/sbin" "${TMP:?}/sudoers.d"
  chmod 750 "${TMP:?}/sudoers.d"
  chmod 700 "${TMP:?}/sbin"
}
reset_dirs_modes
connect_port_install "$AGENT_A" "$SRC_HELPER" >"$TMP/out" 2>&1 || fail "установка в готовые каталоги: $(cat "$TMP/out")"
[ "$(stat -c %a "$TMP/sudoers.d")" = "750" ] || fail "права готового sudoers.d изменены"
[ "$(stat -c %a "$TMP/sbin")" = "700" ] || fail "права готового каталога помощника изменены"
# Нет каталога - создаётся с 0755.
rm -rf -- "${TMP:?}/sbin"
connect_port_install "$AGENT_A" "$SRC_HELPER" >/dev/null 2>&1 || fail "установка без каталога"
[ "$(stat -c %a "$TMP/sbin")" = "755" ] || fail "созданный каталог помощника не 0755"

# ── 4. Отказы: ничего не установлено ─────────────────────────────
# reset_dirs — чистит только подкаталоги собственного временного каталога теста.
reset_dirs() {
  rm -rf -- "${TMP:?}/sbin"
  rm -rf -- "${TMP:?}/sudoers.d"
  mkdir -p -- "${TMP:?}/sudoers.d"
}
reset_dirs
nothing_installed() { [ ! -e "$CONNECT_PORT_HELPER" ] && [ -z "$(ls -A "$TMP/sudoers.d")" ]; }

CONNECT_PORT_VISUDO="$TMP/bin/visudo-bad"
connect_port_install "$AGENT_A" "$SRC_HELPER" >"$TMP/out" 2>&1 && fail "испорченный visudo принят"
nothing_installed || fail "испорченный visudo: что-то установлено"
grep -q 'visudo' "$TMP/out" || fail "нет объяснения про visudo"
CONNECT_PORT_VISUDO="$TMP/bin/visudo-ok"

for bad in "root" "" "no such user" "../x" "a;b" "no-such-user-zz"; do
  connect_port_install "$bad" "$SRC_HELPER" >/dev/null 2>&1 && fail "принят пользователь «$bad»"
done
nothing_installed || fail "после плохих имён что-то установлено"

connect_port_install "$AGENT_A" "$TMP/нет-такого" >/dev/null 2>&1 \
  && fail "принят отсутствующий источник"
saved_py="$CONNECT_PORT_PYTHON"; CONNECT_PORT_PYTHON="$TMP/нет-python"
connect_port_install "$AGENT_A" "$SRC_HELPER" >/dev/null 2>&1 && fail "принято без python"
CONNECT_PORT_PYTHON="$saved_py"
nothing_installed || fail "после отказов что-то установлено"

# ── 5. Подмена путей разрешена только вне root ───────────────────
grep -q 'id -u)" -ne 0 \]; then' "$HERE/connect-port.sh" || fail "подмена путей не ограничена"

# От root visudo и пути из окружения не читаются: сброс стоит до условия «не root».
grep -B1 -A2 'connect_port_paths_init() {' "$HERE/connect-port.sh" | grep -q 'CONNECT_PORT_VISUDO=""' \
  || fail "CONNECT_PORT_VISUDO не сбрасывается явно"
# Остатки временных файлов после установки и после отказа.
[ -z "$(find "$TMP" -name '.labops-connect-port.new.*' | head -1)" ] || fail "остались временные"

# ── 6. connect-port-setup.sh в тестовом режиме ───────────────────
SETUP="$ORCH/connect-port-setup.sh"
out="$(bash "$SETUP" "$AGENT_A" 2>&1)" || fail "setup с аргументом упал: $out"
[ -f "$RULE_FILE" ] || fail "setup не записал правило"
reset_dirs
out="$(env -u SUDO_USER -u AGENT_OS_USER bash "$SETUP" 2>&1)" && fail "setup без пользователя прошёл"
printf '%s' "$out" | grep -q 'аргументом' || fail "setup не объяснил, что передать: $out"
nothing_installed || fail "setup без пользователя что-то установил"
touch "$TMP/sudoers.d/labops-agent-systemd-$AGENT_A"
out="$(env -u SUDO_USER -u AGENT_OS_USER bash "$SETUP" 2>&1)" || fail "setup по файлам роя: $out"
[ -f "$RULE_FILE" ] || fail "setup по файлам роя не записал правило"
out="$(AGENT_OS_USER="$AGENT_B" bash "$SETUP" 2>&1)" || fail "setup по AGENT_OS_USER: $out"
[ -f "$CONNECT_PORT_SUDOERS_DIR/labops-connect-port-$AGENT_B" ] || fail "AGENT_OS_USER не учтён"

# ── 7. Помощник: аргументы и stdin (порт 443 здесь не открываем) ──
# hrc <ожидаемый код> <что проверяем> <stdin> <аргументы...> — код ловим явно (set -e).
hrc() {
  local want="$1" what="$2" input="$3" rc=0
  shift 3
  env -i PATH=/usr/bin:/bin "$SRC_HELPER" "$@" <"$input" >/dev/null 2>&1 || rc=$?
  [ "$rc" -eq "$want" ] || fail "$what: код $rc вместо $want"
}
hrc 2 "без аргументов не отказал" /dev/null
hrc 2 "порт 80 принят" /dev/null 80
hrc 2 "два аргумента приняты" /dev/null 443 443
hrc 2 "пустой аргумент принят" /dev/null ""
hrc 2 "регистр аргумента не проверен" /dev/null CHECK
hrc 0 "check не вернул 0" /dev/null check
hrc 2 "stdin=/dev/null принят" /dev/null 443
hrc 2 "stdin=файл принят" "$SRC_HELPER" 443
rc=0; printf x | env -i PATH=/usr/bin:/bin "$SRC_HELPER" 443 >/dev/null 2>&1 || rc=$?
[ "$rc" -eq 2 ] || fail "stdin=pipe принят (код $rc)"
python3 - "$SRC_HELPER" <<'PY' || fail "stdin=unix-сокет отвергнут как не сокет"
import socket, subprocess, sys
a, b = socket.socketpair()
rc = subprocess.run([sys.argv[1], "443"], stdin=b, capture_output=True, env={}).returncode
# Без root порт 443 не открыть (4) либо он занят (3): важно, что не «не сокет» (2).
ok = rc in (0, 3, 4)
# Чужой порт отвергается даже при верном сокете на stdin.
for bad in ("80", "8443", "0", "443 "):
    a2, b2 = socket.socketpair()
    ok = ok and subprocess.run([sys.argv[1], bad], stdin=b2, capture_output=True,
                               env={}).returncode == 2
sys.exit(0 if ok else 1)
PY
[ "$(head -1 "$SRC_HELPER")" = '#!/usr/bin/python3 -I' ] || fail "нет -I в shebang помощника"
grep -q 'setsockopt(.*SO_REUSEPORT' "$SRC_HELPER" && fail "в помощнике SO_REUSEPORT"

# ── 8. install.sh: оба пути вызывают установку, предупреждение — последней строкой ──
INSTALL="$ORCH/../install.sh"
[ "$(grep -c '^ *grant_connect_port ' "$INSTALL")" -ge 2 ] || fail "install.sh: не оба пути"
[ "$(grep -v '^[[:space:]]*$' "$INSTALL" | tail -1)" = "connect_port_final_notice" ] \
  || fail "install.sh: предупреждение не в самом конце"
bash -n "$INSTALL" || fail "install.sh: синтаксис"

# Предупреждение: функция вырезается из install.sh и гоняется с подставным connect_port_granted.
notice_fn="$(sed -n '/^connect_port_final_notice() {/,/^}/p' "$INSTALL")"
[ -n "$notice_fn" ] || fail "нет connect_port_final_notice"
run_notice() {  # <yes|no> — есть ли право
  bash -c '
    UI_WARN=""; UI_BOLD=""; UI_RESET=""; MODE=full; REPO_DIR=/srv/repo/agent-architecture
    GRANTED="$1"; connect_port_is_root() { return 1; }
    connect_port_granted() { [ "$GRANTED" = yes ]; }
    '"$notice_fn"'
    connect_port_final_notice
  ' _ "$1" 2>&1
}
[ -z "$(run_notice yes)" ] || fail "право есть, а предупреждение печатается"
out="$(run_notice no)"
want="sudo bash /srv/repo/agent-architecture/orchestration/connect-port-setup.sh $(id -un)"
printf '%s' "$out" | grep -qF "$want" || fail "в предупреждении нет точной команды: $out"
printf '%s' "$out" | grep -q 'ChatGPT / claude.ai' || fail "нет пояснения про прежний путь"
out="$(LABOPS_DIRECT_CONNECT=off run_notice no)"
[ -z "$out" ] || fail "выключатель LABOPS_DIRECT_CONNECT=off не учтён"

# Установка целиком от root (М3): право не выдавалось, предупреждение нужно и там.
root_fns="$(sed -n '/^connect_port_granted_for() {/,/^}/p' "$INSTALL")"
[ -n "$root_fns" ] || fail "нет connect_port_granted_for"
run_root_notice() {  # <yes|no> <пользователь или пусто> — право у пользователя агентов
  bash -c '
    UI_WARN=""; UI_BOLD=""; UI_RESET=""; MODE=full; REPO_DIR=/srv/repo/agent-architecture
    GRANTED="$1"; AGENT_OS_USER="$2"
    connect_port_is_root() { return 0; }
    connect_port_granted() { echo "проверка от root недопустима" >&2; return 0; }
    connect_port_granted_for() { [ "$GRANTED" = yes ]; }
    '"$notice_fn"'
    connect_port_final_notice
  ' _ "$1" "$2" 2>&1
}
out="$(run_root_notice no "$AGENT_A")"
printf '%s' "$out" | grep -qF "connect-port-setup.sh $AGENT_A" \
  || fail "root, пользователь известен: нет команды с ним: $out"
out="$(run_root_notice no "")"
printf '%s' "$out" | grep -qF "connect-port-setup.sh <пользователь-агентов>" \
  || fail "root, пользователь неизвестен: нет подсказки: $out"
[ -z "$(run_root_notice yes "$AGENT_A")" ] || fail "root: право есть, а предупреждение печатается"
[ -z "$(LABOPS_DIRECT_CONNECT=off run_root_notice no "$AGENT_A")" ] \
  || fail "root: выключатель не учтён"
# Сама проверка от имени пользователя: не root-проход sudo и не пустое имя.
bash -c '
  CONNECT_PORT_HELPER=/bin/true
  '"$root_fns"'
  connect_port_granted_for ""' && fail "пустой пользователь признан имеющим право"

echo "OK: connect-port — проверки пройдены"
