// Непрерывность разговора на Codex: передача дел при смене нити, перезапуск с изменившейся
// памятью или инструкциями, дневник после сжатия, недоступная общая память.
//
// Поддельный app-server хранит историю каждой нити, а «модель» видит только историю своей
// нити: сводку она собирает из неё, поэтому тест ловит потерю текста по дороге.

import { afterEach, describe, expect, test } from 'bun:test'
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'fs'
import { tmpdir } from 'os'
import { join } from 'path'
import { Writable } from 'stream'

import { instructionsHash, stableInstructionsHash } from '../../src/harness/codex/bootstrap.js'
import {
  CodexDriver,
  ResetCancelledError,
  type CodexDriverDeps,
} from '../../src/harness/codex/driver.js'
import {
  acceptSummary,
  awaitsAnswer,
  composeHandoff,
  dialogFromTurns,
  freshDiary,
  HANDOFF_MARK,
  renderDialog,
  SUMMARY_MAX_CHARS,
} from '../../src/harness/codex/handoff.js'
import { serviceTurnRefusal } from '../../src/harness/codex/mcp-http.js'
import type { LineTransport } from '../../src/harness/codex/rpc.js'
import {
  changeReason,
  type ChangeConditions,
  type ThreadParticipant,
} from '../../src/harness/codex/thread-change.js'
import { createLogger } from '../../src/log.js'

const silent = createLogger('test', {
  stream: new Writable({ write: (_c, _e, cb) => cb() }),
})
const dirs: string[] = []
afterEach(() => {
  for (const d of dirs.splice(0)) rmSync(d, { recursive: true, force: true })
})

type Json = Record<string, unknown>
interface FakeTurn {
  user: string
  /** Дописки в идущий ход (turn/steer). */
  steers?: string[]
  agent: string
}
/** Как «модель» отвечает на запрос сводки. */
type SummaryMode = 'ok' | 'failed' | 'short' | 'hang'

/** 60 ходов подряд на загруженной машине идут дольше обычных 5 с. */
const LONG_TEST_MS = 30_000
const PROMISE = 'ОБЕЩАНИЕ: счёт Ивановой до 30 декабря'

/** Поддельный app-server с историей нитей; переживает перезапуск драйвера. */
class FakeCodex {
  readonly threads = new Map<string, { turns: FakeTurn[]; injected: string[] }>()
  readonly calls: Array<{ method: string; params: Json }> = []
  summary: SummaryMode = 'ok'
  /** Ответ на обычный ход. */
  answer: (text: string) => string = () => 'сделано'
  /** Обычные ходы ждут finish(). */
  manual = false
  failResume = false
  failThreadStart = false
  private seq = 0
  private open:
    | { threadId: string; id: string; user: string; service: boolean; steers: string[] }
    | undefined
  private lineCb: (line: string) => void = () => undefined

  transport(): LineTransport {
    let closed: (code: number | null) => void = () => undefined
    return {
      write: line => {
        const m = JSON.parse(line) as { id?: number; method?: string; params?: Json }
        if (m.method === undefined || m.id === undefined) return
        const { id, method, params } = m
        queueMicrotask(() => this.handle(id, method, params ?? {}))
      },
      onLine: cb => {
        this.lineCb = cb
      },
      onClose: cb => {
        closed = cb
      },
      kill: () => closed(0),
    }
  }

  notify(method: string, params: Json): void {
    this.lineCb(JSON.stringify({ jsonrpc: '2.0', method, params }))
  }
  count(method: string): number {
    return this.calls.filter(c => c.method === method).length
  }
  get serviceTurns(): number {
    return this.calls.filter(
      c => c.method === 'turn/start' && JSON.stringify(c.params).includes(HANDOFF_MARK),
    ).length
  }
  /** Всё, что видит модель в нити. */
  visible(threadId: string): string {
    const t = this.threads.get(threadId)
    return [...(t?.injected ?? []), ...(t?.turns.flatMap(x => [x.user, ...(x.steers ?? []), x.agent]) ?? [])].join('\n')
  }
  finish(status = 'completed', text?: string): void {
    const o = this.open
    if (o === undefined) throw new Error('no open turn')
    this.open = undefined
    const out = text ?? this.answer(o.user)
    if (status === 'completed') this.threads.get(o.threadId)!.turns.push({ user: o.user, steers: o.steers, agent: out })
    this.notify('turn/completed', {
      threadId: o.threadId,
      turn: {
        id: o.id,
        status,
        items: status === 'completed' ? [{ type: 'agentMessage', id: `m${o.id}`, text: out }] : [],
        ...(status === 'failed' ? { error: { message: 'bad request' } } : {}),
      },
    })
  }

