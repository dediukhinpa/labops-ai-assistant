// Драйвер Codex против поддельного app-server: старт и восстановление нити, очередь входящих,
// доставка вдогонку, финальный ответ без дубля reply, события статуса, запросы сервера.

import { describe, expect, test } from 'bun:test'
import { existsSync, mkdtempSync, readFileSync, writeFileSync } from 'fs'
import { tmpdir } from 'os'
import { join } from 'path'
import { Writable } from 'stream'

import { createLogger } from '../../src/log.js'
import {
  asyncQuestionsOf,
  CodexDriver,
  ELICITATION_APPROVAL_POLICY,
  isUsageLimitError,
  questionsToText,
  rotationDue,
  usageLimitNotice,
  usageLimitRetryDelayMs,
  type DeliveryHandle,
  type DriverEffects,
  type ElicitationMode,
  type MemoryHook,
  type PiiMode,
} from '../../src/harness/codex/driver.js'
import type { ElicitationRequest, ElicitationResult } from '../../src/channel/elicitation.js'
import type { RequiredHook } from '../../src/harness/codex/required-hook.js'
import type { LineTransport } from '../../src/harness/codex/rpc.js'
import { HANDOFF_MARK } from '../../src/harness/codex/handoff.js'

const silent = createLogger('test', { stream: new Writable({ write: (_c, _e, cb) => cb() }) })

interface Sent {
  id?: number | string
  method?: string
  params?: Record<string, unknown>
  result?: unknown
  error?: { code: number; message: string }
}

/** Поддельный app-server: отвечает на запросы по таблице, умеет слать события. */
class FakeServer implements LineTransport {
  readonly sent: Sent[] = []
  private lineCb: (line: string) => void = () => undefined
  private closeCb: (code: number | null) => void = () => undefined
  turnSeq = 0
  /** Как отказать в thread/resume: missing — «нити нет», other — прочая ошибка. */
  failResume: false | 'missing' | 'other' = false
  failTurnStart = false
  failSteer = false
  /** Состояние доверия хука в hooks/list; по умолчанию метод не поддержан. */
  hookTrust: string | undefined
  /** Чем закончить ход на turn/interrupt (как настоящий app-server); не задано — молчать. */
  interruptStatus: string | undefined

  write(line: string): void {
    const msg = JSON.parse(line) as Sent
    this.sent.push(msg)
    if (msg.method !== undefined && msg.id !== undefined) queueMicrotask(() => this.answer(msg))
  }
  onLine(cb: (line: string) => void): void {
    this.lineCb = cb
  }
  onClose(cb: (code: number | null) => void): void {
    this.closeCb = cb
  }
  kill(): void {
    this.closeCb(0)
  }

  emit(obj: Record<string, unknown>): void {
    this.lineCb(JSON.stringify({ jsonrpc: '2.0', ...obj }))
  }
  notify(method: string, params: Record<string, unknown>): void {
    this.emit({ method, params })
  }
  crash(): void {
    this.closeCb(1)
  }
  requests(method: string): Sent[] {
    return this.sent.filter(m => m.method === method && m.id !== undefined)
  }
  responseTo(id: number | string): Sent | undefined {
    return this.sent.find(m => m.id === id && m.method === undefined)
  }

  private answer(msg: Sent): void {
    const reply = (result: unknown): void => this.emit({ id: msg.id, result })
    const fail = (message: string): void => this.emit({ id: msg.id, error: { code: -32000, message } })
    switch (msg.method) {
      case 'initialize':
        return reply({ userAgent: 'fake' })
      case 'thread/start':
        return reply({ thread: { id: 'thr-new', path: '/tmp/rollout-new.jsonl' } })
      case 'thread/resume':
        if (this.failResume === 'missing') return fail(`no rollout found for thread id ${String(msg.params?.threadId)}`)
        if (this.failResume === 'other') return fail('mcp startup timed out')
        return reply({ thread: { id: String(msg.params?.threadId) } })
      case 'hooks/list':
        if (this.hookTrust === undefined) return fail('unknown method')
        return reply({
          data: [{
            cwd: '/w', errors: [], warnings: [],
            hooks: [{
              key: 'k', currentHash: 'h', eventName: 'preToolUse', enabled: true,
              trustStatus: this.hookTrust, handlerType: 'command', command: 'guard', matcher: '',
            }],
          }],
        })
      case 'turn/start':
        if (this.failTurnStart) return fail('turn rejected')
        // Служебный ход со сводкой заканчивается сам; подробно — codex-continuity.test.ts.
        if (JSON.stringify(msg.params?.input).includes(HANDOFF_MARK)) {
          reply({ turn: { id: 'handoff', items: [], status: 'inProgress' } })
          const items = [{ type: 'agentMessage', id: 'h', text: `## Незаконченное\n${'дело '.repeat(20)}` }]
          return this.notify('turn/completed', {
            threadId: String(msg.params?.threadId),
            turn: { id: 'handoff', status: 'completed', items },
          })
        }
        this.turnSeq += 1
        return reply({ turn: { id: `turn-${this.turnSeq}`, items: [], status: 'inProgress' } })
      case 'thread/turns/list':
        return reply({ data: [] })
      case 'thread/inject_items':
        return reply({})
      case 'turn/steer':
        return this.failSteer ? fail('no active turn') : reply({ turnId: msg.params?.expectedTurnId })
      case 'turn/interrupt': {
        reply({})
        const status = this.interruptStatus
        if (status === undefined) return
        const turnId = String(msg.params?.turnId)
        return this.notify('turn/completed', {
          threadId: String(msg.params?.threadId),
          turn: { id: turnId, status, items: [] },
        })
      }
      default:
        return fail(`unexpected ${String(msg.method)}`)
    }
  }
}

interface Recorded {
  status: Array<Record<string, unknown>>
  finals: Array<{ chatId: string; text: string }>
  memory: Array<{ hook: MemoryHook; payload: Record<string, unknown> }>
  reads: Array<{ chatId: string; messageId: number }>
  dones: Array<{ chatId: string; messageId: number }>
  rebuilds: number
  notices: string[]
}

function setup(
  opts: {
    saved?: string
    sessionContext?: string
    piiMode?: () => PiiMode
    servers?: Array<{ mode: PiiMode; server: FakeServer }>
    /** Следующие запуски app-server не восстанавливают нить. */
    laterFailResume?: boolean
    /** Сохранённое состояние целиком (вместо saved). */
    savedState?: Record<string, unknown>
    /** Рабочая папка прошлого запуска (перезапуск драйвера). */
    dir?: string
    identityHash?: () => string
    now?: () => number
    turnStallMs?: number
    itemStallMs?: number
    turnWatchMs?: number
    stallGraceMs?: number
    limitRetryBufferMs?: number
    limitRetryFallbackMs?: number
    limitTzOffsetMin?: number
    rotateEveryTurns?: number
    rotateAtBytes?: number
    requiredHook?: RequiredHook
    /** Доверие хука у следующих запусков app-server (смена режима). */
    laterHookTrust?: string
    /** Релей elicitation (effects.elicit); не задан — запросы отклоняются. */
    elicit?: DriverEffects['elicit']
    /** Режим elicitation; не задан — off (умолчание драйвера). */
    elicitationMode?: ElicitationMode
  } = {},
) {
  const dir = opts.dir ?? mkdtempSync(join(tmpdir(), 'codex-driver-'))
  const stateFile = join(dir, 'state', 'codex-thread.json')
  if (opts.saved !== undefined || opts.savedState !== undefined) {
    require('fs').mkdirSync(join(dir, 'state'), { recursive: true })
    writeFileSync(stateFile, JSON.stringify(opts.savedState ?? { threadId: opts.saved }))
  }
  const server = new FakeServer()
  const rec: Recorded = {
    status: [],
    finals: [],
    memory: [],
    reads: [],
    dones: [],
    rebuilds: 0,
    notices: [],
  }
  const effects: DriverEffects = {
    status: async p => {
      rec.status.push(p)
    },
    deliverFinal: async (chatId, text) => {
      rec.finals.push({ chatId, text })
    },
    memory: async (hook, payload) => {
      rec.memory.push({ hook, payload })
      return hook === 'session-start' ? (opts.sessionContext ?? '') : ''
    },
    rebuildIdentity: async () => {
      rec.rebuilds += 1
    },
    markRead: async (chatId, messageId) => {
      rec.reads.push({ chatId, messageId })
    },
    markDone: async (chatId, messageId) => {
      rec.dones.push({ chatId, messageId })
    },
    notifyOperator: async text => {
      rec.notices.push(text)
    },
    ...(opts.elicit !== undefined ? { elicit: opts.elicit } : {}),
  }
  // С opts.servers каждый запуск app-server — новый поддельный сервер (смена режима pii-proxy).
  const connect = (mode: PiiMode): LineTransport => {
    if (opts.servers === undefined) return server
    const fresh = opts.servers.length === 0 ? server : new FakeServer()
    if (fresh !== server && opts.laterFailResume === true) fresh.failResume = 'other'
    if (fresh !== server) fresh.hookTrust = opts.laterHookTrust
    opts.servers.push({ mode, server: fresh })
    return fresh
  }
  const driver = new CodexDriver({
    connect,
    workspace: dir,
    stateFile,
    effects,
    log: silent,
    ...(opts.piiMode !== undefined ? { piiMode: opts.piiMode, piiModePollMs: 5 } : {}),
    ...(opts.elicitationMode !== undefined ? { elicitationMode: opts.elicitationMode } : {}),
    ...(opts.identityHash !== undefined ? { identityHash: opts.identityHash } : {}),
    ...(opts.now !== undefined ? { now: opts.now } : {}),
    ...(opts.turnStallMs !== undefined ? { turnStallMs: opts.turnStallMs } : {}),
    ...(opts.itemStallMs !== undefined ? { itemStallMs: opts.itemStallMs } : {}),
    ...(opts.turnWatchMs !== undefined ? { turnWatchMs: opts.turnWatchMs } : {}),
    ...(opts.stallGraceMs !== undefined ? { stallGraceMs: opts.stallGraceMs } : {}),
    ...(opts.limitRetryBufferMs !== undefined ? { limitRetryBufferMs: opts.limitRetryBufferMs } : {}),
    ...(opts.limitRetryFallbackMs !== undefined ? { limitRetryFallbackMs: opts.limitRetryFallbackMs } : {}),
    ...(opts.limitTzOffsetMin !== undefined ? { limitTzOffsetMin: opts.limitTzOffsetMin } : {}),
    ...(opts.rotateEveryTurns !== undefined ? { rotateEveryTurns: opts.rotateEveryTurns } : {}),
    ...(opts.rotateAtBytes !== undefined ? { rotateAtBytes: opts.rotateAtBytes } : {}),
    ...(opts.requiredHook !== undefined ? { requiredHook: opts.requiredHook } : {}),
  })
  return { driver, server, rec, stateFile, dir }
}

const tick = (): Promise<void> => new Promise(r => setTimeout(r, 5))

function msg(chatId: string, text: string, messageId?: number, extra: Record<string, string> = {}) {
  return {
    content: text,
    meta: {
      source: 'telegram',
      chat_id: chatId,
      ...(messageId !== undefined ? { message_id: String(messageId) } : {}),
      ...extra,
    },
  }
}

