// Упавший ход, /stop и отдельный ход для задач: действие не выполняется дважды, вход не теряется.

import { describe, expect, test } from 'bun:test'
import { mkdirSync, mkdtempSync, readdirSync, readFileSync, writeFileSync } from 'fs'
import { tmpdir } from 'os'
import { join } from 'path'
import { Writable } from 'stream'

import { CodexDriver, type DeliveryHandle, type PiiMode } from '../../src/harness/codex/driver.js'
import { drainInbox, INBOX_DIR } from '../../src/harness/codex/inbox.js'
import type { LineTransport } from '../../src/harness/codex/rpc.js'
import {
  actionLabel, actionsOf, classifyTurnError, describeActions, TURN_RETRY_PAUSES_MS,
} from '../../src/harness/codex/turn-retry.js'
import { createLogger } from '../../src/log.js'

const log = createLogger('test', { stream: new Writable({ write: (_c, _e, cb) => cb() }) })
// С запасом: под нагрузкой таймеры опаздывают на десятки миллисекунд.
const PAUSE_MS = 100
const LONG_PAUSE_MS = 60_000
const wait = (ms: number): Promise<void> => new Promise(r => setTimeout(r, ms))
const tick = (): Promise<void> => wait(2)
/** Дождаться условия; не дождались — дальше упадёт сама проверка. */
const until = async (ok: () => boolean): Promise<void> => {
  for (let i = 0; i < 1_000 && !ok(); i += 1) await tick()
}
const afterPause = (): Promise<void> => wait(PAUSE_MS + 50)

interface Request {
  id?: number
  method?: string
  params?: Record<string, unknown>
}

class FakeServer implements LineTransport {
  readonly sent: Request[] = []
  refuseStart = false
  holdStart = false
  /** turn/steer: ответить сразу, отказать или держать до releaseSteer. */
  steerMode: 'ok' | 'refuse' | 'hold' = 'ok'
  private heldSteers: number[] = []
  turns = 0
  private onLineCb: (line: string) => void = () => undefined
  private onCloseCb: (code: number | null) => void = () => undefined

  constructor(readonly threadId = 'thr') {}
  onLine(cb: (line: string) => void): void {
    this.onLineCb = cb
  }
  onClose(cb: (code: number | null) => void): void {
    this.onCloseCb = cb
  }
  kill(): void {
    this.onCloseCb(0)
  }
  write(line: string): void {
    const m = JSON.parse(line) as Request
    this.sent.push(m)
    if (m.id === undefined || m.method === undefined) return
    queueMicrotask(() => {
      if (m.method === 'turn/start') {
        if (this.refuseStart) return this.emit({ id: m.id, error: { code: -32000, message: 'busy' } })
        this.turns += 1
        if (this.holdStart) return
        return this.emit({ id: m.id, result: { turn: { id: `t${this.turns}` } } })
      }
      if (m.method === 'turn/steer') {
        if (this.steerMode === 'hold') return void this.heldSteers.push(m.id!)
        if (this.steerMode === 'refuse') return this.emit({ id: m.id, error: { code: -32000, message: 'no turn' } })
      }
      this.emit({ id: m.id, result: m.method?.startsWith('thread/') ? { thread: { id: this.threadId } } : {} })
    })
  }
  emit(obj: Record<string, unknown>): void {
    this.onLineCb(JSON.stringify({ jsonrpc: '2.0', ...obj }))
  }
  releaseSteer(ok: boolean): void {
    for (const id of this.heldSteers.splice(0)) {
      this.emit(ok ? { id, result: {} } : { id, error: { code: -32000, message: 'no turn' } })
    }
  }
  /** Модель получила сообщение: app-server записал его в историю. */
  seen(text: string): void {
    this.item('completed', { type: 'userMessage', id: `u${text.length}`, content: [{ type: 'text', text }] })
  }
  item(phase: 'started' | 'completed', item: Record<string, unknown>): void {
    this.emit({ method: `item/${phase}`, params: { threadId: this.threadId, item } })
  }
  end(status: string, error?: Record<string, unknown>, text?: string): void {
    const items = text === undefined ? [] : [{ type: 'agentMessage', id: 'a', text }]
    const turn = { id: `t${this.turns}`, status, items, ...(error !== undefined ? { error } : {}) }
    this.emit({ method: 'turn/completed', params: { threadId: this.threadId, turn } })
  }
  calls(method: string): Request[] {
    return this.sent.filter(m => m.method === method)
  }
  inputOf(n: number): string {
    return JSON.stringify(this.calls('turn/start')[n]?.params?.input ?? null)
  }
}

