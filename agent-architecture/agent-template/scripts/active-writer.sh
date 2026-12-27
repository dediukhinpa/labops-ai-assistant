#!/usr/bin/env bash
set -euo pipefail

# active-writer.sh -- episodic memory writer.
#
# Appends one entry to core/active/episodic.md (the raw, append-only "diary" of
# turns) tagged with a salience class computed by a pure-bash heuristic. No model
# call (`claude -p` is forbidden repo-wide) -- the final, richer judgement of
# importance is made later by the live session during reflection.
#
# Salience classes: ephemeral | error | decision | preference | fact
#
# Usage:
#   printf '%s' "<text>" | active-writer.sh --source stop-hook
#   active-writer.sh --source channel --text "some turn text"
#   classify_salience "<text>"            # (when sourced) -> prints the class
#
# Env:
#   AGENT_WORKSPACE  absolute path to the .claude workspace (default: derive)
#   MEMORY_SNIPPET_MAX  snippet length cap (default 200)
#
# Fail-open: never blocks a hook -- any error exits 0.

readonly SNIPPET_MAX="${MEMORY_SNIPPET_MAX:-200}"

# classify_salience TEXT -> echoes one class. Order matters (most specific first).
classify_salience() {
    local text="${1:-}"
    # Normalise: lowercase, collapse whitespace, strip surrounding punctuation.
    local lc trimmed
    lc="$(printf '%s' "$text" | tr '[:upper:]' '[:lower:]' | tr '\n' ' ')"
    trimmed="$(printf '%s' "$lc" | sed -E 's/^[[:space:]]+//; s/[[:space:]]+$//')"

    # ephemeral: short acknowledgements with no substance
    if [ "${#trimmed}" -lt 15 ] && printf '%s' "$trimmed" \
        | grep -qE '^(ok(ay)?|ок|thanks|thank you|спасибо|спс|yes|no|да|нет|got it|понял|принято|sure|ага|угу|👍|👌|✅|\+)\.?!?$'; then
        echo "ephemeral"; return 0
    fi
    # error: something broke
    if printf '%s' "$trimmed" \
        | grep -qE 'error|fail(ed|ure)?|exception|traceback|crash|broke|broken|\bbug\b|ошибк|сбой|упал|не работает|не сработал'; then
        echo "error"; return 0
    fi
    # decision: a choice was made / agreed
    if printf '%s' "$trimmed" \
        | grep -qE 'decid|decision|resolved|решено|решили|договорились|выбрал|выбрали|остановились на|принял(и)? решение|let'\''?s use|we'\''?ll use|will use|go with|берём|возьмём'; then
        echo "decision"; return 0
    fi
    # preference: a durable liking / rule about how to work
    if printf '%s' "$trimmed" \
        | grep -qE 'prefer|предпочит|не люблю|люблю когда|always|never|всегда|никогда|по умолчанию|default to|правило:|rule:'; then
        echo "preference"; return 0
    fi
    echo "fact"
}

# extract_snippet -- read a payload (JSON or raw) on stdin, emit a <=SNIPPET_MAX
# single-line snippet. Mirrors the extraction stop-hook.sh used inline.
extract_snippet() {
    local payload; payload="$(cat || true)"
    PAYLOAD_E="$payload" MAXLEN="$SNIPPET_MAX" python3 - <<'PY' 2>/dev/null
import json, os
raw = os.environ["PAYLOAD_E"]
maxlen = int(os.environ["MAXLEN"])
text = ""
try:
    obj = json.loads(raw)
    # last_assistant_message -- то, что Claude Code реально кладёт в payload
    # Stop-хука. Прежний список ключей не содержал ни одного существующего,
    # поэтому в дневник 45 дней писалось "(turn ended; no text)": 81 заглушка
    # из ~90 строк. Остальные ключи оставлены для совместимости с иными
    # источниками (--source может быть не только stop-hook).
    for key in ("last_assistant_message", "assistant_response", "summary",
                "last_message", "transcript", "text"):
        v = obj.get(key)
        if isinstance(v, str) and v.strip():
            text = v.strip(); break
    if not text and isinstance(obj.get("transcript_path"), str):
        # Запасной путь: harness может отдать только ссылку на стенограмму.
        try:
            with open(obj["transcript_path"], encoding="utf-8") as fh:
                for line in fh:
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    msg = entry.get("message") or {}
                    if msg.get("role") != "assistant":
                        continue
                    content = msg.get("content")
                    if isinstance(content, str) and content.strip():
                        text = content.strip()
                    elif isinstance(content, list):
                        parts = [c.get("text", "") for c in content
                                 if isinstance(c, dict) and c.get("type") == "text"]
                        joined = " ".join(p for p in parts if p).strip()
                        if joined:
                            text = joined
        except OSError:
            pass
    if not text and isinstance(obj.get("messages"), list):
        for m in reversed(obj["messages"]):
            if isinstance(m, dict) and isinstance(m.get("content"), str):
                text = m["content"].strip(); break
except Exception:
    text = raw.strip()
print(text.replace("\n", " ")[:maxlen])
PY
}

