#!/usr/bin/env bash
# Тесты pii-setup.sh без root и без сети: HOME и CLAUDE_LAB во временном каталоге, systemctl -
# заглушка, зависимости не ставятся (PII_SKIP_BUILD=1). Живые юниты и ~/.config не затрагиваются.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
fail() { echo "FAIL: $1"; exit 1; }

export HOME="$TMP/home"
export CLAUDE_LAB="$TMP/lab"
export PII_RUNTIME_DIR="$TMP/runtime" PII_CONFIG_DIR="$TMP/cfg" PII_UNIT_DIR="$TMP/units"
export PII_SKIP_BUILD=1 PII_SYSTEMCTL="$TMP/systemctl"
mkdir -p "$HOME" "$CLAUDE_LAB"
printf '#!/usr/bin/env bash\necho "$*" >> "%s/systemctl.log"\n' "$TMP" > "$TMP/systemctl"
chmod +x "$TMP/systemctl"

mkagent() {   # <id> - воркспейс с настоящим шаблоном settings.json
  mkdir -p "$CLAUDE_LAB/$1/.claude"
  sed -e 's|{{PRIMARY_MODEL}}|sonnet|' -e 's|{{AGENT_ID}}|'"$1"'|g' -e 's|{{PII_PROXY_URL}}||' \
    "$HERE/../agent-template/templates/settings.json.template" > "$CLAUDE_LAB/$1/.claude/settings.json"
}
mkagent alpha; mkagent beta

# 1. Отключение: ничего не создаётся, предупреждение громкое
out="$(SKIP_PII_PROXY=1 bash "$HERE/pii-setup.sh" agent alpha 2>&1)"
echo "$out" | grep -q 'ОТКЛЮЧЕНО' || fail "нет громкого предупреждения при SKIP_PII_PROXY=1"
[ ! -e "$TMP/cfg" ] || fail "при отключении что-то создано"

# 1b. без Tesseract: громкое предупреждение, host не падает, media-masker не ставится
export PII_TESSERACT_CMD="$TMP/no-such-tesseract"
out="$(bash "$HERE/pii-setup.sh" host 2>&1)" || fail "host без tesseract упал"
echo "$out" | grep -q 'Tesseract (rus+eng) не найден' || fail "нет предупреждения про Tesseract"
[ ! -e "$TMP/cfg/media-masker.token" ] || fail "токен маскера создан без Tesseract"
bash "$HERE/pii-setup.sh" agent alpha >/dev/null 2>&1 || fail "agent без маскера упал"
envf="$CLAUDE_LAB/alpha/.claude/secrets/pii-proxy.env"
grep -qx 'PII_PROXY_IMAGE_POLICY=strip' "$envf" || fail "без маскера политика должна быть strip"
grep -q 'MEDIA_MASKER_API_TOKEN' "$envf" && fail "токен маскера без маскера"
rm -f "$envf"

# 2. host: токен 600, env сервиса, юнит
bash "$HERE/pii-setup.sh" host >/dev/null 2>&1 || fail "host упал"
[ "$(stat -c %a "$TMP/cfg/pseudonymizer.token")" = "600" ] || fail "права токена"
grep -q '^PSEUDONYMIZER_API_TOKEN=.' "$TMP/cfg/pseudonymizer.env" || fail "нет токена в env"
[ -f "$TMP/units/labops-pseudonymizer.service" ] || fail "нет юнита сервиса"
grep -q '__' "$TMP/units/labops-pseudonymizer.service" && fail "плейсхолдеры в юните"
tok1="$(cat "$TMP/cfg/pseudonymizer.token")"
bash "$HERE/pii-setup.sh" host >/dev/null 2>&1
[ "$(cat "$TMP/cfg/pseudonymizer.token")" = "$tok1" ] || fail "повторный host перевыпустил токен"

# 2-bus. Нет user-менеджера systemd (пользователь агентов без входа и без linger): раньше host
# падал на «Failed to connect to bus». Теперь — linger и ожидание шины; не вышло — понятная
# подсказка, и юниты не трогаются.
NOBUS="$TMP/nobus"; mkdir -p "$NOBUS/bin"
cat > "$NOBUS/systemctl" <<EOF
#!/usr/bin/env bash
echo "\$*" >> "$NOBUS/systemctl.log"
if [ "\$2" = show-environment ] && [ ! -e "$NOBUS/linger-on" ]; then
  echo "Failed to connect to bus: No such file or directory" >&2; exit 1
