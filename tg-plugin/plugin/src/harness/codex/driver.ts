// Драйвер агента на Codex: одна долгоживущая нить `codex app-server` вместо сессии Claude
// Code в tmux.
//
// Входы (Telegram, задачи agent router, webhook) приходят в deliver() и идут в одну очередь.
// Свободна нить — сообщение начинает ход (turn/start). Ход уже идёт и сообщение из того же
// чата — оно доставляется вдогонку (turn/steer), как дописка человека в активный разговор.
// Задачи с доски и webhook вдогонку не идут: каждая — отдельный ход.
// Из другого чата — ждёт конца хода: финальный ответ хода уходит в чат, который его начал.
//
// Выходы: события хода → статус и прогресс в Telegram (через формат хуков Claude, см.
// events.ts); финальное сообщение хода → оператору, если агент не отправил тот же текст
// инструментом reply. Хуки памяти (session-start, stop, precompact, heartbeat, session-end)
// вызывает сам драйвер — у Claude их вызывает харнес.
//
// Подтверждения не ожидаются (approval_policy = never), но если придут — отклоняются и
// пишутся в журнал. Запросы MCP elicitation при never app-server решает сам и сюда не передаёт
// (см. ElicitationMode); человеку они показываются, только когда режим включён. Вопрос пользователю (request_user_input) уходит обычным текстом в чат
// хода — без кнопок; ответ оператора (следующее сообщение в том же чате) драйвер возвращает
// как результат синхронного вызова. Асинхронный вопрос (request_user_input_async) ход не
// останавливает: драйвер шлёт его тем же обычным текстом, а ответ человека приходит обычным
// сообщением и начинает (или продолжает) ход — отдельной корреляции ответа не требуется.
//
// Живучесть: heartbeat в простое — по таймеру, во время хода — только по уведомлениям нити,
// поэтому зависший ход виден watchdog. Сверх того сторож хода внутри драйвера: нить молчит
// дольше предела — turn/interrupt, не помогло — выход с ошибкой (watchdog перезапустит).
//
// Надёжность входа: сообщения, ждущие в очереди, сквозь пишутся в файл очереди и
// восстанавливаются на старте; задачи из папки-очереди подтверждаются (файл удаляется) только
// после конца хода, который их взял (DeliveryHandle).
//
// Упавший ход (turn-retry.ts): временный сбой повторяется после паузы, но ход, который уже
// что-то сделал, исходным текстом не повторяется — в нить идёт «продолжи», а при неизвестном
// исходе действия решает человек. Вход идущего хода лежит в файле очереди и переживает падение.
//
// Цель (/goal, goals.ts): пока она активна, ходы начинает сам app-server — драйвер принимает их
// (adoptServerTurn). Свой ход драйвер начинает, только придержав цель, и возвращает её в работу,
// когда очередь пуста (pump).

import { appendFileSync, mkdirSync, readFileSync, renameSync, rmSync, statSync, writeFileSync } from 'fs'
import { dirname, join } from 'path'

import type { Logger } from '../../log.js'
import type { ChannelEvent } from '../../channel/notify.js'
import { formatChannelInbound } from '../../channel/notify.js'
import type { ElicitationRequest, ElicitationResult } from '../../channel/elicitation.js'
import { diaryText } from '../../memory/diary-text.js'
import {
  acceptSummary,
  awaitsAnswer,
  composeHandoff,
  DIALOG_ALONE_CHARS,
  DIALOG_MAX_PAGES,
  DIALOG_PAGE_TURNS,
  MESSAGE_MAX_CHARS,
  DIALOG_WITH_SUMMARY_CHARS,
  dialogFromTurns,
  freshDiary,
  HANDOFF_PROMPT,
  HANDOFF_TIMEOUT_MS,
  historyItem,
  joinDialogs,
  parseCarry,
  renderDialog,
  type DialogLine,
  type HandoffCarry,
} from './handoff.js'
import { McpWatch } from './mcp-watch.js'
import {
  clearHookNotice,
  findRequiredHookProblem,
  hookNoticeDue,
  markHookNotice,
  type RequiredHook,
} from './required-hook.js'
import {
  changeReason,
  HANDOFF_RETRY_TURNS,
  MAX_HANDOFF_FAILURES,
  ThreadParticipants,
  type ThreadBudget,
  type ThreadChangeReason,
  type ThreadParticipant,
} from './thread-change.js'
import { GOAL_BUDGET_DEFAULT_TOKENS, GoalController, goalFailureNotice } from './goals.js'
import { AppServerConnection, RPC_METHOD_NOT_FOUND, RpcError, type LineTransport } from './rpc.js'
import {
  actionsOf,
  classifyTurnError,
  continuationText,
  gaveUpNotice,
  TURN_RETRY_PAUSES_MS,
  uncertainNotice,
  type TurnTrace,
} from './turn-retry.js'
import {
  isAsyncAgentMessage,
  lastAgentMessage,
  normalizeForDedup,
  planHook,
  promptHook,
  replyTextOf,
  stopHook,
  toolHook,
  type CodexItem,
  type HookContext,
  type PlanStep,
} from './events.js'

export { rotationDue } from './thread-change.js'

/** Минимальный интервал между вызовами heartbeat-хука. */
export const HEARTBEAT_MIN_INTERVAL_MS = 15_000
/** Heartbeat в простое: watchdog по нему отличает живой драйвер от зависшего. */
export const IDLE_HEARTBEAT_INTERVAL_MS = 60_000
/** Как часто сторож хода проверяет, не замолчала ли нить. */
export const TURN_WATCH_INTERVAL_MS = 15_000
/**
 * Сколько ход может идти без единого уведомления нити, прежде чем драйвер его прервёт.
 * Должно быть заметно меньше порога watchdog (WATCHDOG_CODEX_HEARTBEAT_STALE_SEC, 300 с):
 * во время хода heartbeat пишется только по уведомлениям, и при пороге выше watchdog
 * перезапустил бы агента раньше, без предупреждения в чат. Действует, только пока у хода
 * нет незавершённых элементов (иначе — ITEM_STALL_DEFAULT_MS); переопределяется TURN_STALL_ENV.
 */
export const TURN_STALL_DEFAULT_MS = 180_000
/** Переменная окружения: предел молчания хода в секундах. */
export const TURN_STALL_ENV = 'LABOPS_CODEX_TURN_STALL_SEC'
/**
 * Предел молчания, пока у хода есть незавершённый элемент (item/started без item/completed:
 * команда, MCP-вызов, рассуждение, правка файлов и т. п.). Ход не завис, а ждёт инструмент или
 * модель: тихая сборка, тесты, sleep, долгое рассуждение без summaries законно молчат минутами.
 * Короткий TURN_STALL_DEFAULT_MS действует только когда незавершённых элементов нет — сервер
 * замолчал между элементами.
 */
export const ITEM_STALL_DEFAULT_MS = 1_800_000
/** Переменная окружения: предел молчания при незавершённом элементе, в секундах. */
export const ITEM_STALL_ENV = 'LABOPS_CODEX_ITEM_STALL_SEC'
/** Сколько ждать конца хода после turn/interrupt сторожа, прежде чем выйти с ошибкой. */
export const STALL_INTERRUPT_GRACE_MS = 30_000
/** Сколько подряд неудачных thread/resume (не «нити нет») терпеть, прежде чем начать новую. */
export const MAX_RESUME_FAILURES = 3
/**
 * Ротация контекста: после скольких ходов нить пересоздаётся (свежий контекст = быстрые и
 * неотупевшие ответы; долгая память переживает сброс в second-brain). 0 — ротация по ходам выкл.
 */
export const CONTEXT_ROTATE_TURNS_DEFAULT = 60
/** Переменная окружения: порог ротации по числу ходов (0 — выключить). */
export const CONTEXT_ROTATE_TURNS_ENV = 'LABOPS_CODEX_ROTATE_TURNS'
/** Ротация контекста: при каком размере журнала нити (байт) пересоздавать. 0 — по размеру выкл. */
export const CONTEXT_ROTATE_BYTES_DEFAULT = 6_000_000
/** Переменная окружения: порог ротации по размеру журнала нити в байтах (0 — выключить). */
export const CONTEXT_ROTATE_BYTES_ENV = 'LABOPS_CODEX_ROTATE_BYTES'
/** Активная цель без ходов дольше этого — сервер её не продолжает, нужно подтолкнуть. */
export const GOAL_IDLE_NUDGE_MS = 60_000
/** Реакция «агент прочитал сообщение» — как у Claude (ставится, когда ход взял сообщение). */
export const READ_REACTION = '👀'
/** Реакция «готово» на конец хода — как Stop-хук у Claude (заменяет 👀 на сообщениях хода). */
export const DONE_REACTION = '👌'
/** Сколько ждать старта нити (resume/start грузят историю и MCP-серверы). */
export const THREAD_START_TIMEOUT_MS = 120_000
/** Как часто драйвер сверяет файл режима pii-proxy. */
export const PII_MODE_POLL_INTERVAL_MS = 5_000
/** Сколько ждать конца хода после turn/interrupt при переходе напрямую. */
export const PII_INTERRUPT_TIMEOUT_MS = 10_000
/** Шаг ожидания конца прерванного хода, мс. */
const INTERRUPT_POLL_MS = 50
/** Сколько id асинхронных сообщений агента помнить, чтобы не отправить одно дважды. */
export const ASYNC_SEEN_LIMIT = 200
/**
 * Запас к объявленному времени снятия лимита использования: бэкенд снимает лимит не минута
 * в минуту, поэтому авто-повтор ставится позже. Переопределяется USAGE_LIMIT_BUFFER_ENV.
 */
export const USAGE_LIMIT_RETRY_BUFFER_DEFAULT_MS = 180_000
/** Переменная окружения: запас к времени снятия лимита, секунды. */
export const USAGE_LIMIT_BUFFER_ENV = 'LABOPS_CODEX_LIMIT_BUFFER_SEC'
/** Отложенный повтор, когда время снятия лимита из текста ошибки не разобрать. */
export const USAGE_LIMIT_RETRY_FALLBACK_DEFAULT_MS = 1_800_000
/** Переменная окружения: отложенный повтор при неизвестном времени снятия, секунды. */
export const USAGE_LIMIT_FALLBACK_ENV = 'LABOPS_CODEX_LIMIT_FALLBACK_SEC'
/** Верхний предел отложенного повтора: страховка от абсурдной паузы при кривом разборе времени. */
export const USAGE_LIMIT_RETRY_MAX_MS = 21_600_000
/**
 * Переменная окружения: смещение (минуты) часового пояса, в котором бэкенд называет
 * «try again at H:MM»; по умолчанию UTC (0). Промах пояса безопасен: повтор самокорректируется.
 */
export const USAGE_LIMIT_TZ_OFFSET_ENV = 'LABOPS_CODEX_LIMIT_TZ_OFFSET_MIN'
/** Единица времени → множитель в мс (для «try again in N …»). */
const RETRY_UNIT_MS: Record<string, number> = { second: 1_000, minute: 60_000, hour: 3_600_000 }
/** Миллисекунд в сутках (для поиска ближайшего будущего «try again at H:MM»). */
const DAY_MS = 86_400_000

/**
 * Ход упал из-за исчерпанного лимита использования модели — по одному тексту ошибки. Краткий
 * 429 («слишком часто, повторите через секунды») лимитом не считается: см. classifyTurnError.
 *
 * @param message Текст ошибки хода (turn.error.message).
 */
export function isUsageLimitError(message: string): boolean {
  return classifyTurnError({ message }).kind === 'limit'
}

/**
 * Время снятия лимита из текста ошибки, мс от now (без запаса). «try again in N minutes/hours» —
 * прямо; «try again at H:MM AM/PM» — ближайшее будущее в поясе tzOffsetMin. Не разобрать — null.
 */
function usageLimitBaseDelayMs(message: string, now: number, tzOffsetMin: number): number | null {
  const relative = /try again in\s+(\d+)\s*(second|minute|hour)s?/i.exec(message)
  if (relative !== null) {
    const amount = Number.parseInt(relative[1]!, 10)
    const unit = RETRY_UNIT_MS[relative[2]!.toLowerCase()]
    if (unit !== undefined) return amount * unit
  }
  const absolute = /try again at\s+(\d{1,2}):(\d{2})\s*(am|pm)?/i.exec(message)
  if (absolute !== null) {
    let hour = Number.parseInt(absolute[1]!, 10)
    const minute = Number.parseInt(absolute[2]!, 10)
    const meridiem = absolute[3]?.toLowerCase()
    if (meridiem === 'pm' && hour < 12) hour += 12
    if (meridiem === 'am' && hour === 12) hour = 0
    if (hour > 23 || minute > 59) return null
    // «Настенное» время указано в поясе tzOffsetMin: считаем в сдвинутой шкале, затем — в UTC.
    const shifted = new Date(now + tzOffsetMin * 60_000)
    let target =
      Date.UTC(shifted.getUTCFullYear(), shifted.getUTCMonth(), shifted.getUTCDate(), hour, minute, 0) -
      tzOffsetMin * 60_000
    while (target <= now) target += DAY_MS
    return target - now
  }
  return null
}

/**
 * Через сколько мс повторять упавший по лимиту ход: время из текста ошибки (или fallback) плюс
 * запас, зажатое в [bufferMs, maxMs]. Промах в разборе времени не опасен — верхний предел и
 * последующая самокоррекция по новому тексту ошибки доведут повтор до момента снятия лимита.
 */
export function usageLimitRetryDelayMs(
  message: string,
  now: number,
  opts: { bufferMs: number; fallbackMs: number; maxMs: number; tzOffsetMin: number },
): number {
  const base = usageLimitBaseDelayMs(message, now, opts.tzOffsetMin)
  const delay = (base ?? opts.fallbackMs) + opts.bufferMs
  return Math.min(Math.max(delay, opts.bufferMs), opts.maxMs)
}

/**
 * Сообщение клиенту о лимите: исходный текст ошибки (в нём названо время снятия) плюс когда
 * будет авто-повтор. retryAt — абсолютное время запланированного повтора (мс эпохи);
 * willRetry = false — исход последнего действия неизвестен, запрос сам не повторится.
 */
export function usageLimitNotice(originalMessage: string, retryAt: number, willRetry = true): string {
  const hhmm = new Date(retryAt).toISOString().slice(11, 16)
  return (
    `⚠️ Достигнут лимит использования модели.\n${originalMessage.trim()}\n\n` +
    (willRetry
      ? '⏳ Повторю ваш последний запрос автоматически после снятия лимита'
      : '⏳ Снова смогу работать после снятия лимита') +
    ` — ориентировочно ${hhmm} UTC (с запасом). Пока лимит действует, новые сообщения встанут в очередь и уйдут агенту следом.`
  )
}

/** Версия клиента в initialize. */
const CLIENT_INFO = { name: 'labops-codex-driver', version: '1.0.0' }

/**
 * Режим относительно pii-proxy: через прокси (норма) или напрямую (прокси не отвечает, решение
 * владельца 23.11.2026). Выбирает watchdog, драйвер только применяет.
 */
export type PiiMode = 'proxy' | 'direct'

/** Хук памяти рабочей папки агента. */
export type MemoryHook = 'session-start' | 'stop' | 'precompact' | 'heartbeat' | 'session-end'

/**
 * Подтверждение доставки для входа, у которого есть своя постоянная копия (файл задачи):
 * ack — ход, взявший вход, закончился, копию можно удалить; release — вход не дошёл до модели,
 * копию можно отдать повторно.
 */
export interface DeliveryHandle {
  ack(): void
  release(): void
  /** Повторы кончились или исход неизвестен: копию отложить, а не удалять (папка failed/). */
  fail?(): void
  /** Записать в копию, что ход по ней уже сделал: повторная выдача не начнёт задачу сначала. */
  touch?(trace: TurnTrace, failures: number): void
  /** Что сделал ход прошлого процесса по этой копии. */
  touched?: TurnTrace
  /** Сколько раз ход по этой копии уже падал на временном сбое. */
  failures?: number
}

/**
 * Что делать с запросами MCP elicitation. Проверено на codex 0.171.0: при approval_policy = never
 * app-server сам принимает подтверждения без полей, сам отклоняет формы и ссылки и клиенту
 * ничего не шлёт. Чтобы запросы доходили, нужна политика granular с mcp_elicitations; но с ней
 * codex спрашивает и собственное разрешение на каждый вызов инструмента без readOnlyHint
 * (_meta.codex_approval_kind) — его драйвер принимает всегда, иначе встали бы запись в общую
 * память и действия подключённых сервисов.
 *  - off (умолчание): политика never, запросы решает сам codex. Смена политики разрешений —
 *    только явной настройкой: обновление плагина не должно менять её у работающих агентов;
 *  - on: ссылки, формы и подтверждения сервиса показываются человеку в его ходе; в
 *    фоновом и тихом ходе подтверждение без полей принимается, как при never (задания по
 *    расписанию не ломаются), ссылки и формы отклоняются;
 *  - strict: то же, но в фоновом и тихом ходе отклоняется и подтверждение без полей.
 * Политику нить запоминает. Плагин старой версии отклоняет все запросы, поэтому перед откатом на
 * него нужен запуск в режиме off: он возвращает нити never.
 */