const OVERLOADED = { message: 'overloaded', codexErrorInfo: 'serverOverloaded' }
const MAIL = { type: 'mcpToolCall', id: 'm1', server: 'mail', tool: 'send', arguments: {} }

interface SetupOptions {
  /** Паузы перед повторами, если обычные слишком коротки для теста. */
  retryPausesMs?: readonly number[]
  dir?: string
  threadId?: string
  /** Отправка человеку не работает. */
  mute?: boolean
  piiMode?: () => PiiMode
}

async function setup(opts: SetupOptions = {}) {
  const dir = opts.dir ?? mkdtempSync(join(tmpdir(), 'codex-retry-'))
  const server = new FakeServer(opts.threadId)
  const finals: string[] = []
  const memory: Array<Record<string, unknown>> = []
  const status: unknown[] = []
  const driver = new CodexDriver({
    connect: () => server,
    workspace: dir,
    stateFile: join(dir, 'state', 'codex-thread.json'),
    log,
    ...(opts.piiMode !== undefined ? { piiMode: opts.piiMode, piiModePollMs: 5 } : {}),
    piiInterruptMs: PAUSE_MS,
    turnRetryPausesMs: opts.retryPausesMs ?? [PAUSE_MS, PAUSE_MS],
    limitRetryBufferMs: PAUSE_MS,
    limitRetryFallbackMs: 0,
    effects: {
      status: async p => void status.push(p.hook_event_name),
      deliverFinal: async (_chat, text) => {
        if (opts.mute === true) throw new Error('telegram недоступен')
        finals.push(text)
      },
      memory: async (hook, payload) => {
        if (hook === 'stop') memory.push(payload)
        return ''
      },
      rebuildIdentity: async () => undefined,
      markRead: async () => undefined,
      markDone: async () => undefined,
      notifyOperator: async () => undefined,
    },
  })
  driver.onExit(() => undefined)
  await driver.start()
  return { dir, server, finals, memory, status, driver }
}

const say = (content: string, meta: Record<string, string> = {}) => ({
  content,
  meta: { source: 'telegram', chat_id: '42', ...meta },
})
const task = (content: string) => say(content, { source: 'task_board' })
const STOP = say('/stop', { command: 'stop' })

function handle() {
  const calls: string[] = []
  const h: DeliveryHandle = {
    ack: () => void calls.push('ack'),
    release: () => void calls.push('release'),
    fail: () => void calls.push('fail'),
  }
  return { h, calls }
}

describe('разбор ошибки хода', () => {
  test('краткий 429 — временный сбой, исчерпанный лимит — лимит', () => {
    const kind = (message: string, codexErrorInfo?: unknown) => classifyTurnError({ message, codexErrorInfo }).kind
    expect(kind('Rate limit reached, try again in 20s', 'rateLimitExceeded')).toBe('transient')
    expect(kind('exceeded retry limit, last status: 429 Too Many Requests')).toBe('transient')
    expect(kind('429', { responseTooManyFailedAttempts: { httpStatusCode: 429 } })).toBe('transient')
    expect(kind("You've hit your usage limit.", { responseTooManyFailedAttempts: { httpStatusCode: 429 } })).toBe('limit')
    expect(kind('any', 'usageLimitExceeded')).toBe('limit')
    expect(kind('Rate limit reached, try again in 3 hours', 'rateLimitExceeded')).toBe('limit')
    expect(kind('bad', { httpConnectionFailed: { httpStatusCode: 401 } })).toBe('permanent')
    expect(kind('connection text', 'contextWindowExceeded')).toBe('permanent')
    expect(classifyTurnError({ message: 'try again in 20s' }).retryAfterMs).toBe(21_000)
  })

  test('действие или чтение', () => {
    const cmd = (command: string, type: string) =>
      actionLabel({ type: 'commandExecution', command, commandActions: [{ type }] })
    expect(cmd('cat a', 'read')).toBeUndefined()
    expect(cmd('cat a > b', 'read')).toBe('команда')
    expect(cmd('python x', 'unknown')).toBe('команда')
    expect(actionLabel({ ...MAIL, readOnlyHint: true })).toBeUndefined()
    expect(actionLabel(MAIL)).toBe('mail.send')
  })
})