  private handle(id: number, method: string, params: Json): void {
    this.calls.push({ method, params })
    const reply = (result: unknown): void =>
      this.lineCb(JSON.stringify({ jsonrpc: '2.0', id, result }))
    const fail = (message: string): void =>
      this.lineCb(JSON.stringify({ jsonrpc: '2.0', id, error: { code: -32000, message } }))
    const threadId = String(params.threadId ?? '')
    switch (method) {
      case 'initialize':
        return reply({})
      case 'thread/start': {
        if (this.failThreadStart) return fail('no space')
        const fresh = `thr-${this.threads.size + 1}`
        this.threads.set(fresh, { turns: [], injected: [] })
        return reply({ thread: { id: fresh, path: `/nowhere/${fresh}.jsonl` } })
      }
      case 'thread/resume':
        if (this.failResume) return fail(`no rollout found for thread id ${threadId}`)
        return reply({ thread: { id: threadId } })
      case 'thread/inject_items': {
        const items = params.items as Array<{ content: Array<{ text: string }> }>
        this.threads.get(threadId)!.injected.push(...items.map(i => i.content[0]!.text))
        return reply({})
      }
      case 'thread/turns/list': {
        const turns = this.threads.get(threadId)?.turns
        if (turns === undefined) return fail('no such thread')
        // Как настоящий: в кратком виде дописок нет, страницы идут от новых ходов к старым.
        const full = params.itemsView === 'full'
        const data = [...turns].reverse().map(t => ({
          items: [
            ...[t.user, ...(full ? (t.steers ?? []) : [])].map(text => ({
              type: 'userMessage',
              content: [{ type: 'text', text }],
            })),
            { type: 'agentMessage', text: t.agent },
          ],
        }))
        const from = Number(params.cursor ?? 0)
        const to = from + Number(params.limit)
        return reply({
          data: data.slice(from, to),
          nextCursor: to < data.length ? String(to) : null,
        })
      }
      case 'turn/start': {
        const user = (params.input as Array<{ text: string }>).map(i => i.text).join('\n')
        const turnId = `turn-${++this.seq}`
        const service = user.includes(HANDOFF_MARK)
        this.open = { threadId, id: turnId, user, service, steers: [] }
        reply({ turn: { id: turnId } })
        if (!service) {
          if (!this.manual) this.finish()
          return
        }
        if (this.summary === 'hang') return
        if (this.summary === 'failed') return this.finish('failed')
        if (this.summary === 'short') return this.finish('completed', 'Готово.')
        // «Модель» переносит обещания из всей видимой истории.
        const found = this.visible(threadId).match(/ОБЕЩАНИЕ: [^\n]+/g) ?? []
        const body = [...new Set(found)].join('\n')
        return this.finish('completed', `## Обещания\n${body}\n## Черновики\nнет${' '.repeat(80)}.`)
      }
      case 'turn/steer':
        this.open!.steers.push((params.input as Array<{ text: string }>)[0]!.text)
        return reply({ turnId: params.expectedTurnId })
      case 'turn/interrupt':
        reply({})
        if (this.open !== undefined) this.finish('interrupted')
        return
      case 'mcpServerStatus/list':
        return reply({ data: [] })
      default:
        return reply({})
    }
  }
}

interface Rig {
  driver: CodexDriver
  finals: string[]
  status: Json[]
  hooks: Array<{ hook: string; payload: Json }>
  notices: string[]
  exits: number
}

function newDir(): string {
  const dir = mkdtempSync(join(tmpdir(), 'codex-cont-'))
  dirs.push(dir)
  mkdirSync(join(dir, 'state'))
  return dir
}

function rig(codex: FakeCodex, dir: string, extra: Partial<CodexDriverDeps> = {}, diary = () => ''): Rig {
  const out: Omit<Rig, 'driver'> = { finals: [], status: [], hooks: [], notices: [], exits: 0 }
  const driver = new CodexDriver({
    connect: () => codex.transport(),
    workspace: dir,
    stateFile: join(dir, 'state', 'codex-thread.json'),
    log: silent,
    rotateAtBytes: 0,
    turnRetryPausesMs: [],
    effects: {
      status: async p => void out.status.push(p),
      deliverFinal: async (_chat, text) => void out.finals.push(text),
      memory: async (hook, payload) => {
        out.hooks.push({ hook, payload })
        return hook === 'session-start' ? diary() : ''
      },
      rebuildIdentity: async () => undefined,
      markRead: async () => undefined,
      markDone: async () => undefined,
      notifyOperator: async text => void out.notices.push(text),
    },
    ...extra,
  })
  const result = Object.assign(out, { driver })
  driver.onExit(() => void (result.exits += 1))
  return result
}