export type ElicitationMode = 'off' | 'on' | 'strict'

/** Политика для режимов on и strict: всё, кроме elicitation, отклоняется без вопроса, как при never. */
export const ELICITATION_APPROVAL_POLICY = {
  granular: {
    sandbox_approval: false,
    rules: false,
    skill_approval: false,
    request_permissions: false,
    mcp_elicitations: true,
  },
} as const

/** Маркер пункта списка в начале строки: «- », «• », «1. », «2) ». */
const LIST_MARKER = /^\s*(?:[-*•–—]|\d+[.)])\s+/

/** Вопрос request_user_input от Codex. */
export interface UserInputQuestion {
  id: string
  header: string
  question: string
  isOther: boolean
  isSecret: boolean
  options: Array<{ label: string; description: string }> | null
}

/** Вопрос request_user_input_async (AsyncUserInputQuestion протокола app-server 0.171.0). */
export interface AsyncUserInputQuestion {
  title: string
  options: string[] | null
}

/**
 * Вопросы асинхронного сообщения агента (поле questions элемента agentMessage). Пустые
 * заголовки и варианты отбрасываются.
 *
 * @param item Элемент agentMessage с delivery = "async".
 * @returns Вопросы; пусто — это не вопрос, а просто сообщение (send_message_to_user_async).
 */
export function asyncQuestionsOf(item: Record<string, unknown>): AsyncUserInputQuestion[] {
  if (!Array.isArray(item.questions)) return []
  const out: AsyncUserInputQuestion[] = []
  for (const raw of item.questions as unknown[]) {
    const q = record(raw)
    if (typeof q.title !== 'string' || q.title.trim() === '') continue
    const options = Array.isArray(q.options)
      ? (q.options as unknown[]).filter((o): o is string => typeof o === 'string' && o.trim() !== '')
      : null
    out.push({ title: q.title, options: options !== null && options.length > 0 ? options : null })
  }
  return out
}

/**
 * Вопрос(ы) одним обычным сообщением — без кнопок: ведущий текст, затем для каждого вопроса
 * заголовок и варианты списком. Оператор отвечает обычным сообщением. Используется и для
 * синхронного request_user_input, и для асинхронного request_user_input_async.
 *
 * Модель часто пересказывает вопросы с вариантами в самом тексте: тогда уходит только текст,
 * иначе человек видит вопрос дважды.
 *
 * @param lead Ведущий текст (у async — текст самого сообщения агента; у sync — пусто).
 * @param questions Вопросы: заголовок и необязательные варианты.
 * @returns Текст сообщения; пустые заголовки/дубли ведущего текста не повторяются.
 */
export function questionsToText(
  lead: string,
  questions: ReadonlyArray<{ title: string; options: readonly string[] | null }>,
): string {
  const parts: string[] = []
  const head = lead.trim()
  for (const q of questions) {
    const title = q.title.trim()
    if (title !== '' && title !== head && !parts.includes(title)) parts.push(title)
    if (q.options !== null && q.options.length > 0) parts.push(q.options.map(o => `• ${o}`).join('\n'))
  }
  const list = parts.join('\n')
  if (head === '') return list
  if (repeatsQuestions(head, questions)) return head
  return list === '' ? head : `${head}\n${list}`
}

/** Строки текста без маркеров списка и лишних пробелов. */
function bareLines(text: string): string[] {
  return text.split('\n').map(l => normalizeForDedup(l.replace(LIST_MARKER, ''))).filter(l => l !== '')
}

/**
 * Есть ли в тексте уже всё: каждый заголовок и каждый вариант отдельной строкой. Вариант внутри
 * фразы не считается («да» нашлось бы и в «когда»), а одна строка — один вариант: у двух вопросов
 * «Да/Нет» нужны два списка. Лучше повторить, чем потерять.
 */
function repeatsQuestions(
  text: string,
  questions: ReadonlyArray<{ title: string; options: readonly string[] | null }>,
): boolean {
  const lines = bareLines(text)
  const takeLine = (option: string): boolean => {
    const at = lines.indexOf(normalizeForDedup(option))
    if (at >= 0) lines.splice(at, 1)
    return at >= 0
  }
  const flat = normalizeForDedup(text)
  return questions.every(q =>
    flat.includes(normalizeForDedup(q.title)) && (q.options ?? []).every(takeLine))
}

/** Ответ на request_user_input: id вопроса → выбранные варианты/текст. */
export interface UserInputAnswers {
  answers: Record<string, { answers: string[] }>
}

/** Внешние действия драйвера: всё, что касается Telegram, файлов памяти и скриптов. */
export interface DriverEffects {
  /** Событие статуса в формате хука Claude (StatusManager / ProgressReporter / TaskMirror). */
  status(payload: Record<string, unknown>): Promise<void>
  /** Отправить финальный ответ хода оператору. */
  deliverFinal(chatId: string, text: string): Promise<void>
  /** Запустить хук памяти; вернуть его stdout (session-start даёт контекст для первого хода). */
  memory(hook: MemoryHook, payload: Record<string, unknown>): Promise<string>
  /** Пересобрать AGENTS.md из AGENTS.src.md и файлов памяти. */
  rebuildIdentity(): Promise<void>
  /** Отметить сообщение Telegram прочитанным (реакция). */
  markRead(chatId: string, messageId: number): Promise<void>
  /** Отметить сообщение Telegram обработанным: ход, взявший его, закончился (реакция). */
  markDone(chatId: string, messageId: number): Promise<void>
  /** Предупредить оператора (личка) о событии, требующем внимания. */
  notifyOperator(text: string): Promise<void>
  /**
   * Передать человеку запрос MCP elicitation (подтверждение, ссылка, форма) и дождаться ответа.
   * Не задано — любой запрос отклоняется, как до появления релея. Signal отменяет ожидание.
   */
  elicit?(req: ElicitationRequest, chatId: string, signal: AbortSignal): Promise<ElicitationResult>
}

export interface CodexDriverDeps {
  /** Режим запросов MCP elicitation; не задан — off. */
  elicitationMode?: ElicitationMode
  /** Запуск процесса app-server в заданном режиме pii-proxy. */
  connect: (mode: PiiMode) => LineTransport
  /** Рабочая папка агента (cwd нити). */
  workspace: string
  /** Где хранить id нити между перезапусками. */
  stateFile: string
  effects: DriverEffects
  log: Logger
  now?: () => number
  /** Нужный сейчас режим pii-proxy (файл режима агента); не задан — всегда через прокси. */
  piiMode?: () => PiiMode
  /** Интервал сверки режима, мс (тесты ставят меньше). */
  piiModePollMs?: number
  /**
   * Отпечаток инструкций агента без вставленных файлов памяти. Изменился — в удобный момент
   * начинается новая нить с передачей дел. Память нить не меняет: новый AGENTS.md Codex сам
   * дописывает в неё при thread/resume (проверено на 0.171.0). Не задан — не сравнивается.
   */
  identityHash?: () => string
  /** Отпечаток AGENTS.md целиком: пишется только для старых версий плагина (откат). */
  fullIdentityHash?: () => string
  /** Модули со своим состоянием в нити: участвуют в её смене. */
  participants?: ThreadParticipant[]
  /** Сколько ждать служебный ход со сводкой, мс (по умолчанию HANDOFF_TIMEOUT_MS). */
  handoffTimeoutMs?: number
  /** Обязательный защитный хук: без него в загруженной нити ходы не начинаются. */
  requiredHook?: RequiredHook
  /** Файл очереди входящих; по умолчанию codex-queue.json рядом с stateFile. */
  queueFile?: string
  /** Сколько ждать конца хода при переходе мимо прокси, мс (по умолчанию PII_INTERRUPT_TIMEOUT_MS). */
  piiInterruptMs?: number
  /** Предел молчания хода без незавершённых элементов, мс (по умолчанию TURN_STALL_DEFAULT_MS). */
  turnStallMs?: number
  /** Предел молчания при незавершённом элементе, мс (по умолчанию ITEM_STALL_DEFAULT_MS). */
  itemStallMs?: number
  /** Шаг сторожа хода и heartbeat в простое, мс (тесты ставят меньше). */
  turnWatchMs?: number
  /** Сколько ждать конца хода после прерывания сторожем, мс. */
  stallGraceMs?: number
  /** Запас к времени снятия лимита перед авто-повтором, мс (по умолчанию USAGE_LIMIT_RETRY_BUFFER_DEFAULT_MS). */
  limitRetryBufferMs?: number
  /** Отложенный повтор при неизвестном времени снятия лимита, мс (по умолчанию USAGE_LIMIT_RETRY_FALLBACK_DEFAULT_MS). */
  limitRetryFallbackMs?: number
  /** Смещение пояса (минуты) для разбора «try again at H:MM» в тексте лимита (по умолчанию 0 = UTC). */
  limitTzOffsetMin?: number
  /** Паузы перед повторами временного сбоя, мс (по умолчанию TURN_RETRY_PAUSES_MS). */
  turnRetryPausesMs?: readonly number[]
  /** Бюджет цели (/goal) по умолчанию, токены (по умолчанию GOAL_BUDGET_DEFAULT_TOKENS). */
  goalBudgetTokens?: number
  /** Ротация нити: после скольких ходов пересоздавать (по умолчанию CONTEXT_ROTATE_TURNS_DEFAULT; 0 — выкл). */
  rotateEveryTurns?: number
  /** Ротация нити: при каком размере журнала нити в байтах пересоздавать (по умолчанию CONTEXT_ROTATE_BYTES_DEFAULT; 0 — выкл). */
  rotateAtBytes?: number
}

interface QueuedInput {
  text: string
  chatId: string
  /** message_id сообщения Telegram (для реакции «прочитано»); у задач и webhook его нет. */
  messageId: number | undefined
  /** Подтверждение для входа с постоянной копией (задача из папки-очереди). */
  handle?: DeliveryHandle
  /** Служебный вход (разбор памяти): его ход ничего не пишет в чат. */
  silent?: boolean
  /**
   * Вход от человека (Telegram) или от подключения сервиса (connect_service). Ход, где нет ни
   * одного такого входа, фоновый: человека он не будит, запросы elicitation в нём отклоняются.
   */
  human: boolean
  /** Перед ходом этого входа перезапустить app-server (новые инструменты), нить та же. */
  refreshTools?: boolean
  /** Время (мс эпохи), когда подключение стало известно: app-server новее — перезапуск не нужен. */
  refreshTs?: number
  /** Сколько раз ход с этим входом уже падал на временном сбое. */
  attempts?: number
  /** Ход с этим входом уже что-то сделал: вместо текста уйдёт «продолжи» (continuationText). */
  resume?: TurnTrace
  /** Вход возвращён в очередь после прерванного хода: /stop снимает и его. */
  replay?: boolean
  /**
   * Id упавшего хода: его входы повторяются вместе. Иначе «продолжи» ушло бы отдельно от имени
   * человека и отдельно от задачи, и второй ход не знал бы, что сделал первый.
   */
  group?: string
}

/** Источники входа, которые считаются человеческими (не фоновыми). */
const HUMAN_SOURCES: ReadonlySet<string> = new Set(['telegram', 'connect_service'])

/** Ответ на отклонённый запрос elicitation. */
const ELICITATION_DECLINED = { action: 'decline', content: null, _meta: null } as const
const ELICITATION_ACCEPTED = { action: 'accept', content: {}, _meta: null } as const
/** _meta.codex_approval_kind: codex спрашивает разрешение на вызов инструмента MCP. */
const MCP_TOOL_APPROVAL = 'mcp_tool_call'

interface ActiveTurn {
  /** Id хода; пусто, пока turn/start не ответил и turn/started не пришло. */
  id: string
  chatId: string
  replies: Set<string>
  /** Входы хода (первые и вдогонку): на конце хода подтверждаются, при повторе — в очередь. */
  inputs: QueuedInput[]
  lastAgentText: string
  /** message_id сообщений Telegram, взятых ходом: на конце хода им ставится 👌. */
  messageIds: number[]
  /** Служебный ход: без статуса, ответа и ошибок в чат; уступает сообщению человека. */
  silent: boolean
  /** Действия хода (id → подпись и завершено ли): от них зависит, можно ли повторять. */
  actions: Map<string, { label: string; done: boolean }>
  /** Id действий, оборванных нашим turn/interrupt: исход неизвестен, что бы ни сказал элемент. */
  cutOff: Set<string>
  /** Дописки в пути (turn/steer без ответа): конец хода разбирается после них. */
  steers: Set<Promise<boolean>>
  /** Входы этих дописок: судьбу каждого решает ответ на turn/steer. */
  steering: Set<QueuedInput>
  /** Идёт разбор ждущих дописок: второй разбор отправил бы те же сообщения ещё раз. */
  steeringQueue: boolean
  /** Ход закончился, итог разбирается: новых дописок не принимает. */
  finishing: boolean
  /** Входы, дописанные вдогонку, которые модель ещё не видела: их повторять можно и нужно. */
  unseen: Set<QueuedInput>
  /** Человек прислал /stop: ход не повторяется, его обрывок не отправляется. */
  stopped: boolean
  /** Зависший ход, от которого драйвер отказался: на старте не восстанавливается. */
  abandoned: boolean
  /** Служебный ход самого драйвера (сводка перед сменой нити): итог забирает changeThread. */
  service?: 'handoff'
  /** Служебный ход не уступает сообщениям человека: нить меняется, они уйдут уже в новую. */
  holds?: boolean
  /** Почему ход прерван снаружи: такое прерывание — не неудача сводки. */
  cut?: ServiceCut
  /** Агент задал вопрос асинхронным сообщением. */
  asked?: boolean
  /** Ход начал app-server ради активной цели. */
  goal?: boolean
  /** Ход начал app-server (ради цели или нет): своего входа у него нет. */
  byServer?: boolean
}

/** Кто прервал служебный ход: сообщение человека, /stop или смена режима pii-proxy. */
type ServiceCut = 'message' | 'stop' | 'mode'

/** Чем закончился служебный ход. */
interface ServiceResult {
  status: string
  text: string
  cut: ServiceCut | undefined
}

/** Чем закончилась смена нити: со сводкой, только с репликами, не состоялась. */
export type ThreadChangeResult = 'summary' | 'dialog' | 'none'

/** Человек отменил /reset командой /stop. */
export class ResetCancelledError extends Error {}

/** Сохранённое состояние нити между перезапусками драйвера. */
interface ThreadState {
  threadId: string
  /** Отпечаток AGENTS.md целиком; сами его не сравниваем, он нужен старым версиям плагина. */
  identityHash?: string
  /** Отпечаток инструкций (без памяти), с которыми нить создана или впервые замечена. */
  instructionsHash?: string
  /** Ходов в нити: без него счётчик обнулялся при каждом перезапуске. */
  turns?: number
  /** Неудачные сводки подряд. */
  handoffFailures?: number
  /** Раньше какого хода сводку не повторять. */
  handoffRetryAt?: number
  /** Чаты, где агент ждёт ответа человека. */
  awaiting?: string[]
  /** Последняя запись дневника, переданная в нить (freshDiary). */
  diaryMark?: string
  /** Неудачные thread/resume подряд (не «нити нет»). */
  resumeFailures?: number
}

/** Сообщение человеку, найденное при старте; лежит в файле, пока не отправлено. */
interface StartNotice {
  chatId: string
  text: string
}

/** Вход очереди в файле (без подтверждения: у задач есть свои файлы). */
interface PersistedInput {
  text: string
  chatId: string
  messageId?: number
  /** Старый файл без поля читается как «от человека» (раньше в очереди были почти только они). */
  human?: boolean
  attempts?: number
  resume?: TurnTrace
  replay?: boolean
  /** Только у входов идущего хода: дописка, которую модель ещё не видела. */
  unseen?: boolean
}

/**
 * Ошибка thread/resume говорит, что такой нити нет (а не «app-server не успел» и т. п.).
 * Точный код ошибки в протоколе app-server не описан; сверяемся с текстом («no rollout found
 * for thread id …» / «… not found»). НЕ проверено на живом codex 0.171.0.
 */
export function isThreadMissingError(err: unknown): boolean {
  return err instanceof RpcError && /no rollout|not found/i.test(err.message)
}

function record(value: unknown): Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {}
}

/** Служебные поля входа (обновление инструментов) модели не показываются. */
function withoutServiceMeta(event: ChannelEvent): ChannelEvent {
  if (event.meta.refresh_tools === undefined && event.meta.refresh_ts === undefined) return event
  const { refresh_tools: _tools, refresh_ts: _ts, ...meta } = event.meta
  return { ...event, meta }
}

function textInput(text: string): Record<string, unknown> {
  return { type: 'text', text, text_elements: [] }
}

/**
 * Драйвер одной нити Codex.
 */
