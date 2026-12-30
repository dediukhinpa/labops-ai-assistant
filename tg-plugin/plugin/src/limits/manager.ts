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
  redeliveryNote,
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
// Попытка упала не на лимите (сбой сервера, вход): пауза растёт от пяти минут до часа.
const RETRY_MIN_MS = 5 * 60 * 1000
const RETRY_MAX_MS = 60 * 60 * 1000
// Ход кончился без ответа. Обычно его тут же продолжает reply_guard, ждём этого. Столько же
// выданное сообщение задерживает следующее в том же чате.
const SILENT_STOP_MS = 10 * 60 * 1000
// Названный срок сброса уже прошёл, а отказ всё ещё идёт: проверяем снова через столько.
const STALE_RESET_MS = 10 * 60 * 1000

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
  /** Ответ агента ушёл в чат. Не бросает. */
  noteReply(chatId: string): Promise<void>
  /** Один такт: повторная выдача и уборка файла. Не бросает. */
  tick(): Promise<void>
  /** Запускает такты; возвращает функцию остановки. */
  start(intervalMs: number): () => void
}

function sameMessage(a: LimitEntry, b: { chatId: string; messageId: string }): boolean {
  return a.chatId === b.chatId && a.messageId === b.messageId
}

function isWaiting(entry: LimitEntry): boolean {
  return !entry.resuming && !entry.redelivered
}

/** Возвращает запись в ожидание: следующая попытка не раньше `notBefore`. */
function release(entry: LimitEntry, notBefore: number): void {
  Object.assign(entry, {
    resuming: false,
    redelivered: false,
    replied: false,
    stoppedSilent: false,
    notBefore,
  })
}

/** Над этой записью работал завершившийся ход сессии? */
function inTurnOf(entry: LimitEntry, sessionId: string, records: JournalRecord[]): boolean {
  // После перезапуска сессия новая: выданное заново узнаём по её журналу.
  return entry.redelivered
    ? hasMessage(records, entry.chatId, entry.messageId, entry.redeliveredAt)
    : entry.resuming && entry.sessionId === sessionId
}

function retryPause(attempts: number): number {
  return Math.min(RETRY_MIN_MS * 2 ** Math.max(attempts - 1, 0), RETRY_MAX_MS)
}