const tick = (ms = 5): Promise<void> => new Promise(r => setTimeout(r, ms))
const say = (d: CodexDriver, content: string, chat = '42'): Promise<boolean> =>
  d.deliver({ content, meta: { source: 'telegram', chat_id: chat } })
async function talk(d: CodexDriver, n: number, from = 1): Promise<void> {
  for (let i = from; i < from + n; i++) {
    await say(d, `сообщение ${i}`)
    await tick(2)
  }
}
const state = (dir: string): Json =>
  JSON.parse(readFileSync(join(dir, 'state', 'codex-thread.json'), 'utf8')) as Json

describe('передача дел при смене нити', () => {
  test('обещание с 5-го хода из 60 доходит до новой нити; прежним способом не дошло бы', async () => {
    const codex = new FakeCodex()
    codex.answer = u => (/сообщение 5(?!\d)/.test(u) ? `Хорошо. ${PROMISE}` : 'сделано')
    // Дневник, как его пишет stop-hook: обрезок до 200 символов на ход, в нить шло 3000 байт.
    const entry = (i: number): string =>
      `### 2026-12-27 10:${String(i).padStart(2, '0')} [stop-hook] {fact}\n\n` +
      `Просьба: сообщение ${i} | Ответ: ${i === 5 ? PROMISE : 'сделано '.repeat(20)}\n\n`
    const recap = Buffer.from(Array.from({ length: 60 }, (_, i) => entry(i + 1)).join(''))
      .subarray(-3000)
      .toString('utf8')
    const r = rig(codex, newDir(), {}, () => recap)
    await r.driver.start()
    await talk(r.driver, 60)
    await tick(20)
    expect(recap).not.toContain(PROMISE)
    expect(codex.serviceTurns).toBe(1)
    expect(r.driver.thread).toBe('thr-2')
    expect(codex.threads.get('thr-2')!.injected).toHaveLength(1)
    expect(codex.visible('thr-2')).toContain(PROMISE)
    // Следующее сообщение идёт уже в новую нить, следующей смены нет.
    await say(r.driver, 'что со счётом?')
    await tick()
    expect(codex.threads.get('thr-2')!.turns.at(-1)!.user).toContain('что со счётом?')
    expect(codex.count('thread/start')).toBe(2)
  }, LONG_TEST_MS)

  test('обещание переживает и вторую смену нити', async () => {
    const codex = new FakeCodex()
    codex.answer = u => (/сообщение 1(?!\d)/.test(u) ? PROMISE : 'сделано')
    const r = rig(codex, newDir(), { rotateEveryTurns: 10 })
    await r.driver.start()
    await talk(r.driver, 10)
    await tick(20)
    await talk(r.driver, 10, 11)
    await tick(20)
    expect(r.driver.thread).toBe('thr-3')
    expect(codex.visible('thr-3')).toContain(PROMISE)
  })

  test('человек служебного хода не видит: ни сообщений, ни статуса, ни дневника', async () => {
    const codex = new FakeCodex()
    const r = rig(codex, newDir(), { rotateEveryTurns: 1 })
    codex.manual = true
    codex.summary = 'hang'
    await r.driver.start()
    await say(r.driver, 'привет')
    await tick()
    codex.finish()
    await tick()
    expect(r.driver.inServiceTurn).toBe(true)
    const seen = [r.finals.length, r.status.length, r.hooks.filter(h => h.hook === 'stop').length]
    codex.finish('completed', 'x'.repeat(200))
    await tick(20)
    expect(r.driver.inServiceTurn).toBe(false)
    expect(r.driver.thread).toBe('thr-2')
    expect([r.finals.length, r.status.length, r.hooks.filter(h => h.hook === 'stop').length]).toEqual(seen)
    expect(serviceTurnRefusal().isError).toBe(true)
  })

  test.each(['failed', 'short'] as const)('сводка не удалась (%s): нить прежняя, повтор через 5 ходов', async mode => {
    const codex = new FakeCodex()
    codex.summary = mode
    const r = rig(codex, newDir(), { rotateEveryTurns: 10 })
    await r.driver.start()
    await talk(r.driver, 10)
    await tick(10)
    expect([codex.serviceTurns, r.driver.thread]).toEqual([1, 'thr-1'])
    await talk(r.driver, 4, 11)
    expect(codex.serviceTurns).toBe(1)
    codex.summary = 'ok'
    await talk(r.driver, 1, 15)
    await tick(20)
    expect([codex.serviceTurns, r.driver.thread]).toEqual([2, 'thr-2'])
  })

  test('двойной порог: после трёх неудач нить меняется с репликами, оператор предупреждён раз', async () => {
    const codex = new FakeCodex()
    codex.summary = 'failed'
    codex.answer = u => (/сообщение 3(?!\d)/.test(u) ? PROMISE : 'сделано')
    const r = rig(codex, newDir(), { rotateEveryTurns: 10 })
    await r.driver.start()
    await talk(r.driver, 20)
    await tick(20)
    expect(codex.serviceTurns).toBe(3)
    expect(r.driver.thread).toBe('thr-2')
    expect(codex.visible('thr-2')).toContain(PROMISE)
    expect(codex.visible('thr-2')).toContain('без сводки')
    expect(r.notices).toHaveLength(1)
  })

  test('агент ждёт ответа — нить не меняется и после перезапуска; ответ снимает ожидание', async () => {
    const codex = new FakeCodex()
    const dir = newDir()
    codex.answer = u => (/сообщение 2(?!\d)/.test(u) ? 'Отправлять письмо?' : 'сделано')
    let r = rig(codex, dir, { rotateEveryTurns: 2 })
    await r.driver.start()
    await talk(r.driver, 2)
    await tick(10)
    expect(codex.serviceTurns).toBe(0)
    await r.driver.stop()
    r = rig(codex, dir, { rotateEveryTurns: 2 })
    await r.driver.start()
    await tick(10)
    expect(codex.serviceTurns).toBe(0)
    await say(r.driver, 'да, отправляй')
    await tick(20)
    expect(r.driver.thread).toBe('thr-2')
  })

  test('ожидание ответа не держит нить дальше двойного порога', async () => {
    const codex = new FakeCodex()
    codex.answer = () => 'Продолжать?'
    const r = rig(codex, newDir(), { rotateEveryTurns: 3 })
    await r.driver.start()
    await talk(r.driver, 5)
    expect(codex.serviceTurns).toBe(0)
    await talk(r.driver, 1, 6)
    await tick(20)
    expect(r.driver.thread).toBe('thr-2')
  })

  test('обычный порог: сообщение человека прерывает сводку, это не неудача', async () => {
    const codex = new FakeCodex()
    const dir = newDir()
    const r = rig(codex, dir, { rotateEveryTurns: 3 })
    codex.summary = 'hang'
    await r.driver.start()
    await talk(r.driver, 3)
    await tick()
    expect(r.driver.inServiceTurn).toBe(true)
    codex.summary = 'ok'
    await say(r.driver, 'срочно')
    await tick(20)
    expect(codex.count('turn/interrupt')).toBe(1)
    expect(codex.threads.get('thr-1')!.turns.at(-2)!.user).toContain('срочно')
    expect(state(dir).handoffFailures).toBeUndefined()
    // Следующая попытка — сразу после ответа.
    expect(r.driver.thread).toBe('thr-2')
  })

  test('/reset: сообщение во время сводки ждёт и уходит в новую нить', async () => {
    const codex = new FakeCodex()
    const r = rig(codex, newDir())
    await r.driver.start()
    await talk(r.driver, 2)
    codex.summary = 'hang'
    const reset = r.driver.resetThread()
    await tick()
    await say(r.driver, 'после сброса')
    await tick()
    expect(codex.count('turn/interrupt')).toBe(0)
    codex.finish('completed', 'y'.repeat(100))
    await reset
    await tick()
    expect(codex.threads.get('thr-2')!.turns[0]!.user).toContain('после сброса')
    expect(codex.visible('thr-1')).not.toContain('после сброса')
  })

  test('/reset без сводки всё равно меняет нить и отдаёт реплики', async () => {
    const codex = new FakeCodex()
    codex.summary = 'failed'
    codex.answer = () => PROMISE
    const r = rig(codex, newDir())
    await r.driver.start()
    await talk(r.driver, 1)
    await r.driver.resetThread()
    expect(r.driver.thread).toBe('thr-2')
    expect(codex.visible('thr-2')).toContain(PROMISE)
    expect(r.notices).toEqual([])
  })

  test('зависшая сводка прерывается по времени, нить прежняя', async () => {
    const codex = new FakeCodex()
    codex.summary = 'hang'
    const r = rig(codex, newDir(), { rotateEveryTurns: 1, handoffTimeoutMs: 20 })
    await r.driver.start()
    await talk(r.driver, 1)
    await tick(60)
    expect([codex.count('turn/interrupt'), r.driver.thread, r.exits]).toEqual([1, 'thr-1', 0])
    codex.manual = true
    await say(r.driver, 'ещё')
    await tick()
    expect(codex.serviceTurns).toBe(1)
    expect(r.driver.busy).toBe(true)
  })

  test('thread/start не удался — старая нить работает дальше', async () => {
    const codex = new FakeCodex()
    const aborted: string[] = []
    const r = rig(codex, newDir(), {
      rotateEveryTurns: 2,
      participants: [{ name: 'p', changeAborted: async id => void aborted.push(id) }],
    })
    await r.driver.start()
    codex.failThreadStart = true
    await talk(r.driver, 2)
    await tick(20)
    expect([r.driver.thread, aborted]).toEqual(['thr-1', ['thr-1']])
    await say(r.driver, 'работаешь?')
    await tick()
    expect(r.finals).toHaveLength(3)
  })
})