export class CodexDriver {
  private conn: AppServerConnection | undefined
  private threadId = ''
  private transcriptPath = ''
  private ready = false
  private stopping = false
  private active: ActiveTurn | undefined
  private readonly queue: QueuedInput[] = []
  /**
   * message_id сообщений прерванного хода, чей вход повторяется (по чатам): 👀 на них уже
   * стоит, а 👌 поставит ход-повтор, когда закончится.
   */
  private readonly replayMessageIds = new Map<string, number[]>()
  /** Контекст session-start для первого хода новой нити. */
  private sessionContext = ''
  private lastHeartbeat = 0
  /** Последнее уведомление нити (или начало хода): по нему сторож хода видит зависание. */
  private lastTurnActivity = 0
  /** Идёт обработка зависшего хода (прерывание, выход). */
  private stallHandling = false
  /** Незавершённые элементы текущего хода: id → тип (item/started без item/completed). */
  private readonly openItems = new Map<string, string>()
  /** Id уже доставленных асинхронных сообщений агента (элемент мог прийти повторно). */
  private readonly asyncSeen = new Set<string>()
  /** Сколько вопросов пользователю ждут ответа: ход законно молчит, пока человек думает. */
  private waitingOnUser = 0
  /** Запросы elicitation, ждущие человека: отменяются концом хода, /stop, остановкой. */
  private readonly elicitAborts = new Set<AbortController>()
  /** Те же запросы по id запроса app-server: для уведомления serverRequest/resolved. */
  private readonly elicitByRequest = new Map<string, AbortController>()
  /** Номер «поколения» ожиданий человека: растёт при отмене, устаревшие ожидания не начинаются. */
  private humanEpoch = 0
  /** Хвост очереди ожиданий человека по чатам: вопрос агента и elicitation не крадут ответы. */
  private readonly humanTails = new Map<string, Promise<void>>()
  /** Когда запущен текущий app-server, мс (по нему решается, нужен ли перезапуск за инструментами). */
  private serverStartedAt = 0
  /** Ждём ответ оператора на синхронный request_user_input: следующее сообщение этого чата — ответ. */
  private pendingAsk: { chatId: string; resolve: (text: string | null) => void } | undefined
  /** Отпечаток инструкций текущей нити. */
  private identityHash: string | undefined
  /** Инструкции изменились после создания нити: сменить её в удобный момент. */
  private identityStale = false
  /** Идёт смена нити: новых ходов не начинать. */
  private changing = false
  /** Кто ждёт конца служебного хода. */
  private serviceDone: ((r: ServiceResult) => void) | undefined
  /** Чаты, где последнее слово агента — вопрос человеку. */
  private readonly awaiting = new Set<string>()
  private handoffFailures = 0
  private handoffRetryAt = 0
  private diaryMark: string | undefined
  /** Хвост очереди вставок дневника после сжатия: параллельные вставили бы одно и то же. */
  private diaryRestore: Promise<void> = Promise.resolve()
  /** Историю сжали посреди служебного хода. */
  private missedCompaction = false
  /** /stop пришёл во время смены нити, возможно, между двумя попытками сводки. */
  private stoppedWhileChanging = false
  private readonly participants: ThreadParticipants
  private readonly mcpWatch: McpWatch
  private heartbeatTimer: ReturnType<typeof setInterval> | undefined
  private modeTimer: ReturnType<typeof setInterval> | undefined
  /** Нить, в которой проверен обязательный хук; сбрасывается с каждым app-server. */
  private hookCheckedThread: string | undefined
  /** Режим, в котором запущен текущий app-server. */
  private appliedMode: PiiMode = 'proxy'
  /** Идёт смена режима: старый app-server закрыт, новый поднимается. */
  private switching = false
  /** Ход, прерванный ради перехода напрямую: его вход повторится в новом app-server. */
  private interrupting: ActiveTurn | undefined
  private readonly exitListeners: Array<(code: number | null) => void> = []
  private readonly now: () => number

  /** До какого времени (мс эпохи) не стартовать ходы: действует лимит использования модели. */
  private limitedUntil = 0
  /** Таймер авто-повтора после снятия лимита. */
  private limitRetryTimer: ReturnType<typeof setTimeout> | undefined
  /** До какого времени (мс эпохи) ждать перед повтором после временного сбоя. */
  private retryUntil = 0
  /** Таймер повтора после временного сбоя. */
  private retryTimer: ReturnType<typeof setTimeout> | undefined
  /** Сообщения человеку, найденные при разборе файла очереди: отправляются после старта нити. */
  private readonly startNotices: StartNotice[] = []
  /** Клиент уже уведомлён о текущем эпизоде лимита (чтобы не слать повторные уведомления). */
  private limitNotified = false
  /** Ходов с начала текущей нити — для ротации контекста (сбрасывается при создании нити). */
  private turnsSinceThreadStart = 0

  /** Цель нити (/goal). */
  private readonly goals: GoalController
  /** Ход, который app-server начал, пока драйвер разбирал итог предыдущего. */
  private pendingServerTurn: string | undefined
  /** Чат, где открыт статус ходов цели: он один на все её ходы подряд. */
  private goalStatusChat: string | undefined

  private readonly queueFile: string

  constructor(private readonly deps: CodexDriverDeps) {
    this.now = deps.now ?? Date.now
    this.goals = new GoalController({
      stateFile: join(dirname(deps.stateFile), 'codex-goal.json'),
      budgetTokens: deps.goalBudgetTokens ?? GOAL_BUDGET_DEFAULT_TOKENS,
      request: (method, params) =>
        this.conn === undefined
          ? Promise.reject(new Error(`${method}: app-server is not running`))
          : this.conn.request(method, params),
      threadId: () => this.threadId,
      deliver: (chatId, text) => this.safeDeliver(chatId, text),
      log: deps.log,
      now: this.now,
    })
    // Цель участвует в смене нити: придерживается до неё и переносится в новую.
    this.participants = new ThreadParticipants([this.goals, ...(deps.participants ?? [])], deps.log)
    this.mcpWatch = new McpWatch({
      request: (method, params) =>
        this.conn === undefined
          ? Promise.reject(new Error('app-server is not running'))
          : this.conn.request(method, params),
      canReload: () => this.ready && !this.switching && !this.busy,
      notifyOperator: text => this.deps.effects.notifyOperator(text),
      log: deps.log,
      now: this.now,
    })
    this.queueFile = deps.queueFile ?? join(dirname(deps.stateFile), 'codex-queue.json')
    // Очередь прошлого процесса — до любого deliver(): иначе первая же запись её затрёт.
    this.restoreQueue()
  }

  /** Id текущей нити (для журнала и тестов). */
  get thread(): string {
    return this.threadId
  }

  /** Идёт ли ход или смена нити. */
  get busy(): boolean {
    return this.active !== undefined || this.changing
  }

  /** Идёт служебный ход: инструменты канала в нём не должны ничего писать человеку. */
  get inServiceTurn(): boolean {
    return this.active?.service !== undefined
  }

  /** Подключить модуль со своим состоянием в нити. */
  registerParticipant(participant: ThreadParticipant): void {
    this.participants.add(participant)
  }

  /** Подписка на смерть app-server: процесс драйвера должен завершиться и подняться заново. */
  onExit(cb: (code: number | null) => void): void {
    this.exitListeners.push(cb)
  }

  /** Режим pii-proxy, в котором работает app-server сейчас. */
  get piiMode(): PiiMode {
    return this.appliedMode
  }

  /**
   * Запустить app-server, восстановить нить агента или начать новую.
   */
  async start(): Promise<void> {
    const conn = await this.openConnection()

    // Идентичность собирается до старта нити: Codex читает AGENTS.md при её создании.
    await this.deps.effects.rebuildIdentity()
    const hash = this.deps.identityHash?.()

    const saved = this.readState()
    let resumed = false
    if (saved.threadId !== '') {
      try {
        this.threadId = saved.threadId
        await this.holdGoalBeforeResume(saved.threadId)
        const res = record(
          await conn.request('thread/resume', this.resumeParams(saved.threadId), THREAD_START_TIMEOUT_MS),
        )
        this.adoptThread(record(res.thread))
        resumed = true
      } catch (err) {
        await this.onResumeFailure(saved, err)
      }
    }
    if (resumed) {
      this.adoptState(saved)
      // Состояние старой версии отпечатка инструкций не знает: он только запоминается, чтобы
      // обновление плагина не обнулило разговор всем агентам сразу.
      this.identityHash = saved.instructionsHash ?? hash
      this.identityStale = hash !== undefined && this.identityHash !== hash
    } else {
      this.identityHash = hash
      await this.startReplacementThread(saved.threadId)
    }
    this.saveThread()
    await this.checkRequiredHook()
    // Нить новая, а цель записана за старой: переносится до первого хода.
    await this.goals.attach()
    this.ready = true
    this.deps.log.info('codex thread ready', { thread_id: this.threadId, resumed, instructions_changed: this.identityStale })
    void this.heartbeat(true)
    this.heartbeatTimer = setInterval(() => void this.watchTick(), this.deps.turnWatchMs ?? TURN_WATCH_INTERVAL_MS)
    this.heartbeatTimer.unref?.()
    if (this.deps.piiMode !== undefined) {
      this.modeTimer = setInterval(
        () => void this.maybeSwitchMode(),
        this.deps.piiModePollMs ?? PII_MODE_POLL_INTERVAL_MS,
      )
      this.modeTimer.unref?.()
    }
    await this.sendStartNotices()
    // Сводка может идти минуты: старт плагина (и приём Telegram) её не ждёт.
    void this.maybeChangeThread().then(started => {
      if (!started) void this.pump()
    })
  }

  /** Новая нить на старте; старую (если была) продолжить нельзя — берём из неё, что удастся. */
  private async startReplacementThread(oldThreadId: string): Promise<void> {
    if (oldThreadId === '') {
      await this.startNewThread('startup')
      return
    }
    const { handoff, carry } = await this.buildHandoff(oldThreadId, undefined)
    await this.startNewThread('startup', handoff)
    this.saveCarry(carry)
    await this.participants.after('lost', oldThreadId, this.threadId)
  }

  /**
   * thread/resume не удался. Нити нет — новая нить (сохранять нечего). Иная ошибка (таймаут
   * медленного старта MCP, сбой app-server) — сохранённый id не трогаем и выходим с ошибкой:
   * watchdog перезапустит, и нить, скорее всего, восстановится. Чтобы не крутиться вечно,
   * после MAX_RESUME_FAILURES подряд старый id уходит в бэкап, нить новая, оператор
   * предупреждён.
   *
   * @throws Ошибка resume, если ещё не исчерпан счётчик попыток.
   */
  private async onResumeFailure(saved: ThreadState, err: unknown): Promise<void> {
    const error = err instanceof Error ? err.message : String(err)
    if (isThreadMissingError(err)) {
      this.deps.log.warn('codex thread not found on resume — starting a new thread', {
        thread_id: saved.threadId,
        error,
      })
      this.backupThreadId(saved.threadId, 'not-found')
      return
    }
    const failures = (saved.resumeFailures ?? 0) + 1
    if (failures < MAX_RESUME_FAILURES) {
      this.writeState({ ...saved, resumeFailures: failures })
      this.deps.log.error('codex thread resume failed — driver exits, saved thread kept', {
        thread_id: saved.threadId,
        failures,
        error,
      })
      throw err instanceof Error ? err : new Error(error)
    }
    this.backupThreadId(saved.threadId, 'resume-failed')
    this.deps.log.error('codex thread resume keeps failing — starting a new thread', {
      thread_id: saved.threadId,
      failures,
      error,
    })
    try {
      await this.deps.effects.notifyOperator(
        '⚠️ Не получилось продолжить прежний разговор, начинаю новый. Могу не помнить ' +
          'давние дела: о важных лучше напомнить.',
      )
    } catch (notifyErr) {
      this.deps.log.warn('codex operator notice failed', {
        error: notifyErr instanceof Error ? notifyErr.message : String(notifyErr),
      })
    }
  }

  /** Записать id нити, которую драйвер бросает, в журнал рядом с файлом состояния. */
  private backupThreadId(threadId: string, reason: string): void {
    try {
      mkdirSync(dirname(this.deps.stateFile), { recursive: true })
      const line = JSON.stringify({ threadId, reason, at: new Date(this.now()).toISOString() })
      appendFileSync(this.backupFile(), `${line}\n`, { mode: 0o600 })
    } catch (err) {
      this.deps.log.warn('codex thread backup failed', { error: err instanceof Error ? err.message : String(err) })
    }
  }

  private backupFile(): string {
    return join(dirname(this.deps.stateFile), 'codex-thread.backup.jsonl')
  }

  /**
   * Шаг таймера: heartbeat в простое и сторож хода. Во время хода heartbeat пишут только
   * уведомления нити (onNotification) — иначе watchdog не увидит зависший ход. Исключения —
   * ожидание ответа человека на вопрос и незавершённый элемент хода (ждём инструмент или
   * модель): тогда heartbeat тикает, а предел молчания длинный (itemStallMs).
   */
  private async watchTick(): Promise<void> {
    if (!this.ready || this.stopping || this.switching) return
    const t = this.now()
    const turn = this.active
    void this.mcpWatch.tick(this.threadId)
    if (turn === undefined) {
      if (t - this.lastHeartbeat >= IDLE_HEARTBEAT_INTERVAL_MS) await this.heartbeat(true)
      // Цель активна, а сервер следующий ход не начал (например, прошлый прервал сторож):
      // пауза и возврат в работу запускают её заново.
      if (this.goals.serverActive && t - this.lastTurnActivity >= GOAL_IDLE_NUDGE_MS) {
        this.lastTurnActivity = t
        this.deps.log.warn('codex goal is active but idle — nudging', { thread_id: this.threadId })
        void this.goals.hold().then(() => this.pump())
      }
      return
    }
    if (this.waitingOnUser > 0) {
      this.lastTurnActivity = t
      await this.heartbeat(false)
      return
    }
    if (this.stallHandling || this.interrupting !== undefined) return
    const waitingOnItem = this.openItems.size > 0
    const limit = waitingOnItem
      ? (this.deps.itemStallMs ?? ITEM_STALL_DEFAULT_MS)
      : (this.deps.turnStallMs ?? TURN_STALL_DEFAULT_MS)
    const silent = t - this.lastTurnActivity
    if (silent < limit) {
      if (waitingOnItem) await this.heartbeat(false)
      return
    }
    this.deps.log.error('codex turn silent past the limit', {
      open_items: [...this.openItems.values()],
      limit_ms: limit,
    })
    await this.onTurnStall(turn, silent)
  }

  /**
   * Ход молчит дольше предела: предупредить чат хода, turn/interrupt. Ход закончился — он
   * закрывается как обычно (его задачи подтверждаются: пользователь предупреждён, повтор
   * зависшей задачи по кругу хуже). Не закончился — выход драйвера с ошибкой (server.ts делает
   * штатную остановку с brain-flush, watchdog поднимает заново); задачи такого хода не
   * подтверждены и придут повторно (папка-очередь ограничивает число попыток).
   */
  private async onTurnStall(turn: ActiveTurn, silentMs: number): Promise<void> {
    this.stallHandling = true
    const minutes = Math.max(1, Math.round(silentMs / 60_000))
    this.deps.log.error('codex turn stalled — interrupting', { turn_id: turn.id, chat_id: turn.chatId, silent_ms: silentMs })
    try {
      await this.deliverFrom(
        turn,
        `⚠️ Агент ${minutes} мин не подаёт признаков жизни — прерываю зависший ход. Если ответ ещё нужен, повторите запрос.`,
      )
      if (turn.id !== '' && this.conn !== undefined) {
        try {
          await this.conn.request('turn/interrupt', { threadId: this.threadId, turnId: turn.id }, PII_INTERRUPT_TIMEOUT_MS)
        } catch (err) {
          this.deps.log.warn('codex stalled turn/interrupt failed', {
            error: err instanceof Error ? err.message : String(err),
          })
        }
      }
      const grace = this.deps.stallGraceMs ?? STALL_INTERRUPT_GRACE_MS
      for (let waited = 0; this.active === turn && waited < grace; waited += INTERRUPT_POLL_MS) {
        await new Promise(resolve => setTimeout(resolve, INTERRUPT_POLL_MS))
      }
      if (this.active !== turn) {
        this.deps.log.info('codex stalled turn interrupted', { turn_id: turn.id })
        return
      }
      this.deps.log.error('codex stalled turn did not stop — driver exits for a clean restart', { turn_id: turn.id })
      await this.deliverFrom(turn, '⚠️ Прервать ход не удалось — перезапускаю агента.')
      // Драйвер больше не работает: новых ходов и повторного срабатывания сторожа не будет,
      // пока server.ts завершает процесс.
      this.ready = false
      // Человеку сказано повторить запрос самому: сам зависший ход на старте не возвращается.
      turn.abandoned = true
      this.persistQueue()
      if (this.heartbeatTimer !== undefined) clearInterval(this.heartbeatTimer)
      this.exit(null)
    } finally {
      this.stallHandling = false
    }
  }