describe('старт нити', () => {
  test('новая нить: initialize → initialized → AGENTS.md → thread/start, id сохранён', async () => {
    const { driver, server, rec, stateFile } = setup()
    await driver.start()
    const methods = server.sent.map(m => m.method).filter(Boolean)
    expect(methods.slice(0, 3)).toEqual(['initialize', 'initialized', 'thread/start'])
    expect(rec.rebuilds).toBe(1)
    expect(server.requests('thread/start')[0]!.params).toMatchObject({ approvalPolicy: 'never', sandbox: 'danger-full-access' })
    expect(JSON.parse(readFileSync(stateFile, 'utf8')).threadId).toBe('thr-new')
    expect(rec.memory.some(m => m.hook === 'session-start')).toBe(true)
  })

  test('сохранённая нить восстанавливается, session-start не зовётся', async () => {
    const { driver, server, rec } = setup({ saved: 'thr-old' })
    await driver.start()
    expect(server.requests('thread/resume')[0]!.params).toMatchObject({ threadId: 'thr-old' })
    expect(server.requests('thread/start')).toHaveLength(0)
    expect(driver.thread).toBe('thr-old')
    expect(rec.memory.some(m => m.hook === 'session-start')).toBe(false)
  })

  test('нити нет (no rollout found) — новая, старый id в бэкапе', async () => {
    const { driver, server, dir } = setup({ saved: 'thr-gone' })
    server.failResume = 'missing'
    await driver.start()
    expect(server.requests('thread/start')).toHaveLength(1)
    expect(driver.thread).toBe('thr-new')
    const backup = readFileSync(join(dir, 'state', 'codex-thread.backup.jsonl'), 'utf8')
    expect(JSON.parse(backup.trim())).toMatchObject({ threadId: 'thr-gone', reason: 'not-found' })
  })
})

describe('входящие', () => {
  test('свободная нить: ход с контекстом session-start и текстом канала, 👀 на сообщение', async () => {
    const { driver, server, rec } = setup({ sessionContext: '## Журнал' })
    await driver.start()
    expect(await driver.deliver(msg('42', 'Привет', 7))).toBe(true)
    await tick()
    const start = server.requests('turn/start')[0]!
    const input = start.params!.input as Array<{ text: string }>
    expect(input[0]!.text).toBe('## Журнал')
    expect(input[1]!.text).toContain('chat_id="42"')
    expect(input[1]!.text).toContain('Привет')
    expect(rec.reads).toEqual([{ chatId: '42', messageId: 7 }])
  })

  test('тот же чат во время хода — turn/steer с expectedTurnId', async () => {
    const { driver, server, rec } = setup()
    await driver.start()
    await driver.deliver(msg('42', 'Первое', 1))
    await tick()
    await driver.deliver(msg('42', 'Дописка', 2))
    await tick()
    const steer = server.requests('turn/steer')[0]!
    expect(steer.params).toMatchObject({ threadId: 'thr-new', expectedTurnId: 'turn-1' })
    expect(server.requests('turn/start')).toHaveLength(1)
    expect(rec.reads.map(r => r.messageId)).toEqual([1, 2])
  })

  test('конец хода — 👌 на все его сообщения (как Stop-хук у Claude), до конца — нет', async () => {
    const { driver, server, rec } = setup()
    await driver.start()
    await driver.deliver(msg('42', 'Первое', 1))
    await tick()
    await driver.deliver(msg('42', 'Дописка', 2))
    await tick()
    expect(rec.dones).toEqual([])
    server.notify('turn/completed', {
      threadId: 'thr-new',
      turn: { id: 'turn-1', status: 'completed', items: [{ type: 'agentMessage', id: 'a', text: 'Ок' }] },
    })
    await tick()
    expect(rec.dones).toEqual([
      { chatId: '42', messageId: 1 },
      { chatId: '42', messageId: 2 },
    ])
  })

  test('ход с ошибкой тоже закрывается 👌; задача без message_id — без реакции', async () => {
    const { driver, server, rec } = setup()
    await driver.start()
    await driver.deliver(msg('42', 'Сломай', 5))
    await tick()
    server.notify('turn/completed', {
      threadId: 'thr-new',
      turn: { id: 'turn-1', status: 'failed', error: { message: 'boom' }, items: [] },
    })
    await tick()
    expect(rec.dones).toEqual([{ chatId: '42', messageId: 5 }])
    await driver.deliver(msg('42', 'задача'))
    await tick()
    server.notify('turn/completed', { threadId: 'thr-new', turn: { id: 'turn-2', status: 'completed', items: [] } })
    await tick()
    expect(rec.dones).toHaveLength(1)
  })

  test('другой чат во время хода ждёт конца хода', async () => {
    const { driver, server, rec } = setup()
    await driver.start()
    await driver.deliver(msg('42', 'Первое'))
    await tick()
    await driver.deliver(msg('99', 'Из группы'))
    await tick()
    expect(server.requests('turn/start')).toHaveLength(1)
    server.notify('turn/completed', {
      threadId: 'thr-new',
      turn: { id: 'turn-1', status: 'completed', items: [{ type: 'agentMessage', id: 'a', text: 'Ответ' }] },
    })
    await tick()
    expect(rec.finals).toEqual([{ chatId: '42', text: 'Ответ' }])
    const second = server.requests('turn/start')[1]!
    expect(JSON.stringify(second.params)).toContain('chat_id=\\"99\\"')
  })

  test('steer отклонён (ход закончился) — сообщение начинает следующий ход', async () => {
    const { driver, server } = setup()
    await driver.start()
    await driver.deliver(msg('42', 'Первое'))
    await tick()
    server.failSteer = true
    await driver.deliver(msg('42', 'Опоздавшее'))
    await tick()
    server.notify('turn/completed', { threadId: 'thr-new', turn: { id: 'turn-1', status: 'completed', items: [] } })
    await tick()
    expect(server.requests('turn/start')).toHaveLength(2)
  })

  test('без chat_id сообщение отклоняется', async () => {
    const { driver } = setup()
    await driver.start()
    expect(await driver.deliver({ content: 'x', meta: {} })).toBe(false)
  })

  test('/stop прерывает текущий ход', async () => {
    const { driver, server } = setup()
    await driver.start()
    await driver.deliver(msg('42', 'Долгая задача'))
    await tick()
    await driver.deliver(msg('42', '/stop', undefined, { command: 'stop' }))
    await tick()
    expect(server.requests('turn/interrupt')[0]!.params).toMatchObject({ turnId: 'turn-1' })
    expect(server.requests('turn/steer')).toHaveLength(0)
  })
})

describe('конец хода', () => {
  test('финальный ответ, уже отправленный reply, не дублируется', async () => {
    const { driver, server, rec } = setup()
    await driver.start()
    await driver.deliver(msg('42', 'Вопрос'))
    await tick()
    server.notify('item/completed', {
      threadId: 'thr-new',
      turnId: 'turn-1',
      item: {
        type: 'mcpToolCall',
        id: 'm1',
        server: 'labops-channel',
        tool: 'reply',
        status: 'completed',
        arguments: { chat_id: '42', text: 'Готово:  всё сделал' },
      },
    })
    server.notify('turn/completed', {
      threadId: 'thr-new',
      turn: { id: 'turn-1', status: 'completed', items: [{ type: 'agentMessage', id: 'a', text: 'Готово: всё сделал' }] },
    })
    await tick()
    expect(rec.finals).toHaveLength(0)
  })

  test('ошибка хода — оператору сообщение об ошибке; stop-хук получает запрос и ответ', async () => {
    const { driver, server, rec } = setup()
    await driver.start()
    await driver.deliver(msg('42', 'Сделай'))
    await tick()
    server.notify('turn/completed', {
      threadId: 'thr-new',
      turn: { id: 'turn-1', status: 'failed', error: { message: 'внутренняя ошибка' }, items: [] },
    })
    await tick()
    expect(rec.finals[0]!.text).toContain('внутренняя ошибка')
    const stop = rec.memory.find(m => m.hook === 'stop')!
    expect(String(stop.payload.last_user_message)).toContain('Сделай')
    expect(rec.status.at(-1)).toMatchObject({ hook_event_name: 'Stop', chatId: '42' })
  })

  test('прерванный ход — без сообщения оператору', async () => {
    const { driver, server, rec } = setup()
    await driver.start()
    await driver.deliver(msg('42', 'x'))
    await tick()
    server.notify('turn/completed', { threadId: 'thr-new', turn: { id: 'turn-1', status: 'interrupted', items: [] } })
    await tick()
    expect(rec.finals).toHaveLength(0)
  })
})

describe('события статуса', () => {
  test('команда и план идут в статус как хуки Claude', async () => {
    const { driver, server, rec } = setup()
    await driver.start()
    await driver.deliver(msg('42', 'x'))
    await tick()
    server.notify('item/started', {
      threadId: 'thr-new',
      turnId: 'turn-1',
      item: { type: 'commandExecution', id: 'c1', command: 'ls -la', status: 'inProgress' },
    })
    server.notify('turn/plan/updated', {
      threadId: 'thr-new',
      turnId: 'turn-1',
      plan: [{ step: 'Прочитать', status: 'inProgress' }],
    })
    await tick()
    expect(rec.status).toContainEqual(
      expect.objectContaining({ hook_event_name: 'PreToolUse', tool_name: 'Bash', tool_input: { command: 'ls -la' } }),
    )
    expect(rec.status).toContainEqual(
      expect.objectContaining({
        tool_name: 'TodoWrite',
        tool_input: { todos: [{ content: 'Прочитать', status: 'in_progress' }] },
      }),
    )
  })

  test('сжатие контекста вызывает precompact-хук', async () => {
    const { driver, server, rec } = setup()
    await driver.start()
    server.notify('item/started', { threadId: 'thr-new', turnId: 't', item: { type: 'contextCompaction', id: 'k' } })
    await tick()
    expect(rec.memory.some(m => m.hook === 'precompact')).toBe(true)
  })

  test('события чужой нити игнорируются', async () => {
    const { driver, server, rec } = setup()
    await driver.start()
    await driver.deliver(msg('42', 'x'))
    await tick()
    server.notify('turn/completed', {
      threadId: 'other',
      turn: { id: 'turn-1', status: 'completed', items: [{ type: 'agentMessage', id: 'a', text: 'чужое' }] },
    })
    await tick()
    expect(rec.finals).toHaveLength(0)
    expect(driver.busy).toBe(true)
  })
})

describe('запросы сервера', () => {
  test('подтверждение команды отклоняется, неизвестный метод — ошибка', async () => {
    const { driver, server } = setup()
    await driver.start()
    server.emit({ id: 'r1', method: 'item/commandExecution/requestApproval', params: {} })
    server.emit({ id: 'r2', method: 'attestation/generate', params: {} })
    await tick()
    expect(server.responseTo('r1')!.result).toEqual({ decision: 'decline' })
    expect(server.responseTo('r2')!.error!.code).toBe(-32601)
  })

  test('вопрос пользователю уходит текстом; ответ — следующим сообщением чата', async () => {
    const { driver, server, rec } = setup()
    await driver.start()
    await driver.deliver(msg('42', 'x'))
    await tick()
    server.emit({
      id: 'q1',
      method: 'item/tool/requestUserInput',
      params: {
        threadId: 'thr-new',
        turnId: 'turn-1',
        itemId: 'i1',
        questions: [
          { id: 'q', header: 'H', question: 'Как назвать агента?', isOther: false, isSecret: false, options: null },
        ],
      },
    })
    await tick()
    // Вопрос ушёл обычным текстом (без кнопок); вызов ещё ждёт ответа.
    expect(rec.finals).toEqual([{ chatId: '42', text: 'Как назвать агента?' }])
    expect(server.responseTo('q1')).toBeUndefined()
    // Ответ оператора приходит обычным сообщением того же чата — он и есть ответ, не новый ход.
    await driver.deliver(msg('42', 'Борис', 9))
    await tick()
    expect(server.responseTo('q1')!.result).toEqual({ answers: { q: { answers: ['Борис'] } } })
    // Ответ не породил второй turn/start.
    expect(server.requests('turn/start')).toHaveLength(1)
  })

  test('вопрос с вариантами: они перечислены текстом списком, не кнопками', async () => {
    const { driver, server, rec } = setup()
    await driver.start()
    await driver.deliver(msg('42', 'x'))
    await tick()
    server.emit({
      id: 'q2',
      method: 'item/tool/requestUserInput',
      params: {
        threadId: 'thr-new',
        turnId: 'turn-1',
        itemId: 'i2',
        questions: [
          {
            id: 'q',
            header: 'H',
            question: 'Модель?',
            isOther: false,
            isSecret: false,
            options: [
              { label: 'sonnet', description: '' },
              { label: 'opus', description: '' },
            ],
          },
        ],
      },
    })
    await tick()
    expect(rec.finals).toEqual([{ chatId: '42', text: 'Модель?\n• sonnet\n• opus' }])
  })
})

