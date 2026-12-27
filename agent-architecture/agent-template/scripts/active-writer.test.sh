#!/usr/bin/env bash
set -euo pipefail

# Unit + integration tests for active-writer.sh (episodic writer + salience).
# Run: bash active-writer.test.sh

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=/dev/null
source "$SCRIPT_DIR/active-writer.sh"   # provides classify_salience (main is guarded)

pass=0; fail=0
check() { # check <expected> <actual> <label>
    if [ "$1" = "$2" ]; then pass=$((pass+1)); else
        fail=$((fail+1)); echo "  FAIL: $3 -- expected '$1' got '$2'"; fi
}

echo "== classify_salience =="
check ephemeral  "$(classify_salience 'ок')"                              "ru ack"
check ephemeral  "$(classify_salience 'thanks')"                         "en ack"
check ephemeral  "$(classify_salience 'ok.')"                            "ack with dot"
check error      "$(classify_salience 'deploy failed with a traceback')" "en error"
check error      "$(classify_salience 'сервис упал, не работает')"        "ru error"
check decision   "$(classify_salience 'решили взять Postgres')"           "ru decision"
check decision   "$(classify_salience 'we will use pgvector for recall')" "en decision"
check preference "$(classify_salience 'оператор предпочитает краткость')" "ru preference"
check preference "$(classify_salience 'always quote shell variables')"    "en preference"
check fact       "$(classify_salience 'the watchdog runs under systemd')" "default fact"
# a long ack-like string is NOT ephemeral (only short acks are)
check fact       "$(classify_salience 'yes and here is a long substantive follow up about the router')" "long non-ephemeral"

echo "== integration: main appends a tagged entry =="
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
export AGENT_WORKSPACE="$TMP/.claude"
mkdir -p "$AGENT_WORKSPACE/core/active"
EP="$AGENT_WORKSPACE/core/active/episodic.md"

printf '%s' 'решили выкатить через systemd' | bash "$SCRIPT_DIR/active-writer.sh" --source stop-hook >/dev/null
grep -q '\[stop-hook\] {decision}' "$EP"; check 0 $? "entry header has source+salience"
grep -q 'systemd' "$EP";               check 0 $? "entry body preserved"

# --text path + snippet cap
bash "$SCRIPT_DIR/active-writer.sh" --source channel --text 'a plain observation' >/dev/null
grep -q '\[channel\] {fact}' "$EP";     check 0 $? "text-arg path + fact class"

# JSON payload extraction
printf '{"assistant_response":"the build broke on CI"}' | bash "$SCRIPT_DIR/active-writer.sh" --source stop-hook >/dev/null
grep -q '{error}' "$EP";                check 0 $? "json payload extraction + error class"

echo "== реальный payload Stop-хука попадает в дневник =="
# Claude Code кладёт текст ответа в last_assistant_message. Прежний список
# ключей его не содержал, и дневник 45 дней набивался заглушками.
RWS="$TMP/real"; mkdir -p "$RWS/core/active"
printf '%s' '{"hook_event_name":"Stop","last_assistant_message":"Починил ранжирование recall в memory_router."}' \
    | AGENT_WORKSPACE="$RWS" bash "$SCRIPT_DIR/active-writer.sh" --source stop-hook >/dev/null
grep -q 'ранжирование recall' "$RWS/core/active/episodic.md"; check 0 $? "текст ответа записан"
# Отрицательная проверка через if: `grep -q; check $?` под set -e убил бы тест.
if grep -q 'turn ended; no text' "$RWS/core/active/episodic.md"; then
    check 0 1 "заглушка не записана"
else
    check 0 0 "заглушка не записана"
fi

echo "== стенограмма как запасной источник =="
TWS="$TMP/transcript"; mkdir -p "$TWS/core/active"
TRANSCRIPT="$TMP/transcript.jsonl"
printf '%s\n' '{"message":{"role":"user","content":"вопрос"}}' \
    '{"message":{"role":"assistant","content":[{"type":"text","text":"Ответ из стенограммы"}]}}' \
    > "$TRANSCRIPT"
printf '{"hook_event_name":"Stop","transcript_path":"%s"}' "$TRANSCRIPT" \
    | AGENT_WORKSPACE="$TWS" bash "$SCRIPT_DIR/active-writer.sh" --source stop-hook >/dev/null
grep -q 'Ответ из стенограммы' "$TWS/core/active/episodic.md"; check 0 $? "текст взят из стенограммы"

echo "== просьба человека пишется рядом с ответом =="
QWS="$TMP/req"; mkdir -p "$QWS/core/active"
TR="$TMP/transcript.jsonl"
{
    printf '%s\n' '{"message":{"role":"user","content":"старый вопрос"}}'
    printf '%s\n' '{"message":{"role":"assistant","content":[{"type":"text","text":"старый ответ"}]}}'
    printf '%s\n' '{"message":{"role":"user","content":"<channel source=\"labops-channel\" chat_id=\"1\">\nДобавь два ID в список доступа\n</channel>"}}'
    printf '%s\n' '{"message":{"role":"user","content":[{"type":"tool_result","content":"ШУМ_ИНСТРУМЕНТА"}]}}'
} > "$TR"
printf '{"last_assistant_message":"Оба ID добавил.","transcript_path":"%s"}' "$TR" \
    | AGENT_WORKSPACE="$QWS" bash "$SCRIPT_DIR/active-writer.sh" --source stop-hook >/dev/null