fi
exit 0
EOF
cat > "$NOBUS/bin/loginctl" <<EOF
#!/usr/bin/env bash
echo "loginctl \$*" >> "$NOBUS/systemctl.log"
case "\$1" in
  show-user) echo "Linger=no" ;;
  enable-linger) [ -e "$NOBUS/linger-allowed" ] || exit 1; : > "$NOBUS/linger-on" ;;
esac
EOF
chmod +x "$NOBUS/systemctl" "$NOBUS/bin/loginctl"
nobus_host() {
  PATH="$NOBUS/bin:$PATH" PII_SYSTEMCTL="$NOBUS/systemctl" PII_USER_MANAGER_WAIT_SEC=1 \
    PII_RUNTIME_DIR="$NOBUS/runtime" PII_CONFIG_DIR="$NOBUS/cfg" PII_UNIT_DIR="$NOBUS/units" \
    bash "$HERE/pii-setup.sh" host 2>&1
}
: > "$NOBUS/linger-allowed"
out="$(nobus_host)" || { echo "$out"; fail "host не поднялся после включения linger"; }
grep -q '^loginctl enable-linger' "$NOBUS/systemctl.log" || fail "host не попытался включить linger"
[ "$(grep -n 'enable-linger' "$NOBUS/systemctl.log" | head -n1 | cut -d: -f1)" -lt \
  "$(grep -n 'daemon-reload' "$NOBUS/systemctl.log" | head -n1 | cut -d: -f1)" ] \
  || fail "linger включается после daemon-reload — юниты ставились без user-менеджера"
rm -rf "$NOBUS/linger-allowed" "$NOBUS/linger-on" "$NOBUS/runtime" "$NOBUS/cfg" "$NOBUS/units"
: > "$NOBUS/systemctl.log"
out="$(nobus_host)" && fail "host без user-менеджера завершился успешно"
echo "$out" | grep -q 'Failed to connect to bus' && fail "оператору показана голая ошибка D-Bus"
echo "$out" | grep -q 'loginctl enable-linger' || { echo "$out"; fail "нет подсказки про linger"; }
grep -q 'daemon-reload' "$NOBUS/systemctl.log" && fail "юниты ставились без user-менеджера"
[ -e "$NOBUS/cfg/pseudonymizer.token" ] && fail "host без user-менеджера дошёл до установки"

# 2a. labops-pii: вендоренная копия в рабочей папке, юниты на её модули, адреса включены
[ -f "$TMP/runtime/labops-pii/labops_pii/__main__.py" ] || fail "нет копии labops_pii"
[ -f "$TMP/runtime/labops-pii/VERSION" ] || fail "нет VERSION вендоренной копии"
# TS-часть лежит там, куда указывает tsconfig pii-proxy (../vendor/labops-pii/ts), без node_modules
[ -f "$TMP/runtime/vendor/labops-pii/ts/src/index.ts" ] || fail "нет вендоренной TS-части"
[ -f "$TMP/runtime/vendor/labops-pii/ts/bun.lock" ] || fail "нет bun.lock вендоренной TS-части"
[ ! -e "$TMP/runtime/labops-pii/ts" ] || fail "TS-часть попала в копию Python-библиотеки"
grep -q '"@labops/pii": \["../vendor/labops-pii/ts/src/index.ts"\]' \
  "$TMP/runtime/pii-proxy/tsconfig.json" || fail "tsconfig pii-proxy не указывает на вендоренную TS-часть"
grep -q 'python -m labops_pii$' "$TMP/units/labops-pseudonymizer.service" || fail "ExecStart сервиса"
grep -q "^Environment=PYTHONPATH=$TMP/runtime/labops-pii$" "$TMP/units/labops-pseudonymizer.service" \
  || fail "PYTHONPATH юнита"
# labops-pii 1.0.0: профилей нет; с LABOPS_PII_PROFILE сервис не стартует
! grep -q '^Environment=LABOPS_PII_PROFILE' "$TMP/units/labops-pseudonymizer.service" \
  || fail "в юните сервиса остался LABOPS_PII_PROFILE"
for flag in DELETE_THREADS EXPOSE_BOOT_ID CASE_LABELS; do
  grep -qx "Environment=PSEUDONYMIZER_ENABLE_${flag}=on" "$TMP/units/labops-pseudonymizer.service" \
    || fail "маршрут ${flag} не включён в юните (нужен pii-proxy)"