  /** Сообщить подписчикам, что драйвер должен завершиться (server.ts: shutdown(1)). */
  private exit(code: number | null): void {
    for (const cb of this.exitListeners) cb(code)
  }

  /** Запустить app-server в нужном сейчас режиме pii-proxy и пройти initialize. */
  private async openConnection(): Promise<AppServerConnection> {
    const mode = this.desiredMode()
    const conn = new AppServerConnection(this.deps.connect(mode), message =>
      this.deps.log.warn('codex app-server protocol', { message }),
    )
    this.conn = conn
    this.serverStartedAt = this.now()
    this.hookCheckedThread = undefined
    this.appliedMode = mode
    this.mcpWatch.onServerRestart()
    conn.onNotification((method, params) => {
      if (this.conn === conn) this.onNotification(method, params)
    })
    conn.setServerRequestHandler((method, params, id) => this.onServerRequest(method, params, id))
    conn.onClose(code => {
      // Старый app-server, закрытый при смене режима, — штатно, драйвер живёт дальше.
      if (this.conn !== conn) return
      this.ready = false
      this.cancelElicitations()
      if (this.heartbeatTimer !== undefined) clearInterval(this.heartbeatTimer)
      if (this.modeTimer !== undefined) clearInterval(this.modeTimer)
      if (!this.stopping) this.deps.log.error('codex app-server exited', { code })
      this.exit(code)
    })
    // granular — экспериментальное поле протокола; в режиме off оно не нужно.
    const capabilities = this.elicitationMode === 'off' ? null : { experimentalApi: true, requestAttestation: false }
    await conn.request('initialize', { clientInfo: CLIENT_INFO, capabilities })
    conn.notify('initialized')
    return conn
  }

  private desiredMode(): PiiMode {
    return this.deps.piiMode?.() ?? 'proxy'
  }

  /**
   * Сменить режим pii-proxy, если watchdog записал другой. Адрес модели codex читает на старте
   * app-server, поэтому app-server перезапускается, а нить продолжается (thread/resume) — с
   * историей разговора; новые сообщения на время смены ждут в очереди. Не вышло — драйвер
   * завершается, watchdog поднимет его заново (на старте нить тоже восстанавливается).
   *
   * Возврат через прокси — только между ходами. Переход напрямую (решение владельца 23.11.2026)
   * прокси мёртв, ход всё равно упадёт: turn/interrupt и повтор того же входа в той же нити уже
   * напрямую (interruptForReplay), пользователь ничего не пересылает.
   *
   * @returns true — смена была (или завершилась ошибкой); false — менять нечего или не время.
   */
  private async maybeSwitchMode(): Promise<boolean> {
    if (!this.ready || this.stopping || this.switching) return false
    const want = this.desiredMode()
    if (want === this.appliedMode) return false
    // Нить как раз создаётся: app-server закрывать нельзя, режим сменится следующим шагом.
    if (this.changing && this.active === undefined) return false
    if (this.active !== undefined) {
      if (want !== 'direct' || this.active.id === '') return false
      this.switching = true
      try {
        await this.interruptForReplay(this.active)
      } finally {
        this.switching = false
      }
      // Ход успел закончиться сам — режим сменится между ходами обычным путём (pump).
      if (this.active !== undefined) return false
    }
    this.switching = true
    this.ready = false
    const from = this.appliedMode
    this.deps.log.info('codex pii mode switch', { from, to: want, thread_id: this.threadId })
    try {
      await this.reopenAppServer()
      this.ready = true
      this.deps.log.info('codex pii mode switched', {
        mode: this.appliedMode,
        thread_id: this.threadId,
      })
    } catch (err) {
      this.deps.log.error('codex pii mode switch failed — driver exits for a clean restart', {
        to: want,
        error: err instanceof Error ? err.message : String(err),
      })
      this.exit(null)
      return true
    } finally {
      this.switching = false
    }
    void this.pump()
    return true
  }

  /**
   * Закрыть app-server, поднять новый и продолжить ТУ ЖЕ нить (thread/resume, никогда не
   * thread/start). Общий путь смены режима и обновления инструментов. Вызывающий держит
   * `switching` и `ready = false` и обрабатывает ошибку.
   */
  private async reopenAppServer(): Promise<void> {
    const old = this.conn
    this.conn = undefined
    old?.close()
    const conn = await this.openConnection()
    await this.holdGoalBeforeResume(this.threadId)
    const res = record(
      await conn.request('thread/resume', this.resumeParams(this.threadId), THREAD_START_TIMEOUT_MS),
    )
    this.adoptThread(record(res.thread))
    await this.checkRequiredHook()
  }

  /**
   * Активная цель начала бы ход сразу после thread/resume — раньше проверки обязательного хука
   * и раньше очереди. Поэтому она придерживается до него; в работу её вернёт pump.
   */
  private async holdGoalBeforeResume(threadId: string): Promise<void> {
    this.goalStatusChat = undefined
    this.pendingServerTurn = undefined
    const notice = await this.goals.beforeResume(threadId)
    if (notice === undefined) return
    if (notice.chatId !== '') {
      this.startNotices.push(notice)
      this.persistQueue()
      if (this.ready) await this.sendStartNotices()
      return
    }
    try {
      await this.deps.effects.notifyOperator(notice.text)
    } catch (err) {
      this.deps.log.warn('codex goal notice failed', { error: err instanceof Error ? err.message : String(err) })
    }
  }

  /**
   * Перезапустить app-server между ходами, чтобы нить увидела инструменты только что
   * подключённого сервиса. Нить та же (thread/resume); сбой — выход драйвера, watchdog поднимет
   * заново, а вход остаётся неподтверждённым в файле.
   */
  private async refreshTools(): Promise<void> {
    this.switching = true
    this.ready = false
    this.deps.log.info('codex app-server restart for new tools', { thread_id: this.threadId })
    try {
      await this.reopenAppServer()
      this.ready = true
    } catch (err) {
      this.deps.log.error('codex tools refresh failed — driver exits for a clean restart', {
        error: err instanceof Error ? err.message : String(err),
      })
      this.exit(null)
      return
    } finally {
      this.switching = false
    }
    void this.pump()
  }

  /**
   * Прервать ход ради перехода напрямую. Его вход встаёт в начало очереди и уйдёт первым ходом
   * после смены app-server. Ход, успевший закончиться сам (turn/completed не interrupted),
   * обрабатывается как обычно и не повторяется — ответ уже был.
   */
  private async interruptForReplay(turn: ActiveTurn): Promise<void> {
    const limitMs = this.deps.piiInterruptMs ?? PII_INTERRUPT_TIMEOUT_MS
    this.cancelPendingAsk()
    this.cancelElicitations()
    this.interrupting = turn
    turn.cut ??= 'mode'
    for (const [id, action] of turn.actions) if (!action.done) turn.cutOff.add(id)
    this.deps.log.info('codex turn interrupted for direct mode', { turn_id: turn.id })
    try {
      await this.conn?.request(
        'turn/interrupt',
        { threadId: this.threadId, turnId: turn.id },
        limitMs,
      )
    } catch (err) {
      this.deps.log.warn('codex turn/interrupt failed — replaying anyway', {
        error: err instanceof Error ? err.message : String(err),
      })
    }
    // Ждём turn/completed прерванного хода; не пришёл — старый app-server всё равно закрывается.
    for (
      let waited = 0;
      this.active === turn && waited < limitMs;
      waited += INTERRUPT_POLL_MS
    ) {
      await new Promise(resolve => setTimeout(resolve, INTERRUPT_POLL_MS))
    }
    if (this.active === turn && turn.service !== undefined) {
      this.active = undefined
      this.settleService(turn, 'interrupted', '')
    }
    if (this.active === turn) {
      this.active = undefined
      // Дописку без ответа вернёт в очередь её отправитель, когда соединение закроется.
      turn.inputs = turn.inputs.filter(q => !turn.steering.has(q))
      if (!turn.stopped) await this.requeueOrAsk(turn)
      else for (const q of turn.inputs) q.handle?.ack()
    }
    this.interrupting = undefined
  }

  /** Что ход сделал к этому моменту. */
  private traceOf(turn: ActiveTurn): TurnTrace {
    const done: string[] = []
    const open: string[] = []
    for (const [id, a] of turn.actions) (a.done && !turn.cutOff.has(id) ? done : open).push(a.label)
    return { threadId: this.threadId, done, open }
  }

  /**
   * Вернуть вход упавшего хода в начало очереди — или отдать решение человеку. Ход ничего не
   * сделал — вход повторяется как есть; сделал — вместо него уйдёт «продолжи»; исход последнего
   * действия неизвестен — повтора нет, задача откладывается в failed/.
   *
   * @param turn Упавший или прерванный ход.
   * @param attempts Новое число неудачных попыток; не задано — прежнее (лимит, смена прокси).
   * @returns true — вход в очереди; false — спросили человека.
   */
  private async requeueOrAsk(turn: ActiveTurn, attempts?: number): Promise<boolean> {
    const trace = this.traceOf(turn)
    if (trace.open.length > 0) {
      // Дописку, которую модель не видела, терять нельзя: она уйдёт обычным новым ходом.
      const unseen = turn.inputs.filter(q => turn.unseen.has(q))
      turn.inputs = turn.inputs.filter(q => !turn.unseen.has(q))
      turn.messageIds = turn.messageIds.filter(id => !unseen.some(q => q.messageId === id))
      for (const q of turn.inputs) settleFailed(q)
      this.queue.unshift(...unseen)
      this.persistQueue()
      this.deps.log.warn('codex turn not replayed: action outcome unknown', { turn_id: turn.id, open: trace.open })
      if (!turn.silent) this.awaiting.add(turn.chatId)
      const goalOnly = turn.goal && turn.inputs.length === 0
      const notice = goalOnly ? goalFailureNotice(undefined, 1, trace) : uncertainNotice(trace)
      await this.deliverFrom(turn, withGoalLine(notice, this.goals.onTurnGivenUp(turn.goal === true)))
      await this.closeTurn(turn, turn.lastAgentText)
      return false
    }
    const inputs = turn.inputs.map((q): QueuedInput => {
      const next: QueuedInput = { ...q, messageId: undefined, replay: true }
      if (turn.inputs.length > 1 && turn.id !== '') next.group = turn.id
      if (attempts !== undefined) next.attempts = attempts
      if (trace.done.length > 0 && !turn.unseen.has(q)) {
        next.resume = { ...trace, done: [...(q.resume?.done ?? []), ...trace.done] }
      }
      q.handle?.touch?.(next.resume ?? { ...trace, done: [] }, next.attempts ?? 0)
      return next
    })
    this.queue.unshift(...inputs)
    this.persistQueue()
    if (turn.messageIds.length > 0) {
      const carried = this.replayMessageIds.get(turn.chatId) ?? []
      this.replayMessageIds.set(turn.chatId, [...carried, ...turn.messageIds])
    }
    this.deps.log.info('codex turn input queued for replay', {
      chat_id: turn.chatId,
      messages: inputs.length,
      actions_done: trace.done.length,
    })
    return true
  }

  /**
   * Ход упал из-за лимита использования модели: вернуть вход в очередь (без подтверждения),
   * один раз уведомить клиента (исходный текст ошибки + время авто-повтора) и запланировать
   * повтор после снятия лимита с запасом. Пока лимит действует, pump() ходы не стартует.
   *
   * @returns false — повтора не будет, ход уже закрыт (исход его действия неизвестен).
   */
  private async handleUsageLimit(turn: ActiveTurn, message: string): Promise<boolean> {
    this.deps.log.warn('codex turn hit usage limit', { turn_id: turn.id, chat_id: turn.chatId })
    const delay = usageLimitRetryDelayMs(message, this.now(), {
      bufferMs: this.deps.limitRetryBufferMs ?? USAGE_LIMIT_RETRY_BUFFER_DEFAULT_MS,
      fallbackMs: this.deps.limitRetryFallbackMs ?? USAGE_LIMIT_RETRY_FALLBACK_DEFAULT_MS,
      maxMs: USAGE_LIMIT_RETRY_MAX_MS,
      tzOffsetMin: this.deps.limitTzOffsetMin ?? 0,
    })
    this.limitedUntil = this.now() + delay
    if (this.limitRetryTimer !== undefined) clearTimeout(this.limitRetryTimer)
    this.limitRetryTimer = setTimeout(() => {
      this.limitRetryTimer = undefined
      this.limitedUntil = 0
      void this.pump()
    }, delay)
    this.limitRetryTimer.unref?.()
    const goalLine = this.goals.onUsageLimit()
    const requeued = await this.requeueOrAsk(turn)
    if (!this.limitNotified || goalLine !== '') {
      this.limitNotified = true
      // У хода цели своего запроса нет: обещать его повтор нельзя.
      const text =
        turn.inputs.length > 0
          ? usageLimitNotice(message, this.limitedUntil, requeued)
          : `⚠️ Достигнут лимит использования модели.\n${message.trim()}`
      if (!turn.silent) void this.safeDeliver(turn.chatId, withGoalLine(text, goalLine))
    }
    return requeued
  }

  /**
   * Временный сбой хода (сеть, перегрузка, краткий 429): повторить после паузы. Человеку о
   * паузе не пишем — обычно повтор проходит, и сбой ему незаметен.
   *
   * @returns false — попытки кончились, ход закрывается как упавший.
   */
  private async retryTransient(turn: ActiveTurn, message: string, retryAfterMs?: number): Promise<boolean> {
    const pauses = this.deps.turnRetryPausesMs ?? TURN_RETRY_PAUSES_MS
    const failures = turn.goal ? Math.max(failuresOf(turn), this.goals.transientFailures) : failuresOf(turn)
    const pause = pauses[failures]
    if (pause === undefined) return false
    // Цель уже остановлена (бюджет, человек), а своего входа у хода нет: повторять нечего.
    if (turn.byServer && turn.inputs.length === 0 && !this.goals.running) return false
    const delay = Math.max(pause, retryAfterMs ?? 0)
    this.retryUntil = this.now() + delay
    if (this.retryTimer !== undefined) clearTimeout(this.retryTimer)
    this.retryTimer = setTimeout(() => {
      this.clearRetryPause()
      void this.pump()
    }, delay)
    this.retryTimer.unref?.()
    this.deps.log.warn('codex turn failed on a transient error', {
      turn_id: turn.id,
      error: message,
      attempt: failures + 1,
      retry_in_ms: delay,
    })
    if (!(await this.requeueOrAsk(turn, failures + 1))) {
      this.clearRetryPause()
      void this.pump()
      return true
    }
    // Сервер из-за сбоя пометил цель blocked; после паузы её вернёт в работу pump.
    this.goals.onTransientFailure(turn.goal === true)
    return true
  }

  private clearRetryPause(): void {
    if (this.retryTimer !== undefined) clearTimeout(this.retryTimer)
    this.retryTimer = undefined
    this.retryUntil = 0
  }

  /**
   * Принять входящее сообщение (Telegram, задача, webhook).
   *
   * @param event Событие канала; meta.chat_id обязателен.
   * @param handle Подтверждение для входа с постоянной копией (файл задачи): ack — после
   *   конца хода, взявшего вход. Без него вход до начала хода живёт в файле очереди.
   * @returns true — принято (доставлено вдогонку или поставлено в очередь).
   */
  async deliver(event: ChannelEvent, handle?: DeliveryHandle): Promise<boolean> {
    const chatId = event.meta.chat_id ?? ''
    if (chatId === '') {
      this.deps.log.error('codex inbound without chat_id dropped')
      return false
    }
    if (this.stopping) return false
    // /stop из Telegram: прервать текущий ход, а не дописывать «/stop» модели.
    if (event.meta.command === 'stop') {
      await this.stopChat(chatId)
      handle?.ack()
      return true
    }
    if (event.meta.command === 'goal') {
      await this.goalCommand(chatId, event.content)
      handle?.ack()
      return true
    }
    const rawId = Number.parseInt(event.meta.message_id ?? '', 10)
    const input: QueuedInput = {
      text: formatChannelInbound(withoutServiceMeta(event)),
      chatId,
      messageId: Number.isFinite(rawId) ? rawId : undefined,
      ...(handle !== undefined ? { handle } : {}),
      ...(event.meta.silent === 'true' ? { silent: true } : {}),
      human: HUMAN_SOURCES.has(event.meta.source ?? ''),
      ...(event.meta.refresh_tools === 'true' ? { refreshTools: true } : {}),
    }
    const refreshTs = Number(event.meta.refresh_ts)
    if (input.refreshTools === true && Number.isFinite(refreshTs) && refreshTs > 0) input.refreshTs = refreshTs
    // Задачу уже начинал прошлый процесс: сначала её не начинаем, исход неизвестен — к человеку.
    if (handle?.touched !== undefined) {
      if (handle.touched.open.length > 0) {
        await this.safeDeliver(chatId, uncertainNotice(handle.touched))
        settleFailed(input)
        return true
      }
      if (handle.touched.done.length > 0) input.resume = handle.touched
      if (handle.failures !== undefined && handle.failures > 0) input.attempts = handle.failures
    }
    // Подключение сервиса — не ответ на вопрос цели.
    if (input.human && input.silent !== true && input.refreshTools !== true) {
      this.goals.onHumanInput(chatId)
    }
    // Ждём ответ на синхронный вопрос этого чата: сообщение человека — ответ, а не новый
    // ход/вход. Задача с доски и webhook ответом быть не могут.
    if (input.human && input.silent !== true && input.refreshTools !== true && this.pendingAsk !== undefined && this.pendingAsk.chatId === chatId) {
      const resolve = this.pendingAsk.resolve
      this.pendingAsk = undefined
      this.markRead(input)
      handle?.ack()
      resolve(event.content)
      return true
    }
    // Вход с обновлением инструментов вдогонку не идёт: сперва перезапуск между ходами.
    const joinable =
      this.active?.silent === false &&
      // После /stop сообщение человека — новое задание: в прерываемый ход его не дописываем.
      !this.active.stopped &&
      // Задача с доски или webhook идёт своим ходом, в разговор человека не вливается.
      input.human &&
      input.silent !== true &&
      input.refreshTools !== true &&
      // За входом с обновлением инструментов сообщения не обгоняют его (порядок человека).
      !this.queue.some(q => q.refreshTools === true)
    if (joinable && this.ready && this.active !== undefined && !this.active.finishing && this.active.id !== '' && this.active.chatId === chatId) {
      const turn = this.active
      if (await this.steer(turn, input)) return true
      // Пока дописка была в пути, человек прислал /stop: она отменена вместе с ходом.
      if (turn.stopped) {
        handle?.ack()
        return true
      }
    }
    this.queue.push(input)
    this.persistQueue()
    await this.yieldSilentTurn()
    // Вход ждёт конца хода цели: придержать её сейчас, иначе сервер начнёт следующий ход раньше нас.
    if (this.ready && this.goals.serverActive) void this.goals.hold()
    void this.pump()
    return true
  }