describe('асинхронный вопрос (request_user_input_async)', () => {
  /** Элемент agentMessage так, как его отдаёт app-server 0.171.0 для request_user_input_async. */
  function asyncQuestion(id: string, title: string, options: string[] | null): Record<string, unknown> {
    return {
      threadId: 'thr-new',
      turnId: 'turn-1',
      item: {
        type: 'agentMessage',
        id,
        text: title,
        phase: null,
        memoryCitation: null,
        moderation: null,
        delivery: 'async',
        questions: [{ title, options }],
      },
    }
  }

  test('вопрос уходит обычным текстом, варианты перечислены списком, без кнопок', async () => {
    const { driver, server, rec } = setup()
    await driver.start()
    await driver.deliver(msg('42', 'создай агента'))
    await tick()
    server.notify('item/completed', asyncQuestion('call_961', 'Как назвать агента?', ['Дизайнер', 'Арт-директор']))
    await tick()
    // Вопрос ушёл обычным сообщением; варианты — списком, не кнопками.
    expect(rec.finals).toEqual([{ chatId: '42', text: 'Как назвать агента?\n• Дизайнер\n• Арт-директор' }])
    // Ход не ждёт ответа: модель продолжает работу.
    expect(driver.busy).toBe(true)
  })

  test('текст сообщения сам повторяет вопрос с вариантами — в чат уходит один раз', async () => {
    const { driver, server, rec } = setup()
    await driver.start()
    await driver.deliver(msg('42', 'создай агента'))
    await tick()
    const question = asyncQuestion('call_962', 'Как назвать агента?', ['Дизайнер', 'Арт-директор'])
    const item = question.item as Record<string, unknown>
    item.text = 'Как назвать агента?\n- Дизайнер\n- Арт-директор'
    server.notify('item/completed', question)
    await tick()
    expect(rec.finals).toEqual([{ chatId: '42', text: 'Как назвать агента?\n- Дизайнер\n- Арт-директор' }])
  })

  test('вступление, которого нет в вопросе, сохраняется', async () => {
    const { driver, server, rec } = setup()
    await driver.start()
    await driver.deliver(msg('42', 'создай агента'))
    await tick()
    const question = asyncQuestion('call_963', 'Как назвать агента?', ['Дизайнер', 'Арт-директор'])
    const item = question.item as Record<string, unknown>
    item.text = 'Папка готова. Как назвать агента?\n1. Дизайнер\n2. Арт-директор'
    server.notify('item/completed', question)
    await tick()
    expect(rec.finals).toEqual([
      { chatId: '42', text: 'Папка готова. Как назвать агента?\n1. Дизайнер\n2. Арт-директор' },
    ])
  })

  test.each([
    ['вариант только внутри фразы', 'Когда начать?', [{ title: 'Когда начать?', options: ['да'] }], 'Когда начать?\n• да'],
    ['пересказан не весь список', 'Где?\n- А', [{ title: 'Где?', options: ['А', 'Б'] }], 'Где?\n- А\nГде?\n• А\n• Б'],
    ['нет одного из вопросов', '- А', [{ title: 'Где?', options: ['А'] }], '- А\nГде?\n• А'],
    [
      'одна строка на два вопроса',
      'Где?\n- А\nКто?',
      [{ title: 'Где?', options: ['А'] }, { title: 'Кто?', options: ['А'] }],
      'Где?\n- А\nКто?\nГде?\n• А\nКто?\n• А',
    ],
    ['пояснение после вариантов', 'Где?\n1. А\n2. Б\nСрок — завтра.', [{ title: 'Где?', options: ['А', 'Б'] }], 'Где?\n1. А\n2. Б\nСрок — завтра.'],
  ])('ничего не теряется: %s', (_name, text, questions, expected) => {
    expect(questionsToText(text, questions)).toBe(expected)
  })

  test('ответ на async-вопрос — обычное сообщение, начинает новый ход (без answer_to)', async () => {
    const { driver, server, rec } = setup()
    await driver.start()
    await driver.deliver(msg('42', 'x'))
    await tick()
    server.notify('item/completed', asyncQuestion('call_1', 'Имя?', null))
    server.notify('turn/completed', { threadId: 'thr-new', turn: { id: 'turn-1', status: 'completed', items: [] } })
    await tick()
    expect(rec.finals).toEqual([{ chatId: '42', text: 'Имя?' }])
    await driver.deliver(msg('42', 'Борис', 9))
    await tick()
    const starts = server.requests('turn/start')
    expect(starts).toHaveLength(2)
    const text = (starts[1]!.params!.input as Array<{ text: string }>).map(i => i.text).join('\n')
    expect(text).toContain('Борис')
    expect(text).toContain('chat_id="42"')
    expect(text).not.toContain('answer_to')
  })

  test('повтор того же элемента и тот же текст финальным сообщением не уходят второй раз', async () => {
    const { driver, server, rec } = setup()
    await driver.start()
    await driver.deliver(msg('42', 'x'))
    await tick()
    const q = asyncQuestion('call_2', 'Как назвать нового агента?', null)
    server.notify('item/completed', q)
    server.notify('item/completed', q)
    await tick()
    // Вопрос ушёл текстом ровно один раз, несмотря на повтор элемента.
    expect(rec.finals).toEqual([{ chatId: '42', text: 'Как назвать нового агента?' }])
    // Тот же текст финальным сообщением хода второй раз не шлётся.
    server.notify('item/completed', {
      threadId: 'thr-new',
      item: { type: 'agentMessage', id: 'm-final', text: 'Как  назвать нового агента?', delivery: null },
    })
    server.notify('turn/completed', { threadId: 'thr-new', turn: { id: 'turn-1', status: 'completed', items: [] } })
    await tick()
    expect(rec.finals).toHaveLength(1)
  })

  test('async-сообщение без вопросов (send_message_to_user_async) уходит текстом один раз', async () => {
    const { driver, server, rec } = setup()
    await driver.start()
    await driver.deliver(msg('42', 'x'))
    await tick()
    server.notify('item/completed', {
      threadId: 'thr-new',
      item: { type: 'agentMessage', id: 'call_m', text: 'Нашёл блокер', delivery: 'async', questions: null },
    })
    await tick()
    expect(rec.finals).toEqual([{ chatId: '42', text: 'Нашёл блокер' }])
    server.notify('turn/completed', {
      threadId: 'thr-new',
      turn: { id: 'turn-1', status: 'completed', items: [] },
    })
    await tick()
    expect(rec.finals).toHaveLength(1)
  })

  test('asyncQuestionsOf отбрасывает пустые заголовки и варианты', () => {
    expect(
      asyncQuestionsOf({ questions: [{ title: '' }, { title: 'Q', options: ['', 'x', 3] }, 'bad', { title: 'R', options: [] }] }),
    ).toEqual([
      { title: 'Q', options: ['x'] },
      { title: 'R', options: null },
    ])
    expect(asyncQuestionsOf({ questions: null })).toEqual([])
  })
})

describe('жизненный цикл', () => {
  test('resetThread: session-end, новая нить с контекстом, id сохранён; во время хода — отказ', async () => {
    const { driver, server, rec, stateFile } = setup({ saved: 'thr-old', sessionContext: 'ctx' })
    await driver.start()
    await driver.deliver(msg('42', 'x'))
    await tick()
    await expect(driver.resetThread()).rejects.toThrow('busy')
    server.notify('turn/completed', { threadId: 'thr-old', turn: { id: 'turn-1', status: 'completed', items: [] } })
    await tick()
    await driver.resetThread()
    expect(driver.thread).toBe('thr-new')
    expect(JSON.parse(readFileSync(stateFile, 'utf8')).threadId).toBe('thr-new')
    const hooks = rec.memory.map(m => m.hook)
    expect(hooks.indexOf('session-end')).toBeLessThan(hooks.lastIndexOf('session-start'))
    await driver.deliver(msg('42', 'после сброса'))
    await tick()
    const input = server.requests('turn/start').at(-1)!.params!.input as Array<{ text: string }>
    expect(input[0]!.text).toBe('ctx')
  })

  test('смерть app-server сообщается подписчику', async () => {
    const { driver, server } = setup()
    await driver.start()
    let code: number | null | undefined
    driver.onExit(c => {
      code = c
    })
    server.crash()
    expect(code).toBe(1)
  })

  test('stop: session-end хук, затем app-server закрыт; новые сообщения не принимаются', async () => {
    const { driver, rec } = setup()
    await driver.start()
    await driver.stop()
    expect(rec.memory.at(-1)!.hook).toBe('session-end')
    expect(await driver.deliver(msg('42', 'x'))).toBe(false)
  })
})

