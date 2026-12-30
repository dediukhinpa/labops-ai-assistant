// Вид лимита, время сброса и тексты: клиенту и модели.

export type LimitKind = 'five_hour' | 'weekly' | 'model' | 'unknown'

const LIMIT_TEXT_RE = /You(?:'|’)ve hit your .*limit/i
const MODEL_TYPE_RE = /opus|sonnet|haiku|fable|model/i
const MODEL_TEXT_RE = /your\s+(?:weekly\s+)?(?:opus|sonnet|haiku|fable)\b[^·]*limit/i
const WEEKLY_RE = /seven_day|weekly/i
const FIVE_HOUR_RE = /five_hour|5-hour|session limit/i
// «resets 8:05pm (UTC)», «resets Jan 2, 2027, 8:20pm (UTC)», «resets 8pm».
const RESET_RE = new RegExp(
  'resets\\s+(?:(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\\s+(\\d{1,2})' +
  '(?:,\\s*(\\d{4}))?,?\\s+(?:at\\s+)?)?(\\d{1,2})(?::(\\d{2}))?\\s*([ap]m)(?:\\s*\\(([^)]+)\\))?',
  'i',
)
const MONTHS = [
  'jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec',
]
const HALF_DAY_HOURS = 12

const KIND_TEXT: Record<LimitKind, string> = {
  five_hour: 'Закончился пятичасовой лимит подписки Claude.',
  weekly: 'Закончился недельный лимит подписки Claude.',
  model: 'Закончился лимит подписки Claude на эту модель.',
  unknown: 'Закончился лимит подписки Claude.',
}

/** Это отказ по лимиту подписки, а не краткий 429? */
export function isLimitText(text: string): boolean {
  return LIMIT_TEXT_RE.test(text)
}

/** Вид лимита по `rateLimitType` из журнала и тексту ошибки. */
export function limitKind(rateLimitType: string | undefined, text: string): LimitKind {
  const type = rateLimitType ?? ''
  if (MODEL_TYPE_RE.test(type) || MODEL_TEXT_RE.test(text)) return 'model'
  if (WEEKLY_RE.test(type) || WEEKLY_RE.test(text)) return 'weekly'
  if (FIVE_HOUR_RE.test(type) || FIVE_HOUR_RE.test(text)) return 'five_hour'
  return 'unknown'
}

function serverTimeZone(): string {
  return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC'
}

/** Пояс из настройки; пустой или неизвестный — пояс сервера. */
export function resolveTimeZone(raw: string | undefined): string {
  if (raw === undefined || raw.trim() === '') return serverTimeZone()
  try {
    return new Intl.DateTimeFormat('en-US', { timeZone: raw.trim() }).resolvedOptions().timeZone
  } catch {
    return serverTimeZone()
  }
}

interface WallTime {
  year: number
  month: number
  day: number
  hour: number
  minute: number
}

function wallTime(ms: number, timeZone: string): WallTime {
  const parts = new Intl.DateTimeFormat('en-US', {
    timeZone,
    hourCycle: 'h23',
    year: 'numeric',
    month: 'numeric',
    day: 'numeric',
    hour: 'numeric',
    minute: 'numeric',
  }).formatToParts(ms)
  const get = (type: Intl.DateTimeFormatPartTypes): number =>
    Number(parts.find((p) => p.type === type)?.value)
  return {
    year: get('year'),
    month: get('month') - 1,
    day: get('day'),
    hour: get('hour'),
    minute: get('minute'),
  }
}

function epochOf(wall: WallTime, timeZone: string): number {
  const target = Date.UTC(wall.year, wall.month, wall.day, wall.hour, wall.minute)
  const offset = (ms: number): number => {
    const w = wallTime(ms, timeZone)
    return Date.UTC(w.year, w.month, w.day, w.hour, w.minute) - ms
  }
  // Второй проход поправляет смещение около перевода часов.
  return target - offset(target - offset(target))
}

/**
 * Время сброса из текста ошибки.
 *
 * @param text - «… resets 8:05pm (UTC)».
 * @param now - Текущее время, мс: от него берётся ближайшая подходящая дата.
 * @returns Мс эпохи или `null`, если времени в тексте нет или пояс неизвестен.
 */
export function parseResetTime(text: string, now: number): number | null {
  const m = RESET_RE.exec(text)
  if (m === null) return null
  const [, month, day, year, hour, minute, half, zone] = m
  const timeZone = zone ?? serverTimeZone()
  try {
    const today = wallTime(now, timeZone)
    const wall: WallTime = {
      year: year === undefined ? today.year : Number(year),
      month: month === undefined ? today.month : MONTHS.indexOf(month.toLowerCase()),
      day: day === undefined ? today.day : Number(day),
      hour: (Number(hour) % HALF_DAY_HOURS) + (half?.toLowerCase() === 'pm' ? HALF_DAY_HOURS : 0),
      minute: Number(minute ?? 0),
    }
    const at = epochOf(wall, timeZone)
    if (at > now || year !== undefined) return at
    // Без даты — завтра, без года — следующий год.
    // Переполнение дня (31 + 1) переносит на следующий месяц само (Date.UTC).
    return month === undefined
      ? epochOf({ ...wall, day: wall.day + 1 }, timeZone)
      : epochOf({ ...wall, year: wall.year + 1 }, timeZone)
  } catch {
    return null
  }
}

/** «в 21:10 (UTC)», для другого дня «2 января в 20:20 (UTC)». */
export function formatResetTime(resetsAt: number, now: number, timeZone: string): string {
  const parts = new Intl.DateTimeFormat('ru-RU', {
    timeZone,
    day: 'numeric',
    month: 'long',
    hour: '2-digit',
    minute: '2-digit',
    timeZoneName: 'short',
  }).formatToParts(resetsAt)
  const get = (type: Intl.DateTimeFormatPartTypes): string =>
    parts.find((p) => p.type === type)?.value ?? ''
  const a = wallTime(resetsAt, timeZone)
  const b = wallTime(now, timeZone)
  const sameDay = a.year === b.year && a.month === b.month && a.day === b.day
  const date = sameDay ? '' : `${get('day')} ${get('month')} `
  return `${date}в ${get('hour')}:${get('minute')} (${get('timeZoneName')})`
}

/** Сообщение клиенту о лимите. */
export function limitNotice(
  kind: LimitKind,
  resetsAt: number | null,
  now: number,
  timeZone: string,
): string {
  const when = resetsAt === null
    ? 'Когда он обновится, пока неизвестно.'
    : `Он обновится ${formatResetTime(resetsAt, now, timeZone)}.`
  return `${KIND_TEXT[kind]} ${when} ` +
    'После этого я продолжу сам, присылать сообщение снова не нужно.'
}

/** Указание модели при продолжении после лимита. */
export function resumeContext(
  messages: ReadonlyArray<{ chatId: string; messageId: string; answered: boolean }>,
): string {
  const list = (answered: boolean): string => messages
    .filter((m) => m.answered === answered)
    .map((m) => `message_id=${m.messageId} (chat_id=${m.chatId})`)
    .join(', ')
  const parts = ['Лимит подписки прервал работу над сообщениями из Telegram.']
  const silent = list(false)
  const answered = list(true)
  if (silent !== '') {
    parts.push(`Без ответа: ${silent}. Ответь на каждое из них ровно один раз через ` +
      'инструмент reply канала labops-channel.')
  }
  if (answered !== '') {
    parts.push(`Ответ уже уходил: ${answered}. Доведи начатое до конца; пиши снова, только ` +
      'если есть новый результат.')
  }
  return `${parts.join(' ')} Уже сделанное не повторяй.`
}

/** Пометка перед повторно выданным сообщением. */
export function redeliveryNote(answered: boolean): string {
  return answered
    ? '[Работа над этим запросом прервана лимитом подписки, первый ответ человеку уже ушёл. ' +
      'Проверь, что сделано, доведи до конца и напиши, только если есть новый результат.]'
    : '[Этот запрос прерван лимитом подписки. Часть работы могла быть уже сделана: проверь ' +
      'это, не повторяй сделанное и ответь один раз. Если твой ответ на него уже есть выше, ' +
      'снова не отвечай.]'
}