describe('упавший ход', () => {
  test('без действий: тот же вход после паузы, человеку ни слова; после двух повторов — причина', async () => {
    const { driver, server, finals } = await setup()
    await driver.deliver(say('Посчитай'))
    await tick()
    server.end('failed', OVERLOADED)
    await tick()
    expect(server.calls('turn/start')).toHaveLength(1)
    await until(() => server.calls('turn/start').length === 2)
    expect(server.inputOf(1)).toContain('Посчитай')
    expect(finals).toEqual([])
    server.end('failed', OVERLOADED)
    await until(() => server.calls('turn/start').length === 3)
    server.end('failed', OVERLOADED)
    await until(() => finals.length > 0)
    expect(server.calls('turn/start')).toHaveLength(3)
    expect(finals).toHaveLength(1)
    expect(finals[0]).toContain('попыток: 3')
  })

  test('после отправленного письма исходный вход не повторяется', async () => {
    const { driver, server, finals } = await setup()
    await driver.deliver(say('Отправь письмо Ивану'))
    await tick()
    server.item('started', MAIL)
    server.item('completed', { ...MAIL, status: 'completed' })
    server.end('failed', OVERLOADED)
    await afterPause()
    expect(server.calls('turn/start')).toHaveLength(2)
    expect(server.inputOf(1)).not.toContain('Отправь письмо')
    expect(server.inputOf(1)).toContain('mail.send')
    // Второй сбой уже без действий: память о письме не теряется.
    server.end('failed', OVERLOADED)
    await afterPause()
    expect(server.inputOf(2)).toContain('mail.send')
    expect(server.inputOf(2)).not.toContain('Отправь письмо')
    expect(finals).toEqual([])
  })

  test('исход письма неизвестен: повтора нет, решает человек, задача отложена', async () => {
    const { driver, server, finals } = await setup()
    const { h, calls } = handle()
    await driver.deliver(task('Отправь письмо'), h)
    await tick()
    server.item('started', MAIL)
    server.end('failed', OVERLOADED)
    await afterPause()
    expect(server.calls('turn/start')).toHaveLength(1)
    expect(finals[0]).toContain('mail.send')
    expect(calls).toEqual(['fail'])
    await driver.deliver(say('продолжай'))
    await tick()
    expect(server.calls('turn/start')).toHaveLength(2)
  })

  test('лимит после действия: после снятия — «продолжи», а не исходный вход', async () => {
    const { driver, server } = await setup()
    await driver.deliver(say('Отправь письмо Ивану'))
    await tick()
    server.item('completed', MAIL)
    server.end('failed', { message: 'limit', codexErrorInfo: 'usageLimitExceeded' })
    await afterPause()
    expect(server.inputOf(1)).not.toContain('Отправь письмо')
  })

  test('дописка, которую модель не видела, уходит вместе с «продолжи»', async () => {
    const { driver, server } = await setup()
    await driver.deliver(say('Отправь письмо'))
    await tick()
    server.item('completed', MAIL)
    await driver.deliver(say('И посчитай итог'))
    await tick()
    server.end('failed', OVERLOADED)
    await afterPause()
    expect(server.inputOf(1)).toContain('И посчитай итог')
    expect(server.inputOf(1)).not.toContain('Отправь письмо')
  })

  test('постоянная ошибка не повторяется; отказ turn/start повторяется', async () => {
    const { driver, server, finals } = await setup()
    await driver.deliver(say('a'))
    await tick()
    server.end('failed', { message: 'bad', codexErrorInfo: 'badRequest' })
    await afterPause()
    expect(server.calls('turn/start')).toHaveLength(1)
    expect(finals[0]).toContain('bad')
    server.refuseStart = true
    await driver.deliver(say('важное'))
    await tick()
    server.refuseStart = false
    await afterPause()
    expect(server.inputOf(2)).toContain('важное')
  })

  test('процесс умер посреди хода: без действий — повтор, с письмом — «продолжи», в новой нити с цитатой', async () => {
    const first = await setup()
    await first.driver.deliver(say('Простая просьба'))
    await tick()
    const second = await setup({ dir: first.dir })
    await tick()
    expect(second.server.inputOf(0)).toContain('Простая просьба')
    second.server.item('completed', MAIL)
    await tick()
    const third = await setup({ dir: first.dir, threadId: 'other' })
    await tick()
    expect(third.server.inputOf(0)).toContain('mail.send')
    expect(third.server.inputOf(0)).toContain('Исходная просьба')
    third.server.item('started', { ...MAIL, id: 'm2' })
    await tick()
    const fourth = await setup({ dir: first.dir })
    await tick()
    expect(fourth.server.calls('turn/start')).toHaveLength(0)
    expect(fourth.finals[0]).toContain('не знаю, завершилось ли')
  })

  test('штатная остановка посреди хода не стирает его вход', async () => {
    const first = await setup()
    await first.driver.deliver(say('Не потеряй'))
    await tick()
    const stopping = first.driver.stop()
    first.server.end('interrupted')
    await stopping
    const second = await setup({ dir: first.dir })
    await tick()
    expect(second.server.inputOf(0)).toContain('Не потеряй')
  })
})