describe('режим pii-proxy', () => {
  test('без файла режима — всегда через прокси, app-server один', async () => {
    const servers: Array<{ mode: PiiMode; server: FakeServer }> = []
    const { driver } = setup({ servers })
    await driver.start()
    await tick()
    expect(servers.map(s => s.mode)).toEqual(['proxy'])
    expect(driver.piiMode).toBe('proxy')
  })

  test('старт напрямую, если так записано', async () => {
    const servers: Array<{ mode: PiiMode; server: FakeServer }> = []
    const { driver } = setup({ servers, piiMode: () => 'direct' })
    await driver.start()
    expect(servers.map(s => s.mode)).toEqual(['direct'])
    expect(driver.piiMode).toBe('direct')
  })

  test('смена режима в простое: новый app-server, та же нить, драйвер жив', async () => {
    let mode: PiiMode = 'proxy'
    const servers: Array<{ mode: PiiMode; server: FakeServer }> = []
    const { driver } = setup({ saved: 'thr-old', servers, piiMode: () => mode })
    let exited = false
    driver.onExit(() => {
      exited = true
    })
    await driver.start()
    mode = 'direct'
    for (let i = 0; i < 20 && driver.piiMode !== 'direct'; i++) await tick()
    await tick()
    expect(servers.map(s => s.mode)).toEqual(['proxy', 'direct'])
    expect(driver.thread).toBe('thr-old')
    const resumed = servers[1]!.server.requests('thread/resume')
    expect(resumed.map(r => r.params!.threadId)).toEqual(['thr-old'])
    expect(exited).toBe(false)
    // Сообщение после смены идёт в новый app-server.
    await driver.deliver(msg('42', 'после смены'))
    await tick()
    expect(servers[1]!.server.requests('turn/start')).toHaveLength(1)
    expect(servers[0]!.server.requests('turn/start')).toHaveLength(0)
  })

  test('прокси упал посреди хода: turn/interrupt и повтор того же входа в той же нити', async () => {
    let mode: PiiMode = 'proxy'
    const servers: Array<{ mode: PiiMode; server: FakeServer }> = []
    const { driver, rec } = setup({ saved: 'thr-old', servers, piiMode: () => mode })
    await driver.start()
    servers[0]!.server.interruptStatus = 'interrupted'
    await driver.deliver(msg('42', 'длинная работа', 7))
    await tick()
    mode = 'direct'
    for (let i = 0; i < 40 && servers.length < 2; i++) await tick()
    for (let i = 0; i < 10; i++) await tick()
    const old = servers[0]!.server
    expect(old.requests('turn/interrupt').map(r => r.params!.turnId)).toEqual(['turn-1'])
    expect(servers.map(s => s.mode)).toEqual(['proxy', 'direct'])
    const fresh = servers[1]!.server
    expect(fresh.requests('thread/resume').map(r => r.params!.threadId)).toEqual(['thr-old'])
    const replay = fresh.requests('turn/start')
    expect(replay).toHaveLength(1)
    // Повторяется ровно тот вход, что ушёл в прерванный ход.
    const first = old.requests('turn/start')[0]!.params!
    expect(replay[0]!.params).toEqual({ ...first, threadId: 'thr-old' })
    expect(JSON.stringify(replay[0]!.params!.input)).toContain('длинная работа')
    // Прерванный ход — не ответ и не ошибка: пользователю ничего не уходит, «прочитано» — раз.
    expect(rec.finals).toHaveLength(0)
    expect(rec.reads).toEqual([{ chatId: '42', messageId: 7 }])
    // 👌 — не на прерванном ходе, а на конце повтора.
    expect(rec.dones).toEqual([])
    fresh.notify('turn/completed', { threadId: 'thr-old', turn: { id: 'turn-1', status: 'completed', items: [] } })
    await tick()
    expect(rec.dones).toEqual([{ chatId: '42', messageId: 7 }])
  })

  test('ход успел закончиться сам до прерывания — ответ один, повтора нет', async () => {
    let mode: PiiMode = 'proxy'
    const servers: Array<{ mode: PiiMode; server: FakeServer }> = []
    const { driver, rec } = setup({ saved: 'thr-old', servers, piiMode: () => mode })
    await driver.start()
    await driver.deliver(msg('42', 'короткий вопрос'))
    await tick()
    const old = servers[0]!.server
    old.interruptStatus = 'completed'
    old.notify('item/completed', {
      threadId: 'thr-old',
      item: { type: 'agentMessage', id: 'a1', text: 'готово' },
    })
    mode = 'direct'
    for (let i = 0; i < 40 && driver.piiMode !== 'direct'; i++) await tick()
    for (let i = 0; i < 10; i++) await tick()
    expect(servers.map(s => s.mode)).toEqual(['proxy', 'direct'])
    expect(servers[1]!.server.requests('turn/start')).toHaveLength(0)
    expect(rec.finals).toEqual([{ chatId: '42', text: 'готово' }])
  })

  test('ход упал на мёртвом прокси — без ошибки пользователю, повтор напрямую', async () => {
    let mode: PiiMode = 'proxy'
    const servers: Array<{ mode: PiiMode; server: FakeServer }> = []
    const { driver, rec } = setup({ saved: 'thr-old', servers, piiMode: () => mode })
    await driver.start()
    await driver.deliver(msg('42', 'посчитай'))
    await tick()
    mode = 'direct'
    servers[0]!.server.notify('turn/completed', {
      threadId: 'thr-old',
      turn: { id: 'turn-1', status: 'failed', items: [], error: { message: 'proxy down' } },
    })
    for (let i = 0; i < 40 && servers.length < 2; i++) await tick()
    for (let i = 0; i < 10; i++) await tick()
    expect(rec.finals).toHaveLength(0)
    expect(servers[1]!.server.requests('turn/start')).toHaveLength(1)
  })

  test('возврат через прокси не рвёт ход: смена ждёт его конца', async () => {
    let mode: PiiMode = 'direct'
    const servers: Array<{ mode: PiiMode; server: FakeServer }> = []
    const { driver } = setup({ saved: 'thr-old', servers, piiMode: () => mode })
    await driver.start()
    await driver.deliver(msg('42', 'длинная работа'))
    await tick()
    mode = 'proxy'
    for (let i = 0; i < 10; i++) await tick()
    expect(servers).toHaveLength(1)
    expect(servers[0]!.server.requests('turn/interrupt')).toHaveLength(0)
    expect(driver.busy).toBe(true)
    servers[0]!.server.notify('turn/completed', {
      threadId: 'thr-old',
      turn: { id: 'turn-1', status: 'completed', items: [] },
    })
    for (let i = 0; i < 20 && driver.piiMode !== 'proxy'; i++) await tick()
    expect(servers.map(s => s.mode)).toEqual(['direct', 'proxy'])
  })

  test('нить не восстановилась после смены — драйвер выходит для чистого рестарта', async () => {
    let mode: PiiMode = 'proxy'
    const servers: Array<{ mode: PiiMode; server: FakeServer }> = []
    const piiMode = (): PiiMode => mode
    const { driver } = setup({ saved: 'thr-old', servers, piiMode, laterFailResume: true })
    let code: number | null | undefined
    driver.onExit(c => {
      code = c
    })
    await driver.start()
    mode = 'direct'
    for (let i = 0; i < 20 && code === undefined; i++) await tick()
    expect(code).toBeNull()
  })
})

const waitFor = async (cond: () => boolean, tries = 100): Promise<void> => {
  for (let i = 0; i < tries && !cond(); i++) await tick()
}

describe('живучесть хода', () => {
  test('heartbeat: в простое по таймеру, во время хода — только по уведомлениям нити', async () => {
    let clock = 1_000_000
    const { driver, server, rec } = setup({ now: () => clock, turnWatchMs: 5 })
    await driver.start()
    const beats = (): number => rec.memory.filter(m => m.hook === 'heartbeat').length
    const startBeats = beats()
    clock += 61_000
    await waitFor(() => beats() > startBeats)
    expect(beats()).toBe(startBeats + 1)
    await driver.deliver(msg('42', 'долго'))
    await tick()
    const inTurn = beats()
    clock += 120_000
    for (let i = 0; i < 5; i++) await tick()
    // Ход молчит — таймер heartbeat не пишет, watchdog увидит зависание.
    expect(beats()).toBe(inTurn)
    // Глобальное уведомление (без threadId) — не признак жизни хода.
    server.notify('account/rateLimits/updated', { rateLimits: {} })
    await tick()
    expect(beats()).toBe(inTurn)
    server.notify('item/started', {
      threadId: 'thr-new',
      turnId: 'turn-1',
      item: { type: 'commandExecution', id: 'c1', command: 'ls', status: 'inProgress' },
    })
    await tick()
    expect(beats()).toBe(inTurn + 1)
  })

  test('нить молчит дольше предела — предупреждение в чат хода и turn/interrupt', async () => {
    const { driver, server, rec } = setup({ turnStallMs: 40, turnWatchMs: 5, stallGraceMs: 200 })
    let exited = false
    driver.onExit(() => {
      exited = true
    })
    await driver.start()
    server.interruptStatus = 'interrupted'
    await driver.deliver(msg('42', 'зависни'))
    await waitFor(() => server.requests('turn/interrupt').length > 0)
    await waitFor(() => !driver.busy)
    expect(server.requests('turn/interrupt')[0]!.params).toMatchObject({ turnId: 'turn-1' })
    expect(rec.finals[0]).toMatchObject({ chatId: '42' })
    expect(rec.finals[0]!.text).toContain('прерываю')
    expect(driver.busy).toBe(false)
    expect(exited).toBe(false)
  })

  test('прерывание не помогло — выход драйвера для перезапуска', async () => {
    const { driver, server, rec, dir } = setup({ turnStallMs: 40, turnWatchMs: 5, stallGraceMs: 60 })
    let code: number | null | undefined
    driver.onExit(c => {
      code = c
    })
    await driver.start()
    await driver.deliver(msg('42', 'зависни намертво'))
    await waitFor(() => code !== undefined, 200)
    expect(server.requests('turn/interrupt')).toHaveLength(1)
    expect(code).toBeNull()
    expect(rec.finals.map(f => f.text).join('\n')).toContain('перезапускаю')
    // Человека попросили повторить запрос: сам зависший ход после перезапуска не вернётся.
    expect(existsSync(join(dir, 'state', 'codex-queue.json'))).toBe(false)
  })

  test('пока человек отвечает на вопрос, ход не считается зависшим', async () => {
    const { driver, server } = setup({ turnStallMs: 40, turnWatchMs: 5 })
    await driver.start()
    await driver.deliver(msg('42', 'спроси меня'))
    await tick()
    server.emit({
      id: 'q1',
      method: 'item/tool/requestUserInput',
      params: {
        threadId: 'thr-new',
        turnId: 'turn-1',
        itemId: 'i1',
        questions: [{ id: 'q', header: 'H', question: '?', isOther: false, isSecret: false, options: null }],
      },
    })
    await tick()
    // Ждём дольше предела молчания, ответа ещё нет — ход законно ждёт человека, не прерывается.
    await new Promise(r => setTimeout(r, 60))
    expect(server.responseTo('q1')).toBeUndefined()
    expect(server.requests('turn/interrupt')).toHaveLength(0)
    // Ответ оператора снимает ожидание и возвращается в синхронный вызов.
    await driver.deliver(msg('42', 'ответ', 9))
    await waitFor(() => server.responseTo('q1') !== undefined, 100)
    expect(server.responseTo('q1')!.result).toEqual({ answers: { q: { answers: ['ответ'] } } })
  })
})

describe('доставка хотя бы раз', () => {
  function handle(): DeliveryHandle & { acks: number; releases: number } {
    const h = {
      acks: 0,
      releases: 0,
      ack: () => void (h.acks += 1),
      release: () => void (h.releases += 1),
    }
    return h
  }

  test('задача подтверждается только после конца хода, взявшего её', async () => {
    const { driver, server } = setup()
    await driver.start()
    const h = handle()
    await driver.deliver(msg('7', 'задача'), h)
    await tick()
    expect(h.acks).toBe(0)
    server.notify('turn/completed', { threadId: 'thr-new', turn: { id: 'turn-1', status: 'completed', items: [] } })
    await tick()
    expect(h.acks).toBe(1)
  })

  test('задача вдогонку (steer) подтверждается концом того же хода', async () => {
    const { driver, server } = setup()
    await driver.start()
    await driver.deliver(msg('7', 'первая'))
    await tick()
    const h = handle()
    await driver.deliver(msg('7', 'вдогонку'), h)
    await tick()
    expect(server.requests('turn/steer')).toHaveLength(1)
    expect(h.acks).toBe(0)
    server.notify('turn/completed', { threadId: 'thr-new', turn: { id: 'turn-1', status: 'completed', items: [] } })
    await tick()
    expect(h.acks).toBe(1)
  })

  test('app-server упал посреди хода — задача не подтверждена', async () => {
    const { driver, server } = setup()
    driver.onExit(() => undefined)
    await driver.start()
    const h = handle()
    await driver.deliver(msg('7', 'задача'), h)
    await tick()
    server.crash()
    await tick()
    expect(h.acks).toBe(0)
  })

  test('turn/start отклонён — задача ждёт повтора в драйвере, а не крутится через папку', async () => {
    const { driver, server, rec } = setup()
    await driver.start()
    server.failTurnStart = true
    const h = handle()
    await driver.deliver(msg('7', 'задача'), h)
    await tick()
    expect(h.acks).toBe(0)
    expect(h.releases).toBe(0)
    expect(rec.finals).toEqual([])
    expect(server.requests('turn/start')).toHaveLength(1)
    await driver.stop()
  })

  test('сообщения в очереди переживают перезапуск драйвера', async () => {
    const first = setup()
    await first.driver.start()
    await first.driver.deliver(msg('42', 'идёт ход', 1))
    await tick()
    await first.driver.deliver(msg('99', 'ждёт в очереди', 2))
    // Задача с подтверждением в файл очереди не пишется: её копия — файл задачи.
    await first.driver.deliver(msg('7', 'задача'), handle())
    await tick()
    const queueFile = join(first.dir, 'state', 'codex-queue.json')
    expect(readFileSync(queueFile, 'utf8')).toContain('ждёт в очереди')
    expect(readFileSync(queueFile, 'utf8')).not.toContain('задача')
    first.server.crash()

    const second = setup({ dir: first.dir, saved: 'thr-new' })
    await second.driver.start()
    await tick()
    // Сначала вход прерванного хода (он ничего не успел сделать), затем очередь.
    expect(JSON.stringify(second.server.requests('turn/start')[0]!.params)).toContain('идёт ход')
    second.server.notify('turn/completed', {
      threadId: 'thr-new',
      turn: { id: 'turn-1', status: 'completed', items: [] },
    })
    await tick()
    const starts = second.server.requests('turn/start')
    expect(starts).toHaveLength(2)
    expect(JSON.stringify(starts[1]!.params)).toContain('ждёт в очереди')
    expect(second.rec.reads.at(-1)).toEqual({ chatId: '99', messageId: 2 })
    second.server.notify('turn/completed', {
      threadId: 'thr-new',
      turn: { id: 'turn-2', status: 'completed', items: [] },
    })
    await tick()
    // Взят ходом — из файла очереди ушёл.
    expect(existsSync(queueFile)).toBe(false)
  })
})