# Последняя просьба человека из журнала сессии (transcript_path в payload Стоп-хука).
# Без неё запись хранит только ответ агента: после перезапуска непонятно, о чём шла речь.
# Обёртка <channel ...> из сообщений Telegram снимается, остаётся текст человека. Теги <media>
# плагина заменяются на короткие пометки (те же строки пишет TS-код), цитаты убираются.
extract_request() {
    local payload="${1:-}"
    PAYLOAD_E="$payload" MAXLEN="$SNIPPET_MAX" python3 -I - <<'PY2' 2>/dev/null || true
import html, json, os, re
maxlen = int(os.environ["MAXLEN"])

# Тег рендерит renderMediaDescriptor плагина: внутри значений «>» и кавычки экранированы,
# поэтому первый «>» закрывает тег. Незакрытый тег съедается до конца: file_id важнее.
MEDIA_TAG = re.compile(r'<media\s+kind=[^>]*(?:>|$)')
MEDIA_ATTR = re.compile(r'([\w-]+)="([^"]*)"')
# Тело цитаты — одна строка JSON без экранирования «<», поэтому настоящий закрывающий тег
# ищем в начале строки: такой же текст внутри цитаты блок не обрывает.
QUOTE_BLOCKS = (
    re.compile(r'<untrusted_metadata\b[^>]*>.*?\n</untrusted_metadata>', re.DOTALL),
    re.compile(r'<untrusted_metadata\b[^>]*>.*?</untrusted_metadata>', re.DOTALL),
)
PLAIN_LABELS = {"photo": "[фото]", "video_note": "[видеосообщение]", "sticker": "[стикер]"}

def media_label(match):
    attrs = {k: html.unescape(v).strip() for k, v in MEDIA_ATTR.findall(match.group(0))}
    kind = attrs.get("kind", "")
    name = attrs.get("name", "")
    if kind == "voice":
        spoken = attrs.get("transcript", "")
        label = f"[голосовое] {spoken}" if spoken else "[голосовое без расшифровки]"
    elif kind == "document":
        label = f"[файл {name}]" if name else "[файл]"
    elif kind == "audio":
        title = attrs.get("title") or name
        label = f"[аудио {title}]" if title else "[аудио]"
    elif kind == "video":
        label = f"[видео {name}]" if name else "[видео]"
    else:
        label = PLAIN_LABELS.get(kind, "[вложение]")
    return f" {label} "

try:
    payload = json.loads(os.environ["PAYLOAD_E"])
except Exception:
    payload = {}
if not isinstance(payload, dict):
    payload = {}
path = payload.get("transcript_path")
# Драйвер Codex кладёт запрос хода прямо в payload: журнал нити Codex в другом формате.
last = payload.get("last_user_message") if isinstance(payload.get("last_user_message"), str) else ""
if not last and isinstance(path, str):
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    msg = json.loads(line).get("message") or {}
                except ValueError:
                    continue
                if msg.get("role") != "user":
                    continue
                content = msg.get("content")
                if isinstance(content, list):
                    # результаты инструментов тоже приходят ролью user: это не человек
                    content = " ".join(c.get("text", "") for c in content
                                       if isinstance(c, dict) and c.get("type") == "text")
                if isinstance(content, str) and content.strip():
                    last = content
    except OSError:
        pass
for block in QUOTE_BLOCKS:
    last = block.sub(" ", last)
last = re.sub(r"</?channel[^>]*>", " ", last)
# Замена тегов — последней и за один проход: разэкранированный текст повторно не разбирается.
last = MEDIA_TAG.sub(media_label, last)
print(" ".join(last.split())[:maxlen])
PY2
}

main() {
    local source="agent" text=""
    while [ $# -gt 0 ]; do
        case "$1" in
            --source) source="${2:-agent}"; shift 2 ;;
            --text)   text="${2:-}"; shift 2 ;;
            *) shift ;;
        esac
    done

    local ws script_dir
    script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
    ws="${AGENT_WORKSPACE:-$(cd "$script_dir/.." && pwd)}"
    local episodic="$ws/core/active/episodic.md"
    mkdir -p "$(dirname "$episodic")"
    touch "$episodic"

    # Text may come via --text or be extracted from a stdin payload.
    if [ -z "$text" ]; then
        local payload request
        payload="$(cat || true)"
        text="$(printf '%s' "$payload" | extract_snippet)"
        request="$(extract_request "$payload")"
        if [ -n "$request" ] && [ -n "$text" ]; then
            text="Просьба: ${request} | Ответ: ${text}"
        fi
    else
        text="$(printf '%s' "$text" | tr '\n' ' ')"
        text="${text:0:$SNIPPET_MAX}"
    fi
    [ -z "$text" ] && text="(turn ended; no text)"

    local salience ts
    salience="$(classify_salience "$text")"
    ts="$(date -u +%Y-%m-%d\ %H:%M)"

    {
        echo ""
        echo "### ${ts} [${source}] {${salience}}"
        echo ""
        echo "${text}"
    } >> "$episodic"
    return 0
}

# Only run main when executed directly (so tests can source classify_salience).
if [ "${BASH_SOURCE[0]}" = "${0}" ]; then
    main "$@" || exit 0
fi
