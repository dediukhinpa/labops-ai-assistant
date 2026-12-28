// Решения по упавшему ходу: временный ли сбой, можно ли повторить вход и чем его заменить.
//
// Главное правило: ход, который уже что-то сделал (письмо, запись, команда), не повторяется
// исходным текстом — иначе действие выполнится дважды. Все действия завершены — в ту же нить
// идёт «продолжи»; исход действия неизвестен — решает человек.

/** Паузы перед повторами временного сбоя; их число — предел повторов. */
export const TURN_RETRY_PAUSES_MS: readonly number[] = [15_000, 60_000]
/** Подсказка «try again in N» длиннее этого — уже не краткий 429, а лимит использования. */
export const SHORT_RETRY_HINT_MAX_MS = 600_000
/** Запас к подсказке сервера о паузе. */
const RETRY_HINT_MARGIN_MS = 1_000
/** Сколько символов исходной просьбы напоминать в новой нити. */
const REQUEST_QUOTE_MAX = 4_000

export type FailureKind = 'limit' | 'transient' | 'permanent'

export interface TurnFailure {
  kind: FailureKind
  /** Сколько просит подождать сервер, мс. */
  retryAfterMs?: number
}

/** Что ход успел сделать: завершённые действия и начатые с неизвестным исходом. */
export interface TurnTrace {
  /** Нить, в истории которой эти действия видны модели. */
  threadId: string
  done: string[]
  open: string[]
}

const LIMIT_TEXT = /usage limit|hit your usage|quota|try again at\b/i
const TRANSIENT_TEXT =
  /rate.?limit|too many requests|\b(?:408|425|429|5\d\d)\b|overloaded|at capacity|time[d ]?.?out|connection|disconnected|temporar|network/i
const RETRY_HINT = /try again in\s+(\d+(?:\.\d+)?)\s*(ms|milliseconds?|s|secs?|seconds?|m|mins?|minutes?|h|hours?)\b/i

const LIMIT_CODES: ReadonlySet<string> = new Set(['usageLimitExceeded', 'sessionBudgetExceeded'])
const TRANSIENT_CODES: ReadonlySet<string> = new Set([
  'rateLimitExceeded',
  'flexUnavailable',
  'serverOverloaded',
  'policyCapacityUnavailable',
  'internalServerError',
])
/** Варианты с кодом HTTP внутри: временные, если сервер не отверг сам запрос. */
const HTTP_CODES: ReadonlySet<string> = new Set([
  'httpConnectionFailed',
  'responseStreamConnectionFailed',
  'responseStreamDisconnected',
  'responseTooManyFailedAttempts',
])
const RETRYABLE_4XX: ReadonlySet<number> = new Set([408, 425, 429])
const HTTP_SERVER_ERROR = 500
const HTTP_CLIENT_ERROR = 400

function record(value: unknown): Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {}
}

function retryHintMs(message: string): number | undefined {
  const m = RETRY_HINT.exec(message)
  if (m === null) return undefined
  const amount = Number.parseFloat(m[1]!)
  const unit = m[2]!.toLowerCase()
  if (unit === 'ms' || unit.startsWith('milli')) return amount
  if (unit.startsWith('s')) return amount * 1_000
  if (unit.startsWith('m')) return amount * 60_000
  return amount * 3_600_000
}

/**
 * Разобрать ошибку хода. Код ошибки app-server (codexErrorInfo) важнее текста: краткий 429
 * («слишком часто») и исчерпанный лимит подписки пишутся похоже, а ждать их надо по-разному.
 *
 * @param error Поле error хода (TurnError).
 */