describe('дописка в пути', () => {
  test('ответ turn/start и turn/started вместе: дописка уходит один раз, задача в очереди цела', async () => {
    const { driver, server } = await setup()
    server.holdStart = true
    server.steerMode = 'hold'
    await driver.deliver(say('Начало'))
    await tick()
    await driver.deliver(say('Дописка'))
    await driver.deliver(task('Задача доски'))
    const startId = server.calls('turn/start')[0]!.id
    server.emit({ method: 'turn/started', params: { threadId: 'thr', turn: { id: 't1' } } })
    server.emit({ id: startId, result: { turn: { id: 't1' } } })
    await tick()
    server.releaseSteer(true)
    await tick()
    expect(server.calls('turn/steer')).toHaveLength(1)
    server.holdStart = false
    server.end('completed', undefined, 'ок')
    await tick()
    expect(server.inputOf(1)).toContain('Задача доски')
  })

  test('/stop, пока дописка в пути: отменена она, а не задача', async () => {
    const { driver, server } = await setup()
    server.holdStart = true
    server.steerMode = 'hold'
    await driver.deliver(say('Начало'))
    await tick()
    await driver.deliver(say('Дописка'))
    await driver.deliver(task('Задача доски'))
    server.emit({ method: 'turn/started', params: { threadId: 'thr', turn: { id: 't1' } } })
    await tick()
    await driver.deliver(STOP)
    server.releaseSteer(false)
    server.holdStart = false
    server.end('interrupted')
    await tick()
    expect(server.calls('turn/start')).toHaveLength(2)
    expect(server.inputOf(1)).toContain('Задача доски')
    expect(server.inputOf(1)).not.toContain('Дописка')
  })

  test('ход упал раньше ответа на дописку: принятая повторяется, отвергнутая не пропадает', async () => {
    for (const accepted of [true, false]) {
      const { driver, server } = await setup()
      server.steerMode = 'hold'
      await driver.deliver(say('Начало'))
      await tick()
      const sent = driver.deliver(say('Дописка'))
      await tick()
      server.end('failed', OVERLOADED)
      server.releaseSteer(accepted)
      await sent
      await afterPause()
      const all = server.calls('turn/start').slice(1).map(c => JSON.stringify(c.params)).join('')
      expect(all.split('Дописка').length - 1).toBe(1)
      expect(all).toContain('Начало')
    }
  })

  test('ход брошен при переходе мимо прокси, ответа на дописку нет: она уходит ровно один раз', async () => {
    let mode: PiiMode = 'proxy'
    const { driver, server } = await setup({ piiMode: () => mode })
    server.steerMode = 'hold'
    await driver.deliver(say('Начало'))
    await tick()
    const sent = driver.deliver(say('Дописка'))
    await tick()
    mode = 'direct'
    for (let i = 0; i < 60 && server.calls('turn/start').length < 2; i++) await tick()
    server.releaseSteer(true)
    await sent
    server.end('completed', undefined, 'ок')
    await afterPause()
    const all = [...server.calls('turn/start').slice(1), ...server.calls('turn/steer').slice(1)]
    expect(JSON.stringify(all).split('Дописка').length - 1).toBe(1)
  })

  test('увиденная моделью дописка после действия исходным текстом не повторяется', async () => {
    const { driver, server } = await setup()
    await driver.deliver(say('Отправь письмо'))
    await tick()
    await driver.deliver(say('И второе'))
    await tick()
    const steered = server.calls('turn/steer')[0]!.params!.input as Array<{ text: string }>
    server.seen(steered[0]!.text)
    server.item('completed', MAIL)
    server.end('failed', OVERLOADED)
    await afterPause()
    expect(server.inputOf(1)).not.toContain('И второе')
  })

  test('исход действия неизвестен: непрочитанная дописка идёт новым ходом и в дневник прошлого не пишется', async () => {
    const { driver, server, memory } = await setup()
    await driver.deliver(say('Отправь письмо'))
    await tick()
    server.item('started', MAIL)
    await driver.deliver(say('И посчитай итог'))
    await tick()
    server.end('failed', OVERLOADED)
    await afterPause()
    expect(server.inputOf(1)).toContain('И посчитай итог')
    expect(memory[0]!.last_user_message).toBe('Отправь письмо')
  })

  test('перезапуск после действия: непрочитанная дописка уходит обычным входом', async () => {
    const first = await setup()
    await first.driver.deliver(say('Отправь письмо'))
    await tick()
    first.server.item('completed', MAIL)
    await first.driver.deliver(say('И посчитай итог'))
    await tick()
    const second = await setup({ dir: first.dir })
    await tick()
    expect(second.server.inputOf(0)).toContain('И посчитай итог')
    expect(second.server.inputOf(0)).not.toContain('Отправь письмо')
  })

  test('дописка человека в ход задачи: после сбоя — один общий ход «продолжи»', async () => {
    const { driver, server } = await setup()
    const { h, calls } = handle()
    await driver.deliver(task('Задача'), h)
    await tick()
    await driver.deliver(say('Уточнение'))
    await tick()
    server.item('completed', MAIL)
    server.end('failed', OVERLOADED)
    await afterPause()
    expect(server.calls('turn/start')).toHaveLength(2)
    expect(server.inputOf(1)).toContain('mail.send')
    expect(server.inputOf(1)).toContain('Уточнение')
    server.end('completed', undefined, 'ок')
    await tick()
    expect(calls).toEqual(['ack'])
    expect(server.calls('turn/start')).toHaveLength(2)
  })
})

