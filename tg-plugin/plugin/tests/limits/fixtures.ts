// Образцы записей журнала и тегов канала для тестов лимита.

export const LIMIT_TEXT = "You've hit your 5-hour limit · resets 8:05pm (UTC)"
export const RESETS_AT_SEC = 1_798_661_113
export const CHAT = '1001'

export function tag(messageId: string, body: string, chatId: string = CHAT): string {
  return `<channel source="labops-channel" source="telegram" chat_id="${chatId}" ` +
    `user_id="${chatId}" ts="2026-12-30T20:03:00Z" message_id="${messageId}">\n` +
    `${body}\n</channel>`
}

export function user(content: string, promptId?: string): object {
  return {
    type: 'user',
    isSidechain: false,
    ...(promptId !== undefined ? { promptId } : {}),
    message: { role: 'user', content },
  }
}

export function queued(prompt: string): object {
  return { type: 'attachment', attachment: { type: 'queued_command', prompt } }
}

/** Успешный вызов reply: вызов и его результат. */
export function replied(chatId: string = CHAT, isError = false): object[] {
  return [
    { type: 'assistant', message: { stop_reason: 'tool_use', content: [{
      type: 'tool_use', id: 't1', name: 'mcp__labops-channel__reply',
      input: { chat_id: chatId, text: 'делаю' },
    }] } },
    { type: 'user', message: { role: 'user', content: [{
      type: 'tool_result', tool_use_id: 't1', is_error: isError, content: 'sent',
    }] } },
  ]
}

/** Хук Stop не дал закончить ход. */
export function blockedStop(): object {
  return { type: 'user', isMeta: true,
    message: { role: 'user', content: 'Stop hook feedback:\nОтветь в чат' } }
}

export function endTurn(): object {
  return {
    type: 'assistant',
    message: { content: [{ type: 'text', text: 'OK' }], stop_reason: 'end_turn' },
  }
}

export function apiError(
  text: string = LIMIT_TEXT,
  rateLimitType: string = 'five_hour',
  resetsAt: number = RESETS_AT_SEC,
): object {
  return {
    type: 'assistant',
    isSidechain: false,
    message: { content: [{ type: 'text', text }], stop_reason: 'stop_sequence' },
    isApiErrorMessage: true,
    apiError: 'usage_limit_reached',
    error: 'rate_limit',
    quotaLimits: { status: 'rejected', resetsAt, rateLimitType },
  }
}

export function jsonl(records: object[]): string {
  return records.map((r) => `${JSON.stringify(r)}\n`).join('')
}