describe('находки ревью: ничего не теряется тихо', () => {
  test('дописка человека в идущий ход попадает в дословные реплики', async () => {
    const codex = new FakeCodex()
    codex.manual = true
    codex.summary = 'failed'
    const r = rig(codex, newDir())
    await r.driver.start()
    await say(r.driver, 'сделай отчёт')
    await tick()
    await say(r.driver, 'и пришли его Петрову до пятницы')
    await tick()
    codex.finish()
    await tick()
    expect(await r.driver.resetThread()).toBe('dialog')
    expect(codex.visible('thr-2')).toContain('Петрову до пятницы')
  })

  test('обещание из прошлой сводки переживает две смены подряд без сводки', async () => {
    const codex = new FakeCodex()
    codex.answer = u => (/сообщение 1(?!\d)/.test(u) ? PROMISE : 'сделано')
    const r = rig(codex, newDir())
    await r.driver.start()
    await talk(r.driver, 1)
    expect(await r.driver.resetThread()).toBe('summary')
    codex.summary = 'failed'
    await say(r.driver, 'реплика второй нити')
    await tick()
    await r.driver.resetThread()
    await say(r.driver, 'реплика третьей нити')
    await tick()
    await r.driver.resetThread()
    const seen = codex.visible('thr-4')
    expect(seen).toContain(PROMISE)
    expect(seen).toContain('реплика второй нити')
    expect(seen).toContain('реплика третьей нити')
    // Удачная сводка заменяет накопленное.
    codex.summary = 'ok'
    await r.driver.resetThread()
    expect(codex.visible('thr-5')).toContain(PROMISE)
    expect(codex.visible('thr-5')).not.toContain('Более ранняя сводка')
  })

  test('ответ человека вдогонку к задаче снимает ожидание', async () => {
    const codex = new FakeCodex()
    const dir = newDir()
    codex.answer = u => (u.includes('письмо') ? 'Отправлять?' : 'сделано')
    const r = rig(codex, dir)
    await r.driver.start()
    await say(r.driver, 'подготовь письмо')
    await tick()
    expect(state(dir).awaiting).toEqual(['42'])
    codex.manual = true
    await r.driver.deliver({ content: 'задача', meta: { source: 'task_board', chat_id: '42' } })
    await tick()
    await say(r.driver, 'да')
    await tick()
    codex.finish()
    await tick()
    expect(state(dir).awaiting).toBeUndefined()
  })

  test('/stop во время сводки: /reset отменён, нить прежняя, неудача не засчитана', async () => {
    const codex = new FakeCodex()
    const dir = newDir()
    const r = rig(codex, dir)
    await r.driver.start()
    await talk(r.driver, 1)
    codex.summary = 'hang'
    const reset = r.driver.resetThread().catch((e: unknown) => e)
    await tick()
    const stop = { source: 'telegram', chat_id: '42', command: 'stop' }
    await r.driver.deliver({ content: '/stop', meta: stop })
    expect(await reset).toBeInstanceOf(ResetCancelledError)
    expect(r.driver.thread).toBe('thr-1')
    expect(state(dir).handoffFailures).toBeUndefined()
  })

  test('режим прокси сменился посреди сводки: она повторяется и нить меняется с ней', async () => {
    const codex = new FakeCodex()
    let mode: 'proxy' | 'direct' = 'proxy'
    const r = rig(codex, newDir(), { piiMode: () => mode, piiModePollMs: 5 })
    codex.answer = () => PROMISE
    await r.driver.start()
    await talk(r.driver, 1)
    codex.summary = 'hang'
    const reset = r.driver.resetThread()
    await tick()
    codex.summary = 'ok'
    mode = 'direct'
    expect(await reset).toBe('summary')
    expect([codex.serviceTurns, r.driver.piiMode]).toEqual([2, 'direct'])
    expect(codex.visible('thr-2')).toContain(PROMISE)
  })

  test('/stop между двумя попытками сводки тоже отменяет /reset', async () => {
    const codex = new FakeCodex()
    let mode: 'proxy' | 'direct' = 'proxy'
    const r = rig(codex, newDir(), { piiMode: () => mode, piiModePollMs: 5 })
    await r.driver.start()
    await talk(r.driver, 1)
    codex.summary = 'hang'
    const reset = r.driver.resetThread().catch((e: unknown) => e)
    await tick()
    codex.summary = 'ok'
    mode = 'direct'
    // Прокси-режим уже меняется: служебный ход прерван, новый ещё не начат.
    for (let i = 0; i < 200 && r.driver.inServiceTurn; i++) await Bun.sleep(1)
    expect(r.driver.inServiceTurn).toBe(false)
    const stop = { source: 'telegram', chat_id: '42', command: 'stop' }
    await r.driver.deliver({ content: '/stop', meta: stop })
    expect(await reset).toBeInstanceOf(ResetCancelledError)
    expect([codex.serviceTurns, r.driver.thread]).toEqual([1, 'thr-1'])
  })

  test('асинхронный вопрос, отвеченный вдогонку в том же ходу, нить не держит', async () => {
    const codex = new FakeCodex()
    const dir = newDir()
    codex.manual = true
    const r = rig(codex, dir)
    await r.driver.start()
    await say(r.driver, 'подготовь документ')
    await tick()
    const questions = [{ title: 'Отправлять?', options: null }]
    const item = { type: 'agentMessage', id: 'q', delivery: 'async', text: 'Уточнение', questions }
    codex.notify('item/completed', { threadId: 'thr-1', item })
    await tick()
    await say(r.driver, 'да')
    await tick()
    codex.finish('completed', 'Отправил.')
    await tick()
    expect(state(dir).awaiting).toBeUndefined()
  })

  test('один длинный отчёт не мешает дочитать более ранние реплики', async () => {
    const codex = new FakeCodex()
    codex.answer = u => (u.includes('отчёт') ? 'о'.repeat(30_000) : 'сделано')
    const r = rig(codex, newDir())
    await r.driver.start()
    await say(r.driver, 'ранняя просьба')
    await tick()
    await talk(r.driver, 10)
    await say(r.driver, 'пришли отчёт')
    await tick()
    codex.summary = 'failed'
    await r.driver.resetThread()
    expect(codex.visible('thr-2')).toContain('ранняя просьба')
  })

  test('сжатие посреди неудачной сводки: дневник возвращается в прежнюю нить', async () => {
    const codex = new FakeCodex()
    codex.summary = 'hang'
    let diary = ''
    const r = rig(codex, newDir(), { rotateEveryTurns: 1 }, () => diary)
    await r.driver.start()
    await talk(r.driver, 1)
    await tick()
    diary = '### 1 запись\nодин\n'
    codex.notify('item/completed', {
      threadId: 'thr-1',
      item: { type: 'contextCompaction', id: 'c' },
    })
    codex.finish('failed')
    await tick(10)
    expect(codex.threads.get('thr-1')!.injected.join()).toContain('один')
  })

  test('появление файла памяти не меняет отпечаток инструкций', () => {
    const dir = newDir()
    const file = join(dir, 'AGENTS.md')
    const path = 'core/passive/decisions.md'
    writeFileSync(file, `# П\n@${path}\nконец\n`)
    const before = stableInstructionsHash(dir, '')
    writeFileSync(file, `# П\n<!-- begin ${path} -->\nрешение\n<!-- end ${path} -->\nконец\n`)
    expect(stableInstructionsHash(dir, '')).toBe(before)
  })
})