describe('границы повторов', () => {
  test('паузы по умолчанию — 15 и 60 секунд', () => {
    expect(TURN_RETRY_PAUSES_MS).toEqual([15_000, 60_000])
  })

  test('перезапуски засчитываются как попытки: ход, который валит процесс, не крутится вечно', async () => {
    let run = await setup()
    await run.driver.deliver(say('Роняет агента'))
    await tick()
    for (let i = 0; i < 2; i++) {
      run = await setup({ dir: run.dir })
      await tick()
      expect(run.server.calls('turn/start')).toHaveLength(1)
    }
    run = await setup({ dir: run.dir })
    await tick()
    expect(run.server.calls('turn/start')).toHaveLength(0)
    expect(run.finals[0]).toContain('попыток: 3')
  })

  test('предупреждение, которое не удалось отправить, доходит после следующего запуска', async () => {
    const first = await setup()
    await first.driver.deliver(say('Письмо'))
    await tick()
    first.server.item('started', MAIL)
    await tick()
    const muted = await setup({ dir: first.dir, mute: true })
    expect(muted.finals).toEqual([])
    const next = await setup({ dir: first.dir })
    expect(next.finals[0]).toContain('mail.send')
    const last = await setup({ dir: first.dir })
    expect(last.finals).toEqual([])
  })

  test('счётчик сбоев задачи переживает перезапуск', async () => {
    const { dir, driver, server } = await setup()
    const inbox = join(dir, INBOX_DIR)
    mkdirSync(inbox, { recursive: true })
    writeFileSync(join(inbox, '1.json'), JSON.stringify({ text: 'Задача' }))
    const opts = { workspace: dir, chatId: '42', log }
    await drainInbox({ ...opts, deliver: (e, h) => driver.deliver(e, h) })
    await tick()
    server.end('failed', OVERLOADED)
    await afterPause()
    server.end('failed', OVERLOADED)
    await tick()
    const next = await setup({ dir })
    await drainInbox({ ...opts, deliver: (e, h) => next.driver.deliver(e, h) })
    await tick()
    next.server.end('failed', OVERLOADED)
    await afterPause()
    expect(next.server.calls('turn/start')).toHaveLength(1)
    expect(next.finals[0]).toContain('попыток: 3')
    expect(readdirSync(join(inbox, 'failed'))).toEqual(['1.json'])
  })

  test('/stop снимает паузу: новое сообщение не ждёт её конца', async () => {
    const { driver, server } = await setup({ retryPausesMs: [LONG_PAUSE_MS] })
    await driver.deliver(say('Упадёт'))
    await tick()
    server.end('failed', OVERLOADED)
    await tick()
    await driver.deliver(STOP)
    await driver.deliver(say('Новое'))
    await tick()
    expect(server.inputOf(1)).toContain('Новое')
    expect(server.inputOf(1)).not.toContain('Упадёт')
  })
})

