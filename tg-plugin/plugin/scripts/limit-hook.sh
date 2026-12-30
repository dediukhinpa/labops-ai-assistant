#!/usr/bin/env bash
# limit-hook.sh — хук StopFailure / Stop / UserPromptSubmit: сообщает плагину о лимите подписки
# (POST /hooks/limit). Регистрирует его session-exec.sh на старте агента.
#
# Всегда код 0 и пустой stdout, кроме context в ответ на UserPromptSubmit: сбой хука не должен
# мешать сессии. Токен берётся только из окружения (не в argv) и никуда не печатается.
set -euo pipefail
trap 'exit 0' EXIT

# stdin вычитываем ДО любого раннего выхода, иначе пишущий в нас процесс словит SIGPIPE.
payload="$(cat 2>/dev/null || true)"

[ "${CLAUDE_SDK_CHILD:-0}" != "1" ] || exit 0

# Быстрый путь: Stop и UserPromptSubmit идут на каждом ходу, а пока лимита не было, файла
# состояния нет — ни python, ни сети. Внутри строк JSON кавычки экранированы, поэтому текст
# prompt под этот шаблон не подходит.
failure_re='"hook_event_name"[[:space:]]*:[[:space:]]*"StopFailure"'
if [ ! -f "${TELEGRAM_STATE_DIR:-}/limit-state.json" ] && ! [[ "$payload" =~ $failure_re ]]; then
  exit 0
fi

# Без порта или токена слать некуда.
[ -n "${TELEGRAM_WEBHOOK_PORT:-}" ] && [ -n "${TELEGRAM_WEBHOOK_TOKEN:-}" ] || exit 0

# http.client не читает прокси из окружения и не ходит по редиректам — токен уйдёт только
# плагину. Трассировки глушим: в тексте исключения может оказаться значение заголовка.
sender="$(cat <<'PY'
import http.client, json, os, signal, sys

DEADLINE_S = 3.0
# Маршрут ограничивает тело запроса; на Stop в этом поле весь ответ модели.
MAX_MESSAGE_CHARS = 8192
RESUME_PREFIX = "Your claude.ai usage limit has reset"
EVENTS = ("StopFailure", "Stop", "UserPromptSubmit")


def main():
    # Общий предел на весь обмен: таймаут сокета действует лишь на отдельную операцию.
    signal.signal(signal.SIGALRM, lambda *_: os._exit(0))
    signal.setitimer(signal.ITIMER_REAL, DEADLINE_S)
    data = json.loads(sys.stdin.buffer.read())
    event = data.get("hook_event_name")
    if event not in EVENTS:
        return
    body = {"event": event}
    for key in ("session_id", "transcript_path", "prompt_id", "error", "last_assistant_message"):
        value = data.get(key)
        if isinstance(value, str):
            body[key] = value[:MAX_MESSAGE_CHARS] if key == "last_assistant_message" else value
    body["stop_hook_active"] = data.get("stop_hook_active") is True
    prompt = data.get("prompt")
    body["resumed"] = isinstance(prompt, str) and prompt.startswith(RESUME_PREFIX)
    conn = http.client.HTTPConnection(
        os.environ.get("TELEGRAM_WEBHOOK_HOST") or "127.0.0.1",
        int(os.environ["TELEGRAM_WEBHOOK_PORT"]),
        timeout=DEADLINE_S,
    )
    conn.request(
        "POST",
        "/hooks/limit",
        body=json.dumps(body, ensure_ascii=False).encode("utf-8", "replace"),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + os.environ["TELEGRAM_WEBHOOK_TOKEN"],
        },
    )
    response = conn.getresponse()
    if response.status != 200 or event != "UserPromptSubmit":
        return
    context = json.loads(response.read()).get("context")
    if isinstance(context, str) and context:
        sys.stdout.buffer.write(context.encode("utf-8", "replace") + b"\n")


try:
    main()
except Exception:
    pass
PY
)"

printf '%s' "$payload" | python3 -I -c "$sender" 2>/dev/null || true
exit 0
