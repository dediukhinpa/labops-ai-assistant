#!/usr/bin/env bash
# Установка помощника порта 443 (labops-connect-port) и правила sudo для него.
#
# Прямое подключение сервисов (skills/connect-service) принимает возврат человека на
# собственном порту 443 сервера. Порт ниже 1024 открывает только root, поэтому install.sh
# кладёт root-копию помощника и выдаёт пользователю агентов NOPASSWD ровно на неё.
# Помощник открывает один порт, отдаёт сокет и выходит; подробности — в нём самом.
#
# Нет права или помощника — ничего не ломается: агент подключает сервисы прежним путём
# (ChatGPT / claude.ai). Поэтому сбой установки здесь только предупреждение.

# shellcheck shell=bash

CONNECT_PORT_HELPER="/usr/local/sbin/labops-connect-port"
CONNECT_PORT_SUDOERS_DIR="/etc/sudoers.d"
# Файл правила — отдельный, не общий с автостартом: сбой или правка одного не задевает другого.
CONNECT_PORT_SUDOERS_PREFIX="labops-connect-port-"
# Файлы автостарта, по которым находим пользователя роя (их пишет root, см. install.sh).
CONNECT_PORT_AGENT_SUDOERS_PREFIX="labops-agent-systemd-"
# Допустимое имя пользователя: попадает в имя файла и в строку sudoers.
CONNECT_PORT_USER_RE='^[A-Za-z_][A-Za-z0-9_-]*$'
CONNECT_PORT_PYTHON="/usr/bin/python3"

# Подмена путей — только для тестов без root. От root переменные окружения игнорируются:
# иначе вызывающий подсунул бы свой помощник или каталог sudoers.
connect_port_paths_init() {
  # Явный сброс: от root visudo берётся только из PATH, а не из окружения.
  CONNECT_PORT_VISUDO=""
  if [ "$(id -u)" -ne 0 ]; then
    CONNECT_PORT_HELPER="${LABOPS_CONNECT_PORT_HELPER:-$CONNECT_PORT_HELPER}"
    CONNECT_PORT_SUDOERS_DIR="${LABOPS_CONNECT_PORT_SUDOERS_DIR:-$CONNECT_PORT_SUDOERS_DIR}"
    CONNECT_PORT_PYTHON="${LABOPS_CONNECT_PORT_PYTHON:-$CONNECT_PORT_PYTHON}"
    CONNECT_PORT_VISUDO="${LABOPS_CONNECT_PORT_VISUDO:-}"
  fi
}
connect_port_paths_init

# connect_port_swarm_users <каталог sudoers.d> — пользователи роя по одному на строку.
# Берём только файлы автостарта, которые пишет root; ~/.claude-lab не доверяем: такую папку
# любой пользователь создал бы сам и получил бы право.
connect_port_swarm_users() {
  local file user
  for file in "$1/$CONNECT_PORT_AGENT_SUDOERS_PREFIX"*; do
    [ -f "$file" ] || continue
    user="${file##*/"$CONNECT_PORT_AGENT_SUDOERS_PREFIX"}"
    [ "$user" != "root" ] && id "$user" >/dev/null 2>&1 || continue
    [[ "$user" =~ $CONNECT_PORT_USER_RE ]] || continue
    printf '%s\n' "$user"
  done
}

# connect_port_resolve_user <явный> <запустивший sudo> <каталог sudoers.d>
# Печатает пользователя; код 1 — не найден или найдено несколько.
# Порядок (R10): явно заданный (работает всегда) → запустивший sudo, только если он из роя →
# единственный пользователь роя. Если роя ещё нет, запустивший sudo администратор правом не
# наделяется: любой, кто умеет sudo, иначе получил бы право на порт 443.
connect_port_resolve_user() {
  local explicit="$1" invoker="$2" users
  if [ -n "$explicit" ]; then
    printf '%s\n' "$explicit"
    return 0
  fi
  users="$(connect_port_swarm_users "$3")"
  if [ -n "$invoker" ] && [ "$invoker" != "root" ]; then
    if printf '%s\n' "$users" | grep -qxF -- "$invoker"; then
      printf '%s\n' "$invoker"
      return 0
    fi
  fi
  [ -n "$users" ] && [ "$(printf '%s\n' "$users" | wc -l)" -eq 1 ] || return 1
  printf '%s\n' "$users"
}