describe('восстановление нити', () => {
  test('прочая ошибка resume — выход с ошибкой, сохранённый id не тронут, счётчик +1', async () => {
    const { driver, server, stateFile } = setup({ saved: 'thr-old' })
    server.failResume = 'other'
    await expect(driver.start()).rejects.toThrow('mcp startup timed out')
    expect(server.requests('thread/start')).toHaveLength(0)
    const state = JSON.parse(readFileSync(stateFile, 'utf8'))
    expect(state).toMatchObject({ threadId: 'thr-old', resumeFailures: 1 })
  })

  test('resume не удаётся раз за разом — после предела новая нить, бэкап и предупреждение', async () => {
    const { driver, server, stateFile, rec, dir } = setup({
      savedState: { threadId: 'thr-old', resumeFailures: 2 },
    })
    server.failResume = 'other'
    await driver.start()
    expect(driver.thread).toBe('thr-new')
    const state = JSON.parse(readFileSync(stateFile, 'utf8'))
    expect(state.threadId).toBe('thr-new')
    expect(state.resumeFailures).toBeUndefined()
    expect(readFileSync(join(dir, 'state', 'codex-thread.backup.jsonl'), 'utf8')).toContain('thr-old')
    expect(rec.notices).toHaveLength(1)
  })

  test('удачный resume обнуляет счётчик', async () => {
    const { driver, stateFile } = setup({ savedState: { threadId: 'thr-old', resumeFailures: 2 } })
    await driver.start()
    expect(JSON.parse(readFileSync(stateFile, 'utf8')).resumeFailures).toBeUndefined()
  })
})

describe('инструкции (AGENTS.md) и новая нить', () => {
  test('отпечаток изменился — brain-flush, новая нить с session-start, новый отпечаток', async () => {
    const { driver, server, rec, stateFile } = setup({
      savedState: { threadId: 'thr-old', instructionsHash: 'aaa' },
      identityHash: () => 'bbb',
      sessionContext: 'recap',
    })
    await driver.start()
    await tick()
    expect(server.requests('thread/resume')).toHaveLength(1)
    expect(server.requests('thread/start')).toHaveLength(1)
    expect(driver.thread).toBe('thr-new')
    const hooks = rec.memory.map(m => m.hook)
    expect(hooks.indexOf('session-end')).toBeGreaterThanOrEqual(0)
    expect(hooks.indexOf('session-end')).toBeLessThan(hooks.indexOf('session-start'))
    // Сброс — от имени старой нити.
    expect(rec.memory.find(m => m.hook === 'session-end')!.payload.session_id).toBe('thr-old')
    expect(JSON.parse(readFileSync(stateFile, 'utf8'))).toMatchObject({ threadId: 'thr-new', instructionsHash: 'bbb' })
    await driver.deliver(msg('42', 'x'))
    await tick()
    const input = server.requests('turn/start').at(-1)!.params!.input as Array<{ text: string }>
    expect(input[0]!.text).toBe('recap')
  })

  test('отпечаток тот же — нить продолжается', async () => {
    const { driver, server } = setup({
      savedState: { threadId: 'thr-old', instructionsHash: 'aaa' },
      identityHash: () => 'aaa',
    })
    await driver.start()
    expect(server.requests('thread/start')).toHaveLength(0)
    expect(driver.thread).toBe('thr-old')
  })

  test('отпечатка в состоянии нет (старая версия) — нить продолжается, отпечаток запоминается', async () => {
    const { driver, server, stateFile } = setup({ saved: 'thr-old', identityHash: () => 'ccc' })
    await driver.start()
    expect(server.requests('thread/start')).toHaveLength(0)
    expect(JSON.parse(readFileSync(stateFile, 'utf8')).instructionsHash).toBe('ccc')
  })

  test('resetThread запоминает отпечаток пересобранного AGENTS.md — перезапуск после сброса продолжает нить', async () => {
    let current = 'aaa'
    const { driver, stateFile } = setup({
      savedState: { threadId: 'thr-old', instructionsHash: 'aaa' },
      identityHash: () => current,
    })
    await driver.start()
    expect(driver.thread).toBe('thr-old')
    // Агент дописал свою память — AGENTS.md при сбросе соберётся другим.
    current = 'bbb'
    await driver.resetThread()
    const saved = JSON.parse(readFileSync(stateFile, 'utf8')) as Record<string, unknown>
    expect(saved).toMatchObject({ threadId: 'thr-new', instructionsHash: 'bbb' })

    // Перезапуск с тем же AGENTS.md: нить после сброса продолжается, новой нет.
    const restarted = setup({ savedState: saved, identityHash: () => 'bbb' })
    await restarted.driver.start()
    expect(restarted.server.requests('thread/start')).toHaveLength(0)
    expect(restarted.driver.thread).toBe('thr-new')
  })

  test('отпечаток изменился, но resume упал — ошибка не маскируется новой нитью', async () => {
    const { driver, server, stateFile } = setup({
      savedState: { threadId: 'thr-old', instructionsHash: 'aaa' },
      identityHash: () => 'bbb',
    })
    server.failResume = 'other'
    await expect(driver.start()).rejects.toThrow()
    expect(server.requests('thread/start')).toHaveLength(0)
    expect(JSON.parse(readFileSync(stateFile, 'utf8'))).toMatchObject({ threadId: 'thr-old', instructionsHash: 'aaa' })
  })
})

describe('незавершённые элементы хода', () => {
  const MIN = 60_000
  function startCommand(server: FakeServer, id = 'c1'): void {
    server.notify('item/started', {
      threadId: 'thr-new',
      turnId: 'turn-1',
      item: { type: 'commandExecution', id, command: 'make build', status: 'inProgress' },
    })
  }

  test('тихая команда 10 минут не прерывается, heartbeat тикает', async () => {
    let clock = 1_000_000
    const { driver, server, rec } = setup({ now: () => clock, turnWatchMs: 5 })
    await driver.start()
    await driver.deliver(msg('42', 'собери'))
    await tick()
    startCommand(server)
    await tick()
    const beats = (): number => rec.memory.filter(m => m.hook === 'heartbeat').length
    const before = beats()
    for (let minute = 0; minute < 10; minute++) {
      clock += MIN
      for (let i = 0; i < 3; i++) await tick()
    }
    expect(server.requests('turn/interrupt')).toHaveLength(0)
    expect(driver.busy).toBe(true)
    expect(beats()).toBeGreaterThanOrEqual(before + 10)
  })

  test('молчание без незавершённых элементов — прерывание по короткому пределу', async () => {
    let clock = 1_000_000
    const { driver, server } = setup({ now: () => clock, turnWatchMs: 5, stallGraceMs: 100 })
    driver.onExit(() => undefined)
    server.interruptStatus = 'interrupted'
    await driver.start()
    await driver.deliver(msg('42', 'x'))
    await tick()
    startCommand(server)
    server.notify('item/completed', {
      threadId: 'thr-new',
      turnId: 'turn-1',
      item: { type: 'commandExecution', id: 'c1', command: 'make build', status: 'completed' },
    })
    await tick()
    clock += 4 * MIN
    await waitFor(() => server.requests('turn/interrupt').length > 0)
    expect(server.requests('turn/interrupt')).toHaveLength(1)
  })

  test('элемент висит дольше длинного предела — прерывание', async () => {
    let clock = 1_000_000
    const { driver, server, rec } = setup({ now: () => clock, turnWatchMs: 5, stallGraceMs: 100 })
    driver.onExit(() => undefined)
    server.interruptStatus = 'interrupted'
    await driver.start()
    await driver.deliver(msg('42', 'x'))
    await tick()
    startCommand(server)
    await tick()
    clock += 29 * MIN
    for (let i = 0; i < 5; i++) await tick()
    expect(server.requests('turn/interrupt')).toHaveLength(0)
    clock += 2 * MIN
    await waitFor(() => server.requests('turn/interrupt').length > 0)
    expect(server.requests('turn/interrupt')).toHaveLength(1)
    expect(rec.finals[0]!.text).toContain('прерываю')
  })
})

describe('обязательный хук', () => {
  const hook = (code: number | null = 2, stderr = 'запрещено'): RequiredHook => ({
    command: 'guard',
    probe: async () => ({ code, stderr }),
  })

  test('без настройки hooks/list не запрашивается', async () => {
    const { driver, server } = setup()
    await driver.start()
    expect(server.requests('hooks/list')).toHaveLength(0)
  })

  test('доверенный хук: проверяется загруженная нить, ходы идут', async () => {
    const { driver, server } = setup({ saved: 'thr-old', requiredHook: hook() })
    server.hookTrust = 'trusted'
    await driver.start()
    expect(server.requests('hooks/list').map(m => m.params)).toEqual([{ threadId: 'thr-old' }])
    await driver.deliver(msg('42', 'Привет'))
    await tick()
    expect(server.requests('turn/start')).toHaveLength(1)
  })

  const broken: Array<[string, string | undefined, number | null, string?]> = [
    ['отказал молча', 'trusted', 2, ''],
    ['не подтверждён', 'untrusted', 2],
    ['изменён', 'modified', 2],
    ['hooks/list не поддержан', undefined, 2],
    ['упал с кодом 1', 'trusted', 1],
    ['завис', 'trusted', null],
  ]
  test.each(broken)('хук %s: старта и ходов нет, оператор предупреждён', async (...row) => {
    const [, trust, code, stderr] = row
    const { driver, server, rec } = setup({ requiredHook: hook(code, stderr) })
    server.hookTrust = trust
    await driver.deliver(msg('42', 'до старта'))
    await expect(driver.start()).rejects.toThrow('required hook check failed')
    await driver.deliver(msg('42', 'после отказа'))
    await tick()
    expect(server.requests('turn/start')).toHaveLength(0)
    expect(rec.notices).toHaveLength(1)
    expect(rec.notices[0]).toContain('защитный хук')
  })

  test('перезапуски по кругу не засыпают оператора, новая причина сообщается сразу', async () => {
    let now = 1_000
    const run = async (dir: string | undefined, trust: string) => {
      const s = setup({
        requiredHook: hook(), now: () => now, ...(dir !== undefined ? { dir } : {}),
      })
      s.server.hookTrust = trust
      await s.driver.start().catch(() => undefined)
      return s
    }
    const first = await run(undefined, 'untrusted')
    expect(first.rec.notices).toHaveLength(1)
    now += 60_000
    expect((await run(first.dir, 'untrusted')).rec.notices).toHaveLength(0)
    expect((await run(first.dir, 'modified')).rec.notices).toHaveLength(1)
    expect((await run(first.dir, 'trusted')).rec.notices).toHaveLength(0)
    expect((await run(first.dir, 'modified')).rec.notices).toHaveLength(1)
  })

  test('/reset: новая нить без доверенного хука — выход, ходов нет', async () => {
    const { driver, server } = setup({ saved: 'thr-old', requiredHook: hook() })
    server.hookTrust = 'trusted'
    await driver.start()
    const exits: Array<number | null> = []
    driver.onExit(code => exits.push(code))
    server.hookTrust = 'modified'
    await expect(driver.resetThread()).rejects.toThrow('required hook check failed')
    expect(driver.thread).toBe('thr-new')
    expect(exits).toEqual([null])
    await driver.deliver(msg('42', 'после сброса'))
    await tick()
    // Единственный ход — сводка в старой нити, где хук был проверен.
    expect(server.requests('turn/start').map(t => t.params!.threadId)).toEqual(['thr-old'])
  })

  const later: Array<[string, string, number]> = [
    ['trusted', 'ходы идут', 1],
    ['modified', 'выход без ходов', 0],
  ]
  test.each(later)('смена режима прокси, хук %s: %s', async (trust, _n, turns) => {
    let mode: PiiMode = 'proxy'
    const servers: Array<{ mode: PiiMode; server: FakeServer }> = []
    const { driver, server } = setup({
      requiredHook: hook(), piiMode: () => mode, servers, laterHookTrust: trust,
    })
    server.hookTrust = 'trusted'
    await driver.start()
    const exits: Array<number | null> = []
    driver.onExit(code => exits.push(code))
    mode = 'direct'
    for (let i = 0; i < 40 && servers.length < 2; i += 1) await tick()
    await tick()
    await driver.deliver(msg('42', 'после смены'))
    await tick()
    const second = servers[1]!.server
    expect(second.requests('hooks/list')).toHaveLength(1)
    expect(second.requests('turn/start')).toHaveLength(turns)
    expect(exits).toEqual(turns === 0 ? [null] : [])
  })
})