describe('участники смены нити', () => {
  test('порядок вызовов и дословный блок', async () => {
    const codex = new FakeCodex()
    const log: string[] = []
    const p: ThreadParticipant = {
      name: 'goals',
      blocksChange: reason => void log.push(`blocks ${reason}`),
      beforeChange: async (reason, id) => void log.push(`before ${reason} ${id}`),
      handoffSection: () => '## Цель\nдойти до конца',
      afterChange: async (reason, a, b) => void log.push(`after ${reason} ${a} ${b}`),
    }
    const broken: ThreadParticipant = {
      name: 'broken',
      beforeChange: async () => {
        throw new Error('x')
      },
    }
    const r = rig(codex, newDir(), { rotateEveryTurns: 1, participants: [broken, p] })
    await r.driver.start()
    await talk(r.driver, 1)
    await tick(20)
    expect(log).toEqual(['blocks budget', 'before budget thr-1', 'after budget thr-1 thr-2'])
    expect(codex.visible('thr-2')).toContain('## Цель\nдойти до конца')
  })

  test('отказ участника держит нить до двойного порога', async () => {
    const codex = new FakeCodex()
    const r = rig(codex, newDir(), {
      rotateEveryTurns: 2,
      participants: [{ name: 'goals', blocksChange: () => 'цель активна' }],
    })
    await r.driver.start()
    await talk(r.driver, 3)
    expect(codex.serviceTurns).toBe(0)
    await talk(r.driver, 1, 4)
    await tick(20)
    expect(r.driver.thread).toBe('thr-2')
  })
})