# connect_port_rule <пользователь> [помощник] — правило sudoers: одна строка NOPASSWD без
# аргументов и звёздочек (sudo-rs звёздочку в аргументах не принимает). Аргументы помощника
# проверяет он сам.
connect_port_rule() {
  local user="$1" helper="${2:-$CONNECT_PORT_HELPER}"
  printf '# Автосоздано labops-agent-architecture/install.sh. Разрешает %s без пароля\n' "$user"
  printf '# открыть порт 443 для прямого подключения сервисов (помощник только отдаёт сокет).\n'
  printf '%s ALL=(root) NOPASSWD: %s\n' "$user" "$helper"
}

# connect_port_install <пользователь> <помощник-источник> — ставит помощника и правило.
# Команды идут через $SUDO (от root он пуст). Файлы кладутся атомарно, помощник — раньше
# правила, чтобы правило никогда не указывало в пустоту. Код 0 — право выдано.
connect_port_install() {
  # Тело идёт в подоболочке со своим trap: временные файлы убираются и при прерывании,
  # а trap самого install.sh не затрагивается.
  (
    tmp_name=".labops-connect-port.new.$BASHPID"
    # Пока в системные каталоги ничего не клали (шаг 2), через sudo не чистим: лишние
    # запросы пароля у человека не нужны. Флаг ставит connect_port_install_inner.
    CONNECT_PORT_TOUCHED=0
    sudo_cmd="$(connect_port_sudo_cmd)"
    # shellcheck disable=SC2317
    cleanup() {
      [ -z "${tmp_rule:-}" ] || rm -f -- "${tmp_rule:?}"
      [ "$CONNECT_PORT_TOUCHED" = "1" ] || return 0
      $sudo_cmd rm -f -- "$(dirname "${CONNECT_PORT_HELPER:?}")/$tmp_name" 2>/dev/null || true
      $sudo_cmd rm -f -- "${CONNECT_PORT_SUDOERS_DIR:?}/$tmp_name" 2>/dev/null || true
    }
    trap cleanup EXIT
    trap 'exit 1' INT TERM HUP
    # Временный файл правила — только из mktemp; сбой mktemp — отказ, а не пустой путь.
    tmp_rule="$(mktemp)" || { echo "connect-port: не удалось создать временный файл" >&2; exit 1; }
    connect_port_install_inner "$1" "$2" "$tmp_rule" "$tmp_name"
  )
}

# connect_port_sudo_cmd — префикс для команд, пишущих в системные каталоги: от root пустой,
# в тесте без root (пути подменены) пустой, иначе $SUDO.
connect_port_sudo_cmd() {
  if [ "$(id -u)" -eq 0 ] || [ -n "${LABOPS_CONNECT_PORT_HELPER:-}" ]; then
    return 0
  fi
  printf '%s' "${SUDO:-}"
}

# connect_port_ensure_dir <префикс sudo> <каталог> — создаёт каталог 0755, только если его
# нет: права готового каталога (например, /etc/sudoers.d с 0750) не меняем.
connect_port_ensure_dir() {
  [ -d "$2" ] && return 0
  $1 install -d -m 755 "$2"
}