/** Создаёт менеджер лимита. Незаконченное прошлым процессом снова ждёт. */
export function createLimitManager(deps: LimitManagerDeps): LimitManager {
  const { stateRoot, telegramApi, log } = deps
  const now = deps.now ?? Date.now
  const sleep = deps.sleep ?? ((ms: number) => new Promise<void>((r) => setTimeout(r, ms)))
  const timeZone = resolveTimeZone(deps.timeZone)
  let ticking = false
  // Журнал текущей сессии, известен после первого её хука.
  let transcript: string | undefined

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

  const readTurn = async (
    request: LimitHookRequest,
  ): Promise<{ turn: InterruptedTurn; records: JournalRecord[] }> => {
    const text = request.last_assistant_message ?? ''
    for (let attemptNo = 0; ; attemptNo += 1) {
      const records = await journal(request.transcript_path)
      const turn = findInterruptedTurn(records, text, request.prompt_id)
      if (turn.error !== null || attemptNo >= JOURNAL_RETRIES) return { turn, records }
      await sleep(JOURNAL_RETRY_MS)
    }
  }

  // Попытка ответить после лимита упала на другой ошибке: записи снова ждут, с паузой.
  const onOtherFailure = (
    request: LimitHookRequest,
    records: JournalRecord[],
  ): LimitHookResponse => {
    const state = loadState(stateRoot)
    const failedNow = state?.entries.filter((e) => inTurnOf(e, request.session_id, records)) ?? []
    if (state !== null && failedNow.length > 0) {
      for (const entry of failedNow) release(entry, now() + retryPause(entry.attempts))
      save(state)
    }
    return { status: 'ignored' }
  }

  const onFailure = async (request: LimitHookRequest): Promise<LimitHookResponse> => {
    if (request.error !== undefined && request.error !== 'rate_limit') {
      const known = loadState(stateRoot) !== null
      return onOtherFailure(request, known ? await journal(request.transcript_path) : [])
    }
    const text = request.last_assistant_message ?? ''
    const { turn: { error, messages }, records } = await readTurn(request)
    const subscription = error?.apiError === 'usage_limit_reached'
      || error?.status === 'rejected'
      || isLimitText(text)
    if (!subscription) return onOtherFailure(request, records)

    const at = now()
    const named = error?.resetsAt ?? parseResetTime(text, at)
    // Срок из прошлого клиенту не называем и по кругу на нём не выдаём.
    const stale = named !== null && named <= at
    const resetsAt = stale ? at + STALE_RESET_MS : named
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
    // Тот же лимит, чей срок уже прошёл: о нём клиент знает.
    const same = stale && previous !== null
    if ((!active && !same) || replaced) {
      state.notified = []
      state.limitedAt = at
    }
    if (!active || (resetsAt !== null && !stale)) {
      state.resetsAt = resetsAt
      state.kind = kind
    }

    for (const entry of state.entries) {
      if (inTurnOf(entry, request.session_id, records)) release(entry, 0)
    }
    const allowed = messages.filter((m) => deps.isChatAllowed(m.chatId))
    for (const message of allowed) {
      const known = state.entries.find((e) => sameMessage(e, message))
      if (known === undefined) {
        state.entries.push({
          ...message,
          sessionId: request.session_id,
          resuming: false,
          redelivered: false,
          redeliveredAt: 0,
          replied: false,
          attempts: 0,
          notBefore: 0,
          stoppedSilent: false,
        })
      } else {
        // Повторно выданное снова упёрлось в лимит: ждёт заново, исходный текст сохраняем.
        known.sessionId = request.session_id
        known.answered ||= message.answered
        release(known, 0)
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
    const notice = limitNotice(
      state.kind, stale && !active ? null : state.resetsAt, at, timeZone)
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
    if (loadState(stateRoot) === null) return { status: 'ok' }
    const records = await journal(request.transcript_path)

    const state = loadState(stateRoot)
    if (state === null) return { status: 'ok' }
    // Ход без ответа уже отмечен: чужие ходы не должны ни закрывать запись, ни двигать срок.
    const ended = state.entries.filter(
      (e) => !e.stoppedSilent && inTurnOf(e, request.session_id, records))
    // Выданное заново модель видела отдельным сообщением и ход закончила: дальше как с любым
    // сообщением. Продолжение без ответа — ещё не конец: его может вернуть reply_guard.
    const done = ended.filter((e) => e.replied || e.answered || e.redelivered)
    for (const entry of ended) {
      if (done.includes(entry)) continue
      entry.stoppedSilent = true
      entry.notBefore = now() + SILENT_STOP_MS
    }
    state.entries = state.entries.filter((e) => !done.includes(e))
    save(state)
    for (const entry of done) await react(entry.chatId, entry.messageId, DONE_REACTION)
    // Следующее сообщение чата ждало конца этого хода.
    if (done.length > 0) await tick()
    return { status: 'ok' }
  }

  const onPrompt = (request: LimitHookRequest): LimitHookResponse => {
    const state = loadState(stateRoot)
    // Срок сброса не проверяем: лимит могли снять раньше (докупили), и тогда ответить на
    // прерванное должен уже этот ход. Не сняли — StopFailure вернёт записи в ожидание.
    if (state === null) return { status: 'ok' }
    // Начался другой ход: ответ в нём уже не относится к ходу, что кончился молча.
    const silent = state.entries.filter((e) => e.stoppedSilent)
    for (const entry of silent) release(entry, entry.notBefore)
    const waiting = state.entries.filter((e) => e.sessionId === request.session_id
      && isWaiting(e) && (request.resumed === true || now() >= e.notBefore))
    if (waiting.length === 0) {
      if (silent.length > 0) save(state)
      return { status: 'ok' }
    }
    for (const entry of waiting) {
      entry.resuming = true
      entry.attempts += 1
    }
    save(state)
    return { status: 'ok', context: resumeContext(waiting) }
  }

  const update = (entry: LimitEntry, change: (current: LimitEntry) => void): void => {
    const state = loadState(stateRoot)
    const current = state?.entries.find((e) => sameMessage(e, entry))
    if (state === null || current === undefined) return
    change(current)
    save(state)
  }

  const noteReply = async (chatId: string): Promise<void> => {
    try {
      const state = loadState(stateRoot)
      const active = state?.entries.filter((e) => e.chatId === chatId && !isWaiting(e)) ?? []
      if (state === null || active.length === 0) return
      // Ход кончился молча, и reply_guard добился ответа: больше ждать нечего.
      const closed = active.filter((e) => e.stoppedSilent)
      for (const entry of active) entry.replied = true
      state.entries = state.entries.filter((e) => !closed.includes(e))
      save(state)
      for (const entry of closed) await react(entry.chatId, entry.messageId, DONE_REACTION)

      // «Ответ уже уходил» пишем, только когда точно ясно, о каком сообщении речь.
      const [only] = active
      if (only === undefined || active.length > 1 || closed.length > 0) return
      if (only.redelivered) {
        const records = transcript === undefined ? [] : await journal(transcript)
        if (!hasMessage(records, chatId, only.messageId, only.redeliveredAt)) return
      }
      update(only, (e) => { e.answered = true })
    } catch (err) {
      failed('reply mark', err)
    }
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
      if (current === undefined || now() < current.notBefore) continue
      if (!isWaiting(current) && !current.stoppedSilent) continue
      // В чат по одному: иначе не понять, на какое из выданных ушёл ответ.
      const busy = loadState(stateRoot)?.entries.some((e) => e.chatId === current.chatId
        && e.redelivered && now() < e.redeliveredAt + SILENT_STOP_MS)
      if (busy === true) continue
      // Отметка на диске раньше выдачи: сбой посередине не приведёт ко второй выдаче.
      update(current, (e) => {
        release(e, 0)
        e.redelivered = true
        e.redeliveredAt = now()
        e.attempts += 1
      })
      const delivered = await deps.deliver({
        content: `${redeliveryNote(current.answered)}\n${current.content}`,
        meta: current.meta,
      })
      if (!delivered) update(current, (e) => release(e, 0))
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

  // Прошлый процесс не доработал: всё незаконченное снова ждёт, даже если ответ уходил — это
  // могло быть «делаю». Пауза даёт сессии, поднятой с --continue, продолжить самой.
  const restored = loadState(stateRoot)
  const unfinished = restored?.entries.filter((e) => !isWaiting(e)) ?? []
  if (restored !== null && unfinished.length > 0) {
    for (const entry of unfinished) release(entry, now() + REDELIVERY_DELAY_MS)
    try {
      save(restored)
    } catch (err) {
      failed('state reset', err)
    }
  }

  return {
    handleHook: async (request) => {
      transcript = request.transcript_path
      if (request.event === 'StopFailure') return onFailure(request)
      if (request.event === 'Stop') return onStop(request)
      return onPrompt(request)
    },
    noteReply,
    tick,
    start(intervalMs) {
      const timer = setInterval(() => void tick(), intervalMs)
      timer.unref?.()
      return () => clearInterval(timer)
    },
  }
}