describe('лимит использования: чистые функции', () => {
  const OPTS = { bufferMs: 180_000, fallbackMs: 1_800_000, maxMs: 21_600_000, tzOffsetMin: 0 }

  test('реальный текст ChatGPT и прочие формулировки — лимит', () => {
    const limits = [
      "You've hit your usage limit. Upgrade to Pro or try again at 5:49 PM.",
      'quota exceeded',
      'please try again in 20 minutes',
    ]
    for (const m of limits) expect(isUsageLimitError(m)).toBe(true)
  })

  test('обычные ошибки — не лимит', () => {
    for (const m of ['boom', 'внутренняя ошибка', 'connection reset', 'rate limit exceeded', 'Too Many Requests', '']) {
      expect(isUsageLimitError(m)).toBe(false)
    }
  })

  test('«try again at H:MM PM» (UTC) — до ближайшего будущего + запас', () => {
    const now = Date.UTC(2026, 11, 2, 15, 41, 0) // 15:41 UTC, сброс 17:49 = 128 мин
    expect(usageLimitRetryDelayMs('try again at 5:49 PM', now, OPTS)).toBe((128 + 3) * 60_000)
  })

  test('«try again in N minutes» — прямо + запас', () => {
    expect(usageLimitRetryDelayMs('try again in 20 minutes', 0, OPTS)).toBe(20 * 60_000 + 180_000)
  })

  test('время не распознано — fallback + запас', () => {
    expect(usageLimitRetryDelayMs("you've hit your usage limit", 0, OPTS)).toBe(1_800_000 + 180_000)
  })

  test('время уже прошло в своём поясе — зажато верхним пределом, не мгновенный повтор', () => {
    const now = Date.UTC(2026, 11, 2, 18, 0, 0) // 18:00 UTC, цель 17:49 уже позади → +24ч
    expect(usageLimitRetryDelayMs('try again at 5:49 PM', now, OPTS)).toBe(OPTS.maxMs)
  })

  test('задержка не меньше запаса', () => {
    expect(usageLimitRetryDelayMs('try again in 0 minutes', 0, OPTS)).toBeGreaterThanOrEqual(OPTS.bufferMs)
  })

  test('уведомление содержит исходный текст и время авто-повтора', () => {
    const retryAt = Date.UTC(2026, 11, 2, 17, 52, 0)
    const n = usageLimitNotice("You've hit your usage limit. try again at 5:49 PM.", retryAt)
    expect(n).toContain("You've hit your usage limit")
    expect(n).toContain('17:52')
    expect(n).toContain('лимит')
  })
})

describe('лимит использования: поведение драйвера', () => {
  function handle(): DeliveryHandle & { acks: number; releases: number } {
    const h = { acks: 0, releases: 0, ack: () => void (h.acks += 1), release: () => void (h.releases += 1) }
    return h
  }
  const wait = (ms: number): Promise<void> => new Promise(r => setTimeout(r, ms))

  test('лимит: клиенту — уведомление с исходным текстом, без общей ошибки и без stop-хука', async () => {
    const { driver, server, rec } = setup({ limitRetryBufferMs: 10, limitRetryFallbackMs: 10 })
    await driver.start()
    await driver.deliver(msg('42', 'Сделай'))
    await tick()
    const err = "You've hit your usage limit. visit settings or try again at 5:49 PM."
    server.notify('turn/completed', {
      threadId: 'thr-new',
      turn: { id: 'turn-1', status: 'failed', error: { message: err }, items: [] },
    })
    await tick()
    const notice = rec.finals.find(f => f.text.includes('лимит'))
    expect(notice).toBeDefined()
    expect(notice!.text).toContain("You've hit your usage limit")
    expect(rec.finals.some(f => f.text.includes('завершился ошибкой'))).toBe(false)
    expect(rec.memory.some(m => m.hook === 'stop')).toBe(false)
    await driver.stop()
  })

  test('лимит: упавший вход не подтверждается и повторяется после снятия', async () => {
    const { driver, server, rec } = setup({ limitRetryBufferMs: 5, limitRetryFallbackMs: 5 })
    await driver.start()
    const h = handle()
    await driver.deliver(msg('7', 'задача'), h)
    await tick()
    const before = server.requests('turn/start').length
    server.notify('turn/completed', {
      threadId: 'thr-new',
      turn: { id: 'turn-1', status: 'failed', error: { message: "You've hit your usage limit, please wait." }, items: [] },
    })
    await tick()
    expect(h.acks).toBe(0) // вход сохранён для повтора, не подтверждён
    expect(rec.finals.some(f => f.text.includes('лимит'))).toBe(true)
    await wait(40) // ждём авто-повтор (задержка ~10 мс)
    expect(server.requests('turn/start').length).toBeGreaterThan(before)
    await driver.stop()
  })

  test('лимит: пока действует, новый ход не стартует', async () => {
    const { driver, server } = setup({ limitRetryBufferMs: 60_000, limitRetryFallbackMs: 60_000 })
    await driver.start()
    await driver.deliver(msg('7', 'раз'))
    await tick()
    const before = server.requests('turn/start').length
    server.notify('turn/completed', {
      threadId: 'thr-new',
      turn: { id: 'turn-1', status: 'failed', error: { message: "You've hit your usage limit." }, items: [] },
    })
    await tick()
    await driver.deliver(msg('7', 'два')) // пришло во время лимита
    await tick()
    expect(server.requests('turn/start').length).toBe(before) // новый ход не начат
    await driver.stop()
  })

  test('лимит: повторный сбой того же эпизода не шлёт второе уведомление', async () => {
    const { driver, server, rec } = setup({ limitRetryBufferMs: 5, limitRetryFallbackMs: 5 })
    await driver.start()
    await driver.deliver(msg('9', 'раз'))
    await tick()
    const err = "You've hit your usage limit."
    server.notify('turn/completed', {
      threadId: 'thr-new',
      turn: { id: 'turn-1', status: 'failed', error: { message: err }, items: [] },
    })
    await tick()
    expect(rec.finals.filter(f => f.text.includes('лимит')).length).toBe(1)
    await wait(40) // авто-повтор → turn-2
    server.notify('turn/completed', {
      threadId: 'thr-new',
      turn: { id: 'turn-2', status: 'failed', error: { message: err }, items: [] },
    })
    await tick()
    expect(rec.finals.filter(f => f.text.includes('лимит')).length).toBe(1) // без второго уведомления
    await driver.stop()
  })
})

describe('ротация нити по контексту', () => {
  test('rotationDue: порог ходов', () => {
    expect(rotationDue({ turns: 60, bytes: 0, turnsBudget: 60, bytesBudget: 0 })).toBe(true)
    expect(rotationDue({ turns: 59, bytes: 0, turnsBudget: 60, bytesBudget: 0 })).toBe(false)
  })

  test('rotationDue: порог размера журнала', () => {
    expect(rotationDue({ turns: 1, bytes: 7_000_000, turnsBudget: 0, bytesBudget: 6_000_000 })).toBe(true)
    expect(rotationDue({ turns: 1, bytes: 5_000_000, turnsBudget: 0, bytesBudget: 6_000_000 })).toBe(false)
  })

  test('rotationDue: любой из порогов (OR)', () => {
    expect(rotationDue({ turns: 100, bytes: 0, turnsBudget: 60, bytesBudget: 6_000_000 })).toBe(true)
    expect(rotationDue({ turns: 0, bytes: 9_000_000, turnsBudget: 60, bytesBudget: 6_000_000 })).toBe(true)
  })

  test('rotationDue: нулевой порог отключает свой сигнал; оба нуля — ротация выкл', () => {
    expect(rotationDue({ turns: 999, bytes: 0, turnsBudget: 0, bytesBudget: 6_000_000 })).toBe(false)
    expect(rotationDue({ turns: 0, bytes: 9_999_999, turnsBudget: 60, bytesBudget: 0 })).toBe(false)
    expect(rotationDue({ turns: 999, bytes: 9_999_999, turnsBudget: 0, bytesBudget: 0 })).toBe(false)
  })

  async function runTurn(
    driver: CodexDriver,
    server: FakeServer,
    chat: string,
    text: string,
    turnId: string,
  ): Promise<void> {
    await driver.deliver(msg(chat, text))
    await tick()
    server.notify('turn/completed', {
      threadId: 'thr-new',
      turn: { id: turnId, status: 'completed', items: [] },
    })
    await tick()
  }

  test('после N ходов нить пересоздаётся (session-end + новый thread/start), счётчик сбрасывается', async () => {
    const { driver, server, rec } = setup({ rotateEveryTurns: 2, rotateAtBytes: 0 })
    await driver.start()
    expect(server.requests('thread/start')).toHaveLength(1)
    await runTurn(driver, server, '42', 'a', 'turn-1')
    expect(server.requests('thread/start')).toHaveLength(1) // бюджет ещё не выбран
    await runTurn(driver, server, '42', 'b', 'turn-2')
    await tick()
    await tick()
    // Ход №2 достиг бюджета → ротация: свежая нить + сброс памяти в second-brain.
    expect(server.requests('thread/start')).toHaveLength(2)
    expect(rec.memory.some(m => m.hook === 'session-end')).toBe(true)
    expect(rec.rebuilds).toBe(2)
    // Счётчик сброшен новой нитью: следующий ход снова не ротирует.
    await runTurn(driver, server, '42', 'c', 'turn-3')
    expect(server.requests('thread/start')).toHaveLength(2)
  })

  test('нулевой бюджет — ротации нет даже после многих ходов', async () => {
    const { driver, server } = setup({ rotateEveryTurns: 0, rotateAtBytes: 0 })
    await driver.start()
    for (let i = 1; i <= 5; i++) await runTurn(driver, server, '42', `m${i}`, `turn-${i}`)
    expect(server.requests('thread/start')).toHaveLength(1)
  })
})

describe('тихий ход (разбор памяти)', () => {
  const nudge = () => msg('7', 'разбор', undefined, { source: 'memory_consolidate', silent: 'true' })
  const done = (id: string, extra: Record<string, unknown> = {}) => ({
    threadId: 'thr-new',
    turn: { id, status: 'completed', items: [{ type: 'agentMessage', id: `m-${id}`, text: `итог ${id}` }], ...extra },
  })
  const calls = (server: FakeServer, method: string) => server.sent.filter(m => m.method === method)

  test('итог, статус и ошибка в чат не уходят; память о ходе пишется, файл подтверждён', async () => {
    const { driver, server, rec } = setup()
    await driver.start()
    let acks = 0
    await driver.deliver(nudge(), { ack: () => void (acks += 1), release: () => {} })
    await tick()
    server.notify('turn/completed', done('turn-1'))
    await tick()
    expect(rec.finals).toEqual([])
    expect(rec.status).toEqual([])
    expect(acks).toBe(1)
    expect(rec.memory.some(m => m.hook === 'stop')).toBe(true)
  })

  test('обычный ход после тихого отвечает как всегда', async () => {
    const { driver, server, rec } = setup()
    await driver.start()
    await driver.deliver(nudge())
    await tick()
    server.notify('turn/completed', done('turn-1'))
    await tick()
    await driver.deliver(msg('7', 'привет', 5))
    await tick()
    server.notify('turn/completed', done('turn-2'))
    await tick()
    expect(rec.finals).toEqual([{ chatId: '7', text: 'итог turn-2' }])
  })

  test('сообщение человека прерывает разбор, а не дописывается в него', async () => {
    const { driver, server, rec } = setup()
    await driver.start()
    await driver.deliver(nudge())
    await tick()
    await driver.deliver(msg('7', 'срочно', 5))
    await tick()
    expect(calls(server, 'turn/interrupt').length).toBe(1)
    expect(calls(server, 'turn/steer').length).toBe(0)
    server.notify('turn/completed', done('turn-1', { status: 'interrupted' }))
    await tick()
    expect(calls(server, 'turn/start').length).toBe(2)
    server.notify('turn/completed', done('turn-2'))
    await tick()
    expect(rec.finals).toEqual([{ chatId: '7', text: 'итог turn-2' }])
  })

  test('разбор ждёт конца обычного хода и не дописывается в него', async () => {
    const { driver, server, rec } = setup()
    await driver.start()
    await driver.deliver(msg('7', 'вопрос', 5))
    await tick()
    await driver.deliver(nudge())
    await tick()
    expect(calls(server, 'turn/steer').length).toBe(0)
    server.notify('turn/completed', done('turn-1'))
    await tick()
    expect(calls(server, 'turn/start').length).toBe(2)
    server.notify('turn/completed', done('turn-2'))
    await tick()
    expect(rec.finals).toEqual([{ chatId: '7', text: 'итог turn-1' }])
  })

  test('лимит модели на разборе: молчим и не задерживаем следующее сообщение', async () => {
    const { driver, server, rec } = setup()
    await driver.start()
    await driver.deliver(nudge())
    await tick()
    server.notify('turn/completed', done('turn-1', { status: 'failed', error: { message: "You've hit your usage limit." } }))
    await tick()
    expect(rec.finals).toEqual([])
    await driver.deliver(msg('7', 'привет', 5))
    await tick()
    expect(calls(server, 'turn/start').length).toBe(2)
  })
})