done
grep -qx 'PSEUDONYMIZER_ADDRESS_MASK=true' "$TMP/cfg/pseudonymizer.env" || fail "адреса не включены"
# старый env-файл (до перехода на labops-pii): ключ дописывается, значение оператора сохраняется
sed -i '/^PSEUDONYMIZER_ADDRESS_MASK=/d' "$TMP/cfg/pseudonymizer.env"
bash "$HERE/pii-setup.sh" host >/dev/null 2>&1
grep -qx 'PSEUDONYMIZER_ADDRESS_MASK=true' "$TMP/cfg/pseudonymizer.env" || fail "env не обновлён"
sed -i 's/^PSEUDONYMIZER_ADDRESS_MASK=.*/PSEUDONYMIZER_ADDRESS_MASK=false/' "$TMP/cfg/pseudonymizer.env"
bash "$HERE/pii-setup.sh" host >/dev/null 2>&1
grep -qx 'PSEUDONYMIZER_ADDRESS_MASK=false' "$TMP/cfg/pseudonymizer.env" \
  || fail "решение оператора перезаписано"
sed -i 's/^PSEUDONYMIZER_ADDRESS_MASK=.*/PSEUDONYMIZER_ADDRESS_MASK=true/' "$TMP/cfg/pseudonymizer.env"

# 2b. с (фиктивным) Tesseract: токен 600, env маскера, юнит, политика mask у агента
printf '#!/usr/bin/env bash\nprintf "List of available languages (3):\\neng\\nosd\\nrus\\n"\n' \
  > "$TMP/tesseract"
chmod +x "$TMP/tesseract"
export PII_TESSERACT_CMD="$TMP/tesseract"
bash "$HERE/pii-setup.sh" host >/dev/null 2>&1 || fail "host с tesseract упал"
[ "$(stat -c %a "$TMP/cfg/media-masker.token")" = "600" ] || fail "права токена маскера"
[ "$(stat -c %a "$TMP/cfg/media-masker.env")" = "600" ] || fail "права env маскера"
grep -q '^MEDIA_MASKER_API_TOKEN=.' "$TMP/cfg/media-masker.env" || fail "нет токена в env маскера"
grep -q "^MEDIA_MASKER_TESSERACT_CMD=$TMP/tesseract" "$TMP/cfg/media-masker.env" || fail "cmd"
grep -qx 'MEDIA_MASKER_ADDRESS_MASK=true' "$TMP/cfg/media-masker.env" || fail "адреса в маскере"
[ -f "$TMP/units/labops-media-masker.service" ] || fail "нет юнита маскера"
grep -q '__' "$TMP/units/labops-media-masker.service" && fail "плейсхолдеры в юните маскера"
! grep -q '^Environment=LABOPS_PII_PROFILE' "$TMP/units/labops-media-masker.service" \
  || fail "в юните media-masker остался LABOPS_PII_PROFILE"
grep -q 'python -m labops_pii.media.mask$' "$TMP/units/labops-media-masker.service" \
  || fail "ExecStart маскера"
grep -q 'enable --now labops-media-masker.service' "$TMP/systemctl.log" || fail "маскер не включён"
mtok="$(cat "$TMP/cfg/media-masker.token")"
bash "$HERE/pii-setup.sh" host >/dev/null 2>&1
[ "$(cat "$TMP/cfg/media-masker.token")" = "$mtok" ] || fail "повторный host перевыпустил токен маскера"