describe('перезапуск', () => {
  const memory = (text: string): string =>
    `# Правила\n<!-- begin core/passive/decisions.md -->\n${text}\n<!-- end core/passive/decisions.md -->\n`

  function withFiles(dir: string): Partial<CodexDriverDeps> {
    return {
      identityHash: () => stableInstructionsHash(dir, ''),
      fullIdentityHash: () => instructionsHash(dir, ''),
    }
  }

  test('изменилась только память — та же нить; изменились правила — новая со сводкой', async () => {
    const codex = new FakeCodex()
    codex.answer = () => PROMISE
    const dir = newDir()
    const file = join(dir, 'AGENTS.md')
    writeFileSync(file, memory('решение 1'))
    let r = rig(codex, dir, withFiles(dir))
    await r.driver.start()
    await talk(r.driver, 1)
    await r.driver.stop()

    writeFileSync(file, memory('решение 1\nрешение 2'))
    r = rig(codex, dir, withFiles(dir))
    await r.driver.start()
    await tick(10)
    expect([r.driver.thread, codex.serviceTurns]).toEqual(['thr-1', 0])
    await r.driver.stop()

    writeFileSync(file, memory('решение 1\nрешение 2').replace('# Правила', '# Правила 2'))
    r = rig(codex, dir, withFiles(dir))
    await r.driver.start()
    await tick(20)
    expect([r.driver.thread, codex.serviceTurns]).toEqual(['thr-2', 1])
    expect(codex.visible('thr-2')).toContain(PROMISE)
    const backup = readFileSync(join(dir, 'state', 'codex-thread.backup.jsonl'), 'utf8')
    expect(backup).toContain('"thr-1"')
    await r.driver.stop()

    r = rig(codex, dir, withFiles(dir))
    await r.driver.start()
    await tick(10)
    expect(codex.count('thread/start')).toBe(2)
  })

  test('состояние старой версии нить не меняет; новое состояние старая версия читает', async () => {
    const codex = new FakeCodex()
    codex.threads.set('thr-1', { turns: [], injected: [] })
    const dir = newDir()
    writeFileSync(join(dir, 'AGENTS.md'), memory('а'))
    const old = { threadId: 'thr-1', identityHash: 'отпечаток-старой-версии' }
    writeFileSync(join(dir, 'state', 'codex-thread.json'), JSON.stringify(old))
    const r = rig(codex, dir, withFiles(dir))
    await r.driver.start()
    await tick(10)
    expect(codex.count('thread/start')).toBe(0)
    // Старая версия сравнивает identityHash с отпечатком всего AGENTS.md.
    expect(state(dir)).toMatchObject({ threadId: 'thr-1', identityHash: instructionsHash(dir, '') })
  })

  test('счётчик ходов переживает перезапуск', async () => {
    const codex = new FakeCodex()
    const dir = newDir()
    let r = rig(codex, dir, { rotateEveryTurns: 4 })
    await r.driver.start()
    await talk(r.driver, 3)
    await r.driver.stop()
    r = rig(codex, dir, { rotateEveryTurns: 4 })
    await r.driver.start()
    await talk(r.driver, 1, 4)
    await tick(20)
    expect(r.driver.thread).toBe('thr-2')
  })

  test('старую нить не продолжить: новая получает её реплики, а без них — прошлую сводку', async () => {
    const codex = new FakeCodex()
    codex.answer = () => PROMISE
    const dir = newDir()
    let r = rig(codex, dir)
    await r.driver.start()
    await talk(r.driver, 1)
    await r.driver.stop()
    codex.failResume = true
    r = rig(codex, dir)
    await r.driver.start()
    expect(codex.visible('thr-2')).toContain(PROMISE)
    await r.driver.resetThread()
    await r.driver.stop()
    // Файлы нитей пропали совсем: остаётся codex-handoff.json.
    expect(existsSync(join(dir, 'state', 'codex-handoff.json'))).toBe(true)
    const lost = new FakeCodex()
    lost.failResume = true
    r = rig(lost, dir)
    await r.driver.start()
    expect(lost.visible('thr-1')).toContain(PROMISE)
  })
})