  /** Команда /goal: ответ приходит из goals.ts, драйвер только подстраивает ходы. */
  private async goalCommand(chatId: string, args: string): Promise<void> {
    if (!this.ready) {
      await this.safeDeliver(chatId, 'Агент перезапускается. Повторите команду через минуту.')
      return
    }
    const limited = this.now() < this.limitedUntil
    const text = await this.goals.command(chatId, args, limited)
    // Цель снята посреди её хода: доделывать его незачем.
    const turn = this.active
    if (turn !== undefined && turn.goal && turn.inputs.length === 0 && this.goals.justStopped()) {
      turn.stopped = true
      await this.interrupt()
    }
    await this.safeDeliver(chatId, text)
    if (this.queue.length > 0 && this.goals.serverActive) void this.goals.hold()
    void this.pump()
  }

  /** Заявка на /reset ждёт простоя, а цель его не даёт. @returns true — цель только что придержана. */
  async prepareReset(): Promise<boolean> {
    const wasActive = this.goals.serverActive
    await this.goals.beforeChange()
    return wasActive
  }

  /** /reset отменён: цель продолжается в прежней нити. */
  async abortReset(): Promise<void> {
    await this.goals.changeAborted()
    void this.pump()
  }

  /**
   * Сбросить контекст (/reset): нить меняется всегда, но незаконченные дела переходят в новую.
   * Во время хода не выполняется — вызывающий ждёт простоя.
   */
  async resetThread(): Promise<ThreadChangeResult> {
    if (!this.ready || this.busy) throw new Error('codex thread is busy')
    const result = await this.changeThread('reset')
    if (result === 'none') throw new Error('codex thread was not changed')
    return result
  }

  /**
   * Сменить нить, если пора и ничто не мешает.
   *
   * @returns true — смена была (удачная или нет), очередь уже запущена.
   */
  private async maybeChangeThread(): Promise<boolean> {
    if (!this.ready || this.busy || this.stopping || this.switching) return false
    if (this.now() < Math.max(this.limitedUntil, this.retryUntil)) return false
    const budget = this.threadBudget()
    const reason = changeReason({
      ...budget,
      identityStale: this.identityStale,
      queued: this.queue.length > 0,
      awaitingHuman: this.awaiting.size > 0,
      retryAtTurn: this.handoffRetryAt,
    })
    if (reason === undefined) return false
    if (reason !== 'limit') {
      const blocker = this.participants.blocker(reason)
      if (blocker !== undefined) {
        this.deps.log.info('codex thread change postponed', { reason, blocker })
        return false
      }
    }
    this.deps.log.info('codex thread change', {
      reason,
      thread_id: this.threadId,
      turns: budget.turns,
      bytes: budget.bytes,
    })
    await this.changeThread(reason)
    return true
  }

  /**
   * Сменить нить с передачей дел: сводка служебным ходом старой нити, последние реплики
   * дословно, затем новая нить. До её создания старая остаётся рабочей при любом сбое.
   *
   * @returns none — нить прежняя.
   * @throws Причина сбоя, если менял человек (/reset).
   */
  private async changeThread(
    reason: Exclude<ThreadChangeReason, 'lost'>,
  ): Promise<ThreadChangeResult> {
    const oldId = this.threadId
    this.missedCompaction = false
    this.stoppedWhileChanging = false
    let changed = false
    this.changing = true
    try {
      await this.participants.before(reason, oldId)
      // Сервер мог успеть начать свой ход до паузы: смена подождёт его конца.
      if (this.active !== undefined) {
        await this.participants.aborted(oldId)
        return 'none'
      }
      const summary = await this.requestSummary(reason)
      if (!(await this.untilReady())) throw new Error('driver is not ready')
      // Цель могла ожить за время сводки (команда была уже в пути): в старой нити её не бросать.
      await this.goals.hold()
      if (this.active !== undefined) {
        await this.participants.aborted(oldId)
        return 'none'
      }
      if (summary === undefined && !this.mayChangeWithoutSummary(reason)) {
        await this.participants.aborted(oldId)
        return 'none'
      }
      const { handoff, carry } = await this.buildHandoff(oldId, summary)
      this.ready = false
      await this.safeMemory('session-end', { hook_event_name: 'SessionEnd', reason: 'clear' })
      await this.deps.effects.rebuildIdentity()
      await this.startNewThread('clear', handoff)
      // Новая нить прочитала только что собранный AGENTS.md — его отпечаток и сохраняем.
      this.identityHash = this.deps.identityHash?.() ?? this.identityHash
      this.saveCarry(carry)
      this.saveThread()
      this.backupThreadId(oldId, reason)
      changed = true
      await this.checkRequiredHook().catch((err: unknown) => {
        this.exit(null)
        throw err
      })
      await this.participants.after(reason, oldId, this.threadId)
      this.deps.log.info('codex thread changed', {
        reason,
        old_thread_id: oldId,
        thread_id: this.threadId,
        summary_chars: summary?.length ?? 0,
        handoff_chars: handoff.length,
      })
      if (summary === undefined && reason === 'limit') await this.warnNoSummary()
      return summary !== undefined ? 'summary' : 'dialog'
    } catch (err) {
      this.deps.log.warn('codex thread change failed', {
        reason,
        changed,
        error: err instanceof Error ? err.message : String(err),
      })
      if (!changed) await this.participants.aborted(oldId)
      // Человек ждёт ответа на /reset: причина должна дойти до вызывающего.
      if (reason === 'reset') throw err
      return 'none'
    } finally {
      this.changing = false
      // Нить осталась, а её история сжалась посреди сводки: дневник ей всё-таки нужен.
      if (!changed && this.missedCompaction) this.queueDiaryRestore()
      if (this.conn?.isClosed === false && !this.switching) this.ready = true
      void this.pump()
    }
  }

  /** Сводка не удалась: можно ли менять нить без неё. */
  private mayChangeWithoutSummary(reason: ThreadChangeReason): boolean {
    return (
      reason === 'reset' ||
      (reason === 'limit' && this.handoffFailures >= MAX_HANDOFF_FAILURES)
    )
  }

  private async warnNoSummary(): Promise<void> {
    try {
      await this.deps.effects.notifyOperator(
        '⚠️ Разговор стал слишком длинным, пришлось начать новый. Могу не помнить ' +
          'давние дела: о важных лучше напомнить.',
      )
    } catch (err) {
      this.deps.log.warn('codex operator notice failed', {
        error: err instanceof Error ? err.message : String(err),
      })
    }
  }

  /** Попросить старую нить написать сводку; undefined — не вышло или ход прервали снаружи. */
  private async requestSummary(reason: ThreadChangeReason): Promise<string | undefined> {
    const holds = reason === 'reset' || reason === 'limit'
    let result = await this.runServiceTurn(HANDOFF_PROMPT, holds)
    // Сменился режим pii-proxy: дождаться нового app-server и спросить ещё раз.
    if (result.cut === 'mode' && (await this.untilReady())) {
      result = this.stoppedWhileChanging
        ? { ...result, cut: 'stop' }
        : await this.runServiceTurn(HANDOFF_PROMPT, holds)
    }
    const summary = result.status === 'completed' ? acceptSummary(result.text) : undefined
    if (summary !== undefined) return summary
    if (result.cut !== undefined) {
      this.deps.log.info('codex handoff interrupted', { by: result.cut })
      if (result.cut === 'stop' && reason === 'reset') {
        throw new ResetCancelledError('reset cancelled by /stop')
      }
      return undefined
    }
    this.handoffFailures += 1
    this.handoffRetryAt = this.turnsSinceThreadStart + HANDOFF_RETRY_TURNS
    this.saveThread()
    this.deps.log.warn('codex handoff summary failed', {
      status: result.status,
      chars: result.text.length,
      failures: this.handoffFailures,
    })
    return undefined
  }

  /**
   * Ход самого драйвера в текущей нити: без чата, статуса и дневника.
   *
   * @param prompt Текст запроса.
   * @param holds Не уступать сообщениям человека.
   */
  private async runServiceTurn(prompt: string, holds: boolean): Promise<ServiceResult> {
    const failed: ServiceResult = { status: 'failed', text: '', cut: undefined }
    if (this.conn === undefined || !this.hookReady()) return failed
    const turn = newTurn('', [], true)
    turn.service = 'handoff'
    turn.holds = holds
    const done = new Promise<ServiceResult>(resolve => {
      this.serviceDone = resolve
    })
    this.active = turn
    this.openItems.clear()
    this.lastTurnActivity = this.now()
    const timer = setTimeout(
      () => void this.stopServiceTurn(turn),
      this.deps.handoffTimeoutMs ?? HANDOFF_TIMEOUT_MS,
    )
    timer.unref?.()
    try {
      const res = record(
        await this.conn.request('turn/start', {
          threadId: this.threadId,
          input: [textInput(prompt)],
        }),
      )
      const id = record(res.turn).id
      if (turn.id === '' && typeof id === 'string') turn.id = id
      await this.yieldSilentTurn()
    } catch (err) {
      this.deps.log.warn('codex handoff turn/start failed', {
        error: err instanceof Error ? err.message : String(err),
      })
      if (err instanceof RpcError && this.active === turn) {
        this.active = undefined
        this.settleService(turn, 'failed', '')
      } else if (this.active === turn && turn.id === '' && !this.conn?.isClosed) {
        // Ответа нет, начался ли ход — неизвестно: чистый перезапуск, нить прежняя.
        this.ready = false
        this.exit(null)
      }
    }
    try {
      return await done
    } finally {
      clearTimeout(timer)
    }
  }

  /** Служебный ход идёт слишком долго: прервать; не остановился — чистый перезапуск. */
  private async stopServiceTurn(turn: ActiveTurn): Promise<void> {
    if (this.active !== turn) return
    this.deps.log.warn('codex handoff turn timed out — interrupting', { turn_id: turn.id })
    await this.interrupt()
    const grace = this.deps.stallGraceMs ?? STALL_INTERRUPT_GRACE_MS
    for (let waited = 0; this.active === turn && waited < grace; waited += INTERRUPT_POLL_MS) {
      await new Promise(resolve => setTimeout(resolve, INTERRUPT_POLL_MS))
    }
    if (this.active !== turn) return
    this.ready = false
    this.exit(null)
  }

  private settleService(turn: ActiveTurn, status: string, text: string): void {
    const done = this.serviceDone
    this.serviceDone = undefined
    done?.({ status, text, cut: turn.cut })
  }

  /** Дождаться конца смены режима pii-proxy, если она началась посреди служебного хода. */
  private async untilReady(): Promise<boolean> {
    for (let waited = 0; waited < THREAD_START_TIMEOUT_MS; waited += INTERRUPT_POLL_MS) {
      if (this.stopping || this.conn?.isClosed === true) return false
      if (this.ready && !this.switching) return true
      await new Promise(resolve => setTimeout(resolve, INTERRUPT_POLL_MS))
    }
    return false
  }

  /** Последние реплики нити дословно; не достать — пусто. */
  private async recentDialog(threadId: string, maxChars: number): Promise<string> {
    let lines: DialogLine[] = []
    let cursor: string | null = null
    try {
      for (let page = 0; page < DIALOG_MAX_PAGES; page++) {
        const params = { threadId, limit: DIALOG_PAGE_TURNS, itemsView: 'full', cursor }
        const res = record(await this.conn!.request('thread/turns/list', params))
        lines = [...dialogFromTurns(res.data), ...lines]
        cursor = typeof res.nextCursor === 'string' ? res.nextCursor : null
        const size = lines.reduce((sum, l) => sum + Math.min(l.text.length, MESSAGE_MAX_CHARS), 0)
        if (cursor === null || size >= maxChars) break
      }
    } catch (err) {
      this.deps.log.warn('codex thread dialog not read', {
        thread_id: threadId,
        error: err instanceof Error ? err.message : String(err),
      })
    }
    return renderDialog(lines, maxChars)
  }

  /**
   * Собрать передачу дел. Без новой сводки к репликам прикладывается прошлая: то, что нить
   * получила при создании, в её репликах не видно, и давние обещания иначе пропали бы.
   */
  private async buildHandoff(
    oldThreadId: string,
    summary: string | undefined,
  ): Promise<{ handoff: string; carry: HandoffCarry }> {
    const sections = this.participants.sections()
    if (summary !== undefined) {
      const dialog = await this.recentDialog(oldThreadId, DIALOG_WITH_SUMMARY_CHARS)
      return {
        handoff: composeHandoff({ summary, dialog, sections }),
        carry: { summary, dialog: '' },
      }
    }
    const kept = this.savedCarry()
    const recent = await this.recentDialog(oldThreadId, DIALOG_ALONE_CHARS)
    const dialog = joinDialogs(kept.dialog, recent, DIALOG_ALONE_CHARS)
    return {
      handoff: composeHandoff({ summary, dialog, sections, previous: kept.summary }),
      carry: { summary: kept.summary, dialog },
    }
  }

  private carryFile(): string {
    return join(dirname(this.deps.stateFile), 'codex-handoff.json')
  }

  /** Запомнить, что получила новая нить: пригодится, если следующая сводка не удастся. */
  private saveCarry(carry: HandoffCarry): void {
    try {
      writeJsonAtomic(this.carryFile(), carry)
    } catch (err) {
      this.deps.log.warn('codex handoff not saved', {
        error: err instanceof Error ? err.message : String(err),
      })
    }
  }

  private savedCarry(): HandoffCarry {
    try {
      return parseCarry(readFileSync(this.carryFile(), 'utf8'))
    } catch {
      return { summary: '', dialog: '' }
    }
  }

  /** Вставить текст в историю нити; не вышло — он уйдёт с первым же ходом. */
  private async injectOrQueue(threadId: string, text: string): Promise<void> {
    try {
      await this.conn!.request('thread/inject_items', { threadId, items: [historyItem(text)] })
    } catch (err) {
      this.deps.log.warn('codex inject refused — text goes with the next turn', {
        error: err instanceof Error ? err.message : String(err),
      })
      this.sessionContext = [this.sessionContext, text].filter(t => t !== '').join('\n\n')
    }
  }

  private queueDiaryRestore(): void {
    const threadId = this.threadId
    this.diaryRestore = this.diaryRestore.then(() => this.restoreDiary(threadId))
  }

  /**
   * История нити сжата: вернуть записи дневника, которых в ней ещё не было. AGENTS.md Codex
   * после сжатия кладёт сам, а ответы агента заменяет сводкой — их и напоминает дневник.
   */
  private async restoreDiary(threadId: string): Promise<void> {
    const recap = await this.safeMemory('session-start', {
      hook_event_name: 'SessionStart',
      source: 'compact',
    })
    if (this.threadId !== threadId || this.stopping) return
    const fresh = freshDiary(recap, this.diaryMark)
    if (fresh.text === '') return
    this.diaryMark = fresh.mark
    await this.injectOrQueue(threadId, fresh.text)
    this.saveThread()
    this.deps.log.info('codex diary restored after compaction', { chars: fresh.text.length })
  }