# 3. agent: порт, env 600, settings, юнит-экземпляр
bash "$HERE/pii-setup.sh" agent alpha >/dev/null 2>&1 || fail "agent alpha упал"
bash "$HERE/pii-setup.sh" agent beta >/dev/null 2>&1 || fail "agent beta упал"
pa="$(sed -n 's/^PII_PROXY_PORT=//p' "$CLAUDE_LAB/alpha/.claude/secrets/pii-proxy.env")"
pb="$(sed -n 's/^PII_PROXY_PORT=//p' "$CLAUDE_LAB/beta/.claude/secrets/pii-proxy.env")"
[ -n "$pa" ] && [ -n "$pb" ] && [ "$pa" != "$pb" ] || fail "порты не уникальны: $pa $pb"
[ "$pa" -ge 6300 ] && [ "$pa" -lt 6400 ] || fail "порт вне диапазона 6300-6399: $pa"
[ "$(stat -c %a "$CLAUDE_LAB/alpha/.claude/secrets/pii-proxy.env")" = "600" ] || fail "права env"
grep -q '^PII_PROXY_AGENT_ID=alpha$' "$CLAUDE_LAB/alpha/.claude/secrets/pii-proxy.env" || fail "id"
grep -q 'enable --now labops-pii-proxy@alpha.service' "$TMP/systemctl.log" || fail "юнит не включён"
python3 - "$CLAUDE_LAB/alpha/.claude/settings.json" "$pa" <<'PY' || fail "settings.json не пропатчен"
import json, sys
d = json.load(open(sys.argv[1]))
assert d["env"]["ANTHROPIC_BASE_URL"] == f"http://127.0.0.1:{sys.argv[2]}"
assert d["env"]["DISABLE_ERROR_REPORTING"] == "1"
cmds = [h["command"] for g in d["hooks"]["SessionEnd"] for h in g["hooks"]]
assert len(cmds) == 2 and "brain-flush" in cmds[0] and "pii-proxy/hooks/session-end.sh" in cmds[1]
assert d["model"] == "sonnet"
PY

# 3b. agent: политика mask и токен маскера в env прокси
grep -qx 'PII_PROXY_IMAGE_POLICY=mask' "$CLAUDE_LAB/alpha/.claude/secrets/pii-proxy.env" \
  || fail "с маскером политика должна быть mask"
grep -qx "MEDIA_MASKER_API_TOKEN=$mtok" "$CLAUDE_LAB/alpha/.claude/secrets/pii-proxy.env" \
  || fail "нет токена маскера в env прокси"
grep -qx 'MEDIA_MASKER_URL=http://127.0.0.1:8320' "$CLAUDE_LAB/alpha/.claude/secrets/pii-proxy.env" \
  || fail "адрес маскера"

# 4. идемпотентность: повтор не плодит хуки и не меняет порт; модуль, которого нет в репо,
# из рабочей копии src/ исчезает (иначе остаётся мёртвый дубль переехавшего в библиотеку кода)
touch "$TMP/runtime/pii-proxy/src/stale-module.ts"
bash "$HERE/pii-setup.sh" agent alpha >/dev/null 2>&1
[ ! -e "$TMP/runtime/pii-proxy/src/stale-module.ts" ] || fail "устаревший модуль остался в src/"
[ -f "$TMP/runtime/pii-proxy/src/main.ts" ] || fail "src/ прокси не восстановлен"
n="$(grep -c 'session-end.sh' "$CLAUDE_LAB/alpha/.claude/settings.json")"
[ "$n" = "1" ] || fail "хук продублирован ($n)"
[ "$(sed -n 's/^PII_PROXY_PORT=//p' "$CLAUDE_LAB/alpha/.claude/secrets/pii-proxy.env")" = "$pa" ] \
  || fail "порт изменился при повторе"

# 5. Рой на Codex: воркспейса ещё нет (шаг идёт до рендера), прокси — к бэкенду ChatGPT,
# settings.json не создаётся и не требуется.
mkdir -p "$CLAUDE_LAB/shared" && echo "HARNESS=codex" > "$CLAUDE_LAB/shared/swarm.env"
bash "$HERE/pii-setup.sh" agent cx >/dev/null 2>&1 || fail "codex: agent cx упал"
cxenv="$CLAUDE_LAB/cx/.claude/secrets/pii-proxy.env"
grep -qx 'PII_PROXY_UPSTREAM=https://chatgpt.com' "$cxenv" || fail "codex: upstream не chatgpt.com"
[ ! -e "$CLAUDE_LAB/cx/.claude/settings.json" ] || fail "codex: создан settings.json"
grep -q 'enable --now labops-pii-proxy@cx.service' "$TMP/systemctl.log" || fail "codex: юнит не включён"
grep -qx 'PII_PROXY_UPSTREAM=https://api.anthropic.com' "$CLAUDE_LAB/alpha/.claude/secrets/pii-proxy.env" \
  || fail "claude-агент потерял upstream Anthropic"