export function classifyTurnError(error: unknown): TurnFailure {
  const err = record(error)
  const message = typeof err.message === 'string' ? err.message : ''
  const hint = retryHintMs(message)
  const transient: TurnFailure = {
    kind: 'transient',
    ...(hint !== undefined ? { retryAfterMs: hint + RETRY_HINT_MARGIN_MS } : {}),
  }
  const info = err.codexErrorInfo
  const code = typeof info === 'string' ? info : (Object.keys(record(info))[0] ?? '')
  if (LIMIT_CODES.has(code)) return { kind: 'limit' }
  const longHint = hint !== undefined && hint > SHORT_RETRY_HINT_MAX_MS
  if (TRANSIENT_CODES.has(code)) return longHint ? { kind: 'limit' } : transient
  if (HTTP_CODES.has(code)) {
    const status = record(record(info)[code]).httpStatusCode
    // Сервер мог назвать лимит только текстом, а кодом дать общий 429.
    if (LIMIT_TEXT.test(message) || longHint) return { kind: 'limit' }
    if (typeof status !== 'number' || status >= HTTP_SERVER_ERROR) return transient
    if (status < HTTP_CLIENT_ERROR || RETRYABLE_4XX.has(status)) return transient
    return { kind: 'permanent' }
  }
  if (code !== '' && code !== 'other') return { kind: 'permanent' }
  if (LIMIT_TEXT.test(message) || longHint) return { kind: 'limit' }
  return hint !== undefined || TRANSIENT_TEXT.test(message) ? transient : { kind: 'permanent' }
}

const READ_ONLY_COMMANDS: ReadonlySet<string> = new Set(['read', 'listFiles', 'search'])

/**
 * Действие хода с возможным последствием — или undefined, если элемент только читает или
 * рассуждает. Сомнение решается в пользу «действие»: лишняя осторожность дешевле второго письма.
 * В подписи нет аргументов: в них бывают личные данные и ключи.
 *
 * @param item Элемент из item/started или item/completed.
 */
export function actionLabel(item: Record<string, unknown>): string | undefined {
  switch (item.type) {
    case 'commandExecution': {
      const parsed = Array.isArray(item.commandActions) ? (item.commandActions as unknown[]) : []
      const readOnly =
        parsed.length > 0 &&
        parsed.every(a => READ_ONLY_COMMANDS.has(String(record(a).type))) &&
        !String(item.command ?? '').includes('>')
      return readOnly ? undefined : 'команда'
    }
    case 'fileChange':
      return 'правка файлов'
    case 'mcpToolCall':
      return item.readOnlyHint === true ? undefined : `${String(item.server)}.${String(item.tool)}`
    case 'dynamicToolCall':
      return String(item.tool ?? 'инструмент')
    case 'collabAgentToolCall':
      return 'субагент'
    case 'imageGeneration':
      return 'создание изображения'
    default:
      return undefined
  }
}

/** Изменение в списке действий хода; label не задан — действие не состоялось, убрать. */
export interface ActionChange {
  id: string
  label: string | undefined
  done: boolean
}

/** Субагент ещё работает: его действия идут в чужой нити, и их исход нам не виден. */
const AGENT_RUNNING: ReadonlySet<string> = new Set(['pendingInit', 'running'])

/** Виды subAgentActivity, после которых субагент больше не работает. */
const AGENT_FINISHED_ACTIVITY: ReadonlySet<string> = new Set(['completed', 'interrupted'])

/**
 * Что элемент нити меняет в списке действий хода.
 *
 * Вызов инструмента субагентов завершается сразу после запуска, поэтому действием считается
 * сам субагент: он открыт, пока app-server не назовёт его состояние конечным.
 *
 * @param item Элемент из item/started или item/completed.
 * @param completed Элемент завершён.
 */
export function actionsOf(item: Record<string, unknown>, completed: boolean): ActionChange[] {
  if (item.type === 'subAgentActivity') {
    if (!AGENT_FINISHED_ACTIVITY.has(String(item.kind))) return []
    return [{ id: `agent:${String(item.agentThreadId)}`, label: 'субагент', done: true }]
  }
  const label = actionLabel(item)
  if (label === undefined) return []
  const id = String(item.id)
  if (item.status === 'declined') return [{ id, label: undefined, done: true }]
  if (item.type === 'collabAgentToolCall' && completed) {
    const states = record(item.agentsStates)
    const receivers = Array.isArray(item.receiverThreadIds) ? item.receiverThreadIds.map(String) : []
    const agents = new Set([...Object.keys(states), ...receivers])
    if (agents.size > 0) {
      return [
        { id, label: undefined, done: true },
        ...[...agents].map(agent => {
          const status = record(states[agent]).status
          return { id: `agent:${agent}`, label, done: typeof status === 'string' && !AGENT_RUNNING.has(status) }
        }),
      ]
    }
  }
  // Ошибка инструмента не значит «ничего не произошло»: модель должна это проверить.
  return [{ id, label: completed && item.status === 'failed' ? `${label} (с ошибкой)` : label, done: completed }]
}

