// Лимит подписки: сообщить клиенту, пометить прерванные сообщения, после сброса добиться
// ответа на них. Изменения состояния (load → save) идут без await между ними, поэтому
// одновременные хуки и такт таймера не затирают записи друг друга.

import type { TelegramApi } from '../channel/tools.js'
import type { ChannelEvent } from '../channel/notify.js'
import type { Logger } from '../log.js'
import type { LimitHookRequest } from '../schemas.js'
import {
  findInterruptedTurn,
  hasMessage,
  readJournalTail,
  type InterruptedTurn,
  type JournalRecord,
} from './journal.js'
import {
  isLimitText,
  limitKind,
  limitNotice,
  parseResetTime,
  REDELIVERY_NOTE,
  resolveTimeZone,
  resumeContext,
} from './message.js'
import { deadlineOf, loadState, saveState, type LimitEntry, type LimitState } from './state.js'

const INTERRUPTED_REACTION = '😴'
const DONE_REACTION = '👌'
// Хук приходит раньше записи об ошибке в журнале: ждём её до двух секунд.
const JOURNAL_RETRY_MS = 250
const JOURNAL_RETRIES = 8
// Даём сессии самой продолжить после сброса, прежде чем выдавать сообщения заново.
const REDELIVERY_DELAY_MS = 3 * 60 * 1000
// Сколько после сброса помнить сообщение, на которое так и не было успешного хода.
const ENTRY_TTL_MS = 24 * 60 * 60 * 1000

export interface LimitHookResponse {
  status: 'ok' | 'ignored'
  context?: string
}

export interface LimitManagerDeps {
  /** Папка состояния плагина. */
  stateRoot: string
  telegramApi: Pick<TelegramApi, 'sendMessage' | 'setMessageReaction'>
  statusManager: { complete(chatId: string): Promise<void> }
  /** Выдать сообщение сессии; `false` — не вышло. */
  deliver: (event: ChannelEvent) => Promise<boolean>
  isChatAllowed: (chatId: string) => boolean
  log: Logger
  /** `TELEGRAM_LIMIT_TZ`. */
  timeZone?: string | undefined
  now?: () => number
  sleep?: (ms: number) => Promise<void>
}

export interface LimitManager {
  handleHook(request: LimitHookRequest): Promise<LimitHookResponse>
  /** Один такт: повторная выдача и уборка файла. Не бросает. */
  tick(): Promise<void>
  /** Запускает такты; возвращает функцию остановки. */
  start(intervalMs: number): () => void
}

function sameMessage(a: LimitEntry, b: { chatId: string; messageId: string }): boolean {
  return a.chatId === b.chatId && a.messageId === b.messageId
}

/** Снимает «продолжается» с записей сессии; `true` — было что снимать. */
function releaseSession(state: LimitState, sessionId: string): boolean {
  const held = state.entries.filter((e) => e.sessionId === sessionId && e.resuming)
  for (const entry of held) entry.resuming = false
  return held.length > 0
}