describe('исход действия', () => {
  test('решает человек — статус закрыт и запись в дневнике одна', async () => {
    const { driver, server, status, memory } = await setup()
    await driver.deliver(say('Письмо'))
    await tick()
    server.item('started', MAIL)
    server.end('failed', OVERLOADED)
    await tick()
    expect(status.at(-1)).toBe('Stop')
    expect(memory).toHaveLength(1)
  })

  test('действие, оборванное сменой прокси, не считается выполненным', async () => {
    let mode: PiiMode = 'proxy'
    const { driver, server, finals } = await setup({ piiMode: () => mode })
    await driver.deliver(say('Письмо'))
    await tick()
    server.item('started', MAIL)
    mode = 'direct'
    for (let i = 0; i < 20 && server.calls('turn/interrupt').length === 0; i++) await tick()
    server.item('completed', { ...MAIL, status: 'failed' })
    server.end('interrupted')
    await afterPause()
    expect(finals).toHaveLength(1)
    expect(finals[0]).toContain('не знаю, завершилось ли последнее действие: mail.send (с ошибкой).')
    expect(finals[0]).not.toContain('Выполнено')
  })

  test('человеку внутренние серверы названы словами, внешние — своим именем', () => {
    const note = 'second_brain-memory.write_note'
    expect(describeActions([note, note, `${note} (с ошибкой)`, 'mail.send', 'команда'])).toBe(
      'запись в память ×2, запись в память (с ошибкой), mail.send, команда',
    )
    expect(describeActions(['second_brain-tasks.create_task'])).toBe('работа с доской задач')
    expect(describeActions(['second_brain-agent_router.notify'])).toBe('обращение к другому агенту')
  })

  test('субагент открыт, пока работает; отказ — не действие; ошибка помечена', () => {
    const agent = (status: string) => ({
      type: 'collabAgentToolCall', id: 'c', status: 'completed', receiverThreadIds: ['a1'],
      agentsStates: { a1: { status, message: null } },
    })
    expect(actionsOf(agent('running'), true).find(c => c.id === 'agent:a1')?.done).toBe(false)
    expect(actionsOf(agent('completed'), true).find(c => c.id === 'agent:a1')?.done).toBe(true)
    expect(actionsOf({ type: 'commandExecution', id: 'x', status: 'declined' }, true)[0]!.label).toBeUndefined()
    expect(actionsOf({ ...MAIL, status: 'failed' }, true)[0]!.label).toBe('mail.send (с ошибкой)')
  })
})

describe('/stop', () => {
  test('снимает очередь чата, обрывок не уходит, следующий ход — только новое сообщение', async () => {
    const { driver, server, finals } = await setup()
    await driver.deliver(say('Долгое', { chat_id: '7' }))
    await tick()
    await driver.deliver(say('Ждёт 1'))
    await driver.deliver(say('Ждёт 2'))
    await driver.deliver(STOP)
    await tick()
    expect(server.calls('turn/interrupt')).toHaveLength(1)
    server.end('interrupted', undefined, 'обрывок отве')
    await tick()
    expect(finals).toEqual([])
    expect(server.calls('turn/start')).toHaveLength(1)
    await driver.deliver(say('Новое'))
    await tick()
    expect(server.inputOf(1)).toContain('Новое')
    expect(server.inputOf(1)).not.toContain('Ждёт')
  })

  test('сообщение сразу после /stop — новое задание, а не дописка в прерываемый ход', async () => {
    for (const mode of ['ok', 'refuse'] as const) {
      const { driver, server } = await setup()
      server.steerMode = mode
      await driver.deliver(say('Долгое'))
      await tick()
      await driver.deliver(STOP)
      await driver.deliver(say('Новое задание'))
      expect(server.calls('turn/steer')).toHaveLength(0)
      server.end('interrupted')
      await tick()
      expect(server.inputOf(1)).toContain('Новое задание')
      expect(server.inputOf(1)).not.toContain('Долгое')
    }
  })

  test('снимает отложенный повтор; задача доски остаётся', async () => {
    // Пауза заведомо длиннее теста: под нагрузкой повтор не должен успеть раньше /stop.
    const { driver, server } = await setup({ retryPausesMs: [LONG_PAUSE_MS] })
    await driver.deliver(say('Упадёт'))
    await tick()
    server.end('failed', OVERLOADED)
    await tick()
    await driver.deliver(task('Задача доски'))
    await driver.deliver(STOP)
    await afterPause()
    expect(server.calls('turn/start')).toHaveLength(2)
    expect(server.inputOf(1)).toContain('Задача доски')
  })

  test('/stop до получения id хода прерывает ход, как только id известен', async () => {
    const { driver, server } = await setup()
    server.holdStart = true
    await driver.deliver(say('Начни'))
    await tick()
    await driver.deliver(STOP)
    expect(server.calls('turn/interrupt')).toHaveLength(0)
    server.emit({ method: 'turn/started', params: { threadId: 'thr', turn: { id: 't1' } } })
    await tick()
    expect(server.calls('turn/interrupt')).toHaveLength(1)
  })
})