# connect_port_install_inner <пользователь> <источник> <временный файл правила> <имя временного>
connect_port_install_inner() {
  local user="$1" src="$2" tmp_rule="$3" tmp_name="$4" visudo owner=() tmp_helper rule_file rc=0
  local sudo_cmd="${SUDO:-}"
  if [ "$(id -u)" -eq 0 ]; then
    owner=(-o root -g root)
    sudo_cmd=""   # от root sudo не нужен, и $SUDO из окружения не используется
  elif [ -n "${LABOPS_CONNECT_PORT_HELPER:-}" ]; then
    sudo_cmd=""   # тест без root: пути подменены, повышать права не нужно
  elif [ -z "$sudo_cmd" ]; then
    echo "connect-port: нет sudo" >&2
    return 1
  fi
  if [ -z "$user" ] || ! [[ "$user" =~ $CONNECT_PORT_USER_RE ]] || [ "$user" = "root" ]; then
    echo "connect-port: недопустимый пользователь: «$user»" >&2
    return 1
  fi
  id "$user" >/dev/null 2>&1 || { echo "connect-port: нет пользователя $user" >&2; return 1; }
  [ -f "$src" ] || { echo "connect-port: нет файла помощника $src" >&2; return 1; }
  [ -x "$CONNECT_PORT_PYTHON" ] \
    || { echo "connect-port: нет $CONNECT_PORT_PYTHON — помощник не запустится" >&2; return 1; }
  visudo="${CONNECT_PORT_VISUDO:-}"
  [ -n "$visudo" ] || visudo="$($sudo_cmd sh -c 'command -v visudo' 2>/dev/null || true)"
  [ -n "$visudo" ] || { echo "connect-port: нет visudo — правило не проверить" >&2; return 1; }

  # 1. Правило проверяем ДО установки чего бы то ни было.
  connect_port_rule "$user" > "${tmp_rule:?}"
  if ! $sudo_cmd "$visudo" -cf "$tmp_rule" >/dev/null 2>&1; then
    echo "connect-port: правило sudoers не прошло проверку visudo — право не выдано" >&2
    $sudo_cmd "$visudo" -cf "$tmp_rule" 2>&1 | sed 's/^/    /' >&2 || true
    return 1
  fi

  # 2. Помощник: рядом во временный файл, затем атомарный mv.
  CONNECT_PORT_TOUCHED=1
  tmp_helper="$(dirname "$CONNECT_PORT_HELPER")/$tmp_name"
  if ! connect_port_ensure_dir "$sudo_cmd" "$(dirname "$CONNECT_PORT_HELPER")" \
     || ! $sudo_cmd install -m 755 ${owner[@]+"${owner[@]}"} "$src" "$tmp_helper" \
     || ! $sudo_cmd mv -f "$tmp_helper" "$CONNECT_PORT_HELPER"; then
    $sudo_cmd rm -f -- "${tmp_helper:?}" 2>/dev/null || true
    echo "connect-port: не удалось установить $CONNECT_PORT_HELPER" >&2
    return 1
  fi

  # 3. Правило. Временное имя с точкой sudo игнорирует, пока файл не переименован.
  rule_file="$CONNECT_PORT_SUDOERS_DIR/$CONNECT_PORT_SUDOERS_PREFIX$user"
  if ! connect_port_ensure_dir "$sudo_cmd" "$CONNECT_PORT_SUDOERS_DIR" \
     || ! $sudo_cmd install -m 440 ${owner[@]+"${owner[@]}"} "$tmp_rule" \
          "$CONNECT_PORT_SUDOERS_DIR/$tmp_name" \
     || ! $sudo_cmd mv -f "$CONNECT_PORT_SUDOERS_DIR/$tmp_name" "$rule_file"; then
    $sudo_cmd rm -f -- "${CONNECT_PORT_SUDOERS_DIR:?}/$tmp_name" 2>/dev/null || true
    rc=1
  fi
  if [ "$rc" -ne 0 ]; then
    echo "connect-port: не удалось записать $rule_file" >&2
    return 1
  fi
  echo "connect-port: помощник $CONNECT_PORT_HELPER, право для $user в $rule_file"
  return 0
}

# connect_port_granted — есть ли у ТЕКУЩЕГО пользователя право без пароля (проверка по факту).
# -k: не засчитывать пароль, введённый минуту назад для apt.
connect_port_granted() {
  [ -x "$CONNECT_PORT_HELPER" ] || return 1
  command -v sudo >/dev/null 2>&1 || return 1
  sudo -k -n "$CONNECT_PORT_HELPER" check >/dev/null 2>&1
}