  /**
   * Проверить обязательный хук загруженной нити. До успешной проверки pump не начинает ходы.
   *
   * @throws Если хук не защищает нить: драйвер должен завершиться.
   */
  private async checkRequiredHook(): Promise<void> {
    const hook = this.deps.requiredHook
    if (hook === undefined) return
    const threadId = this.threadId
    const problem = await findRequiredHookProblem(hook, () =>
      this.conn!.request('hooks/list', { threadId }),
    )
    const noticeFile = join(dirname(this.deps.stateFile), 'codex-hook-notice.json')
    if (problem === undefined) {
      this.hookCheckedThread = threadId
      clearHookNotice(noticeFile)
      this.deps.log.info('codex required hook verified', { thread_id: threadId })
      return
    }
    this.deps.log.error('codex required hook check failed — no turns will start', { problem })
    try {
      if (hookNoticeDue(noticeFile, problem, this.now())) {
        await this.deps.effects.notifyOperator(
          `⛔ Агент не запущен: защитный хук Codex не прошёл проверку (${problem}). ` +
            'Без него запреты не действуют. Проверьте хук и подтвердите его: ' +
            'scripts/codex-hook-trust.ts в папке плагина.',
        )
        markHookNotice(noticeFile, problem, this.now())
      }
    } catch (err) {
      this.deps.log.warn('codex hook notice failed', {
        error: err instanceof Error ? err.message : String(err),
      })
    }
    throw new Error(`required hook check failed: ${problem}`)
  }

  /** Нить можно использовать: обязательный хук не нужен или проверен именно в ней. */
  private hookReady(): boolean {
    return this.deps.requiredHook === undefined || this.hookCheckedThread === this.threadId
  }

  private get elicitationMode(): ElicitationMode {
    return this.deps.elicitationMode ?? 'off'
  }

  private approvalPolicy(): 'never' | typeof ELICITATION_APPROVAL_POLICY {
    return this.elicitationMode === 'off' ? 'never' : ELICITATION_APPROVAL_POLICY
  }

  /** Параметры thread/resume: политика передаётся всегда, потому что нить помнит прежнюю. */
  private resumeParams(threadId: string): Record<string, unknown> {
    return { threadId, excludeTurns: true, approvalPolicy: this.approvalPolicy() }
  }

  private async startNewThread(source: 'startup' | 'clear', handoff = ''): Promise<void> {
    const res = record(
      await this.conn!.request(
        'thread/start',
        { cwd: this.deps.workspace, approvalPolicy: this.approvalPolicy(), sandbox: 'danger-full-access' },
        THREAD_START_TIMEOUT_MS,
      ),
    )
    this.adoptThread(record(res.thread))
    this.adoptState({ threadId: this.threadId })
    this.identityStale = false
    this.sessionContext = ''
    if (handoff !== '') await this.injectOrQueue(this.threadId, handoff)
    const recap = (
      await this.safeMemory('session-start', { hook_event_name: 'SessionStart', source })
    ).trim()
    this.diaryMark = freshDiary(recap, undefined).mark
    this.sessionContext = [this.sessionContext, recap].filter(t => t !== '').join('\n\n')
  }

  /** Счётчики нити из файла состояния (у новой нити — нулевые). */
  private adoptState(state: ThreadState): void {
    this.turnsSinceThreadStart = state.turns ?? 0
    this.handoffFailures = state.handoffFailures ?? 0
    this.handoffRetryAt = state.handoffRetryAt ?? 0
    this.diaryMark = state.diaryMark
    this.awaiting.clear()
    for (const chatId of state.awaiting ?? []) this.awaiting.add(chatId)
  }

  /** Снять ожидание ответа на синхронный вопрос: вызов request_user_input получит пустой ответ. */
  private cancelPendingAsk(): void {
    const pending = this.pendingAsk
    if (pending === undefined) return
    this.pendingAsk = undefined
    pending.resolve(null)
  }

  /** Отменить все ожидания ответа на elicitation: релей получит AbortSignal и ответит decline. */
  private cancelElicitations(): void {
    this.humanEpoch += 1
    for (const c of this.elicitAborts) c.abort()
    this.elicitAborts.clear()
    this.elicitByRequest.clear()
  }

  /**
   * Одно ожидание человека на чат за раз: вопрос агента (request_user_input) и запрос
   * elicitation не печатаются одновременно и не крадут ответы друг у друга. Если пока шли в
   * очереди ожидания были отменены (смена поколения) — `fn` не вызывается, берётся `fallback`.
   */
  private async withHumanLock<T>(chatId: string, epoch: number, fallback: T, fn: () => Promise<T>): Promise<T> {
    const prev = this.humanTails.get(chatId) ?? Promise.resolve()
    let release: () => void = () => {}
    const mine = new Promise<void>(r => {
      release = r
    })
    const tail = prev.then(() => mine)
    this.humanTails.set(chatId, tail)
    await prev
    try {
      if (this.humanEpoch !== epoch) return fallback
      return await fn()
    } finally {
      release()
      if (this.humanTails.get(chatId) === tail) this.humanTails.delete(chatId)
    }
  }

  /**
   * /stop: снять ждущие сообщения этого чата и отложенный повтор, прервать текущий ход. Ещё не
   * начатые задачи с доски остаются: это другая работа, она пойдёт своим ходом.
   */
  private async stopChat(chatId: string): Promise<void> {
    const dropped = this.queue.filter(
      q => q.chatId === chatId && q.silent !== true && (q.human || isRetry(q)),
    )
    for (const q of dropped) {
      this.queue.splice(this.queue.indexOf(q), 1)
      q.handle?.ack()
    }
    this.replayMessageIds.delete(chatId)
    if (!this.queue.some(isRetry)) this.clearRetryPause()
    if (this.active !== undefined && !this.active.silent) this.active.stopped = true
    if (this.changing) this.stoppedWhileChanging = true
    // Слово человека важнее прочих причин: иначе после смены режима сводка пошла бы заново.
    if (this.active?.service !== undefined) this.active.cut = 'stop'
    this.persistQueue()
    this.deps.log.info('codex stop requested', { chat_id: chatId, dropped: dropped.length })
    // Сначала пауза цели: после прерывания сервер начал бы её следующий ход.
    const goalNotice = this.goals.stoppable ? await this.goals.stopByHuman() : undefined
    if (goalNotice !== undefined && this.active !== undefined && !this.active.silent) this.active.stopped = true
    await this.interrupt()
    if (goalNotice !== undefined) await this.safeDeliver(chatId, goalNotice)
    void this.pump()
  }

  /** Прервать текущий ход. Id ещё не известен — прервёт startTurn, как только узнает его. */
  async interrupt(): Promise<void> {
    this.cancelPendingAsk()
    this.cancelElicitations()
    const turn = this.active
    if (turn === undefined || turn.id === '' || this.conn === undefined) return
    try {
      await this.conn.request('turn/interrupt', { threadId: this.threadId, turnId: turn.id })
    } catch (err) {
      this.deps.log.warn('codex turn/interrupt failed', {
        error: err instanceof Error ? err.message : String(err),
      })
    }
  }

  /**
   * Остановить драйвер: хук конца сессии, затем app-server. Очередь уже в файле (пишется
   * сквозь), задачи без ack остаются в папке-очереди — следующий запуск подберёт и то, и другое.
   */
  async stop(): Promise<void> {
    if (this.stopping) return
    this.stopping = true
    this.cancelElicitations()
    this.cancelPendingAsk()
    if (this.heartbeatTimer !== undefined) clearInterval(this.heartbeatTimer)
    if (this.limitRetryTimer !== undefined) clearTimeout(this.limitRetryTimer)
    this.clearRetryPause()
    await this.safeMemory('session-end', { hook_event_name: 'SessionEnd', reason: 'driver-stop' })
    this.conn?.close()
  }

  private adoptThread(thread: Record<string, unknown>): void {
    const id = typeof thread.id === 'string' ? thread.id : ''
    if (id === '') throw new Error('app-server returned a thread without id')
    this.threadId = id
    this.transcriptPath = typeof thread.path === 'string' && thread.path !== '' ? thread.path : this.deps.stateFile
  }

  private readState(): ThreadState {
    try {
      const data = record(JSON.parse(readFileSync(this.deps.stateFile, 'utf8')))
      return {
        threadId: typeof data.threadId === 'string' ? data.threadId : '',
        ...(typeof data.identityHash === 'string' ? { identityHash: data.identityHash } : {}),
        ...(typeof data.instructionsHash === 'string' ? { instructionsHash: data.instructionsHash } : {}),
        ...(typeof data.turns === 'number' ? { turns: data.turns } : {}),
        ...(typeof data.handoffFailures === 'number' ? { handoffFailures: data.handoffFailures } : {}),
        ...(typeof data.handoffRetryAt === 'number' ? { handoffRetryAt: data.handoffRetryAt } : {}),
        ...(typeof data.diaryMark === 'string' ? { diaryMark: data.diaryMark } : {}),
        ...(Array.isArray(data.awaiting) ? { awaiting: (data.awaiting as unknown[]).map(String) } : {}),
        ...(typeof data.resumeFailures === 'number' ? { resumeFailures: data.resumeFailures } : {}),
      }
    } catch {
      return { threadId: '' }
    }
  }

  /**
   * Отпечаток AGENTS.md целиком. Файл меняет только пересборка, а она бывает на старте и при
   * смене нити, поэтому значение на момент записи и есть то, что нить прочитала.
   */
  private get fullHash(): string | undefined {
    return this.deps.fullIdentityHash?.()
  }

  /** Сохранить текущую нить: счётчик неудачных resume обнуляется. */
  private saveThread(): void {
    this.writeState({
      threadId: this.threadId,
      ...(this.fullHash !== undefined ? { identityHash: this.fullHash } : {}),
      ...(this.identityHash !== undefined ? { instructionsHash: this.identityHash } : {}),
      turns: this.turnsSinceThreadStart,
      ...(this.handoffFailures > 0 ? { handoffFailures: this.handoffFailures } : {}),
      ...(this.handoffRetryAt > 0 ? { handoffRetryAt: this.handoffRetryAt } : {}),
      ...(this.awaiting.size > 0 ? { awaiting: [...this.awaiting] } : {}),
      ...(this.diaryMark !== undefined ? { diaryMark: this.diaryMark } : {}),
    })
  }

  private writeState(state: ThreadState): void {
    writeJsonAtomic(this.deps.stateFile, { ...state, savedAt: new Date(this.now()).toISOString() })
  }

  /**
   * Очередь входящих в файл — сквозь, на каждое изменение: переживает и SIGKILL/OOM, не только
   * штатную остановку. Входы с DeliveryHandle не пишутся: их копия — файл задачи.
   */
  private persistQueue(): void {
    const items = this.queue.filter(q => q.handle === undefined).map(persisted)
    const turn = this.active
    // Вход идущего хода — отдельно, с отметкой о действиях: процесс может упасть посреди хода.
    const inflight =
      turn !== undefined && !turn.silent && !turn.stopped && !turn.abandoned
        ? turn.inputs
            .filter(q => q.handle === undefined)
            .map(q => ({ ...persisted(q), ...(turn.unseen.has(q) ? { unseen: true } : {}) }))
        : []
    const notices = this.startNotices
    try {
      if (items.length + inflight.length + notices.length === 0) rmSync(this.queueFile, { force: true })
      else {
        writeJsonAtomic(this.queueFile, {
          items,
          ...(inflight.length > 0 ? { inflight: { items: inflight, trace: this.traceOf(turn!) } } : {}),
          ...(notices.length > 0 ? { notices } : {}),
        })
      }
    } catch (err) {
      this.deps.log.warn('codex queue persist failed', { error: err instanceof Error ? err.message : String(err) })
    }
  }

  private restoreQueue(): void {
    let raw: string
    try {
      raw = readFileSync(this.queueFile, 'utf8')
    } catch {
      return
    }
    let data: Record<string, unknown> = {}
    try {
      data = record(JSON.parse(raw))
    } catch {
      this.deps.log.warn('codex queue file unreadable — dropped')
    }
    for (const it of Array.isArray(data.notices) ? (data.notices as unknown[]) : []) {
      const n = record(it)
      if (typeof n.chatId === 'string' && typeof n.text === 'string') {
        this.startNotices.push({ chatId: n.chatId, text: n.text })
      }
    }
    this.restoreInflight(record(data.inflight))
    this.queue.push(...restoredInputs(data.items))
    if (this.queue.length > 0) this.deps.log.info('codex queue restored', { messages: this.queue.length })
    this.persistQueue()
  }

  /** Вход хода, посреди которого процесс умер: по тем же правилам, что и упавший ход. */
  private restoreInflight(inflight: Record<string, unknown>): void {
    const all = Array.isArray(inflight.items) ? (inflight.items as unknown[]) : []
    // Дописка, которую модель не видела, — обычный новый вход, что бы ни случилось с ходом.
    const unseen = restoredInputs(all.filter(it => record(it).unseen === true))
    const inputs = restoredInputs(all.filter(it => record(it).unseen !== true))
    this.restoreSeen(inputs, inflight)
    this.queue.push(...unseen)
  }

  private restoreSeen(inputs: QueuedInput[], inflight: Record<string, unknown>): void {
    const first = inputs[0]
    if (first === undefined) return
    const trace = parseTrace(inflight.trace) ?? { threadId: '', done: [], open: [] }
    const failures = Math.max(...inputs.map(q => q.attempts ?? 0))
    if (trace.open.length > 0) {
      this.startNotices.push({ chatId: first.chatId, text: uncertainNotice(trace) })
      return
    }
    if (failures >= (this.deps.turnRetryPausesMs ?? TURN_RETRY_PAUSES_MS).length) {
      this.startNotices.push({
        chatId: first.chatId,
        text: gaveUpNotice(failures + 1, trace.done),
      })
      return
    }
    for (const q of inputs) {
      const done = [...(q.resume?.done ?? []), ...trace.done]
      this.queue.push({
        ...q,
        attempts: failures + 1,
        replay: true,
        ...(done.length > 0 ? { resume: { ...trace, done } } : {}),
      })
    }
  }

  /** Отправить найденное при старте; неотправленное остаётся в файле до следующего запуска. */
  private async sendStartNotices(): Promise<void> {
    for (const notice of [...this.startNotices]) {
      if (!(await this.safeDeliver(notice.chatId, notice.text))) continue
      this.startNotices.splice(this.startNotices.indexOf(notice), 1)
      this.persistQueue()
    }
  }

  /** Отметить действия хода в постоянных копиях его входов (файл очереди, файлы задач). */
  private recordActions(turn: ActiveTurn): void {
    this.persistQueue()
    const trace = this.traceOf(turn)
    if (turn.goal) this.goals.recordOpen(trace.open)
    for (const q of turn.inputs) {
      q.handle?.touch?.({ ...trace, done: [...(q.resume?.done ?? []), ...trace.done] }, q.attempts ?? 0)
    }
  }

  /** Учесть действие хода: от этого зависит, можно ли повторить ход после сбоя. */
  private trackAction(turn: ActiveTurn, method: string, item: CodexItem): void {
    const changes = actionsOf(item, method === 'item/completed')
    if (changes.length === 0) return
    for (const c of changes) {
      if (c.label === undefined) turn.actions.delete(c.id)
      else turn.actions.set(c.id, { label: c.label, done: c.done })
    }
    if (!turn.silent) this.recordActions(turn)
  }

  private hookContext(chatId: string): HookContext {
    return { chatId, threadId: this.threadId, cwd: this.deps.workspace, transcriptPath: this.transcriptPath }
  }

  /**
   * Дописать вход в идущий ход. Вход числится за ходом с момента отправки: упадёт ход или
   * процесс, пока ответа нет, — дописка вернётся вместе с остальным входом.
   *
   * @returns false — app-server отказал (ход успел закончиться), вход снова ничей.
   */
  private steer(turn: ActiveTurn, input: QueuedInput): Promise<boolean> {
    turn.inputs.push(input)
    turn.unseen.add(input)
    turn.steering.add(input)
    this.persistQueue()
    const sent = this.sendSteer(turn, input)
    turn.steers.add(sent)
    void sent.finally(() => {
      turn.steers.delete(sent)
      turn.steering.delete(input)
    })
    return sent
  }

  private async sendSteer(turn: ActiveTurn, input: QueuedInput): Promise<boolean> {
    try {
      await this.conn!.request('turn/steer', {
        threadId: this.threadId,
        expectedTurnId: turn.id,
        input: [textInput(input.text)],
      })
      // Пока ответа не было, ход бросили (переход мимо прокси): дописка вернётся в очередь.
      if (!turn.inputs.includes(input)) return false
      if (input.messageId !== undefined) turn.messageIds.push(input.messageId)
      this.markRead(input)
      // Вдогонку пишет только человек: его ответ снимает ожидание, как и обычное сообщение.
      if (input.human) {
        this.awaiting.delete(input.chatId)
        turn.asked = false
      }
      return true
    } catch (err) {
      turn.inputs = turn.inputs.filter(q => q !== input)
      turn.unseen.delete(input)
      // Ход успел закончиться — сообщение начнёт следующий.
      this.deps.log.info('codex steer refused — queued for the next turn', {
        error: err instanceof Error ? err.message : String(err),
      })
      return false
    }
  }

