// Разбор журнала сессии Claude Code: запись об ошибке лимита и сообщения из Telegram,
// оставшиеся без ответа из-за неё. Разбор тега channel повторяет reply_guard.py.

import { open } from 'node:fs/promises'
import { z } from 'zod'

// Журналы вырастают до десятков мегабайт, а нужен только хвост.
const TAIL_BYTES = 8 * 1024 * 1024

const CHANNEL_TAG_RE =
  /^\s*<channel((?:\s+\w+="[^"]*")*)\s*>\n?([\s\S]*?)(?:\n?<\/channel>\s*)?$/
const ATTR_RE = /(\w+)="([^"]*)"/g
const TELEGRAM_SOURCE = 'source="telegram"'

const QuotaSchema = z.object({
  status: z.string().optional(),
  resetsAt: z.number().optional(),
  rateLimitType: z.string().optional(),
})

const RecordSchema = z.object({
  type: z.string(),
  isSidechain: z.boolean().optional(),
  promptId: z.string().optional(),
  isApiErrorMessage: z.boolean().optional(),
  apiError: z.string().optional(),
  quotaLimits: QuotaSchema.nullish(),
  apiErrorParams: z.object({ rate_limit_info: QuotaSchema.nullish() }).nullish(),
  message: z.object({ content: z.unknown(), stop_reason: z.string().nullish() }).optional(),
  attachment: z.object({ type: z.string().optional(), prompt: z.unknown() }).optional(),
})
export type JournalRecord = z.infer<typeof RecordSchema>

const TextBlockSchema = z.object({ type: z.literal('text'), text: z.string() })

/** Сообщение из Telegram, найденное в журнале. */
export interface ChannelMessage {
  chatId: string
  messageId: string
  content: string
  meta: Record<string, string>
}

/** Сведения о лимите из записи об ошибке. */
export interface ErrorInfo {
  apiError: string | undefined
  status: string | undefined
  /** Время сброса, мс эпохи. */
  resetsAt: number | undefined
  rateLimitType: string | undefined
}

/** Итог разбора прерванного хода. */
export interface InterruptedTurn {
  /** `null` — записи об этой ошибке в журнале (ещё) нет. */
  error: ErrorInfo | null
  messages: ChannelMessage[]
}

function textOf(content: unknown): string {
  if (typeof content === 'string') return content
  if (!Array.isArray(content)) return ''
  return content
    .map((block) => TextBlockSchema.safeParse(block))
    .map((parsed) => (parsed.success ? parsed.data.text : ''))
    .join('')
}

/** Разбирает тег channel; не Telegram или без номера сообщения — `null`. */
export function parseChannelTag(text: string): ChannelMessage | null {
  const match = CHANNEL_TAG_RE.exec(text)
  const attrs = match?.[1]
  if (attrs === undefined || !attrs.includes(TELEGRAM_SOURCE)) return null
  const meta: Record<string, string> = {}
  for (const [, key, value] of attrs.matchAll(ATTR_RE)) {
    if (key !== undefined && value !== undefined) meta[key] = value
  }
  const { chat_id: chatId, message_id: messageId } = meta
  if (!chatId || !messageId) return null
  return { chatId, messageId, content: match?.[2] ?? '', meta }
}

/** Значимые записи основной ветки; недописанные и чужие строки пропускаются. */
export function parseJournal(raw: string): JournalRecord[] {
  const records: JournalRecord[] = []
  for (const line of raw.split('\n')) {
    if (line.length === 0) continue
    let value: unknown
    try {
      value = JSON.parse(line)
    } catch {
      continue
    }
    const parsed = RecordSchema.safeParse(value)
    if (parsed.success && parsed.data.isSidechain !== true) records.push(parsed.data)
  }
  return records
}

/** Читает хвост журнала. Бросает, если файл недоступен. */
export async function readJournalTail(path: string): Promise<JournalRecord[]> {
  const file = await open(path, 'r')
  try {
    const { size } = await file.stat()
    const length = Math.min(size, TAIL_BYTES)
    const buffer = Buffer.alloc(length)
    await file.read(buffer, 0, length, size - length)
    return parseJournal(buffer.toString('utf8'))
  } finally {
    await file.close()
  }
}

function messageIn(record: JournalRecord): ChannelMessage | null {
  if (record.type === 'user') return parseChannelTag(textOf(record.message?.content))
  if (record.type === 'attachment' && record.attachment?.type === 'queued_command') {
    return parseChannelTag(textOf(record.attachment.prompt))
  }
  return null
}

function isTurnEnd(record: JournalRecord): boolean {
  return record.type === 'assistant'
    && (record.isApiErrorMessage === true || record.message?.stop_reason === 'end_turn')
}

// Ошибка прошлого хода с тем же текстом: после неё уже начался ход этого хука.
function isStale(after: JournalRecord[], promptId: string | undefined): boolean {
  return after.some((record) => promptId === undefined
    ? messageIn(record) !== null
    : record.type === 'user' && record.promptId === promptId)
}

function errorInfo(record: JournalRecord): ErrorInfo {
  const quota = record.quotaLimits ?? record.apiErrorParams?.rate_limit_info
  return {
    apiError: record.apiError,
    status: quota?.status,
    resetsAt: quota?.resetsAt === undefined ? undefined : quota.resetsAt * 1000,
    rateLimitType: quota?.rateLimitType,
  }
}

/**
 * Находит прерванный ход.
 *
 * @param records - Записи журнала.
 * @param errorText - Текст ошибки из хука (`last_assistant_message`).
 * @param promptId - `prompt_id` из хука, если пришёл.
 * @returns Запись об ошибке (или `null`) и сообщения Telegram прерванного хода.
 */
export function findInterruptedTurn(
  records: JournalRecord[],
  errorText: string,
  promptId?: string,
): InterruptedTurn {
  let errorIdx = -1
  for (let i = records.length - 1; i >= 0; i -= 1) {
    const record = records[i]
    if (record?.isApiErrorMessage === true && textOf(record.message?.content) === errorText) {
      if (!isStale(records.slice(i + 1), promptId)) errorIdx = i
      break
    }
  }
  // Записи об ошибке ещё нет — ход тянется до конца файла.
  const end = errorIdx < 0 ? records.length : errorIdx
  const messages: ChannelMessage[] = []
  for (let i = end - 1; i >= 0; i -= 1) {
    const record = records[i]
    if (record === undefined || isTurnEnd(record)) break
    const message = messageIn(record)
    if (message !== null) messages.unshift(message)
  }
  const found = records[errorIdx]
  return { error: found === undefined ? null : errorInfo(found), messages }
}

/** Есть ли сообщение в журнале (попала ли повторная выдача в эту сессию). */
export function hasMessage(records: JournalRecord[], chatId: string, messageId: string): boolean {
  return records.some((record) => {
    const message = messageIn(record)
    return message !== null && message.chatId === chatId && message.messageId === messageId
  })
}