describe('дневник после сжатия', () => {
  const compacted = (codex: FakeCodex): void =>
    codex.notify('item/completed', { threadId: 'thr-1', item: { type: 'contextCompaction', id: 'c' } })

  test('возвращаются только новые записи; повторное сжатие ничего не добавляет', async () => {
    const codex = new FakeCodex()
    let diary = '## Журнал\n\n### 1 запись\nодин\n'
    const r = rig(codex, newDir(), {}, () => diary)
    await r.driver.start()
    diary += '\n### 2 запись\nдва\n'
    compacted(codex)
    compacted(codex)
    await tick(10)
    const injected = codex.threads.get('thr-1')!.injected
    expect(injected).toHaveLength(1)
    expect(injected[0]).toContain('два')
    expect(injected[0]).not.toContain('один')
    expect(r.hooks.some(h => h.hook === 'session-start' && h.payload.source === 'compact')).toBe(true)
    diary += '\n### 3 запись\nтри\n'
    compacted(codex)
    await tick(10)
    expect(injected).toHaveLength(2)
    expect(injected[1]).not.toContain('два')
  })
})

describe('недоступная общая память', () => {
  test('агент узнаёт о сбое в следующем ходе один раз', async () => {
    const codex = new FakeCodex()
    const r = rig(codex, newDir())
    await r.driver.start()
    codex.notify('mcpServer/startupStatus/updated', {
      threadId: 'thr-1',
      name: 'second_brain-memory',
      status: 'failed',
      error: 'refused',
      failureReason: null,
    })
    await talk(r.driver, 2)
    const [first, second] = codex.threads.get('thr-1')!.turns
    expect(first!.user).toContain('second-brain) сейчас недоступна')
    expect(second!.user).not.toContain('недоступна')
  })
})

