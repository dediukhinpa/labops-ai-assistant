// Упавший ход, /stop и отдельный ход для задач: действие не выполняется дважды, вход не теряется.

import { describe, expect, test } from 'bun:test'
import { mkdirSync, mkdtempSync, readdirSync, readFileSync, writeFileSync } from 'fs'
import { tmpdir } from 'os'
import { join } from 'path'
import { Writable } from 'stream'

import { CodexDriver, type DeliveryHandle } from '../../src/harness/codex/driver.js'
import { drainInbox, INBOX_DIR } from '../../src/harness/codex/inbox.js'
import type { LineTransport } from '../../src/harness/codex/rpc.js'
import { actionLabel, classifyTurnError } from '../../src/harness/codex/turn-retry.js'
import { createLogger } from '../../src/log.js'

const log = createLogger('test', { stream: new Writable({ write: (_c, _e, cb) => cb() }) })
const PAUSE_MS = 20
const wait = (ms: number): Promise<void> => new Promise(r => setTimeout(r, ms))
const tick = (): Promise<void> => wait(2)
const afterPause = (): Promise<void> => wait(PAUSE_MS + 15)

interface Request {
  id?: number
  method?: string
  params?: Record<string, unknown>
}

class FakeServer implements LineTransport {
  readonly sent: Request[] = []
  refuseStart = false
  holdStart = false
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
      this.emit({ id: m.id, result: m.method?.startsWith('thread/') ? { thread: { id: this.threadId } } : {} })
    })
  }
  emit(obj: Record<string, unknown>): void {
    this.onLineCb(JSON.stringify({ jsonrpc: '2.0', ...obj }))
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

async function setup(opts: { dir?: string; threadId?: string } = {}) {
  const dir = opts.dir ?? mkdtempSync(join(tmpdir(), 'codex-retry-'))
  const server = new FakeServer(opts.threadId)
  const finals: string[] = []
  const memory: Array<Record<string, unknown>> = []
  const driver = new CodexDriver({
    connect: () => server,
    workspace: dir,
    stateFile: join(dir, 'state', 'codex-thread.json'),
    log,
    turnRetryPausesMs: [PAUSE_MS, PAUSE_MS],
    limitRetryBufferMs: PAUSE_MS,
    limitRetryFallbackMs: 0,
    effects: {
      status: async () => undefined,
      deliverFinal: async (_chat, text) => void finals.push(text),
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
  return { dir, server, finals, memory, driver }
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
    await afterPause()
    expect(server.inputOf(1)).toContain('Посчитай')
    expect(finals).toEqual([])
    server.end('failed', OVERLOADED)
    await afterPause()
    server.end('failed', OVERLOADED)
    await afterPause()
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

  test('снимает отложенный повтор; задача доски остаётся', async () => {
    const { driver, server } = await setup()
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