  /** Начать ход из очереди, если нить свободна. */
  private async pump(): Promise<void> {
    if (!this.ready || this.stopping || this.busy) return
    // Цель остановили в паузе между её ходами: закрыть статус больше некому.
    const statusChat = this.goalStatusChat
    if (statusChat !== undefined && !this.goals.running) {
      this.goalStatusChat = undefined
      void this.emitStatus(stopHook(this.hookContext(statusChat)))
    }
    if (this.queue.length === 0 && !this.goals.releasable) return
    if (!this.hookReady()) return
    // Действует лимит использования модели: ходы не стартуем, вход копится в очереди до авто-повтора.
    if (this.now() < this.limitedUntil) return
    // Пауза перед повтором после временного сбоя: сбой общий, новый ход упал бы так же.
    if (this.now() < this.retryUntil) return
    // Режим сменился — сначала переключиться: сообщение уйдёт уже в нужном режиме.
    if (this.desiredMode() !== this.appliedMode) {
      void this.maybeSwitchMode()
      return
    }
    if (this.goals.changing) {
      void this.goals.settled().then(() => this.pump())
      return
    }
    if (this.queue.length === 0) {
      void this.goals.release()
      return
    }
    // Цель активна: наш turn/start влился бы в ход, который начинает сервер.
    if (this.goals.serverActive) {
      void this.goals.hold().then(() => this.pump())
      return
    }
    // Служебный вход ждёт, пока в очереди есть сообщения людей и задачи, и идёт отдельным ходом.
    // Человек — раньше задач: он ждёт ответа в чате.
    const first =
      this.queue.find(q => q.human && q.silent !== true) ??
      this.queue.find(q => q.silent !== true) ??
      this.queue[0]!
    // Вход с обновлением инструментов: app-server перезапускается между ходами (нить та же).
    // Если app-server уже новее подключения — перезапуск не нужен.
    if (first.refreshTools === true) {
      first.refreshTools = false
      if (first.refreshTs === undefined || this.serverStartedAt <= first.refreshTs) {
        await this.refreshTools()
        return
      }
    }
    const silent = first.silent === true
    // В один ход идут все ожидающие сообщения человека из того же чата: он дописал несколько
    // подряд. Задача с доски или webhook — всегда отдельный ход.
    let batch =
      first.human || silent
        ? this.queue.filter(
            q => q.chatId === first.chatId && (q.silent === true) === silent && (silent || q.human),
          )
        : [first]
    // Входы одного упавшего хода повторяются вместе, даже если это задача и дописка человека.
    if (first.group !== undefined) {
      batch = this.queue.filter(q => batch.includes(q) || q.group === first.group)
    }
    // Вход с обновлением инструментов открывает свой ход после перезапуска: батч обрывается перед ним.
    const cut = batch.findIndex((q, i) => i > 0 && q.refreshTools === true)
    if (cut > 0) batch = batch.slice(0, cut)
    for (const q of batch) this.queue.splice(this.queue.indexOf(q), 1)
    const turn = newTurn(first.chatId, batch, silent)
    if (!silent) turn.messageIds.unshift(...(this.replayMessageIds.get(first.chatId) ?? []))
    // Человек ответил: вопрос этого чата закрыт.
    if (!silent && batch.some(q => q.human)) this.awaiting.delete(first.chatId)
    if (!silent) this.replayMessageIds.delete(first.chatId)
    this.active = turn
    this.persistQueue()
    this.openItems.clear()
    this.lastTurnActivity = this.now()
    const input: Array<Record<string, unknown>> = []
    if (this.sessionContext !== '') {
      input.push(textInput(this.sessionContext))
      this.sessionContext = ''
    }
    const memoryNote = silent ? undefined : this.mcpWatch.takeAgentNote()
    if (memoryNote !== undefined) input.push(textInput(`[служебно] ${memoryNote}`))
    const resumed = batch.filter(q => q.resume !== undefined)
    if (resumed.length > 0) {
      const trace = resumed[0]!.resume!
      input.push(textInput(continuationText(trace, this.threadId, resumed.map(q => q.text))))
    }
    for (const q of batch) if (q.resume === undefined) input.push(textInput(q.text))
    if (!silent) void this.emitStatus(promptHook(this.hookContext(turn.chatId)))
    try {
      const res = record(await this.conn!.request('turn/start', { threadId: this.threadId, input }))
      const id = record(res.turn).id
      if (turn.id === '' && typeof id === 'string') turn.id = id
      for (const q of batch) this.markRead(q)
      if (turn.stopped) await this.interrupt()
      else await this.steerWaiting(turn)
    } catch (err) {
      const error = err instanceof Error ? err.message : String(err)
      this.deps.log.error('codex turn/start failed', { error })
      // Соединение закрыто — драйвер выходит, вход остаётся в файле очереди. Id хода уже есть —
      // ход идёт, потерялся только ответ на запрос: повтор запустил бы его второй раз.
      if (this.conn === undefined || this.conn.isClosed || turn.id !== '') return
      if (!(err instanceof RpcError)) {
        // Ответа нет, начался ли ход — неизвестно. Чистый перезапуск снимет его в любом случае,
        // а вход лежит в файле и повторится по общим правилам.
        this.ready = false
        this.exit(null)
        return
      }
      if (this.active === turn) this.active = undefined
      await this.onStartRefused(turn, error)
    }
  }

  /** app-server не принял ход: модель вход не видела, повторить его безопасно. */
  private async onStartRefused(turn: ActiveTurn, error: string): Promise<void> {
    if (turn.silent) {
      // Служебный вход вернёт папка-очередь (с пределом попыток).
      for (const q of turn.inputs) q.handle?.release()
    } else if (turn.stopped) {
      for (const q of turn.inputs) q.handle?.ack()
    } else if (classifyTurnError({ message: error }).kind === 'limit') {
      await this.handleUsageLimit(turn, error)
      return
    } else {
      if (await this.retryTransient(turn, error)) return
      for (const q of turn.inputs) settleFailed(q)
      await this.deliverFrom(turn, gaveUpNotice(failuresOf(turn) + 1, []))
    }
    this.persistQueue()
    await this.closeTurn(turn, '')
    void this.pump()
  }

  /**
   * Служебный ход прерывается, как только в очереди появился обычный вход: человек не должен
   * ждать разбора памяти. Прерванный разбор не повторяется сразу — отметка о нём не сдвинулась,
   * и следующая побудка запустит его снова.
   */
  private async yieldSilentTurn(): Promise<void> {
    const turn = this.active
    if (turn === undefined || !turn.silent || turn.id === '') return
    if (!this.queue.some(q => q.silent !== true)) return
    if (turn.holds === true) return
    turn.cut ??= 'message'
    this.deps.log.info('codex silent turn yields to an inbound message', { turn_id: turn.id })
    try {
      await this.conn?.request('turn/interrupt', { threadId: this.threadId, turnId: turn.id })
    } catch (err) {
      // Ход успел закончиться сам — очередь разберёт pump после turn/completed.
      this.deps.log.info('codex silent turn/interrupt refused', {
        error: err instanceof Error ? err.message : String(err),
      })
    }
  }

  /** Текст хода в его чат; служебный ход молчит, текст остаётся в журнале. */
  private async deliverFrom(turn: ActiveTurn, text: string): Promise<void> {
    if (turn.silent) {
      this.deps.log.info('codex silent turn text kept out of the chat', { turn_id: turn.id, chars: text.length })
      return
    }
    await this.safeDeliver(turn.chatId, text)
  }

  /** Сообщения того же чата, пришедшие пока turn/start был в пути, — вдогонку. */
  private async steerWaiting(turn: ActiveTurn): Promise<void> {
    if (turn.silent) {
      await this.yieldSilentTurn()
      return
    }
    if (turn.steeringQueue) return
    turn.steeringQueue = true
    try {
      while (this.active === turn && turn.id !== '' && !turn.stopped && !turn.finishing) {
        const idx = this.queue.findIndex(q => q.chatId === turn.chatId && q.human && q.silent !== true)
        if (idx < 0) return
        const next = this.queue[idx]!
        // Вход с обновлением инструментов ждёт своего хода, и всё, что за ним, — тоже (порядок).
        if (next.refreshTools === true) return
        // Из очереди — до ожидания: пока ответа нет, её меняют /stop и новые сообщения.
        this.queue.splice(idx, 1)
        if (await this.steer(turn, next)) continue
        if (turn.stopped) next.handle?.ack()
        else this.queue.splice(Math.min(idx, this.queue.length), 0, next)
        this.persistQueue()
        return
      }
    } finally {
      turn.steeringQueue = false
    }
  }

  private onNotification(method: string, params: unknown): void {
    const p = record(params)
    // Событие о сервере новой нити может прийти раньше, чем ответ на thread/start.
    const settling = !this.ready && typeof p.threadId === 'string'
    this.mcpWatch.onNotification(method, params, settling ? String(p.threadId) : this.threadId)
    if (typeof p.threadId === 'string' && p.threadId !== this.threadId) return
    // Признак жизни — только уведомление своей нити: глобальные (лимиты, статус MCP) могут
    // идти и при зависшем ходе.
    if (p.threadId === this.threadId) {
      this.lastTurnActivity = this.now()
      void this.heartbeat(false)
      this.trackItem(method, record(p.item))
    }
    const turn = this.active
    switch (method) {
      case 'serverRequest/resolved': {
        // codex сам снял запрос (предел времени, конец хода): ждать человека по нему незачем.
        // Только этот запрос по id; своё resolved после нашего ответа уже ничего не находит.
        const key = String(p.requestId)
        const c = this.elicitByRequest.get(key)
        if (c !== undefined) {
          this.elicitByRequest.delete(key)
          c.abort()
        }
        return
      }
      case 'thread/goal/updated':
      case 'thread/goal/cleared':
      case 'thread/tokenUsage/updated':
        this.goals.onNotification(method, p, turn?.silent === false ? turn.chatId : '', turn?.goal === true)
        return
      case 'turn/started': {
        const id = record(p.turn).id
        if (typeof id === 'string' && id !== '' && !this.stopping) {
          if (turn === undefined) {
            this.adoptServerTurn(id)
            return
          }
          if (turn.finishing && turn.id !== id) {
            this.pendingServerTurn = id
            return
          }
        }
        if (turn !== undefined && turn.id === '' && typeof id === 'string') {
          turn.id = id
          if (turn.stopped) void this.interrupt()
          else void this.steerWaiting(turn)
        }
        return
      }
      case 'item/started':
      case 'item/completed': {
        const item = record(p.item) as CodexItem
        if (typeof item.type !== 'string') return
        if (method === 'item/started' && item.type === 'contextCompaction') {
          void this.safeMemory('precompact', { hook_event_name: 'PreCompact', trigger: 'auto' })
          return
        }
        if (method === 'item/completed' && item.type === 'contextCompaction') {
          // Нить со сводкой, скорее всего, сейчас закроется; останется — вернём в changeThread.
          if (turn?.service !== undefined) this.missedCompaction = true
          else this.queueDiaryRestore()
          return
        }
        if (turn === undefined) return
        if (item.type === 'userMessage') markSeen(turn, item)
        this.trackAction(turn, method, item)
        if (isAsyncAgentMessage(item)) {
          if (method === 'item/completed') this.onAsyncAgentMessage(turn, item)
          return
        }
        if (method === 'item/completed') {
          const reply = replyTextOf(item)
          if (reply !== undefined && item.status !== 'failed') turn.replies.add(normalizeForDedup(reply.text))
          if (item.type === 'agentMessage' && typeof item.text === 'string' && item.text.trim() !== '') {
            turn.lastAgentText = item.text
          }
        }
        const phase = method === 'item/started' ? 'PreToolUse' : 'PostToolUse'
        const payload = toolHook(phase, item, this.hookContext(turn.chatId))
        if (payload !== undefined && !turn.silent) void this.emitStatus(payload)
        return
      }
      case 'turn/plan/updated': {
        if (turn === undefined || turn.silent || !Array.isArray(p.plan)) return
        const plan = (p.plan as unknown[]).map(s => {
          const step = record(s)
          return { step: String(step.step ?? ''), status: String(step.status ?? 'pending') } as PlanStep
        })
        void this.emitStatus(planHook(plan, String(p.turnId ?? turn.id), this.hookContext(turn.chatId)))
        return
      }
      case 'turn/completed':
        void this.finishTurn(record(p.turn))
        return
      default:
        return
    }
  }

  /**
   * Асинхронное сообщение агента посреди хода. Вопрос (questions) уходит обычным текстом в чат
   * хода (без кнопок); ответ оператора придёт обычным сообщением и начнёт/продолжит ход. Без
   * вопросов — просто текст в чат. Текст и заголовки вопросов запоминаются как уже
   * отправленные: финальное сообщение с тем же текстом не уйдёт второй раз.
   */
  private onAsyncAgentMessage(turn: ActiveTurn, item: CodexItem): void {
    if (this.asyncSeen.has(item.id)) return
    this.asyncSeen.add(item.id)
    if (this.asyncSeen.size > ASYNC_SEEN_LIMIT) {
      const oldest = this.asyncSeen.values().next().value
      if (oldest !== undefined) this.asyncSeen.delete(oldest)
    }
    const text = typeof item.text === 'string' ? item.text : ''
    const questions = asyncQuestionsOf(item)
    if (text.trim() !== '') turn.replies.add(normalizeForDedup(text))
    for (const q of questions) turn.replies.add(normalizeForDedup(q.title))
    // Вопрос — обычным текстом (заголовок + варианты списком), без кнопок: ответ оператора
    // придёт обычным сообщением и начнёт/продолжит ход. Без вопросов — просто текст сообщения.
    const out = questions.length > 0 ? questionsToText(text, questions) : text
    if (questions.length > 0) turn.asked = true
    if (out.trim() !== '') {
      turn.replies.add(normalizeForDedup(out))
      // Человек это уже прочитал: повтор хода прислал бы то же сообщение второй раз.
      turn.actions.set(item.id, { label: 'сообщение человеку', done: true })
      if (!turn.silent) this.recordActions(turn)
      void this.deliverFrom(turn, out)
    }
  }


  /** Учёт незавершённых элементов хода (любого типа: список типов у Codex растёт). */
  private trackItem(method: string, item: Record<string, unknown>): void {
    if (typeof item.id !== 'string' || item.id === '') return
    if (method === 'item/started') this.openItems.set(item.id, typeof item.type === 'string' ? item.type : '?')
    else if (method === 'item/completed') this.openItems.delete(item.id)
  }

  /**
   * Принять ход, который начал app-server: продолжение цели или, например, итог субагента. Чат —
   * тот, где поставлена цель; иначе последний чат человека. Чат неизвестен — ход тихий.
   */
  private adoptServerTurn(id: string): void {
    const goal = this.goals.serverActive
    const chatId = this.goals.chatForServerTurn()
    const turn = newTurn(chatId, [], chatId === '')
    turn.id = id
    turn.goal = goal
    turn.byServer = true
    this.active = turn
    this.openItems.clear()
    this.lastTurnActivity = this.now()
    this.deps.log.info('codex turn started by the server', { turn_id: id, goal })
    if (this.goals.justStopped()) {
      turn.stopped = true
      void this.interrupt()
      return
    }
    if (turn.silent || this.goalStatusChat === chatId) return
    if (goal) this.goalStatusChat = chatId
    void this.emitStatus(promptHook(this.hookContext(chatId)))
  }