describe('чистые функции', () => {
  const base: ChangeConditions = {
    turns: 0, bytes: 0, turnsBudget: 60, bytesBudget: 6, identityStale: false, queued: false,
    awaitingHuman: false, retryAtTurn: 0,
  }
  test.each<[Partial<ChangeConditions>, string | undefined]>([
    [{}, undefined],
    [{ turns: 60 }, 'budget'],
    [{ bytes: 6 }, 'budget'],
    [{ turns: 60, queued: true }, undefined],
    [{ turns: 60, awaitingHuman: true }, undefined],
    [{ turns: 60, retryAtTurn: 65 }, undefined],
    [{ turns: 120, awaitingHuman: true, queued: true, retryAtTurn: 125 }, 'limit'],
    [{ bytes: 12 }, 'limit'],
    [{ identityStale: true }, 'identity'],
    [{ identityStale: true, awaitingHuman: true }, undefined],
    [{ turns: 999, bytes: 999, turnsBudget: 0, bytesBudget: 0 }, undefined],
  ])('changeReason %j → %s', (over, want) => {
    expect(changeReason({ ...base, ...over })).toBe(want as never)
  })

  test('awaitsAnswer: вопрос в конце — да, в ссылке или середине отчёта — нет', () => {
    expect(awaitsAnswer('Готово. Отправлять?')).toBe(true)
    expect(awaitsAnswer('Пришлите, пожалуйста, договор.')).toBe(true)
    expect(awaitsAnswer('Готово: https://x.ru/?id=1')).toBe(false)
    expect(awaitsAnswer(`Вы спрашивали: где? ${'Отчёт. '.repeat(100)}`)).toBe(false)
  })

  test('сводка: отписка не принимается, слишком длинная обрезается', () => {
    expect(acceptSummary('Готово.')).toBeUndefined()
    expect(acceptSummary('я'.repeat(SUMMARY_MAX_CHARS + 5))!.length).toBeLessThan(SUMMARY_MAX_CHARS + 40)
  })

  test('реплики: служебные части и ходы отброшены, порядок прямой, объём соблюдён', () => {
    const turn = (user: string[], agent: string): Json => ({
      items: [
        { type: 'userMessage', content: user.map(text => ({ type: 'text', text })) },
        { type: 'agentMessage', text: agent },
      ],
    })
    const lines = dialogFromTurns([
      turn([`${HANDOFF_MARK} сводка`], 'секретная сводка'),
      turn(['[служебно] память', '<channel source="telegram" chat_id="1">второй</channel>'], 'ответ 2'),
      turn(['## Журнал предыдущих сессий\n…', 'первый'], 'ответ 1'),
    ])
    expect(lines.map(l => l.text)).toEqual(['первый', 'ответ 1', 'второй', 'ответ 2'])
    expect(renderDialog(lines, 40)).toBe('Человек: второй\nАгент: ответ 2')
  })

  test('нечего передавать — пустой текст; дневник без записей — пусто', () => {
    expect(composeHandoff({ summary: undefined, dialog: '', sections: [] })).toBe('')
    expect(freshDiary('', undefined)).toEqual({ text: '', mark: undefined })
  })
})