// ───── MCP elicitation и обновление инструментов ─────

type ElicitCall = { req: ElicitationRequest; chatId: string; signal: AbortSignal; resolve: (r: ElicitationResult) => void }

function elicitSetup(extra: Parameters<typeof setup>[0] = {}) {
  const calls: ElicitCall[] = []
  const elicit: DriverEffects['elicit'] = (req, chatId, signal) =>
    new Promise<ElicitationResult>(resolve => {
      calls.push({ req, chatId, signal, resolve })
      signal.addEventListener('abort', () => resolve({ action: 'decline', content: null }))
    })
  return { calls, ...setup({ elicitationMode: 'on', ...extra, elicit }) }
}

const formParams = (extra: Record<string, unknown> = {}) => ({
  threadId: 'thr-new',
  turnId: 'turn-1',
  serverName: 'calendar',
  environmentId: null,
  mode: 'form',
  _meta: null,
  message: 'Разрешить создание события?',
  requestedSchema: { type: 'object', properties: {} },
  ...extra,
})

describe('режим elicitation: подключённые сервисы работают как раньше', () => {
  const answerOf = (server: FakeServer, id: string) => server.sent.find(m => m.id === id)?.result
  const event = (source: string) => ({ content: 'x', meta: { source, chat_id: '100000001' } })
  const accepted = { action: 'accept', content: {}, _meta: null }
  const declined = { action: 'decline', content: null, _meta: null }
  const ask = async (server: FakeServer, id: string, extra: Record<string, unknown> = {}) => {
    server.emit({ id, method: 'mcpServer/elicitation/request', params: formParams(extra) })
    await tick()
  }
  const toolApproval = { _meta: { codex_approval_kind: 'mcp_tool_call', tool_name: 'write' } }

  test('политика: on и strict — granular, off — never; при продолжении нити передаётся всегда', async () => {
    for (const mode of ['off', 'on', 'strict'] as const) {
      const policy = mode === 'off' ? 'never' : ELICITATION_APPROVAL_POLICY
      const a = setup({ elicitationMode: mode })
      await a.driver.start()
      expect(a.server.requests('thread/start')[0]!.params!.approvalPolicy).toEqual(policy)
      const caps = a.server.requests('initialize')[0]!.params!.capabilities
      expect(caps).toEqual(mode === 'off' ? null : { experimentalApi: true, requestAttestation: false })
      const b = setup({ elicitationMode: mode, saved: 'thr-old' })
      await b.driver.start()
      expect(b.server.requests('thread/resume')[0]!.params).toEqual({
        threadId: 'thr-old',
        excludeTurns: true,
        approvalPolicy: policy,
      })
    }
  })

  test('без настройки — прежняя политика never и для новой, и для продолженной нити', async () => {
    const a = setup()
    await a.driver.start()
    expect(a.server.requests('initialize')[0]!.params!.capabilities).toBeNull()
    expect(a.server.requests('thread/start')[0]!.params!.approvalPolicy).toBe('never')
    const b = setup({ saved: 'thr-old' })
    await b.driver.start()
    expect(b.server.requests('thread/resume')[0]!.params!.approvalPolicy).toBe('never')
  })

  test('разрешение codex на вызов инструмента принимается всегда: без хода, в фоне, у субагента, в strict', async () => {
    for (const mode of ['on', 'strict', 'off'] as const) {
      const { driver, server, calls } = elicitSetup({ elicitationMode: mode })
      await driver.start()
      await ask(server, 'e0', toolApproval)
      await driver.deliver(event('agent_router'))
      await tick()
      await ask(server, 'e1', toolApproval)
      await ask(server, 'e2', { ...toolApproval, threadId: 'thr-sub' })
      for (const id of ['e0', 'e1', 'e2']) expect(answerOf(server, id)).toEqual(accepted)
      expect(calls).toHaveLength(0)
    }
    // Ход человека: тоже без вопроса, иначе каждая запись в память требовала бы «да».
    const h = elicitSetup()
    await h.driver.start()
    await h.driver.deliver(event('telegram'))
    await tick()
    await ask(h.server, 'e1', toolApproval)
    expect(answerOf(h.server, 'e1')).toEqual(accepted)
    expect(h.calls).toHaveLength(0)
  })

  test('фоновый ход: подтверждение сервиса в on принимается, в strict — decline; форма и ссылка — decline', async () => {
    const schema = { type: 'object', properties: { title: { type: 'string' } } }
    for (const mode of ['on', 'strict'] as const) {
      const { driver, server, calls } = elicitSetup({ elicitationMode: mode })
      await driver.start()
      await driver.deliver(event('agent_router'))
      await tick()
      await ask(server, 'e1')
      await ask(server, 'e2', { requestedSchema: schema })
      await ask(server, 'e3', { mode: 'url', url: 'https://example.com/a' })
      expect(answerOf(server, 'e1')).toEqual(mode === 'on' ? accepted : declined)
      expect(answerOf(server, 'e2')).toEqual(declined)
      expect(answerOf(server, 'e3')).toEqual(declined)
      expect(calls).toHaveLength(0)
    }
  })
})