# 5b. env-файл пережил перевод роя на codex: штатный адрес меняется и прокси перезапускается;
# повтор ничего не делает; свой адрес оператора остаётся.
betaenv="$CLAUDE_LAB/beta/.claude/secrets/pii-proxy.env"
: > "$TMP/systemctl.log"
bash "$HERE/pii-setup.sh" agent beta >/dev/null 2>&1 || fail "codex: agent beta упал"
grep -qx 'PII_PROXY_UPSTREAM=https://chatgpt.com' "$betaenv" || fail "codex: старый upstream остался"
grep -qx -- '--user restart labops-pii-proxy@beta.service' "$TMP/systemctl.log" \
  || fail "codex: прокси не перезапущен после смены адреса"
: > "$TMP/systemctl.log"
bash "$HERE/pii-setup.sh" agent beta >/dev/null 2>&1
grep -q 'restart labops-pii-proxy@beta' "$TMP/systemctl.log" && fail "лишний рестарт прокси"
sed -i 's|^PII_PROXY_UPSTREAM=.*|PII_PROXY_UPSTREAM=https://gw.example|' "$betaenv"
bash "$HERE/pii-setup.sh" agent beta >/dev/null 2>&1 || fail "codex: свой адрес уронил agent"
grep -qx 'PII_PROXY_UPSTREAM=https://gw.example' "$betaenv" || fail "свой адрес оператора перезаписан"
rm -f "$CLAUDE_LAB/shared/swarm.env"

# 6. Имена агентов в исключениях маскирования: латиница и кириллица, ручные слова целы,
# сервис перезапускается только при изменении списка.
envs="$TMP/cfg/pseudonymizer.env"
allowed() { sed -n 's/^PII_ALLOWED_WORDS=//p' "$envs" | tr ',' '\n'; }
grep -q '^PII_ALLOWED_WORDS=' "$envs" || fail "host не записал исключения"
allowed | grep -qx alpha || fail "нет agent-id в исключениях"
allowed | grep -qx 'альфа' || fail "нет кириллицы имени агента"
mkdir -p "$CLAUDE_LAB/rodriguez/.claude"
printf '# Rodriguez -- Content Producer\n' > "$CLAUDE_LAB/rodriguez/.claude/CLAUDE.md"
sed -i 's/^PII_ALLOWED_WORDS=/PII_ALLOWED_WORDS=штурман,/' "$envs"
: > "$TMP/systemctl.log"
bash "$HERE/pii-setup.sh" allowed-words >/dev/null 2>&1 || fail "allowed-words упал"
allowed | grep -qx 'родригес' || fail "нет «родригес» после allowed-words"
allowed | grep -qx 'штурман' || fail "ручное слово потеряно"
allowed | grep -qx 'content' && fail "описание из заголовка попало в исключения"
grep -q 'restart labops-pseudonymizer.service' "$TMP/systemctl.log" || fail "сервис не перезапущен"
: > "$TMP/systemctl.log"
bash "$HERE/pii-setup.sh" allowed-words >/dev/null 2>&1
grep -q 'restart labops-pseudonymizer' "$TMP/systemctl.log" && fail "рестарт без изменений"
rm -rf "$CLAUDE_LAB/rodriguez"
bash "$HERE/pii-setup.sh" allowed-words >/dev/null 2>&1
allowed | grep -qx 'родригес' && fail "слова удалённого агента остались"
allowed | grep -qx 'штурман' || fail "ручное слово потеряно при удалении агента"
[ "$(stat -c %a "$envs")" = 600 ] || fail "env сервиса не 600"

# 7. upstream: только адрес бэкенда в env-файле и рестарт работающего юнита.
UP="$TMP/up"; mkdir -p "$UP"
cat > "$UP/systemctl" <<EOF
#!/usr/bin/env bash
echo "\$*" >> "$UP/systemctl.log"
case "\$2" in
  is-active) [ -e "$UP/active" ] ;;
  restart) [ ! -e "$UP/restart-fails" ] ;;
  *) exit 0 ;;
esac
EOF
chmod +x "$UP/systemctl"
upstream() {   # <agent> [VAR=значение...]
  local a="$1"; shift
  : > "$UP/systemctl.log"
  env PII_SYSTEMCTL="$UP/systemctl" PII_HEALTH_WAIT_SEC=1 "$@" \
    bash "$HERE/pii-setup.sh" upstream "$a" 2>&1
}
upenv="$CLAUDE_LAB/alpha/.claude/secrets/pii-proxy.env"
settings="$CLAUDE_LAB/alpha/.claude/settings.json"
# Прокси у агента намеренно выключен в settings.json: команда не должна включить его обратно.
python3 - "$settings" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
d["env"].pop("ANTHROPIC_BASE_URL")
json.dump(d, open(sys.argv[1], "w"), indent=2)
PY
cp "$settings" "$UP/settings.before"
# Ни токена сервиса, ни кода прокси команда не требует и не создаёт.
rm -rf "$TMP/runtime/pii-proxy"
mv "$TMP/cfg" "$TMP/cfg.saved"