EPQ="$QWS/core/active/episodic.md"
grep -q 'Просьба: Добавь два ID в список доступа | Ответ: Оба ID добавил' "$EPQ"; check 0 $? "просьба и ответ в одной записи"
if grep -q -e '<channel' -e 'ШУМ_ИНСТРУМЕНТА' -e 'старый вопрос' "$EPQ"; then
    check 0 1 "обёртка канала, результаты инструментов и старые вопросы отброшены"
else
    check 0 0 "обёртка канала, результаты инструментов и старые вопросы отброшены"
fi


# Драйвер Codex: запрос хода приходит полем last_user_message, журнала в формате Claude нет.
CWS="$TMP/codex"; mkdir -p "$CWS/core/active"
printf '%s' '{"last_assistant_message":"Готово, 42.","last_user_message":"<channel source=\"telegram\" chat_id=\"1\">\nПосчитай 6*7\n</channel>","transcript_path":"/nonexistent"}' \
    | AGENT_WORKSPACE="$CWS" bash "$SCRIPT_DIR/active-writer.sh" --source stop-hook >/dev/null
grep -q 'Просьба: Посчитай 6\*7 | Ответ: Готово, 42' "$CWS/core/active/episodic.md"; check 0 $? "Codex: просьба из last_user_message"

echo "== теги media и цитаты в просьбе =="
# Прогоняет текст просьбы обоими путями: Claude (журнал) и Codex (last_user_message).
# media_case <метка> <ожидаемая просьба> <сырой текст> [лимит]
media_case() {
    local label="$1" want="$2" raw="$3" limit="${4:-2000}" mode ws
    for mode in claude codex; do
        ws="$TMP/media-$mode"; rm -rf "$ws"; mkdir -p "$ws/core/active"
        MODE="$mode" RAW="$raw" python3 -I -c '
import json, os, sys
raw, out = os.environ["RAW"], {"last_assistant_message": "ok-answer"}
if os.environ["MODE"] == "codex":
    out["last_user_message"] = raw
else:
    with open(sys.argv[1], "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"message": {"role": "user", "content": raw}}) + "\n")
    out["transcript_path"] = sys.argv[1]
print(json.dumps(out))' "$ws/t.jsonl" \
            | AGENT_WORKSPACE="$ws" MEMORY_SNIPPET_MAX="$limit" \
              bash "$SCRIPT_DIR/active-writer.sh" --source stop-hook >/dev/null
        check "Просьба: $want | Ответ: ok-answer" \
            "$(grep '^Просьба:' "$ws/core/active/episodic.md" || true)" "$mode: $label"
    done
}
ID='file_id="SECRET_ID"'
media_case "голос с расшифровкой и разэкранированием" \
    '[голосовое] скажи "да" & <b> it'"'"'s' \
    "<channel source=\"telegram\">
<media kind=\"voice\" $ID mime=\"audio/ogg\" \
transcript=\"скажи &quot;да&quot; &amp; &lt;b&gt; it&#39;s\" transcription_status=\"ok\" />
</channel>"
media_case "голос без расшифровки" '[голосовое без расшифровки]' \
    "<media kind=\"voice\" $ID transcription_status=\"failed\" note=\"x\" />"
media_case "фото с подписью, путь не попадает" '[фото] глянь' \
    "<media kind=\"photo\" $ID local_path=\"/secret/p.jpg\" />
глянь"
media_case "файл с именем и без" '[файл a&b.pdf] [файл]' \
    "<media kind=\"document\" $ID name=\"a&amp;b.pdf\" /> <media kind=\"document\" $ID />"
media_case "аудио: title, name, пусто" '[аудио Песня] [аудио a.mp3] [аудио]' \
    "<media kind=\"audio\" $ID name=\"x.mp3\" title=\"Песня\" />\
<media kind=\"audio\" $ID name=\"a.mp3\" />\
<media kind=\"audio\" $ID />"
media_case "видео, кружок, стикер, прочее" \
    '[видео v.mp4] [видео] [видеосообщение] [стикер] [вложение]' \
    "<media kind=\"video\" $ID name=\"v.mp4\" /><media kind=\"video\" $ID />\
<media kind=\"video_note\" $ID />\
<media kind=\"sticker\" $ID emoji=\"x\" /><media kind=\"poll\" $ID />"
media_case "переносы строк внутри тега" '[голосовое] раз два' \
    "<media
kind=\"voice\"
$ID
transcript=\"раз
два\"
/>"
media_case "разэкранированное повторно не разбирается" \
    '[голосовое] <media kind="photo" file_id="z"> <channel>' \
    "<media kind=\"voice\" $ID transcript=\"&lt;media kind=&quot;photo&quot; \
file_id=&quot;z&quot;&gt; \
&lt;channel&gt;\" />"
media_case "цитата убирается целиком" 'мой ответ' \
    'мой ответ
<untrusted_metadata type="telegram_reply">
{"body":"чужое </untrusted_metadata> <media kind=\"photo\" file_id=\"q\">"}
</untrusted_metadata>'
media_case "обрезка после замены" '[фото] абв' \
    "<media kind=\"photo\" $ID local_path=\"/very/long/path/to/file.jpg\" /> абвгдежз" 10

echo ""
echo "active-writer.test.sh: $pass passed, $fail failed"
[ "$fail" -eq 0 ]