/** Создаёт менеджер лимита. Отметки «продолжается» от прошлого процесса сбрасываются. */
export function createLimitManager(deps: LimitManagerDeps): LimitManager {
  const { stateRoot, telegramApi, log } = deps
  const now = deps.now ?? Date.now
  const sleep = deps.sleep ?? ((ms: number) => new Promise<void>((r) => setTimeout(r, ms)))
  const timeZone = resolveTimeZone(deps.timeZone)
  let ticking = false

  const save = (state: LimitState): void => saveState(stateRoot, state, now())

  const failed = (what: string, err: unknown): void => {
    log.warn(`limits: ${what} failed`, { error: err instanceof Error ? err.message : String(err) })
  }

  const attempt = async (what: string, action: () => Promise<unknown>): Promise<boolean> => {
    try {
      await action()
      return true
    } catch (err) {
      failed(what, err)
      return false
    }
  }

  const react = async (chatId: string, messageId: string, emoji: string): Promise<void> => {
    await attempt('reaction', () =>
      telegramApi.setMessageReaction(chatId, Number(messageId), emoji))
  }

  const journal = async (path: string): Promise<JournalRecord[]> => {
    try {
      return await readJournalTail(path)
    } catch (err) {
      failed('journal read', err)
      return []
    }
  }

  const readTurn = async (request: LimitHookRequest): Promise<InterruptedTurn> => {
    const text = request.last_assistant_message ?? ''
    for (let attemptNo = 0; ; attemptNo += 1) {
      const records = await journal(request.transcript_path)
      const turn = findInterruptedTurn(records, text, request.prompt_id)
      if (turn.error !== null || attemptNo >= JOURNAL_RETRIES) return turn
      await sleep(JOURNAL_RETRY_MS)
    }
  }

  const onFailure = async (request: LimitHookRequest): Promise<LimitHookResponse> => {
    if (request.error !== undefined && request.error !== 'rate_limit') {
      // Продолжение после лимита упало на другом сбое: записи снова ждут выдачи.
      const state = loadState(stateRoot)
      if (state !== null && releaseSession(state, request.session_id)) save(state)
      return { status: 'ignored' }
    }
    const text = request.last_assistant_message ?? ''
    const { error, messages } = await readTurn(request)
    const subscription = error?.apiError === 'usage_limit_reached'
      || error?.status === 'rejected'
      || isLimitText(text)
    if (!subscription) return { status: 'ignored' }

    const at = now()
    const resetsAt = error?.resetsAt ?? parseResetTime(text, at)
    const kind = limitKind(error?.rateLimitType, text)
    const previous = loadState(stateRoot)
    const active = previous !== null && at < deadlineOf(previous)
    const state: LimitState = previous ?? {
      version: 1, resetsAt, limitedAt: at, kind, notified: [], entries: [],
    }
    // Другой лимит с более поздним сбросом (после пятичасового — недельный): клиенту
    // названо уже неверное время, поэтому о нём сообщаем снова.
    const replaced = active && resetsAt !== null && kind !== state.kind
      && resetsAt > deadlineOf(state)
    if (!active || replaced) {
      state.notified = []
      state.limitedAt = at
    }
    if (!active || resetsAt !== null) {
      state.resetsAt = resetsAt
      state.kind = kind
    }

    releaseSession(state, request.session_id)
    const allowed = messages.filter((m) => deps.isChatAllowed(m.chatId))
    for (const message of allowed) {
      const known = state.entries.find((e) => sameMessage(e, message))
      if (known === undefined) {
        state.entries.push({
          ...message, sessionId: request.session_id, resuming: false, redelivered: false,
        })
      } else {
        // Повторно выданное снова упёрлось в лимит: ждёт заново, исходный текст сохраняем.
        Object.assign(known, {
          sessionId: request.session_id, resuming: false, redelivered: false,
        })
      }
    }
    const chats = [...new Set(allowed.map((m) => m.chatId))]
    const unnotified = chats.filter((chatId) => !state.notified.includes(chatId))
    state.notified.push(...unnotified)
    save(state)

    for (const chatId of chats) {
      await attempt('status close', () => deps.statusManager.complete(chatId))
    }
    for (const message of allowed) {
      await react(message.chatId, message.messageId, INTERRUPTED_REACTION)
    }
    const notice = limitNotice(state.kind, state.resetsAt, at, timeZone)
    for (const chatId of unnotified) {
      if (await attempt('notice', () => telegramApi.sendMessage(chatId, notice, {}))) continue
      const current = loadState(stateRoot)
      if (current === null) continue
      current.notified = current.notified.filter((id) => id !== chatId)
      save(current)
    }
    return { status: 'ok' }
  }

  const onStop = async (request: LimitHookRequest): Promise<LimitHookResponse> => {
    const before = loadState(stateRoot)
    if (before === null) return { status: 'ok' }
    // После перезапуска сессия новая: повторно выданное узнаём по её журналу.
    const foreign = before.entries.filter(
      (e) => e.redelivered && e.sessionId !== request.session_id)
    const records = foreign.length > 0 ? await journal(request.transcript_path) : []
    const adopted = foreign.filter((e) => hasMessage(records, e.chatId, e.messageId))

    const state = loadState(stateRoot)
    if (state === null) return { status: 'ok' }
    const done = state.entries.filter(
      (e) => e.sessionId === request.session_id || adopted.some((a) => sameMessage(e, a)))
    state.entries = state.entries.filter((e) => !done.includes(e))
    save(state)
    for (const entry of done) await react(entry.chatId, entry.messageId, DONE_REACTION)
    return { status: 'ok' }
  }

  const onPrompt = (request: LimitHookRequest): LimitHookResponse => {
    const state = loadState(stateRoot)
    // Срок сброса не проверяем: лимит могли снять раньше (докупили), и тогда ответить на
    // прерванное должен уже этот ход. Не сняли — StopFailure вернёт записи в ожидание.
    if (state === null) return { status: 'ok' }
    const waiting = state.entries.filter(
      (e) => e.sessionId === request.session_id && !e.resuming && !e.redelivered)
    if (waiting.length === 0) return { status: 'ok' }
    for (const entry of waiting) entry.resuming = true
    save(state)
    return { status: 'ok', context: resumeContext(waiting) }
  }

  const setRedelivered = (entry: LimitEntry, value: boolean): void => {
    const state = loadState(stateRoot)
    const current = state?.entries.find((e) => sameMessage(e, entry))
    if (state === null || current === undefined) return
    current.redelivered = value
    save(state)
  }

  const redeliver = async (): Promise<void> => {
    const state = loadState(stateRoot)
    if (state === null) return
    if (now() >= deadlineOf(state) + ENTRY_TTL_MS) {
      // Успешного хода так и не было: файл не должен жить вечно.
      log.warn('limits: entries expired without an answer', { count: state.entries.length })
      save({ ...state, entries: [] })
      return
    }
    const delay = state.resetsAt === null ? 0 : REDELIVERY_DELAY_MS
    if (now() < deadlineOf(state) + delay) return
    if (state.entries.length === 0) {
      save(state)
      return
    }
    for (const entry of state.entries) {
      // Перечитываем: пока шла прошлая выдача, хук мог изменить или снять запись.
      const current = loadState(stateRoot)?.entries.find((e) => sameMessage(e, entry))
      if (current === undefined || current.resuming || current.redelivered) continue
      // Отметка на диске раньше выдачи: сбой посередине не приведёт ко второй выдаче.
      setRedelivered(current, true)
      const delivered = await deps.deliver({
        content: `${REDELIVERY_NOTE}\n${current.content}`,
        meta: current.meta,
      })
      if (!delivered) setRedelivered(current, false)
    }
  }

  const tick = async (): Promise<void> => {
    if (ticking) return
    ticking = true
    try {
      await redeliver()
    } catch (err) {
      failed('tick', err)
    } finally {
      ticking = false
    }
  }

  const restored = loadState(stateRoot)
  if (restored !== null && restored.entries.some((e) => e.resuming)) {
    for (const entry of restored.entries) entry.resuming = false
    try {
      save(restored)
    } catch (err) {
      failed('state reset', err)
    }
  }

  return {
    handleHook: async (request) => {
      if (request.event === 'StopFailure') return onFailure(request)
      if (request.event === 'Stop') return onStop(request)
      return onPrompt(request)
    },
    tick,
    start(intervalMs) {
      const timer = setInterval(() => void tick(), intervalMs)
      timer.unref?.()
      return () => clearInterval(timer)
    },
  }
}