/** Подписи действий одной строкой: «команда ×3, правка файлов». */
export function summarizeActions(labels: readonly string[]): string {
  const counts = new Map<string, number>()
  for (const label of labels) counts.set(label, (counts.get(label) ?? 0) + 1)
  return [...counts].map(([label, n]) => (n > 1 ? `${label} ×${n}` : label)).join(', ')
}

/** Внутренние серверы агента: их имена человеку ничего не говорят. */
const INNER_SERVERS: readonly (readonly [RegExp, string])[] = [
  [/^second_brain-memory[\w-]*\.[\w-]+/, 'запись в память'],
  [/^second_brain-task[\w-]*\.[\w-]+/, 'работа с доской задач'],
  [/^second_brain-[\w-]+\.[\w-]+/, 'обращение к другому агенту'],
  [/^labops-channel\.[\w-]+/, 'сообщение в чат'],
]

/**
 * Те же действия для человека. Имена внешних инструментов (mail.send) остаются: по ним видно,
 * что проверить, когда исход действия неизвестен.
 */
export function describeActions(labels: readonly string[]): string {
  return summarizeActions(
    labels.map(label =>
      INNER_SERVERS.reduce((text, [name, words]) => text.replace(name, words), label),
    ),
  )
}

/**
 * Вход вместо исходного, когда ход упал после завершённых действий.
 *
 * @param trace Что сделал упавший ход.
 * @param threadId Нить, в которую уйдёт вход.
 * @param requests Исходные просьбы: в другой нити их нет в истории, поэтому они цитируются.
 */
export function continuationText(
  trace: TurnTrace,
  threadId: string,
  requests: readonly string[],
): string {
  const lines = [
    '[Служебное сообщение драйвера, не от человека]',
    'Прошлый ход прервался из-за сбоя связи с моделью. ' +
      `Уже выполнено: ${summarizeActions(trace.done)}.`,
    'Не начинай задачу сначала и не повторяй выполненные действия, особенно отправку сообщений ' +
      'и запись. Проверь по истории и по результату, на чём остановился, и доведи до конца. ' +
      'Если непонятно, состоялось ли действие, спроси человека.',
  ]
  if (threadId !== trace.threadId) {
    const quote = requests.join('\n').slice(0, REQUEST_QUOTE_MAX)
    lines.push('Прежней истории в этой нити нет. Исходная просьба, уже частично выполненная:', quote)
  }
  return lines.join('\n')
}

/** Сообщение человеку: исход действия неизвестен, сам драйвер ход не повторяет. */
export function uncertainNotice(trace: TurnTrace): string {
  const done = trace.done.length > 0 ? `Выполнено: ${describeActions(trace.done)}.\n` : ''
  return (
    '⚠️ Работа прервалась из-за сбоя, и я не знаю, завершилось ли последнее действие: ' +
    `${describeActions(trace.open)}.\n${done}` +
    'Сам не повторяю, чтобы не сделать это дважды. Напишите «продолжай», и я сначала проверю, что получилось.'
  )
}

/** Сообщение человеку: повторы не помогли. Текст ошибки остаётся в журнале. */
export function gaveUpNotice(attempts: number, done: readonly string[]): string {
  const did = done.length > 0 ? `\nДо сбоя выполнено: ${describeActions(done)}.` : ''
  return (
    `⚠️ Не получилось выполнить запрос из-за сбоя, попыток: ${attempts}.${did}\n` +
    'Напишите «продолжай», когда попробовать снова.'
  )
}