# Всё уже на месте: ни правки, ни systemctl.
cp "$upenv" "$UP/env.before"
upstream alpha >/dev/null || fail "upstream без изменений упал"
cmp -s "$upenv" "$UP/env.before" || fail "upstream изменил env без нужды"
[ ! -s "$UP/systemctl.log" ] || fail "upstream без изменений позвал systemctl"

# Агент переведён на codex, юнит активен: одна строка, рестарт, предупреждение о /health.
# Порт заведомо пустой.
sed -i 's/^PII_PROXY_PORT=.*/PII_PROXY_PORT=47751/' "$upenv"
cp "$upenv" "$UP/env.before"
echo "HARNESS_AGENT_ALPHA=codex" > "$CLAUDE_LAB/shared/swarm.env"
: > "$UP/active"
out="$(upstream alpha SKIP_PII_PROXY=1 PII_SKIP_BUILD=0)" || { echo "$out"; fail "upstream упал"; }
grep -qx 'PII_PROXY_UPSTREAM=https://chatgpt.com' "$upenv" || fail "upstream не сменён на codex"
[ "$(diff "$UP/env.before" "$upenv" | grep -c '^>')" = 1 ] || fail "upstream изменил лишнее"
grep -qx -- '--user restart labops-pii-proxy@alpha.service' "$UP/systemctl.log" \
  || fail "upstream не перезапустил активный прокси"
echo "$out" | grep -q '/health не ответил' || fail "нет предупреждения о /health"
grep -qE 'enable|daemon-reload|show-environment' "$UP/systemctl.log" \
  && fail "upstream ставил юниты"
cmp -s "$settings" "$UP/settings.before" || fail "upstream тронул settings.json"
[ ! -e "$TMP/runtime/pii-proxy" ] || fail "upstream копировал код прокси"
[ ! -e "$TMP/cfg" ] || fail "upstream создал конфиг сервиса"

# Обратно на claude при остановленном юните: адрес меняется, рестарта нет.
rm -f "$CLAUDE_LAB/shared/swarm.env" "$UP/active"
upstream alpha >/dev/null || fail "upstream при остановленном юните упал"
grep -qx 'PII_PROXY_UPSTREAM=https://api.anthropic.com' "$upenv" || fail "адрес не вернулся"
grep -q ' restart ' "$UP/systemctl.log" && fail "рестарт остановленного юнита"

# Рестарт не удался: код 1.
echo "HARNESS_AGENT_ALPHA=codex" > "$CLAUDE_LAB/shared/swarm.env"
: > "$UP/active"; : > "$UP/restart-fails"
upstream alpha >/dev/null; [ "$?" = 1 ] || fail "неудачный рестарт — не код 1"
rm -f "$UP/restart-fails"

# Свой адрес оператора остаётся, с предупреждением.
sed -i 's|^PII_PROXY_UPSTREAM=.*|PII_PROXY_UPSTREAM=https://gw.example|' "$upenv"
out="$(upstream alpha)" || fail "upstream со своим адресом упал"
grep -qx 'PII_PROXY_UPSTREAM=https://gw.example' "$upenv" || fail "upstream переписал свой адрес"
echo "$out" | grep -q 'нестандартный' || fail "нет предупреждения о своём адресе"
grep -q ' restart ' "$UP/systemctl.log" && fail "рестарт при своём адресе"

# Нет env-файла: тихо 0, ничего не создаётся.
out="$(upstream nobody)" || fail "upstream без env-файла упал"
[ -z "$out" ] && [ ! -s "$UP/systemctl.log" ] && [ ! -e "$CLAUDE_LAB/nobody" ] \
  || fail "upstream без env-файла не тихий"
rm -f "$CLAUDE_LAB/shared/swarm.env"
mv "$TMP/cfg.saved" "$TMP/cfg"

echo "OK: pii-setup.test.sh"