describe('задача — отдельным ходом', () => {
  test('не вливается в разговор человека и не склеивается с другой задачей', async () => {
    const { driver, server } = await setup()
    await driver.deliver(say('Разговор'))
    await tick()
    await driver.deliver(task('Задача 1'))
    await driver.deliver(say('Webhook', { source: 'webhook' }))
    await tick()
    expect(server.calls('turn/steer')).toHaveLength(0)
    server.end('completed', undefined, 'ок')
    await tick()
    expect(server.inputOf(1)).toContain('Задача 1')
    expect(server.inputOf(1)).not.toContain('Webhook')
    server.end('completed', undefined, 'ок')
    await tick()
    expect(server.inputOf(2)).toContain('Webhook')
  })

  test('не принимается за ответ на вопрос агента', async () => {
    const { driver, server } = await setup()
    await driver.deliver(say('Спроси'))
    await tick()
    const questions = [{ id: 'q', header: '', question: 'Какой?', options: null }]
    server.emit({ id: 'ask', method: 'item/tool/requestUserInput', params: { threadId: 'thr', questions } })
    await tick()
    await driver.deliver(task('Задача'))
    await tick()
    expect(server.sent.some(m => String(m.id) === 'ask')).toBe(false)
    await driver.deliver(say('Синий'))
    await tick()
    expect(JSON.stringify(server.sent.find(m => String(m.id) === 'ask'))).toContain('Синий')
  })
})

describe('файл задачи', () => {
  test('действие отмечается в файле, повторная выдача — «продолжи»; отказ — в failed/', async () => {
    const { dir, driver, server } = await setup()
    const inbox = join(dir, INBOX_DIR)
    mkdirSync(inbox, { recursive: true })
    const file = join(inbox, '1.json')
    writeFileSync(file, JSON.stringify({ text: 'Отправь отчёт', source: 'task_board' }))
    const opts = { workspace: dir, chatId: '42', log }
    await drainInbox({ ...opts, deliver: (e, h) => driver.deliver(e, h) })
    await tick()
    server.item('completed', MAIL)
    await tick()
    expect(JSON.parse(readFileSync(file, 'utf8')).touched.done).toEqual(['mail.send'])

    const next = await setup({ dir })
    await drainInbox({ ...opts, deliver: (e, h) => next.driver.deliver(e, h) })
    await tick()
    expect(next.server.inputOf(0)).toContain('mail.send')
    expect(next.server.inputOf(0)).not.toContain('Отправь отчёт')
    next.server.end('failed', { message: 'bad', codexErrorInfo: 'badRequest' })
    await tick()
    expect(readdirSync(join(inbox, 'failed'))).toEqual(['1.json'])
  })
})

test('в дневник уходит понятный текст, а не тег вложения', async () => {
  const { driver, server, memory } = await setup()
  await driver.deliver(say('<media kind="voice" file_id="AwAC" transcript="Позвони Ивану">'))
  await tick()
  server.end('completed', undefined, 'ок')
  await tick()
  expect(memory).toHaveLength(1)
  expect(memory[0]!.last_user_message).toBe('[голосовое] Позвони Ивану')
})