  private async finishTurn(turnData: Record<string, unknown>): Promise<void> {
    const turn = this.active
    if (turn === undefined) return
    const id = typeof turnData.id === 'string' ? turnData.id : ''
    // Ход, который ждал разбора предыдущего, успел закончиться: принимать уже нечего.
    if (id !== '' && id === this.pendingServerTurn) this.pendingServerTurn = undefined
    if (turn.id !== '' && id !== '' && id !== turn.id) return
    // Остановка драйвера оборвала ход: его вход лежит в файле и продолжится после запуска.
    if (this.stopping && turnData.status === 'interrupted' && !turn.stopped) return
    if (turn.finishing) return
    turn.finishing = true
    // Судьба дописок в пути должна решиться до разбора: принята — она часть хода, отказ —
    // вернётся в очередь. Иначе сообщение попало бы и туда, и туда или пропало.
    while (turn.steers.size > 0) await Promise.allSettled(turn.steers)
    if (this.active !== turn) return
    this.cancelPendingAsk()
    this.cancelElicitations()
    this.active = undefined
    this.openItems.clear()
    const status = String(turnData.status ?? '')
    if (this.pendingServerTurn !== undefined) {
      const next = this.pendingServerTurn
      this.pendingServerTurn = undefined
      this.adoptServerTurn(next)
    }
    if (turn.service !== undefined) {
      const items = Array.isArray(turnData.items) ? (turnData.items as unknown[]) : []
      this.settleService(turn, status, lastAgentMessage(items) || turn.lastAgentText)
      return
    }

    // Ход прерван ради перехода напрямую или упал, пока прокси уже признан мёртвым: не ответ и
    // не ошибка для пользователя — вход повторится напрямую после смены app-server.
    const proxyDead = this.desiredMode() === 'direct' && this.appliedMode !== 'direct'
    const interrupted = this.interrupting === turn && status === 'interrupted'
    if (!turn.stopped && (interrupted || (proxyDead && status === 'failed'))) {
      if (await this.requeueOrAsk(turn)) this.goals.onTransientFailure(false)
      void this.pump()
      return
    }

    // Лимит использования модели: ход не выполнен, но вход не теряем — уведомляем клиента и
    // повторяем автоматически после снятия лимита. Вход не подтверждаем (нужен для повтора).
    // Служебный ход паузу не включает: иначе следующее сообщение человека легло бы в очередь
    // молча. Лимит обнаружит и объявит первый обычный ход, а разбор повторит новая побудка.
    const message = String(record(turnData.error).message ?? 'неизвестная ошибка')
    if (!turn.silent && !turn.stopped && status === 'failed') {
      const failure = classifyTurnError(turnData.error)
      if (failure.kind === 'limit') {
        const open = await this.handleUsageLimit(turn, message)
        // У хода сервера входа нет, повтора не будет: закрыть его для человека и дневника.
        if (open && turn.byServer === true && turn.inputs.length === 0) {
          await this.closeTurn(turn, turn.lastAgentText)
        }
        return
      }
      if (failure.kind === 'transient' && (await this.retryTransient(turn, message, failure.retryAfterMs))) return
    }

    const items = Array.isArray(turnData.items) ? (turnData.items as unknown[]) : []
    const finalText = lastAgentMessage(items) || turn.lastAgentText
    // Ход закончился — файлы его задач удаляются; упавшая задача откладывается в failed/.
    const failed = status === 'failed' && !turn.stopped && !turn.silent
    for (const q of turn.inputs) {
      if (failed) settleFailed(q)
      else q.handle?.ack()
    }
    this.persistQueue()
    // Ход дошёл до конца не по лимиту — эпизод лимита (если был) закрыт: следующий снова уведомит.
    if (status !== 'failed') this.limitNotified = false
    if (status === 'failed') {
      this.deps.log.error('codex turn failed', { turn_id: id, error: message })
      if (!turn.stopped) {
        const trace = this.traceOf(turn)
        const { done } = trace
        const attempts = failuresOf(turn) + 1
        const text =
          turn.goal && turn.inputs.length === 0
            ? goalFailureNotice(message, this.goals.transientFailures + 1, trace)
            : attempts > 1 || done.length > 0
            ? gaveUpNotice(attempts, done)
            : `⚠️ Ход агента завершился ошибкой: ${message}`
        await this.deliverFrom(turn, withGoalLine(text, this.goals.onTurnGivenUp(turn.goal === true)))
      }
    } else {
      // Обрывок прерванного хода — не ответ: человек сам остановил работу или уже предупреждён.
      if (status === 'interrupted') {
        this.deps.log.info('codex interrupted turn text dropped', { turn_id: id, chars: finalText.length })
      }
      const text = this.goals.turnFinished({
        goalTurn: turn.goal === true,
        hasInput: turn.inputs.length > 0,
        status,
        finalText,
        alreadySent: turn.replies.has(normalizeForDedup(finalText)),
      })
      if (text !== '') await this.deliverFrom(turn, text)
    }
    await this.closeTurn(turn, finalText)
    // Вопрос без ответа держит нить: сменить её сейчас — значит забыть, о чём спросили.
    if (!turn.silent && status !== 'failed' && !turn.stopped) {
      // Промежуточный ход цели человеку не показан: вопрос в его тексте никто не ждёт.
      const unseenStep = turn.goal === true && turn.inputs.length === 0 && this.goals.running
      if (turn.asked === true || (!unseenStep && awaitsAnswer(finalText))) this.awaiting.add(turn.chatId)
    }
    this.turnsSinceThreadStart++
    this.saveThread()
    if (!(await this.maybeChangeThread())) void this.pump()
  }

  /** Закрыть ход для человека и памяти: реакции, статус, одна запись в дневник. */
  private async closeTurn(turn: ActiveTurn, finalText: string): Promise<void> {
    for (const messageId of turn.messageIds) this.markDone(turn.chatId, messageId)
    // Статус цели один на все её ходы подряд: он закрывается, когда следующего хода не будет.
    const goalGoesOn =
      turn.goal && turn.inputs.length === 0 && this.goals.serverActive && this.goals.running
    if (!goalGoesOn) {
      if (this.goalStatusChat === turn.chatId) this.goalStatusChat = undefined
      if (!turn.silent) await this.emitStatus(stopHook(this.hookContext(turn.chatId)))
    }
    void this.safeMemory('stop', {
      hook_event_name: 'Stop',
      session_id: this.threadId,
      transcript_path: this.transcriptPath,
      cwd: this.deps.workspace,
      last_assistant_message: finalText,
      last_user_message:
        turn.inputs.length > 0
          ? turn.inputs.map(q => diaryText(q.text)).join('\n')
          : this.goals.diaryPrompt(turn.goal === true),
    })
  }

  private threadBudget(): ThreadBudget {
    return {
      turns: this.turnsSinceThreadStart,
      bytes: this.rolloutBytes(),
      turnsBudget: this.deps.rotateEveryTurns ?? CONTEXT_ROTATE_TURNS_DEFAULT,
      bytesBudget: this.deps.rotateAtBytes ?? CONTEXT_ROTATE_BYTES_DEFAULT,
    }
  }

  /** Размер журнала текущей нити в байтах; 0 — путь не журнал, файла нет или не прочитать. */
  private rolloutBytes(): number {
    if (this.transcriptPath === '' || this.transcriptPath === this.deps.stateFile) return 0
    try {
      return statSync(this.transcriptPath).size
    } catch {
      return 0
    }
  }

  /**
   * Запрос MCP elicitation от сервера: показать человеку и вернуть его ответ. Без активного
   * хода, в чужой нити, в тихом или фоновом ходе — decline без сообщения человеку.
   */
  private async onElicitation(p: Record<string, unknown>, requestId: number | string): Promise<unknown> {
    const isForm = p.mode === 'form' || p.mode === 'openai/form' || p.mode === 'openaiForm'
    const emptyForm = isForm && Object.keys(record(record(p.requestedSchema).properties)).length === 0
    // Собственное разрешение codex на вызов инструмента: при never он его не спрашивал вовсе.
    if (emptyForm && record(p._meta).codex_approval_kind === MCP_TOOL_APPROVAL) return ELICITATION_ACCEPTED
    const elicit = this.deps.effects.elicit
    const turn = this.active
    if (
      elicit === undefined ||
      turn === undefined ||
      turn.silent ||
      !turn.inputs.some(q => q.human) ||
      p.threadId !== this.threadId
    ) {
      // Спросить некого. Подтверждение без полей codex принимал сам — так и остаётся.
      if (emptyForm && this.elicitationMode !== 'strict') return ELICITATION_ACCEPTED
      this.deps.log.info('codex elicitation declined without asking', {
        server: String(p.serverName ?? ''),
        mode: String(p.mode ?? ''),
        active: turn !== undefined,
        silent: turn?.silent === true,
        background: turn !== undefined && !turn.inputs.some(q => q.human),
        own_thread: p.threadId === this.threadId,
      })
      return ELICITATION_DECLINED
    }
    const server = typeof p.serverName === 'string' ? p.serverName : ''
    const message = typeof p.message === 'string' ? p.message : ''
    const meta = record(p._meta)
    const details = meta.tool_params ?? meta.toolParams
    let req: ElicitationRequest
    switch (p.mode) {
      case 'form':
      case 'openai/form':
      case 'openaiForm':
        req = { server, mode: 'form', message, schema: p.requestedSchema, details }
        break
      case 'url':
        if (typeof p.url !== 'string') return ELICITATION_DECLINED
        req = {
          server,
          mode: 'url',
          message,
          url: p.url,
          ...(typeof p.elicitationId === 'string' ? { elicitationId: p.elicitationId } : {}),
        }
        break
      default:
        // openai/userVerification и неизвестные режимы человеку не показываются.
        return ELICITATION_DECLINED
    }
    const chatId = turn.chatId
    const controller = new AbortController()
    this.elicitAborts.add(controller)
    const requestKey = String(requestId)
    this.elicitByRequest.set(requestKey, controller)
    const epoch = this.humanEpoch
    this.waitingOnUser += 1
    this.lastTurnActivity = this.now()
    try {
      const res = await this.withHumanLock<ElicitationResult>(
        chatId,
        epoch,
        { action: 'decline', content: null },
        () => elicit(req, chatId, controller.signal),
      )
      return {
        action: res.action,
        content: res.action === 'accept' ? res.content : null,
        _meta: null,
      }
    } catch (err) {
      this.deps.log.warn('codex elicitation relay failed — declined', {
        error: err instanceof Error ? err.message : String(err),
      })
      return ELICITATION_DECLINED
    } finally {
      this.elicitAborts.delete(controller)
      if (this.elicitByRequest.get(requestKey) === controller) this.elicitByRequest.delete(requestKey)
      this.waitingOnUser -= 1
      this.lastTurnActivity = this.now()
    }
  }

  private async onServerRequest(method: string, params: unknown, id: number | string): Promise<unknown> {
    const p = record(params)
    switch (method) {
      case 'item/commandExecution/requestApproval':
      case 'item/fileChange/requestApproval':
        this.deps.log.warn('codex approval request declined (approval_policy=never expected)', { method })
        return { decision: 'decline' }
      case 'execCommandApproval':
      case 'applyPatchApproval':
        this.deps.log.warn('codex legacy approval request declined', { method })
        return { decision: 'denied' }
      case 'mcpServer/elicitation/request':
        return this.onElicitation(p, id)
      case 'item/tool/requestUserInput': {
        const chatId = this.active?.chatId ?? ''
        const questions = Array.isArray(p.questions) ? (p.questions as UserInputQuestion[]) : []
        if (chatId === '' || questions.length === 0 || this.active?.silent === true) return { answers: {} }
        // Вопрос — обычным текстом, без кнопок; ответ оператора вернётся следующим сообщением.
        // Одно ожидание человека на чат за раз: запрос elicitation не перехватит этот ответ.
        const epoch = this.humanEpoch
        this.waitingOnUser += 1
        this.lastTurnActivity = this.now()
        try {
          return await this.withHumanLock<unknown>(chatId, epoch, { answers: {} }, async () => {
            await this.safeDeliver(
              chatId,
              questionsToText('', questions.map(q => ({ title: q.question, options: q.options?.map(o => o.label) ?? null }))),
            )
            this.cancelPendingAsk()
            const answer = await new Promise<string | null>(resolve => {
              this.pendingAsk = { chatId, resolve }
            })
            if (answer === null || answer.trim() === '') return { answers: {} }
            return { answers: { [questions[0]!.id]: { answers: [answer] } } }
          })
        } finally {
          this.waitingOnUser -= 1
          this.lastTurnActivity = this.now()
        }
      }
      default:
        throw new RpcError(method, RPC_METHOD_NOT_FOUND, `unsupported: ${method}`, null)
    }
  }

  private markRead(input: QueuedInput): void {
    if (input.messageId === undefined) return
    void this.deps.effects.markRead(input.chatId, input.messageId).catch((err: unknown) => {
      this.deps.log.debug('codex read reaction failed (ignored)', {
        error: err instanceof Error ? err.message : String(err),
      })
    })
  }

  private markDone(chatId: string, messageId: number): void {
    void this.deps.effects.markDone(chatId, messageId).catch((err: unknown) => {
      this.deps.log.debug('codex done reaction failed (ignored)', {
        error: err instanceof Error ? err.message : String(err),
      })
    })
  }

  private async emitStatus(payload: Record<string, unknown>): Promise<void> {
    try {
      await this.deps.effects.status(payload)
    } catch (err) {
      this.deps.log.warn('codex status event failed (ignored)', {
        error: err instanceof Error ? err.message : String(err),
      })
    }
  }

  /** @returns false — отправить не удалось (ошибка в журнале). */
  private async safeDeliver(chatId: string, text: string): Promise<boolean> {
    try {
      await this.deps.effects.deliverFinal(chatId, text)
      return true
    } catch (err) {
      this.deps.log.error('codex final message delivery failed', {
        chat_id: chatId,
        error: err instanceof Error ? err.message : String(err),
      })
      return false
    }
  }

  private async safeMemory(hook: MemoryHook, payload: Record<string, unknown>): Promise<string> {
    try {
      return await this.deps.effects.memory(hook, {
        session_id: this.threadId,
        transcript_path: this.transcriptPath,
        cwd: this.deps.workspace,
        ...payload,
      })
    } catch (err) {
      this.deps.log.warn('codex memory hook failed (ignored)', {
        hook,
        error: err instanceof Error ? err.message : String(err),
      })
      return ''
    }
  }

  private async heartbeat(force: boolean): Promise<void> {
    const t = this.now()
    if (!force && t - this.lastHeartbeat < HEARTBEAT_MIN_INTERVAL_MS) return
    this.lastHeartbeat = t
    await this.safeMemory('heartbeat', { hook_event_name: 'Heartbeat' })
  }
}

function newTurn(chatId: string, inputs: readonly QueuedInput[], silent: boolean): ActiveTurn {
  return {
    id: '',
    chatId,
    replies: new Set(),
    inputs: [...inputs],
    lastAgentText: '',
    messageIds: inputs.flatMap(q => (q.messageId !== undefined ? [q.messageId] : [])),
    silent,
    actions: new Map(),
    cutOff: new Set(),
    steers: new Set(),
    steering: new Set(),
    steeringQueue: false,
    finishing: false,
    unseen: new Set(),
    stopped: false,
    abandoned: false,
  }
}

/** Сколько раз вход хода уже падал на временном сбое. */
function failuresOf(turn: ActiveTurn): number {
  return Math.max(0, ...turn.inputs.map(q => q.attempts ?? 0))
}

/** Дописать к сообщению строку о цели, если она есть. */
function withGoalLine(text: string, line: string): string {
  return line === '' ? text : `${text}\n\n${line}`
}

/** Вход ждёт повтора, а не первого хода. */
function isRetry(q: QueuedInput): boolean {
  return q.replay === true || q.attempts !== undefined || q.resume !== undefined
}

/** Закрыть вход, который повторять нельзя: файл задачи откладывается, а не пропадает. */
function settleFailed(q: QueuedInput): void {
  if (q.handle?.fail !== undefined) q.handle.fail()
  else q.handle?.ack()
}

/** Модель получила дописку: app-server записал её в историю нити элементом userMessage. */
function markSeen(turn: ActiveTurn, item: CodexItem): void {
  const parts = Array.isArray(item.content) ? (item.content as unknown[]) : []
  const texts = new Set(parts.map(c => record(c).text))
  for (const q of turn.unseen) if (texts.has(q.text)) turn.unseen.delete(q)
}

function persisted(q: QueuedInput): PersistedInput {
  return {
    text: q.text,
    chatId: q.chatId,
    human: q.human,
    ...(q.messageId !== undefined ? { messageId: q.messageId } : {}),
    ...(q.attempts !== undefined ? { attempts: q.attempts } : {}),
    ...(q.resume !== undefined ? { resume: q.resume } : {}),
    ...(q.replay === true ? { replay: true } : {}),
  }
}

/** Прочитать записанный TurnTrace; чужой формат — undefined. */
export function parseTrace(value: unknown): TurnTrace | undefined {
  const r = record(value)
  if (typeof r.threadId !== 'string' || !Array.isArray(r.done) || !Array.isArray(r.open)) return undefined
  return { threadId: r.threadId, done: r.done.map(String), open: r.open.map(String) }
}

function restoredInputs(items: unknown): QueuedInput[] {
  const out: QueuedInput[] = []
  for (const it of Array.isArray(items) ? (items as unknown[]) : []) {
    const r = record(it)
    if (typeof r.text !== 'string' || typeof r.chatId !== 'string' || r.chatId === '') continue
    const resume = parseTrace(r.resume)
    out.push({
      text: r.text,
      chatId: r.chatId,
      messageId: typeof r.messageId === 'number' ? r.messageId : undefined,
      // Старый файл без поля — вход от Telegram.
      human: r.human !== false,
      ...(typeof r.attempts === 'number' ? { attempts: r.attempts } : {}),
      ...(resume !== undefined ? { resume } : {}),
      ...(r.replay === true ? { replay: true } : {}),
    })
  }
  return out
}

/** Записать JSON атомарно (временный файл + rename), права 0600. */
function writeJsonAtomic(path: string, data: unknown): void {
  mkdirSync(dirname(path), { recursive: true })
  const tmp = `${path}.tmp`
  writeFileSync(tmp, `${JSON.stringify(data)}\n`, { mode: 0o600 })
  renameSync(tmp, path)
}
