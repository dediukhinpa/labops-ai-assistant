// Цели Codex (/goal): требования G1–G7 из SPEC пакета C.
//
// FakeServer ведёт цель так, как настоящий app-server 0.171.0 (журналы probe/): сам начинает
// ход при активной цели после goal/set, конца хода и thread/resume; turn/start во время хода
// вливается в него; пауза ход не прерывает; ошибка хода → blocked, лимит → usageLimited.

import { afterEach, describe, expect, test } from 'bun:test'
import { mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from 'fs'
import { tmpdir } from 'os'
import { join } from 'path'
import { Writable } from 'stream'
import type { Context } from 'grammy'

import { setInboundSink, type ChannelEvent } from '../../src/channel/notify.js'
import type { TelegramApi } from '../../src/channel/tools.js'
import { handleOobCommand, parseOobCommand, type OobContext } from '../../src/commands/oob.js'
import type { AppConfig } from '../../src/config.js'
import { CodexDriver, type CodexDriverDeps } from '../../src/harness/codex/driver.js'
import {
  formatTokens,
  GOAL_BUDGET_DEFAULT_TOKENS,
  GOAL_BUDGET_ENV,
  GOAL_OBJECTIVE_MAX_CHARS,
  goalBudgetFromEnv,
} from '../../src/harness/codex/goals.js'
import { HANDOFF_MARK } from '../../src/harness/codex/handoff.js'
import { serveResetRequest } from '../../src/harness/codex/inbox.js'
import type { LineTransport } from '../../src/harness/codex/rpc.js'
import { TURN_RETRY_PAUSES_MS } from '../../src/harness/codex/turn-retry.js'
import { createLogger } from '../../src/log.js'
import { handleInboundText, type HandlerDeps } from '../../src/telegram/handlers.js'

const log = createLogger('test', { stream: new Writable({ write: (_c, _e, cb) => cb() }) })

/** Пауза повтора временного сбоя и запас лимита, мс. */
const PAUSE_MS = 10
/** Через сколько сервер сам начинает ход цели, мс. */
const AUTO_START_MS = 1
/** Сколько ждать, чтобы убедиться, что ничего не произошло, мс. */
const QUIET_MS = 30
const UNTIL_LIMIT_MS = 3_000
const BUDGET = 100_000
const SUMMARY = `## Незаконченное\nцель в работе, следующий шаг впереди. ${'.'.repeat(100)}`

const wait = (ms: number): Promise<void> => new Promise(r => setTimeout(r, ms))
const quiet = (): Promise<void> => wait(QUIET_MS)

async function until(cond: () => boolean, label: string): Promise<void> {
  const deadline = Date.now() + UNTIL_LIMIT_MS
  while (!cond()) {
    if (Date.now() > deadline) throw new Error(`не дождались: ${label}`)
    await wait(1)
  }
}

interface Request {
  id?: number
  method?: string
  params?: Record<string, unknown>
}

interface Goal {
  threadId: string
  objective: string
  status: string
  tokenBudget: number | null
  tokensUsed: number
  timeUsedSeconds: number
}

interface Turn {
  id: string
  /** Начат самим сервером ради цели. */
  auto: boolean
  inputs: string[]
}

class FakeServer implements LineTransport {
  readonly sent: Request[] = []
  readonly goals = new Map<string, Goal>()
  readonly started: Turn[] = []
  current: Turn | undefined
  /** Автозапуск следующего хода при активной цели. */
  autoStart = true
  /** thread/resume отвечает «нити нет». */
  threadLost = false
  /** Служебный ход со сводкой сам не кончается: его завершает тест. */
  holdHandoff = false
  /** Отказывать в goal/set, для которого функция вернула true. */
  refuseSet: (params: Record<string, unknown>) => boolean = () => false
  /** Задержка уведомления cleared после ответа на goal/clear, мс. */
  clearedDelayMs = 0
  private threadId = 'thr'
  private turns = 0
  private threads = 0
  private onLineCb: (line: string) => void = () => undefined
  private onCloseCb: (code: number | null) => void = () => undefined
  private closed = false

  onLine(cb: (line: string) => void): void {
    this.onLineCb = cb
  }
  onClose(cb: (code: number | null) => void): void {
    this.onCloseCb = cb
  }
  kill(): void {
    this.closed = true
    this.onCloseCb(0)
  }

  write(line: string): void {
    const m = JSON.parse(line) as Request
    this.sent.push(m)
    if (m.id === undefined || m.method === undefined) return
    const { id, method } = m
    const p = m.params ?? {}
    queueMicrotask(() => this.handle(id, method, p))
  }

  private reply(id: number, result: Record<string, unknown>): void {
    this.emit({ id, result })
  }

  private refuse(id: number, message: string): void {
    this.emit({ id, error: { code: -32000, message } })
  }

  private handle(id: number, method: string, p: Record<string, unknown>): void {
    const threadId = String(p.threadId ?? this.threadId)
    // Потерянной нити сервер не знает и в запросах о цели. Что настоящий app-server отвечает
    // здесь ошибкой, а не goal=null, пробами не проверено.
    if (this.threadLost && threadId === 'thr' && method.startsWith('thread/goal/')) {
      return this.refuse(id, `thread not found: ${threadId}`)
    }
    switch (method) {
      case 'thread/start': {
        this.threads += 1
        this.threadId = this.threads === 1 && !this.threadLost ? 'thr' : `thr-new${this.threads}`
        return this.reply(id, { thread: { id: this.threadId } })
      }
      case 'thread/resume': {
        if (this.threadLost) return this.refuse(id, `no rollout found for thread id ${threadId}`)
        this.threadId = threadId
        this.reply(id, { thread: { id: threadId } })
        return this.scheduleAuto()
      }
      case 'thread/goal/get':
        return this.reply(id, { goal: this.goals.get(threadId) ?? null })
      case 'thread/goal/set':
        return this.setGoal(id, threadId, p)
      case 'thread/goal/clear': {
        const cleared = this.goals.delete(threadId)
        this.reply(id, { cleared })
        if (!cleared) return
        const notify = (): void =>
          this.emit({ method: 'thread/goal/cleared', params: { threadId } })
        if (this.clearedDelayMs > 0) setTimeout(notify, this.clearedDelayMs)
        else notify()
        return
      }
      case 'turn/start': {
        const texts = inputTexts(p)
        // Ход уже идёт: вход вливается в него, id тот же.
        if (this.current !== undefined) {
          this.current.inputs.push(...texts)
          return this.reply(id, { turn: { id: this.current.id } })
        }
        const turn = this.newTurn(false, texts)
        this.reply(id, { turn: { id: turn.id } })
        // Служебный ход со сводкой перед сменой нити «модель» заканчивает сразу.
        if (texts.join('').includes(HANDOFF_MARK) && !this.holdHandoff) this.end('completed', { text: SUMMARY })
        return
      }
      case 'turn/steer': {
        if (this.current?.id !== p.expectedTurnId || this.current === undefined) {
          return this.refuse(id, 'no active turn')
        }
        this.current.inputs.push(...inputTexts(p))
        return this.reply(id, {})
      }
      case 'turn/interrupt': {
        this.reply(id, {})
        // Цель остаётся active, но следующего хода нет, пока её не тронут.
        if (this.current?.id === p.turnId) this.end('interrupted')
        return
      }
      default:
        return this.reply(id, {})
    }
  }

  private setGoal(id: number, threadId: string, p: Record<string, unknown>): void {
    if (this.refuseSet(p)) return this.refuse(id, 'goal update failed')
    let goal = this.goals.get(threadId)
    if (goal === undefined) {
      if (typeof p.objective !== 'string') return this.refuse(id, 'no goal')
      goal = emptyGoal(threadId, p.objective)
      this.goals.set(threadId, goal)
    }
    if (typeof p.objective === 'string') goal.objective = p.objective
    if (typeof p.tokenBudget === 'number') goal.tokenBudget = p.tokenBudget
    if (typeof p.status === 'string') goal.status = p.status
    this.limitByBudget(goal)
    this.goalUpdated(goal, null)
    this.reply(id, { goal: { ...goal } })
    this.scheduleAuto()
  }

  private limitByBudget(goal: Goal): void {
    if (goal.status !== 'active' || goal.tokenBudget === null) return
    if (goal.tokensUsed >= goal.tokenBudget) goal.status = 'budgetLimited'
  }

  private newTurn(auto: boolean, inputs: string[]): Turn {
    this.turns += 1
    const turn = { id: `t${this.turns}`, auto, inputs }
    this.current = turn
    this.started.push(turn)
    this.emit({
      method: 'turn/started',
      params: { threadId: this.threadId, turn: { id: turn.id } },
    })
    return turn
  }

  private scheduleAuto(): void {
    setTimeout(() => {
      if (!this.autoStart || this.closed || this.current !== undefined) return
      if (this.goals.get(this.threadId)?.status === 'active') this.newTurn(true, [])
    }, AUTO_START_MS)
  }

  /** Ход, начатый сервером не ради цели (итог субагента). */
  serverTurn(): void {
    this.newTurn(false, [])
  }

  emit(obj: Record<string, unknown>): void {
    if (this.closed) return
    this.onLineCb(JSON.stringify({ jsonrpc: '2.0', ...obj }))
  }

  private goalUpdated(goal: Goal, turnId: string | null): void {
    this.emit({
      method: 'thread/goal/updated',
      params: { threadId: goal.threadId, turnId, goal: { ...goal } },
    })
  }

  get goal(): Goal {
    const goal = this.goals.get(this.threadId)
    if (goal === undefined) throw new Error('цели на сервере нет')
    return goal
  }

  /** Расход модели внутри хода: сервер считает его в цель, только пока она активна. */
  spend(tokens: number): void {
    const turnId = this.current?.id ?? null
    const goal = this.goals.get(this.threadId)
    const last = { inputTokens: tokens, cachedInputTokens: 0, outputTokens: 0 }
    this.emit({
      method: 'thread/tokenUsage/updated',
      params: { threadId: this.threadId, turnId, tokenUsage: { last } },
    })
    if (goal?.status !== 'active') return
    goal.tokensUsed += tokens
    this.limitByBudget(goal)
    this.goalUpdated(goal, turnId)
  }

  /** update_goal из хода. */
  modelStatus(status: string): void {
    this.goal.status = status
    this.goalUpdated(this.goal, this.current?.id ?? null)
  }

  /** create_goal из хода. */
  modelCreate(objective: string, tokenBudget: number | null = null): void {
    const goal = emptyGoal(this.threadId, objective)
    goal.status = 'active'
    goal.tokenBudget = tokenBudget
    this.goals.set(this.threadId, goal)
    this.goalUpdated(goal, this.current?.id ?? null)
  }

  item(phase: 'started' | 'completed', item: Record<string, unknown>): void {
    this.emit({ method: `item/${phase}`, params: { threadId: this.threadId, item } })
  }

  end(status: string, opts: { error?: Record<string, unknown>; text?: string } = {}): void {
    const turn = this.current
    if (turn === undefined) throw new Error('нет идущего хода')
    this.current = undefined
    const goal = this.goals.get(this.threadId)
    if (status === 'failed' && goal?.status === 'active') {
      goal.status = opts.error?.codexErrorInfo === 'usageLimitExceeded' ? 'usageLimited' : 'blocked'
      this.goalUpdated(goal, turn.id)
    }
    const items =
      opts.text === undefined ? [] : [{ type: 'agentMessage', id: 'a', text: opts.text }]
    const done = {
      id: turn.id,
      status,
      items,
      ...(opts.error !== undefined ? { error: opts.error } : {}),
    }
    this.emit({ method: 'turn/completed', params: { threadId: this.threadId, turn: done } })
    if (status === 'completed') this.scheduleAuto()
  }

  calls(method: string): Request[] {
    return this.sent.filter(m => m.method === method)
  }

  sets(): Array<Record<string, unknown>> {
    return this.calls('thread/goal/set').map(m => m.params ?? {})
  }

  inputOf(n: number): string {
    return JSON.stringify(this.calls('turn/start')[n]?.params?.input ?? null)
  }

  /** Служебные ходы со сводкой. */
  get handoffs(): number {
    return this.calls('turn/start').filter(m => JSON.stringify(m.params).includes(HANDOFF_MARK))
      .length
  }

  /** Порядковый номер первого запроса, подходящего под условие. */
  indexOf(method: string, status?: string): number {
    return this.sent.findIndex(
      m => m.method === method && (status === undefined || m.params?.status === status),
    )
  }
}

function emptyGoal(threadId: string, objective: string): Goal {
  return {
    threadId,
    objective,
    status: 'active',
    tokenBudget: null,
    tokensUsed: 0,
    timeUsedSeconds: 0,
  }
}

function inputTexts(p: Record<string, unknown>): string[] {
  const input = Array.isArray(p.input) ? (p.input as Array<{ text?: string }>) : []
  return input.map(i => i.text ?? '')
}

const running: Array<{ driver: CodexDriver; server: FakeServer }> = []

afterEach(async () => {
  for (const { driver, server } of running.splice(0)) {
    server.autoStart = false
    await driver.stop()
  }
})

interface SetupOptions {
  dir?: string
  server?: FakeServer
  deps?: Partial<CodexDriverDeps>
  /** Не задавать бюджет цели: проверяется умолчание драйвера. */
  defaultBudget?: boolean
}

interface Sent {
  chat: string
  text: string
}

async function setup(opts: SetupOptions = {}) {
  const dir = opts.dir ?? mkdtempSync(join(tmpdir(), 'codex-goals-'))
  const server = opts.server ?? new FakeServer()
  const sent: Sent[] = []
  const diary: Array<Record<string, unknown>> = []
  const status: Array<Record<string, unknown>> = []
  const driver = new CodexDriver({
    connect: () => server,
    workspace: dir,
    stateFile: join(dir, 'state', 'codex-thread.json'),
    log,
    ...(opts.defaultBudget === true ? {} : { goalBudgetTokens: BUDGET }),
    turnRetryPausesMs: [PAUSE_MS, PAUSE_MS],
    limitRetryBufferMs: PAUSE_MS,
    limitRetryFallbackMs: 0,
    effects: {
      status: async p => void status.push(p),
      deliverFinal: async (chat, text) => void sent.push({ chat, text }),
      memory: async (hook, payload) => {
        if (hook === 'stop') diary.push(payload)
        return ''
      },
      rebuildIdentity: async () => undefined,
      markRead: async () => undefined,
      markDone: async () => undefined,
      notifyOperator: async () => undefined,
    },
    ...opts.deps,
  })
  driver.onExit(() => undefined)
  running.push({ driver, server })
  await driver.start()

  const texts = (): string[] => sent.map(s => s.text)
  /** Сколько сообщений человеку содержат подстроку. */
  const count = (part: string): number => texts().filter(t => t.includes(part)).length
  const cmd = async (args: string, chat = '42'): Promise<string> => {
    const before = sent.length
    await driver.deliver(say(args, { command: 'goal', chat_id: chat }))
    await until(() => sent.length > before, `ответ на /goal ${args}`)
    return sent.slice(before).map(s => s.text).join('\n')
  }
  /** Дождаться n-го по счёту хода сервера (с единицы). */
  const turnNo = async (n: number): Promise<Turn> => {
    await until(() => server.started.length >= n && server.current !== undefined, `ход ${n}`)
    return server.current!
  }
  /** Поставить цель и дождаться первого хода. */
  const begin = async (objective = 'Разобрать почту'): Promise<void> => {
    await cmd(objective)
    await turnNo(server.started.length || 1)
  }
  /** Закончить ход и подождать, пока драйвер его разберёт. */
  const finish = async (
    status: string,
    o: { error?: Record<string, unknown>; text?: string } = {},
  ): Promise<void> => {
    server.end(status, o)
    await wait(AUTO_START_MS * 4)
  }
  return {
    dir, server, driver, sent, diary, status, texts, count, cmd, turnNo, begin, finish,
  }
}

const say = (content: string, meta: Record<string, string> = {}): ChannelEvent => ({
  content,
  meta: { source: 'telegram', chat_id: '42', ...meta },
})
const task = (content: string): ChannelEvent => say(content, { source: 'task_board' })
const STOP = say('/stop', { command: 'stop' })

const OVERLOADED = { message: 'overloaded', codexErrorInfo: 'serverOverloaded' }
const LIMIT = { message: 'You hit your usage limit.', codexErrorInfo: 'usageLimitExceeded' }
const MAIL = { type: 'mcpToolCall', id: 'm1', server: 'mail', tool: 'send', arguments: {} }

function goalFile(dir: string): { goal?: Record<string, unknown>; lastChatId?: string } {
  return JSON.parse(readFileSync(join(dir, 'state', 'codex-goal.json'), 'utf8')) as {
    goal?: Record<string, unknown>
    lastChatId?: string
  }
}

// ── команда ─────────────────────────────────────────────────────────

describe('команда /goal', () => {
  test('G1: постановка — goal/set с origin=user и бюджетом, сервер сам начинает ход', async () => {
    const t = await setup()
    const answer = await t.cmd('Разобрать почту')
    expect(answer).toContain('Цель принята')
    expect(answer).toContain('100 тыс.')
    expect(t.server.sets()[0]).toMatchObject({
      objective: 'Разобрать почту',
      status: 'active',
      origin: 'user',
      tokenBudget: BUDGET,
    })
    await t.turnNo(1)
    expect(t.server.calls('turn/start')).toHaveLength(0)
  })

  test('G1: /goal показывает статус, расход, бюджет и время', async () => {
    const t = await setup()
    expect(await t.cmd('')).toContain('Цели нет')
    await t.begin()
    t.server.goal.timeUsedSeconds = 180
    t.server.spend(30_000)
    const answer = await t.cmd('')
    expect(answer).toContain('в работе')
    expect(answer).toContain('Потрачено: 30 тыс. токенов, 3 мин')
    expect(answer).toContain('Осталось в бюджете: 70 тыс.')
  })

  test('G1: pause, resume и clear', async () => {
    const t = await setup()
    await t.begin()
    expect(await t.cmd('pause')).toContain('на паузе')
    expect(t.server.sets().at(-1)).toMatchObject({ status: 'paused', origin: 'user' })
    expect(t.server.calls('turn/interrupt')).toHaveLength(0)
    await t.finish('completed', { text: 'шаг' })
    await quiet()
    expect(t.server.started).toHaveLength(1)
    expect(await t.cmd('resume')).toContain('Продолжаю')
    await t.turnNo(2)
    expect(await t.cmd('clear')).toBe('Цель снята.')
    expect(t.server.calls('thread/goal/clear')).toHaveLength(1)
    // Снятая посреди хода цель: доделывать ход незачем.
    await until(() => t.server.calls('turn/interrupt').length === 1, 'прерывание')
    await quiet()
    expect(t.server.started).toHaveLength(2)
    expect(await t.cmd('')).toContain('Цели нет')
  })

  test('G1: незавершённая цель не заменяется молча', async () => {
    const t = await setup()
    await t.begin('Первая')
    const before = t.server.sets().length
    expect(await t.cmd('Вторая')).toContain('Уже есть незавершённая цель')
    expect(t.server.sets()).toHaveLength(before)
    expect(t.server.goal.objective).toBe('Первая')
  })

  test.each([
    ['латиница', 'a'],
    ['эмодзи (2 единицы UTF-16 на символ)', '🎯'],
  ])('G1: 4000 символов принимаются, 4001 — отказ без запроса: %s', async (_name, ch) => {
    const t = await setup()
    t.server.autoStart = false
    const before = t.server.sent.length
    const long = await t.cmd(ch.repeat(GOAL_OBJECTIVE_MAX_CHARS + 1))
    expect(long).toContain('4001 символов')
    expect(t.server.sent).toHaveLength(before)
    expect(await t.cmd(ch.repeat(GOAL_OBJECTIVE_MAX_CHARS))).toContain('Цель принята')
    expect(t.server.sets()).toHaveLength(1)
  })

  test('G1: отказ сервера в goal/set — понятный ответ, цель не остаётся в драйвере', async () => {
    const t = await setup()
    t.server.refuseSet = () => true
    expect(await t.cmd('Цель')).toContain('Не удалось')
    expect(await t.cmd('')).toContain('Цели нет')
  })

  test('G1: новая цель после выполненной не пропадает от уведомления cleared', async () => {
    for (const delay of [0, 5]) {
      const t = await setup()
      t.server.clearedDelayMs = delay
      await t.begin('Первая')
      t.server.modelStatus('complete')
      await t.finish('completed', { text: 'итог' })
      expect(await t.cmd('Вторая')).toContain('Цель принята')
      await wait(delay + 5)
      expect(await t.cmd('')).toContain('Вторая')
      expect(goalFile(t.dir).goal?.objective).toBe('Вторая')
      // Снятие извне после этого по-прежнему замечается.
      t.server.emit({ method: 'thread/goal/cleared', params: { threadId: 'thr' } })
      expect(await t.cmd('')).toContain('Цели нет')
    }
  })
})

// ── Claude и доступ ─────────────────────────────────────────────────

function oobContext(): OobContext {
  return {
    chatId: '42',
    senderId: '42',
    config: {} as unknown as AppConfig,
    telegramApi: {} as unknown as TelegramApi,
    log,
  }
}

describe('/goal вне драйвера', () => {
  test('G1a: на Claude — честный ответ, модель не будится', async () => {
    setInboundSink(undefined)
    const res = await handleOobCommand(parseOobCommand('/goal сделай всё')!, oobContext())
    expect(res.notifyChannel).toBeUndefined()
    expect(res.replyToTelegram?.text).toContain('не работает')
  })

  test.each([
    { who: 'личка допущенного', from: 1, chat: 1, type: 'private', reached: 1 },
    { who: 'посторонний', from: 2, chat: 2, type: 'private', reached: 0 },
    { who: 'чужой чат', from: 1, chat: 3, type: 'private', reached: 0 },
    { who: 'группа', from: 1, chat: 1, type: 'supergroup', reached: 0 },
  ])('G1b: доступ как у /stop и /reset — $who', async c => {
    const events: ChannelEvent[] = []
    setInboundSink(async event => {
      events.push(event)
      return true
    })
    const root = mkdtempSync(join(tmpdir(), 'codex-goals-h-'))
    const deps = {
      server: { notification: async () => undefined },
      config: { allowed_user_ids: [1], allowed_chat_ids: [1], dm_only: true },
      statePaths: { root },
      telegramApi: { sendMessage: async () => ({ message_id: 1 }) },
      log,
      bot: { id: 9, username: 'bot' },
      env: {},
    } as unknown as HandlerDeps
    const chat = { id: c.chat, type: c.type }
    const from = { id: c.from, is_bot: false, first_name: 'x' }
    const ctx = {
      chat,
      from,
      message: { message_id: 5, date: 1_700_000_000, text: '/goal x', chat, from },
    } as unknown as Context
    try {
      // Не-OOB путь в этом урезанном стенде может упасть: важно лишь, дошла ли команда.
      await handleInboundText(ctx, deps).catch(() => undefined)
      expect(events.filter(e => e.meta.command === 'goal')).toHaveLength(c.reached)
    } finally {
      setInboundSink(undefined)
      rmSync(root, { recursive: true, force: true })
    }
  })
})

// ── ход сервера ─────────────────────────────────────────────────────

describe('ход, начатый сервером', () => {
  test('G2: прогресс и дневник есть, итог — в чат цели, а не в последний чат', async () => {
    const t = await setup()
    t.server.autoStart = false
    await t.cmd('Разобрать почту')
    await t.driver.deliver(say('привет', { chat_id: '77' }))
    await t.turnNo(1)
    t.server.autoStart = true
    await t.finish('completed', { text: 'здравствуйте' })
    await t.turnNo(2)
    t.server.item('started', { ...MAIL, id: 'x' })
    t.server.item('completed', { ...MAIL, id: 'x', status: 'completed' })
    await quiet()
    expect(t.status.filter(s => s.hook_event_name === 'PreToolUse')).toHaveLength(1)
    expect(t.status.filter(s => s.hook_event_name === 'UserPromptSubmit').length).toBeGreaterThan(0)
    t.server.modelStatus('complete')
    await t.finish('completed', { text: 'готово' })
    expect(t.sent.at(-1)?.chat).toBe('42')
    expect(t.sent.at(-1)?.text).toContain('готово')
    expect(t.diary.at(-1)?.last_user_message).toBe('[цель] Разобрать почту')
  })

  test('G2: /stop прерывает ход, начатый сервером', async () => {
    const t = await setup()
    await t.begin()
    const id = t.server.current!.id
    await t.driver.deliver(STOP)
    expect(t.server.calls('turn/interrupt')[0]?.params?.turnId).toBe(id)
  })

  test('G2: ход не ради цели — в последний чат человека', async () => {
    const t = await setup()
    await t.driver.deliver(say('привет', { chat_id: '77' }))
    await t.turnNo(1)
    await t.finish('completed', { text: 'здравствуйте' })
    t.server.serverTurn()
    await t.finish('completed', { text: 'итог субагента' })
    await quiet()
    expect(t.sent.at(-1)).toEqual({ chat: '77', text: 'итог субагента' })
    expect(t.diary).toHaveLength(2)
    expect(String(t.diary.at(-1)?.last_user_message)).not.toContain('[цель]')
  })

  // Раньше дневник помечал «[цель]» любой ход без входа, пока в драйвере есть запись о
  // цели (на паузе или уже выполненной), хотя ход начат не ради неё.
  test('G2: ход не ради цели при выполненной цели не помечается «[цель]»', async () => {
    const t = await setup()
    await t.begin()
    t.server.modelStatus('complete')
    await t.finish('completed', { text: 'итог' })
    t.server.serverTurn()
    await t.finish('completed', { text: 'итог субагента' })
    await quiet()
    expect(String(t.diary.at(-1)?.last_user_message)).not.toContain('[цель]')
  })

  test('G2a: цель от модели получает бюджет, чат хода и одно сообщение', async () => {
    const t = await setup()
    await t.driver.deliver(say('Поставь себе цель', { chat_id: '77' }))
    await t.turnNo(1)
    t.server.modelCreate('цель от модели')
    await quiet()
    expect(t.server.sets()).toEqual([
      expect.objectContaining({ tokenBudget: BUDGET, origin: 'automatic' }),
    ])
    expect(t.count('Агент поставил себе цель')).toBe(1)
    await t.finish('completed', { text: 'поставил' })
    await t.turnNo(2)
    t.server.modelStatus('complete')
    await t.finish('completed', { text: 'сделано' })
    expect(t.sent.at(-1)?.chat).toBe('77')
    expect(t.count('Агент поставил себе цель')).toBe(1)
  })

  test('G2a: свой меньший бюджет модели сохраняется, больший урезается', async () => {
    for (const [own, expected] of [[5_000, 5_000], [BUDGET * 9, BUDGET]] as const) {
      const t = await setup()
      await t.driver.deliver(say('цель'))
      await t.turnNo(1)
      t.server.modelCreate('м', own)
      await quiet()
      expect(t.server.goal.tokenBudget).toBe(expected)
      expect(goalFile(t.dir).goal?.tokenBudget).toBe(expected)
    }
  })

  test('G2a: бюджет не поставился — цель встаёт на паузу', async () => {
    const t = await setup()
    t.server.refuseSet = p => p.tokenBudget !== undefined
    await t.driver.deliver(say('цель'))
    await t.turnNo(1)
    t.server.modelCreate('м')
    await until(() => t.server.goal.status === 'paused', 'пауза')
    await t.finish('completed', { text: 'ок' })
    await quiet()
    expect(t.server.started).toHaveLength(1)
  })
})

// ── перезапуск ──────────────────────────────────────────────────────

/** Второй процесс драйвера на той же папке; сервер помнит цель прежней нити. */
async function restart(
  first: Awaited<ReturnType<typeof setup>>,
  deps: Partial<CodexDriverDeps> = {},
) {
  first.server.autoStart = false
  const server = new FakeServer()
  for (const [id, goal] of first.server.goals) server.goals.set(id, { ...goal })
  return setup({ dir: first.dir, server, deps })
}

describe('перезапуск', () => {
  test('G2b: goal/set paused раньше thread/resume, чат и цель сохранены', async () => {
    const first = await setup()
    await first.begin()
    const second = await restart(first)
    const paused = second.server.indexOf('thread/goal/set', 'paused')
    expect(paused).toBeGreaterThanOrEqual(0)
    expect(paused).toBeLessThan(second.server.indexOf('thread/resume'))
    await second.turnNo(1)
    second.server.modelStatus('complete')
    await second.finish('completed', { text: 'итог' })
    expect(second.sent).toHaveLength(1)
    expect(second.sent[0]?.chat).toBe('42')
  })

  test('G2b: проверка хука раньше возобновления цели, очередь раньше цели', async () => {
    const first = await setup()
    await first.begin()
    await first.driver.deliver(task('задача из очереди'))
    const hook = { command: 'guard', probe: async () => ({ code: 2, stderr: 'нет' }) }
    const listed = {
      key: 'k', currentHash: 'h', eventName: 'preToolUse', enabled: true,
      trustStatus: 'trusted', handlerType: 'command', command: 'guard',
    }
    first.server.autoStart = false
    const server = new FakeServer()
    for (const [id, goal] of first.server.goals) server.goals.set(id, { ...goal })
    const write = server.write.bind(server)
    server.write = line => {
      const m = JSON.parse(line) as Request
      if (m.method !== 'hooks/list') return write(line)
      server.sent.push(m)
      queueMicrotask(() => server.emit({ id: m.id, result: { data: [{ hooks: [listed] }] } }))
    }
    const second = await setup({ dir: first.dir, server, deps: { requiredHook: hook } })
    await second.turnNo(1)
    const hooksAt = server.indexOf('hooks/list')
    expect(server.indexOf('thread/goal/set', 'paused')).toBeLessThan(hooksAt)
    expect(hooksAt).toBeLessThan(server.indexOf('turn/start'))
    expect(server.current?.auto).toBe(false)
    expect(server.inputOf(0)).toContain('задача из очереди')
    expect(server.indexOf('thread/goal/set', 'active')).toBe(-1)
    await second.finish('completed')
    await second.turnNo(2)
    expect(server.current?.auto).toBe(true)
  })

  test('G2b: намерение «на паузе» переживает перезапуск', async () => {
    const first = await setup()
    await first.begin()
    await first.driver.deliver(STOP)
    const second = await restart(first)
    await quiet()
    expect(second.server.started).toHaveLength(0)
    expect(await second.cmd('')).toContain('на паузе')
  })

  test('G2c: смерть посреди действия цели — пауза, вопрос человеку, сама не идёт', async () => {
    const first = await setup()
    await first.begin()
    first.server.item('started', MAIL)
    expect(goalFile(first.dir).goal?.open).toEqual(['mail.send'])
    const second = await restart(first)
    await quiet()
    expect(second.server.started).toHaveLength(0)
    expect(second.count('перезапустился посреди действия')).toBe(1)
    expect(second.sent[0]?.text).toContain('mail.send')
    expect(second.sent[0]?.chat).toBe('42')
    await second.cmd('resume')
    await second.turnNo(1)
  })

  test('G2c: действие завершилось до смерти — цель продолжается', async () => {
    const first = await setup()
    await first.begin()
    first.server.item('started', MAIL)
    first.server.item('completed', { ...MAIL, status: 'completed' })
    const second = await restart(first)
    await second.turnNo(1)
    expect(second.sent).toHaveLength(0)
  })

  // Было: модель отметила цель выполненной, а процесс умер до конца хода — после
  // перезапуска человек не получает ни итога, ни отметки о выполнении.
  test('G7: «выполнена» не теряется при перезапуске до конца хода', async () => {
    const first = await setup()
    await first.begin()
    first.server.modelStatus('complete')
    const second = await restart(first)
    await quiet()
    expect(second.count('Цель выполнена')).toBe(1)
  })
})

// ── человек, задачи, /stop ──────────────────────────────────────────

describe('сообщения и задачи во время цели', () => {
  test('G3: в ходе цели — дописка, ответ в конце этого хода, цель идёт дальше', async () => {
    const t = await setup()
    await t.begin()
    await t.driver.deliver(say('Сколько осталось?'))
    await until(() => t.server.calls('turn/steer').length === 1, 'дописка')
    expect(t.server.calls('turn/start')).toHaveLength(0)
    await t.finish('completed', { text: 'Осталось три письма' })
    await t.turnNo(2)
    expect(t.sent.at(-1)).toEqual({ chat: '42', text: 'Осталось три письма' })
    expect(t.diary).toHaveLength(1)
    expect(String(t.diary[0]?.last_user_message)).toContain('Сколько осталось?')
  })

  test('G3: между ходами цели — свой ход, затем цель продолжается', async () => {
    const t = await setup()
    t.server.autoStart = false
    await t.cmd('Цель')
    await t.driver.deliver(say('Вопрос'))
    await t.turnNo(1)
    expect(t.server.calls('turn/start')).toHaveLength(1)
    expect(t.server.goal.status).toBe('paused')
    t.server.autoStart = true
    await t.finish('completed', { text: 'Ответ' })
    await t.turnNo(2)
    expect(t.server.current?.auto).toBe(true)
    expect(t.server.goal.status).toBe('active')
    expect(t.texts()).toContain('Ответ')
  })

  test.each([
    ['задача доски', task('Отчёт по задаче')],
    ['служебный вход', say('разбор памяти', { source: 'agent_router', silent: 'true' })],
  ])('G3a: %s — пауза цели, отдельный turn/start, затем снова active', async (_n, event) => {
    const t = await setup()
    await t.begin()
    await t.driver.deliver(event)
    await until(() => t.server.goal.status === 'paused', 'пауза цели')
    expect(t.server.calls('turn/steer')).toHaveLength(0)
    expect(t.server.calls('turn/start')).toHaveLength(0)
    await t.finish('completed', { text: 'шаг' })
    await t.turnNo(2)
    expect(t.server.current?.auto).toBe(false)
    expect(t.server.calls('turn/start')).toHaveLength(1)
    await t.finish('completed', { text: 'задача сделана' })
    await t.turnNo(3)
    expect(t.server.current?.auto).toBe(true)
    expect(t.server.goal.status).toBe('active')
    // Придержанный шаг цели человеку не уходит.
    expect(t.texts()).not.toContain('шаг')
  })

  test('G3a: задача в зазоре между ходами цели — пауза раньше следующего хода', async () => {
    const t = await setup()
    await t.begin()
    // Сервер начнёт следующий ход через миллисекунду: задача приходит раньше.
    t.server.end('completed')
    await t.driver.deliver(task('задача'))
    await until(() => t.server.calls('turn/start').length === 1, 'turn/start задачи')
    await quiet()
    expect(t.server.started).toHaveLength(2)
    expect(t.server.current?.auto).toBe(false)
    expect(t.server.current?.inputs.join('')).toContain('задача')
  })

  test('G4: /stop — goal/set paused раньше turn/interrupt, одно сообщение, тишина', async () => {
    const t = await setup()
    await t.begin()
    const before = t.sent.length
    await t.driver.deliver(STOP)
    const paused = t.server.indexOf('thread/goal/set', 'paused')
    expect(paused).toBeGreaterThanOrEqual(0)
    expect(paused).toBeLessThan(t.server.indexOf('turn/interrupt'))
    await quiet()
    expect(t.server.started).toHaveLength(1)
    expect(t.sent.slice(before)).toHaveLength(1)
    expect(t.sent.at(-1)?.text).toContain('/goal resume')
    await t.cmd('resume')
    await t.turnNo(2)
  })

  test('G4: /stop во время задачи при придержанной цели — цель не возвращается', async () => {
    const t = await setup()
    await t.begin()
    await t.driver.deliver(task('задача'))
    await t.finish('completed')
    await t.turnNo(2)
    await t.driver.deliver(STOP)
    await quiet()
    expect(t.server.started).toHaveLength(2)
    expect(t.server.goal.status).toBe('paused')
  })

  test('G4: сервер не принял паузу — человек получает предупреждение', async () => {
    const t = await setup()
    await t.begin()
    t.server.refuseSet = p => p.status === 'paused'
    await t.driver.deliver(STOP)
    expect(t.count('Пришлите /stop ещё раз')).toBe(1)
  })

  // Было: после отказа паузы драйвер считал цель стоящей (status=paused, want=stop), и
  // повторный /stop не доходит до stopByHuman: на сервере цель остаётся active и после
  // следующего хода человека сама продолжает работу.
  test('G4: повторный /stop после отказа паузы ставит цель на паузу', async () => {
    const t = await setup()
    await t.begin()
    t.server.refuseSet = p => p.status === 'paused'
    await t.driver.deliver(STOP)
    t.server.refuseSet = () => false
    await t.driver.deliver(STOP)
    // Последствие: обычное сообщение, его ход кончается — и сервер продолжает «стоящую» цель.
    await t.driver.deliver(say('Который час?'))
    await t.turnNo(2)
    await t.finish('completed', { text: 'Полдень' })
    await quiet()
    expect(t.server.started).toHaveLength(2)
    expect(t.server.goal.status).toBe('paused')
  })

  // Было: цель заблокирована и ждёт ответа; /stop (или /goal pause) не снимает ожидание,
  // и следующее любое сообщение человека возобновляет остановленную им цель.
  test('G4: /stop при заблокированной цели — обычное сообщение её не будит', async () => {
    const t = await setup()
    await t.begin()
    t.server.modelStatus('blocked')
    await t.finish('completed', { text: 'Нужен пароль' })
    await t.driver.deliver(STOP)
    await t.driver.deliver(say('Который час?'))
    await t.turnNo(2)
    await t.finish('completed', { text: 'Полдень' })
    await quiet()
    expect(t.server.started).toHaveLength(2)
  })
})

// ── бюджет и лимит ──────────────────────────────────────────────────

describe('бюджет и лимит', () => {
  test('G5: умолчание 500 000, переменная окружения, мусор и ноль — умолчание', () => {
    expect(GOAL_BUDGET_DEFAULT_TOKENS).toBe(500_000)
    const of = (raw?: string) => goalBudgetFromEnv({ [GOAL_BUDGET_ENV]: raw })
    expect(of('1234')).toBe(1234)
    expect(of(' 70000 ')).toBe(70_000)
    for (const bad of [undefined, '', '0', '-5', '1.5', '10k', '9'.repeat(30)]) {
      expect(of(bad)).toBe(GOAL_BUDGET_DEFAULT_TOKENS)
    }
  })

  test('G5: у цели без настройки — бюджет 500 000', async () => {
    const t = await setup({ defaultBudget: true })
    t.server.autoStart = false
    await t.cmd('Цель')
    expect(t.server.sets()[0]?.tokenBudget).toBe(GOAL_BUDGET_DEFAULT_TOKENS)
  })

  test('G5a: пока действует лимит, /goal resume и новая цель не запускаются', async () => {
    const t = await setup({ deps: { limitRetryBufferMs: 60_000 } })
    await t.begin()
    await t.finish('failed', { error: LIMIT })
    const before = t.server.sets().length
    expect(await t.cmd('resume')).toContain('исчерпан лимит')
    expect(await t.cmd('Другая')).toContain('исчерпан лимит')
    expect(t.server.sets()).toHaveLength(before)
    expect(await t.cmd('')).toContain('исчерпан лимит подписки')
  })

  test('G5: formatTokens', () => {
    expect(formatTokens(0)).toBe('0')
    expect(formatTokens(999)).toBe('999')
    expect(formatTokens(1_000)).toBe('1 тыс.')
    expect(formatTokens(312_400)).toBe('312 тыс.')
    expect(formatTokens(1_200_000)).toBe('1,2 млн')
  })

  test('G5: /goal resume после исчерпания даёт ещё столько же', async () => {
    const t = await setup()
    await t.begin()
    t.server.spend(BUDGET + 1_000)
    await t.finish('completed', { text: 'успел половину' })
    expect(await t.cmd('resume')).toContain('Осталось в бюджете: 100 тыс.')
    expect(t.server.sets().at(-1)).toMatchObject({ tokenBudget: 2 * BUDGET + 1_000 })
    await t.turnNo(2)
    expect(t.server.goal.status).toBe('active')
  })

  test('G5: расход после придержки уменьшает бюджет при возврате', async () => {
    const t = await setup()
    await t.begin()
    t.server.spend(10_000)
    await t.driver.deliver(task('задача'))
    await until(() => t.server.goal.status === 'paused', 'пауза')
    t.server.spend(7_000)
    await t.finish('completed')
    await t.turnNo(2)
    // Расход самой задачи в цель не идёт.
    t.server.spend(50_000)
    await t.finish('completed')
    await t.turnNo(3)
    expect(t.server.sets().at(-1)).toMatchObject({
      status: 'active',
      tokenBudget: BUDGET - 7_000,
    })
    expect(await t.cmd('')).toContain('Потрачено: 17 тыс.')
  })

  test('G5a: budgetLimited — пауза и ровно одно сообщение с итогом', async () => {
    const t = await setup()
    await t.begin()
    t.server.spend(BUDGET)
    await t.finish('completed', { text: 'сводка сделанного' })
    await quiet()
    expect(t.count('Бюджет цели исчерпан')).toBe(1)
    expect(t.count('сводка сделанного')).toBe(1)
    expect(t.server.started).toHaveLength(1)
    await t.driver.deliver(say('что там?'))
    await t.turnNo(2)
    await t.finish('completed', { text: 'пауза' })
    await quiet()
    expect(t.count('Бюджет цели исчерпан')).toBe(1)
    expect(t.server.started).toHaveLength(2)
  })

  test('G5a: бюджет кончился на остатке придержанного хода — одно сообщение', async () => {
    const t = await setup()
    await t.begin()
    await t.driver.deliver(task('задача'))
    await until(() => t.server.goal.status === 'paused', 'пауза')
    t.server.spend(BUDGET)
    await t.finish('completed')
    await t.turnNo(2)
    await t.finish('completed', { text: 'задача сделана' })
    await quiet()
    expect(t.count('Бюджет цели исчерпан')).toBe(1)
    expect(t.server.started).toHaveLength(2)
  })

  test('G5a: usageLimited — одно сообщение, после снятия лимита не возобновляется', async () => {
    const t = await setup()
    await t.begin()
    const before = t.sent.length
    await t.finish('failed', { error: LIMIT })
    await wait(PAUSE_MS * 3)
    expect(t.sent.slice(before)).toHaveLength(1)
    expect(t.sent.at(-1)?.text).toContain('лимит')
    expect(t.sent.at(-1)?.text).toContain('сама не возобновится')
    expect(t.server.started).toHaveLength(1)
    expect(t.server.goal.status).toBe('usageLimited')
    await t.cmd('resume')
    await t.turnNo(2)
  })

  test('G5b: промежуточные ходы цели молчат, дневник — по записи на ход', async () => {
    const t = await setup()
    await t.begin()
    const before = t.sent.length
    for (let n = 1; n <= 3; n += 1) {
      await t.turnNo(n)
      await t.finish('completed', { text: `шаг ${n}` })
    }
    await t.turnNo(4)
    expect(t.sent).toHaveLength(before)
    expect(t.diary).toHaveLength(3)
    for (const [i, entry] of t.diary.entries()) {
      expect(entry.last_user_message).toBe('[цель] Разобрать почту')
      expect(entry.last_assistant_message).toBe(`шаг ${i + 1}`)
    }
    // Статус один на всю серию ходов.
    expect(t.status.filter(s => s.hook_event_name === 'UserPromptSubmit')).toHaveLength(1)
    expect(t.status.filter(s => s.hook_event_name === 'Stop')).toHaveLength(0)
  })
})

// ── смена нити и сбои ───────────────────────────────────────────────

describe('смена нити', () => {
  test('G6: на обычном пороге нить не меняется, на двойном — цель с остатком', async () => {
    const t = await setup({ deps: { rotateEveryTurns: 2 } })
    await t.begin()
    t.server.spend(30_000)
    for (let n = 1; n <= 3; n += 1) {
      await t.turnNo(n)
      await t.finish('completed')
    }
    await t.turnNo(4)
    expect(t.server.calls('thread/start')).toHaveLength(1)
    expect(t.server.handoffs).toBe(0)
    await t.finish('completed')
    await until(() => t.server.calls('thread/start').length === 2, 'новая нить')
    // Пятый ход — сводка, шестой — снова ход цели.
    await t.turnNo(6)
    expect(t.server.handoffs).toBe(1)
    expect(t.driver.thread).toBe('thr-new2')
    expect(t.server.current?.auto).toBe(true)
    expect(t.server.goal).toMatchObject({
      objective: 'Разобрать почту',
      status: 'active',
      tokenBudget: BUDGET - 30_000,
    })
    expect(JSON.stringify(t.server.calls('thread/inject_items'))).toContain('Цель (в работе')
    expect(await t.cmd('')).toContain('Потрачено: 30 тыс.')
  })

  test('G6: потеря нити — цель переносится с остатком бюджета', async () => {
    const first = await setup()
    await first.begin()
    first.server.spend(40_000)
    first.server.autoStart = false
    const server = new FakeServer()
    server.threadLost = true
    const second = await setup({ dir: first.dir, server })
    await second.turnNo(1)
    expect(server.goal).toMatchObject({
      objective: 'Разобрать почту',
      tokenBudget: BUDGET - 40_000,
    })
    expect(server.goal.threadId).toBe('thr-new1')
  })

  test('G6: /reset при активной цели — придержка, новая нить, цель идёт дальше', async () => {
    const t = await setup()
    await t.begin()
    t.server.spend(20_000)
    const requestPath = join(t.dir, 'reset-request')
    writeFileSync(requestPath, '42')
    const notes: string[] = []
    const serve = () =>
      serveResetRequest({
        requestPath,
        busy: () => t.driver.busy,
        reset: () => t.driver.resetThread(),
        prepare: () => t.driver.prepareReset(),
        abort: () => t.driver.abortReset(),
        notify: async (_chat, text) => void notes.push(text),
        log,
      })
    expect(await serve()).toBe(false)
    expect(t.server.goal.status).toBe('paused')
    expect(await serve()).toBe(false)
    await t.finish('completed')
    await quiet()
    expect(t.server.started).toHaveLength(1)
    expect(await serve()).toBe(true)
    expect(notes.join()).toContain('Сессия сброшена')
    // Второй ход — сводка старой нити, третий — ход цели в новой.
    await t.turnNo(3)
    expect(t.server.handoffs).toBe(1)
    expect(t.server.current?.auto).toBe(true)
    expect(t.server.goal).toMatchObject({ status: 'active', tokenBudget: BUDGET - 20_000 })
    expect(t.server.goal.threadId).toBe('thr-new2')
  })

  test('G6: /reset отменён по ожиданию — цель продолжается в прежней нити', async () => {
    const t = await setup()
    await t.begin()
    const requestPath = join(t.dir, 'reset-request')
    writeFileSync(requestPath, '42')
    const opts = {
      requestPath,
      busy: () => t.driver.busy,
      reset: () => t.driver.resetThread(),
      prepare: () => t.driver.prepareReset(),
      abort: () => t.driver.abortReset(),
      notify: async () => undefined,
      log,
    }
    await serveResetRequest(opts)
    const late = statSync(requestPath).mtimeMs + 31 * 60_000
    expect(await serveResetRequest({ ...opts, now: () => late })).toBe(true)
    await t.finish('completed')
    await t.turnNo(2)
    expect(t.server.calls('thread/start')).toHaveLength(1)
    expect(t.server.goal.status).toBe('active')
  })
})

describe('временный сбой хода цели', () => {
  test('G6a: паузы 15 и 60 с', () => {
    expect([...TURN_RETRY_PAUSES_MS]).toEqual([15_000, 60_000])
  })

  test('G6a: два повтора подряд, затем пауза цели и одно сообщение', async () => {
    const t = await setup()
    await t.begin()
    const before = t.sent.length
    for (let n = 1; n <= 3; n += 1) {
      await t.turnNo(n)
      await t.finish('failed', { error: OVERLOADED })
    }
    await wait(PAUSE_MS * 3)
    expect(t.server.started).toHaveLength(3)
    expect(t.sent.slice(before)).toHaveLength(1)
    expect(t.sent.at(-1)?.text).toContain('Работа над целью прервалась из-за сбоя, попыток: 3')
    // Текст ошибки остаётся в журнале.
    expect(t.sent.at(-1)?.text).not.toContain('overloaded')
    expect(t.sent.at(-1)?.text).toContain('Цель на паузе')
    expect(await t.cmd('')).toContain('на паузе')
  })

  test('G6a: удачный ход обнуляет счётчик повторов', async () => {
    const t = await setup()
    await t.begin()
    const before = t.sent.length
    const script = ['failed', 'failed', 'completed', 'failed', 'failed']
    for (const [i, status] of script.entries()) {
      await t.turnNo(i + 1)
      await t.finish(status, status === 'failed' ? { error: OVERLOADED } : {})
    }
    await t.turnNo(6)
    expect(t.sent).toHaveLength(before)
  })

  test('G6a: исход действия неизвестен — повтора нет, решает человек', async () => {
    const t = await setup()
    await t.begin()
    const before = t.sent.length
    t.server.item('started', MAIL)
    await t.finish('failed', { error: OVERLOADED })
    await wait(PAUSE_MS * 3)
    expect(t.server.started).toHaveLength(1)
    expect(t.sent.slice(before)).toHaveLength(1)
    expect(t.sent.at(-1)?.text).toContain('Работа над целью прервалась из-за сбоя')
    expect(t.sent.at(-1)?.text).toContain('mail.send')
    expect(t.sent.at(-1)?.text).toContain('Цель на паузе')
  })

  test('G6a: /stop во время паузы повтора — повтора нет', async () => {
    const t = await setup()
    await t.begin()
    await t.finish('failed', { error: OVERLOADED })
    await t.driver.deliver(STOP)
    await wait(PAUSE_MS * 3)
    expect(t.server.started).toHaveLength(1)
  })
})

// ── окончание ───────────────────────────────────────────────────────

describe('окончание', () => {
  test('G7: «выполнена» — ровно один раз, с итогом и расходом', async () => {
    const t = await setup()
    await t.begin()
    t.server.spend(12_000)
    t.server.modelStatus('complete')
    await t.finish('completed', { text: 'всё разобрано' })
    await quiet()
    t.server.serverTurn()
    await t.finish('completed')
    await quiet()
    expect(t.count('Цель выполнена')).toBe(1)
    const done = t.texts().find(x => x.includes('Цель выполнена'))
    expect(done).toContain('всё разобрано')
    expect(done).toContain('12 тыс.')
    expect(t.server.started).toHaveLength(2)
  })

  test('G7: «выполнена» на придержанном ходе — одно сообщение, цель не будится', async () => {
    const t = await setup()
    await t.begin()
    await t.driver.deliver(task('задача'))
    await until(() => t.server.goal.status === 'paused', 'пауза')
    t.server.modelStatus('complete')
    await t.finish('completed', { text: 'итог' })
    await t.turnNo(2)
    await t.finish('completed', { text: 'задача сделана' })
    await quiet()
    expect(t.count('Цель выполнена')).toBe(1)
    expect(t.server.started).toHaveLength(2)
  })

  test('G7: blocked — вопрос текстом, ответ из чата цели продолжает работу', async () => {
    const t = await setup()
    await t.begin()
    t.server.modelStatus('blocked')
    await t.finish('completed', { text: 'Нужен пароль от почты?' })
    await quiet()
    expect(t.count('Нужен пароль от почты?')).toBe(1)
    expect(t.server.started).toHaveLength(1)
    expect(await t.cmd('')).toContain('ждёт вашего ответа')
    await t.driver.deliver(say('другой чат', { chat_id: '77' }))
    await t.turnNo(2)
    await t.finish('completed', { text: 'ок' })
    await quiet()
    expect(t.server.started).toHaveLength(2)
    await t.driver.deliver(say('Пароль в сейфе'))
    await t.turnNo(3)
    await t.finish('completed', { text: 'принял' })
    await t.turnNo(4)
    expect(t.server.current?.auto).toBe(true)
    expect(t.server.goal.status).toBe('active')
  })

  test('G7: пауза самой моделью во время придержки драйвером не отменяется', async () => {
    const t = await setup()
    await t.begin()
    await t.driver.deliver(task('задача'))
    await until(() => t.server.goal.status === 'paused', 'пауза')
    t.server.modelStatus('paused')
    await t.finish('completed', { text: 'поставил на паузу' })
    await t.turnNo(2)
    await t.finish('completed', { text: 'задача сделана' })
    await quiet()
    expect(t.server.started).toHaveLength(2)
    expect(t.server.goal.status).toBe('paused')
    expect(t.texts()).toContain('поставил на паузу')
  })
})

describe('стыки: смена нити, перезапуск, сбои', () => {
  test.each(['resume', 'Новая цель'])('G6: /goal %s во время смены нити — отказ, агент не виснет', async args => {
    const t = await setup()
    await t.begin()
    await t.cmd(args === 'resume' ? 'pause' : 'clear')
    if (t.server.current !== undefined) await t.finish('completed', { text: 'шаг' })
    await quiet()
    t.server.holdHandoff = true
    const reset = t.driver.resetThread()
    await until(() => t.server.current !== undefined, 'ход со сводкой')
    const turns = t.server.started.length
    expect(await t.cmd(args)).toContain('Повторите команду')
    await t.finish('completed', { text: SUMMARY })
    await reset
    await quiet()
    expect(t.driver.busy).toBe(false)
    expect(t.server.started.length).toBe(turns)
    t.server.holdHandoff = false
    expect(await t.cmd(args)).toContain(args === 'resume' ? 'Продолжаю' : 'Цель принята')
    await t.turnNo(turns + 1)
  })

  test('G5: исчерпанный бюджет при /reset сам не пополняется, /goal resume даёт порцию', async () => {
    const t = await setup()
    await t.begin()
    await t.driver.prepareReset()
    t.server.spend(BUDGET + 50_000)
    await t.finish('completed', { text: 'шаг' })
    await t.driver.resetThread()
    await quiet()
    expect(t.count('Бюджет цели исчерпан')).toBe(1)
    expect(t.server.goal.status).toBe('paused')
    expect(goalFile(t.dir).goal).toMatchObject({ want: 'stop', tokenBudget: 0 })
    expect(await t.cmd('')).toContain('бюджет исчерпан')
    expect(await t.cmd('resume')).toContain('100 тыс.')
    expect(t.server.goal.status).toBe('active')
  })

  test('G2c: смерть посреди действия и потеря нити — пауза и одно сообщение', async () => {
    const first = await setup()
    await first.begin()
    first.server.item('started', MAIL)
    await quiet()
    first.server.autoStart = false
    await first.driver.stop()
    const server = new FakeServer()
    server.threadLost = true
    const next = await setup({ dir: first.dir, server })
    await quiet()
    expect(next.server.started).toHaveLength(0)
    expect(next.count('посреди действия')).toBe(1)
    expect(goalFile(next.dir).goal).toMatchObject({ want: 'stop', open: [] })
  })

  test('G7: blocked, перезапуск до конца хода — вопрос задан, ответ продолжает цель', async () => {
    const first = await setup()
    await first.begin()
    first.server.modelStatus('blocked')
    await quiet()
    first.server.autoStart = false
    await first.driver.stop()
    const server = new FakeServer()
    server.goals.set('thr', { ...first.server.goal })
    const next = await setup({ dir: first.dir, server })
    await quiet()
    expect(server.started).toHaveLength(0)
    expect(next.count('Работа над целью остановилась')).toBe(1)
    await next.driver.deliver(say('Что мешает?'))
    await next.turnNo(1)
    await next.finish('completed', { text: 'Нужен был доступ, уже есть' })
    await until(() => server.goal.status === 'active', 'цель снова в работе')
  })

  test('G5a: лимит на ходе цели закрывает статус и пишет дневник', async () => {
    const t = await setup()
    await t.begin()
    await t.finish('failed', { error: LIMIT })
    await quiet()
    expect(t.status.map(s => s.hook_event_name)).toEqual(['UserPromptSubmit', 'Stop'])
    expect(t.diary).toHaveLength(1)
  })

  test('G5a: лимит посреди действия цели — ход закрывается один раз', async () => {
    const t = await setup()
    await t.begin()
    t.server.item('started', MAIL)
    await quiet()
    await t.finish('failed', { error: LIMIT })
    await quiet()
    expect(t.status.filter(s => s.hook_event_name === 'Stop')).toHaveLength(1)
    expect(t.diary).toHaveLength(1)
  })

  test('G4: /stop в паузе повтора закрывает статус', async () => {
    const t = await setup({ deps: { turnRetryPausesMs: [60_000] } })
    await t.begin()
    await t.finish('failed', { error: OVERLOADED })
    await quiet()
    await t.driver.deliver(STOP)
    await quiet()
    expect(t.status.filter(s => s.hook_event_name === 'Stop')).toHaveLength(1)
  })

  test('G5a: бюджет кончился в ходе с дописанным сообщением, ход упал — сказано один раз', async () => {
    const t = await setup()
    await t.begin()
    await t.driver.deliver(say('и ещё вот это'))
    await quiet()
    t.server.spend(BUDGET + 1)
    await t.finish('failed', { error: OVERLOADED })
    await t.turnNo(2)
    await t.finish('completed', { text: 'ответ' })
    await quiet()
    expect(t.count('Бюджет цели исчерпан')).toBe(1)
    expect(t.count('ответ')).toBe(1)
  })
})