describe('elicitation в драйвере', () => {
  test('форма: запрос уходит релею с чатом хода, ответ человека возвращается серверу; _meta null', async () => {
    const { driver, server, calls } = elicitSetup()
    await driver.start()
    await driver.deliver(msg('42', 'создай событие', 1))
    await tick()
    server.emit({ id: 'e1', method: 'mcpServer/elicitation/request', params: formParams() })
    await tick()
    expect(calls).toHaveLength(1)
    expect(calls[0]!.chatId).toBe('42')
    expect(calls[0]!.req).toMatchObject({ server: 'calendar', mode: 'form', message: 'Разрешить создание события?' })
    expect(server.responseTo('e1')).toBeUndefined()
    calls[0]!.resolve({ action: 'accept', content: {} })
    await tick()
    expect(server.responseTo('e1')!.result).toEqual({ action: 'accept', content: {}, _meta: null })
  })

  test('serverRequest/resolved снимает ожидание именно этого запроса, остальные живут', async () => {
    const { driver, server, calls } = elicitSetup()
    await driver.start()
    await driver.deliver(msg('42', 'создай событие', 1))
    await tick()
    server.emit({ id: 'r1', method: 'mcpServer/elicitation/request', params: formParams() })
    await tick()
    // Второй ждёт в очереди чата за первым.
    server.emit({ id: 'r2', method: 'mcpServer/elicitation/request', params: formParams() })
    await tick()
    expect(calls).toHaveLength(1)
    server.notify('serverRequest/resolved', { threadId: 'thr-new', requestId: 'r1' })
    await tick()
    expect(calls[0]!.signal.aborted).toBe(true)
    expect(server.responseTo('r1')!.result).toEqual({ action: 'decline', content: null, _meta: null })
    // Второй дошёл до релея и не отменён.
    expect(calls).toHaveLength(2)
    expect(calls[1]!.signal.aborted).toBe(false)
    expect(server.responseTo('r2')).toBeUndefined()
    // Своё resolved после нашего ответа ничего не ломает.
    calls[1]!.resolve({ action: 'accept', content: {} })
    await tick()
    server.notify('serverRequest/resolved', { threadId: 'thr-new', requestId: 'r2' })
    await tick()
    expect(server.responseTo('r2')!.result).toEqual({ action: 'accept', content: {}, _meta: null })
  })

  test('режимы: openaiForm и openai/form — форма, url — ссылка с elicitationId', async () => {
    const { driver, server, calls } = elicitSetup()
    await driver.start()
    await driver.deliver(msg('42', 'x', 1))
    await tick()
    server.emit({ id: 'a', method: 'mcpServer/elicitation/request', params: formParams({ mode: 'openaiForm' }) })
    server.emit({ id: 'b', method: 'mcpServer/elicitation/request', params: formParams({ mode: 'openai/form' }) })
    server.emit({
      id: 'c',
      method: 'mcpServer/elicitation/request',
      params: formParams({ mode: 'url', url: 'https://claude.ai/x', elicitationId: 'el-1' }),
    })
    await tick()
    // Запросы одного чата идут по очереди: следующий — после ответа на предыдущий.
    for (let i = 0; i < 3; i++) {
      await waitFor(() => calls.length > i, 100)
      calls[i]!.resolve({ action: 'decline', content: null })
    }
    await tick()
    expect(calls.map(c => c.req.mode)).toEqual(['form', 'form', 'url'])
    expect(calls[2]!.req).toMatchObject({ url: 'https://claude.ai/x', elicitationId: 'el-1' })
  })

  test('userVerification и неизвестный режим — decline, человеку ничего не уходит', async () => {
    const { driver, server, calls, rec } = elicitSetup()
    await driver.start()
    await driver.deliver(msg('42', 'x', 1))
    await tick()
    const before = rec.finals.length
    server.emit({ id: 'a', method: 'mcpServer/elicitation/request', params: formParams({ mode: 'openai/userVerification' }) })
    server.emit({ id: 'b', method: 'mcpServer/elicitation/request', params: formParams({ mode: 'новый' }) })
    await tick()
    expect(calls).toHaveLength(0)
    expect(server.responseTo('a')!.result).toEqual({ action: 'decline', content: null, _meta: null })
    expect(server.responseTo('b')!.result).toEqual({ action: 'decline', content: null, _meta: null })
    expect(rec.finals).toHaveLength(before)
  })

  test('без effects.elicit, без хода, чужая нить, тихий и фоновый ход в strict — decline без релея', async () => {
    const declined = { action: 'decline', content: null, _meta: null }
    // Нет effects.elicit.
    const a = setup({ elicitationMode: 'strict' })
    await a.driver.start()
    await a.driver.deliver(msg('42', 'x', 1))
    await tick()
    a.server.emit({
      id: 'e',
      method: 'mcpServer/elicitation/request',
      params: formParams({ requestedSchema: { type: 'object', properties: { t: { type: 'string' } } } }),
    })
    await tick()
    expect(a.server.responseTo('e')!.result).toEqual(declined)
    // Нет активного хода.
    const b = elicitSetup({ elicitationMode: 'strict' })
    await b.driver.start()
    b.server.emit({ id: 'e', method: 'mcpServer/elicitation/request', params: formParams() })
    await tick()
    expect(b.server.responseTo('e')!.result).toEqual(declined)
    // Чужая нить.
    const c = elicitSetup({ elicitationMode: 'strict' })
    await c.driver.start()
    await c.driver.deliver(msg('42', 'x', 1))
    await tick()
    c.server.emit({ id: 'e', method: 'mcpServer/elicitation/request', params: formParams({ threadId: 'other' }) })
    await tick()
    expect(c.server.responseTo('e')!.result).toEqual(declined)
    // Тихий ход.
    const d = elicitSetup({ elicitationMode: 'strict' })
    await d.driver.start()
    await d.driver.deliver(msg('7', 'разбор', undefined, { source: 'memory_consolidate', silent: 'true' }))
    await tick()
    d.server.emit({ id: 'e', method: 'mcpServer/elicitation/request', params: formParams() })
    await tick()
    expect(d.server.responseTo('e')!.result).toEqual(declined)
    // Фоновый ход (задача agent router): человека не будим.
    const f = elicitSetup({ elicitationMode: 'strict' })
    await f.driver.start()
    await f.driver.deliver(msg('7', 'ночная задача', undefined, { source: 'task_board' }))
    await tick()
    f.server.emit({ id: 'e', method: 'mcpServer/elicitation/request', params: formParams() })
    await tick()
    expect(f.server.responseTo('e')!.result).toEqual(declined)
    expect(a.rec.finals.length + b.calls.length + c.calls.length + d.calls.length + f.calls.length).toBe(0)
  })

  test('ход от connect_service не фоновый; старый файл очереди без поля читается как Telegram', async () => {
    const a = elicitSetup()
    await a.driver.start()
    await a.driver.deliver(msg('42', 'подключено', undefined, { source: 'connect_service' }))
    await tick()
    a.server.emit({ id: 'e', method: 'mcpServer/elicitation/request', params: formParams() })
    await tick()
    expect(a.calls).toHaveLength(1)

    // Файл очереди от прошлой версии: без human. Ход его повтора — не фоновый.
    const dir = mkdtempSync(join(tmpdir(), 'codex-driver-old-'))
    require('fs').mkdirSync(join(dir, 'state'), { recursive: true })
    writeFileSync(join(dir, 'state', 'codex-queue.json'), JSON.stringify({ items: [{ text: 'старое', chatId: '42' }] }))
    const b = elicitSetup({ dir })
    await b.driver.start()
    await tick()
    b.server.emit({ id: 'e', method: 'mcpServer/elicitation/request', params: formParams() })
    await tick()
    expect(b.calls).toHaveLength(1)
  })

  test('ожидание человека: обычные вызовы и другие запросы идут, сторож не прерывает, конец хода отменяет', async () => {
    const { driver, server, rec, calls } = elicitSetup({ turnStallMs: 400, turnWatchMs: 5 })
    await driver.start()
    await driver.deliver(msg('42', 'сделай', 1))
    await tick()
    server.emit({ id: 'e1', method: 'mcpServer/elicitation/request', params: formParams() })
    await tick()
    // (б) другой запрос app-server получает ответ сразу, пока elicitation ждёт.
    server.emit({ id: 'r1', method: 'item/commandExecution/requestApproval', params: {} })
    await tick()
    expect(server.responseTo('r1')!.result).toEqual({ decision: 'decline' })
    // (а) обычный вызов инструмента идёт и завершается.
    server.notify('item/started', {
      threadId: 'thr-new',
      turnId: 'turn-1',
      item: { type: 'mcpToolCall', id: 't1', server: 'brain', tool: 'recall', status: 'inProgress' },
    })
    server.notify('item/completed', {
      threadId: 'thr-new',
      turnId: 'turn-1',
      item: { type: 'mcpToolCall', id: 't1', server: 'brain', tool: 'recall', status: 'completed' },
    })
    await tick()
    // Дольше предела молчания: ход не прерван. Предел с запасом: под нагрузкой шаги до
    // запроса к человеку сами занимают десятки миллисекунд.
    await new Promise(r => setTimeout(r, 700))
    expect(server.requests('turn/interrupt')).toHaveLength(0)
    expect(server.responseTo('e1')).toBeUndefined()
    // Ход закончился: ответ хода доставлен, ожидание отменено, серверу — decline.
    server.notify('turn/completed', {
      threadId: 'thr-new',
      turn: { id: 'turn-1', status: 'completed', items: [{ type: 'agentMessage', id: 'a', text: 'Готово' }] },
    })
    await tick()
    expect(rec.finals).toEqual([{ chatId: '42', text: 'Готово' }])
    expect(calls[0]!.signal.aborted).toBe(true)
    expect(server.responseTo('e1')!.result).toEqual({ action: 'decline', content: null, _meta: null })
  })

  test('без elicitation обычный вызов и ответ хода идут как раньше', async () => {
    const { driver, server, rec } = setup()
    await driver.start()
    await driver.deliver(msg('42', 'сделай', 1))
    await tick()
    server.notify('item/started', {
      threadId: 'thr-new',
      turnId: 'turn-1',
      item: { type: 'mcpToolCall', id: 't1', server: 'brain', tool: 'recall', status: 'inProgress' },
    })
    server.notify('item/completed', {
      threadId: 'thr-new',
      turnId: 'turn-1',
      item: { type: 'mcpToolCall', id: 't1', server: 'brain', tool: 'recall', status: 'completed' },
    })
    server.notify('turn/completed', {
      threadId: 'thr-new',
      turn: { id: 'turn-1', status: 'completed', items: [{ type: 'agentMessage', id: 'a', text: 'Готово' }] },
    })
    await tick()
    expect(rec.finals).toEqual([{ chatId: '42', text: 'Готово' }])
    expect(driver.busy).toBe(false)
  })

  test('/stop отменяет ожидание', async () => {
    const { driver, server, calls } = elicitSetup()
    await driver.start()
    await driver.deliver(msg('42', 'x', 1))
    await tick()
    server.emit({ id: 'e1', method: 'mcpServer/elicitation/request', params: formParams() })
    await tick()
    await driver.deliver(msg('42', '/stop', 2, { command: 'stop' }))
    await tick()
    expect(calls[0]!.signal.aborted).toBe(true)
    expect(server.responseTo('e1')!.result).toEqual({ action: 'decline', content: null, _meta: null })
  })

  test('остановка драйвера отменяет ожидание', async () => {
    const { driver, server, calls } = elicitSetup()
    await driver.start()
    await driver.deliver(msg('42', 'x', 1))
    await tick()
    server.emit({ id: 'e1', method: 'mcpServer/elicitation/request', params: formParams() })
    await tick()
    await driver.stop()
    expect(calls[0]!.signal.aborted).toBe(true)
  })

  test('вопрос агента и elicitation не крадут ответы друг у друга: вопрос ждёт своей очереди', async () => {
    const { driver, server, rec, calls } = elicitSetup()
    await driver.start()
    await driver.deliver(msg('42', 'x', 1))
    await tick()
    server.emit({ id: 'e1', method: 'mcpServer/elicitation/request', params: formParams() })
    await tick()
    server.emit({
      id: 'q1',
      method: 'item/tool/requestUserInput',
      params: {
        threadId: 'thr-new',
        turnId: 'turn-1',
        itemId: 'i1',
        questions: [{ id: 'q', header: 'H', question: 'Имя?', isOther: false, isSecret: false, options: null }],
      },
    })
    await tick()
    // Пока elicitation ждёт, вопрос агента не напечатан.
    expect(rec.finals).toEqual([])
    calls[0]!.resolve({ action: 'accept', content: {} })
    await tick()
    expect(rec.finals).toEqual([{ chatId: '42', text: 'Имя?' }])
    await driver.deliver(msg('42', 'Борис', 9))
    await tick()
    expect(server.responseTo('q1')!.result).toEqual({ answers: { q: { answers: ['Борис'] } } })
    expect(server.responseTo('e1')!.result).toMatchObject({ action: 'accept' })
  })
})

describe('обновление инструментов (refresh_tools)', () => {
  const refresh = (text: string, extra: Record<string, string> = {}) =>
    msg('42', text, undefined, { source: 'connect_service', refresh_tools: 'true', ...extra })
  const forbidden = ['thread/start', 'account/logout', 'account/login/start', 'plugin/install', 'plugin/uninstall', 'config/write', 'config/batchWrite', 'config/value/write']

  test('в простое: app-server перезапущен, thread/resume той же нити, thread/start нет; ход идёт в новом', async () => {
    const servers: Array<{ mode: PiiMode; server: FakeServer }> = []
    const { driver } = setup({ saved: 'thr-old', servers })
    await driver.start()
    expect(servers).toHaveLength(1)
    await driver.deliver(refresh('Сервис подключён'))
    for (let i = 0; i < 20 && servers.length < 2; i++) await tick()
    await tick()
    expect(servers).toHaveLength(2)
    const fresh = servers[1]!.server
    expect(fresh.requests('thread/resume').map(r => r.params!.threadId)).toEqual(['thr-old'])
    expect(fresh.requests('thread/start')).toHaveLength(0)
    expect(driver.thread).toBe('thr-old')
    expect(fresh.requests('turn/start')).toHaveLength(1)
    expect(servers[0]!.server.requests('turn/start')).toHaveLength(0)
    const all = servers.flatMap(s => s.server.sent.map(m => m.method ?? ''))
    for (const m of forbidden) expect(all.includes(m)).toBe(false)
    // Служебные поля модели не показываются.
    const text = (fresh.requests('turn/start')[0]!.params!.input as Array<{ text: string }>).map(i => i.text).join('')
    expect(text).not.toContain('refresh_tools')
  })

  test('app-server запущен позже ts события — перезапуск не нужен', async () => {
    const servers: Array<{ mode: PiiMode; server: FakeServer }> = []
    let clock = 5_000
    const { driver } = setup({ saved: 'thr-old', servers, now: () => clock })
    await driver.start()
    await driver.deliver(refresh('уже свежий', { refresh_ts: '1000' }))
    await tick()
    expect(servers).toHaveLength(1)
    expect(servers[0]!.server.requests('turn/start')).toHaveLength(1)
  })

  test('(г) без refresh_tools app-server не перезапускается', async () => {
    const servers: Array<{ mode: PiiMode; server: FakeServer }> = []
    const { driver } = setup({ saved: 'thr-old', servers })
    await driver.start()
    await driver.deliver(msg('42', 'обычное', 1))
    await tick()
    await driver.deliver(msg('42', 'ещё', 2, { source: 'connect_service' }))
    await tick()
    expect(servers).toHaveLength(1)
  })

  test('во время хода вход не дописывается вдогонку, ждёт конца хода; порядок сообщений сохранён', async () => {
    const servers: Array<{ mode: PiiMode; server: FakeServer }> = []
    const { driver } = setup({ saved: 'thr-old', servers })
    await driver.start()
    const first = servers[0]!.server
    await driver.deliver(msg('42', 'Первое', 1))
    await tick()
    await driver.deliver(refresh('Подключено'))
    await driver.deliver(msg('42', 'Третье', 3))
    await tick()
    // Ни одно из двух не ушло вдогонку.
    expect(first.requests('turn/steer')).toHaveLength(0)
    expect(servers).toHaveLength(1)
    first.notify('turn/completed', {
      threadId: 'thr-old',
      turn: { id: 'turn-1', status: 'completed', items: [] },
    })
    for (let i = 0; i < 20 && servers.length < 2; i++) await tick()
    await tick()
    expect(servers).toHaveLength(2)
    const second = servers[1]!.server
    const start = second.requests('turn/start')
    expect(start).toHaveLength(1)
    const texts = (start[0]!.params!.input as Array<{ text: string }>).map(i => i.text).join('\n')
    expect(texts.indexOf('Подключено')).toBeGreaterThanOrEqual(0)
    expect(texts.indexOf('Подключено')).toBeLessThan(texts.indexOf('Третье'))
  })

  test('сбой перезапуска: выход драйвера (watchdog поднимет), вход не подтверждён, thread/start не вызывался', async () => {
    const servers: Array<{ mode: PiiMode; server: FakeServer }> = []
    const { driver } = setup({ saved: 'thr-old', servers, laterFailResume: true })
    let exited = false
    driver.onExit(() => {
      exited = true
    })
    await driver.start()
    let acked = false
    await driver.deliver(refresh('Подключено'), { ack: () => void (acked = true), release: () => {} })
    for (let i = 0; i < 30 && !exited; i++) await tick()
    expect(exited).toBe(true)
    expect(acked).toBe(false)
    expect(servers.flatMap(s => s.server.requests('thread/start'))).toHaveLength(0)
  })
})
