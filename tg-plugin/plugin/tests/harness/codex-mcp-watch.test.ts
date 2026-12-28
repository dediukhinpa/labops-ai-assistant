// Наблюдение за MCP-серверами общей памяти (src/harness/codex/mcp-watch.ts).
import { describe, expect, test } from 'bun:test'

import {
  MCP_ATTEMPT_TIMEOUT_MS,
  MCP_FLAP_WINDOW_MS,
  MCP_HUMAN_NOTICE,
  MCP_NOTE_DOWN,
  MCP_NOTE_UP,
  McpWatch,
} from '../../src/harness/codex/mcp-watch.js'

const THREAD = 't1'
const MEMORY = 'second_brain-memory'
const TASKS = 'second_brain-tasks'
const TRANSPORT = 'tool call error\n\nCaused by:\n    Transport send error: error sending request'

interface Listed {
  name: string
  runtimeStatus: string | null
  toolsError?: string | null
}

const UNSET =
  "MCP startup failed: Environment variable AGENT_BEARER for MCP server 'second_brain-memory' is not set"
const NOT_LOGGED_IN = 'The second_brain-memory MCP server is not logged in. Run `codex mcp login`.'
const BAD_KEY = "Error calling tool 'recall': Invalid or unknown bearer token"

function setup() {
  const state = {
    time: 1_000_000,
    idle: true,
    listed: [] as Listed[],
    reloadFails: false,
    listFails: false,
    notifyFails: false,
    reloadGate: undefined as Promise<void> | undefined,
  }
  const calls: Array<{ method: string; params: unknown }> = []
  const sent: string[] = []
  const logged: string[] = []
  const log = (msg: string, ctx?: Record<string, unknown>): void => {
    logged.push(`${msg} ${JSON.stringify(ctx ?? {})}`)
  }
  const watch = new McpWatch({
    request: async (method, params) => {
      calls.push({ method, params })
      if (method === 'config/mcpServer/reload') {
        await state.reloadGate
        if (state.reloadFails) throw new Error('reload сломан')
        return {}
      }
      if (state.listFails) throw new Error('list сломан')
      return { data: state.listed }
    },
    canReload: () => state.idle,
    notifyOperator: async text => {
      if (state.notifyFails) throw new Error('нет сети')
      sent.push(text)
    },
    log: { debug: log, info: log, warn: log, error: log },
    now: () => state.time,
  })
  const startup = (name: string, status: string, extra: object = {}): void =>
    watch.onNotification(
      'mcpServer/startupStatus/updated',
      { threadId: THREAD, name, status, error: null, failureReason: null, ...extra },
      THREAD,
    )
  const toolCall = (status: string, message?: string, server = MEMORY, reply?: string): void =>
    watch.onNotification(
      'item/completed',
      {
        threadId: THREAD,
        item: {
          type: 'mcpToolCall', server, status,
          error: message === undefined ? null : { message },
          result: reply === undefined ? null : { content: [{ type: 'text', text: reply }] },
        },
      },
      THREAD,
    )
  const after = async (ms: number): Promise<void> => {
    state.time += ms
    await watch.tick(THREAD)
  }
  const reloads = (): number => calls.filter(c => c.method === 'config/mcpServer/reload').length
  const fail = (...names: string[]): void => {
    state.listed = names.map(name => ({ name, runtimeStatus: 'failed' }))
    for (const name of names) startup(name, 'failed', { error: 'нет связи' })
  }
  /** Память поднялась: дальше её пропажа — настоящий сбой. */
  const works = (...names: string[]): void => {
    for (const name of names) startup(name, 'ready')
  }
  /** Память вернулась: событие подтверждено списком. */
  const back = async (...names: string[]): Promise<void> => {
    const rest = state.listed.filter(s => !names.includes(s.name))
    state.listed = [...rest, ...names.map(name => ({ name, runtimeStatus: 'connected' }))]
    works(...names)
    await watch.tick(THREAD)
  }
  return {
    watch, state, calls, sent, logged, startup, toolCall, after, reloads, fail, works, back,
  }
}

describe('McpWatch: переподключение', () => {
  test('паузы 5 с, 30 с, 2 мин, 10 мин, последняя повторяется', async () => {
    const t = setup()
    t.fail(MEMORY)
    let done = 0
    for (const pause of [5_000, 30_000, 120_000, 600_000, 600_000]) {
      await t.after(pause - 1)
      expect(t.reloads()).toBe(done)
      await t.after(1)
      done += 1
      expect(t.reloads()).toBe(done)
    }
  })

  test('формы запросов reload и list', async () => {
    const t = setup()
    t.fail(MEMORY)
    await t.after(5_000)
    expect(t.calls).toEqual([
      { method: 'config/mcpServer/reload', params: undefined },
      { method: 'mcpServerStatus/list', params: { threadId: THREAD, detail: 'toolsAndAuthOnly' } },
    ])
  })

  test('во время хода reload не идёт', async () => {
    const t = setup()
    t.fail(MEMORY)
    t.state.idle = false
    await t.after(60_000)
    expect(t.reloads()).toBe(0)
    t.state.idle = true
    await t.after(0)
    expect(t.reloads()).toBe(1)
  })

  test('параллельные tick дают один reload', async () => {
    const t = setup()
    t.fail(MEMORY)
    let open = (): void => undefined
    t.state.reloadGate = new Promise<void>(resolve => { open = resolve })
    t.state.time += 5_000
    const first = t.watch.tick(THREAD)
    const second = t.watch.tick(THREAD)
    open()
    await Promise.all([first, second])
    expect(t.reloads()).toBe(1)
  })

  test('starting после reload — не неудача: ждём события', async () => {
    const t = setup()
    t.fail(MEMORY)
    t.state.listed = [{ name: MEMORY, runtimeStatus: 'starting' }]
    await t.after(5_000)
    await t.after(15_000)
    await t.after(30_000)
    expect(t.reloads()).toBe(1)
    t.startup(MEMORY, 'failed')
    await t.after(30_000)
    expect(t.reloads()).toBe(2)
  })

  test('бесконечный starting считается неудачей по сроку', async () => {
    const t = setup()
    t.fail(MEMORY)
    t.state.listed = [{ name: MEMORY, runtimeStatus: 'starting' }]
    await t.after(5_000)
    await t.after(MCP_ATTEMPT_TIMEOUT_MS)
    await t.after(30_000)
    expect(t.reloads()).toBe(2)
  })

  test('успех по list закрывает инцидент', async () => {
    const t = setup()
    t.fail(MEMORY)
    t.state.listed = [{ name: MEMORY, runtimeStatus: 'connected', toolsError: null }]
    await t.after(5_000)
    await t.after(3_600_000)
    expect(t.reloads()).toBe(1)
    expect(t.logged.some(line => line.includes('снова доступны'))).toBe(true)
    expect(t.sent).toEqual([])
  })

  test('connected с toolsError — сервер всё ещё лежит', async () => {
    const t = setup()
    t.works(MEMORY)
    t.toolCall('failed', TRANSPORT)
    t.state.listed = [{ name: MEMORY, runtimeStatus: 'connected', toolsError: 'startup failed' }]
    await t.after(5_000)
    await t.after(30_000)
    expect(t.reloads()).toBe(2)
    expect(t.sent).toHaveLength(1)
  })
})

describe('McpWatch: разбор событий', () => {
  test('ready после reload при лежащем сервере не закрывает сбой', async () => {
    const t = setup()
    t.works(MEMORY)
    t.toolCall('failed', TRANSPORT)
    t.state.listed = [{ name: MEMORY, runtimeStatus: 'connected', toolsError: 'startup failed' }]
    t.startup(MEMORY, 'ready')
    expect(t.watch.takeAgentNote()).toBe(MCP_NOTE_DOWN)
    await t.after(0)
    await t.after(5_000)
    await t.after(30_000)
    expect(t.watch.takeAgentNote()).toBeUndefined()
    expect(t.sent).toEqual([MCP_HUMAN_NOTICE])
  })

  test('чужая нить и чужой сервер игнорируются, threadId null принимается', () => {
    const t = setup()
    t.startup(MEMORY, 'failed', { threadId: 'other' })
    t.startup('github', 'failed')
    t.toolCall('failed', TRANSPORT, 'github')
    expect(t.watch.takeAgentNote()).toBeUndefined()
    t.startup(MEMORY, 'failed', { threadId: null })
    expect(t.watch.takeAgentNote()).toBe(MCP_NOTE_DOWN)
  })

  test('ошибка самого инструмента — не инцидент', () => {
    const t = setup()
    t.toolCall('failed', 'tool call error: invalid arguments: missing field query')
    expect(t.watch.takeAgentNote()).toBeUndefined()
  })

  test('транспортный сбой открывает инцидент, успешный вызов закрывает', async () => {
    const t = setup()
    t.toolCall('failed', TRANSPORT)
    expect(t.watch.takeAgentNote()).toBe(MCP_NOTE_DOWN)
    t.toolCall('completed')
    await t.after(3_600_000)
    expect(t.reloads()).toBe(0)
    expect(t.watch.takeAgentNote()).toBe(MCP_NOTE_UP)
  })

  test('мусор в params не бросает', () => {
    const t = setup()
    for (const method of ['item/completed', 'mcpServer/startupStatus/updated', 'x']) {
      expect(() => t.watch.onNotification(method, null, THREAD)).not.toThrow()
    }
  })
})

describe('McpWatch: предупреждение оператору', () => {
  test('четыре сервера — одно предупреждение после 2 неудач, простыми словами', async () => {
    const t = setup()
    const names = [MEMORY, TASKS, 'second_brain-memory_router', 'second_brain-agent_router']
    t.works(...names)
    t.fail(...names)
    for (const name of names) t.startup(name, 'failed', { error: 'http://10.0.0.1/mcp?t=secret' })
    await t.after(5_000)
    expect(t.sent).toEqual([])
    await t.after(30_000)
    expect(t.sent).toHaveLength(1)
    expect(t.sent[0]).toBe(MCP_HUMAN_NOTICE)
    expect(t.sent[0]).not.toMatch(/[a-z]|автори|токен|сервер/i)
    await t.after(120_000)
    await t.after(600_000)
    expect(t.sent).toHaveLength(1)
  })

  test('ошибка в журнале обрезана до 200 символов', () => {
    const t = setup()
    t.startup(MEMORY, 'failed', { error: 'я'.repeat(500) })
    expect(t.logged.join()).toContain('я'.repeat(200))
    expect(t.logged.join()).not.toContain('я'.repeat(201))
  })

  test('ключ перестал приниматься: редкие попытки, сообщение после второй неудачи', async () => {
    const t = setup()
    t.works(MEMORY)
    t.state.listed = [{ name: MEMORY, runtimeStatus: 'authenticationRequired' }]
    t.startup(MEMORY, 'failed', { error: NOT_LOGGED_IN })
    await t.after(599_999)
    expect(t.reloads()).toBe(0)
    await t.after(1)
    expect(t.sent).toEqual([])
    await t.after(600_000)
    expect(t.reloads()).toBe(2)
    expect(t.sent).toEqual([MCP_HUMAN_NOTICE])
  })

  test('мигание в пределах 30 минут без второго предупреждения, позже — снова', async () => {
    const t = setup()
    const outage = async (): Promise<void> => {
      t.works(MEMORY)
      t.fail(MEMORY)
      await t.after(5_000)
      await t.after(30_000)
      await t.back(MEMORY)
    }
    await outage()
    await outage()
    expect(t.sent).toHaveLength(1)
    t.state.time += MCP_FLAP_WINDOW_MS
    await outage()
    expect(t.sent).toHaveLength(2)
  })

  test('сбой после мигания затянулся дольше окна — предупреждение всё же уходит', async () => {
    const t = setup()
    t.works(MEMORY)
    t.fail(MEMORY)
    await t.after(5_000)
    await t.after(30_000)
    await t.back(MEMORY)
    t.fail(MEMORY)
    await t.after(5_000)
    t.fail(MEMORY)
    await t.after(30_000)
    t.fail(MEMORY)
    expect(t.sent).toHaveLength(1)
    await t.after(MCP_FLAP_WINDOW_MS)
    t.fail(MEMORY)
    expect(t.sent).toHaveLength(2)
  })

  test('перезапуск app-server не даёт второго предупреждения', async () => {
    const t = setup()
    t.works(MEMORY)
    t.fail(MEMORY)
    await t.after(5_000)
    await t.after(30_000)
    t.state.time += MCP_FLAP_WINDOW_MS
    t.watch.onServerRestart()
    t.fail(MEMORY)
    await t.after(120_000)
    await t.after(600_000)
    expect(t.reloads()).toBeGreaterThan(2)
    expect(t.sent).toHaveLength(1)
  })

  test('несостоявшаяся отправка повторяется при следующей неудаче', async () => {
    const t = setup()
    t.state.notifyFails = true
    t.works(MEMORY)
    t.fail(MEMORY)
    await t.after(5_000)
    await t.after(30_000)
    t.state.notifyFails = false
    await t.after(120_000)
    expect(t.sent).toHaveLength(1)
  })

  test('ошибки reload и list перехвачены и считаются неудачами', async () => {
    const t = setup()
    t.works(MEMORY)
    t.fail(MEMORY)
    t.state.reloadFails = true
    await t.after(5_000)
    t.state.reloadFails = false
    t.state.listFails = true
    await t.after(30_000)
    await t.after(MCP_ATTEMPT_TIMEOUT_MS)
    expect(t.sent).toHaveLength(1)
  })
})

describe('McpWatch: находки ревью', () => {
  test('серверы поднялись по очереди после перезапуска: ложного сообщения нет', async () => {
    for (const order of [[TASKS, MEMORY], [MEMORY, TASKS]]) {
      for (const tickBetween of [false, true]) {
        const t = setup()
        t.works(MEMORY, TASKS)
        t.fail(MEMORY, TASKS)
        await t.after(5_000)
        t.watch.onServerRestart()
        t.state.listed = [MEMORY, TASKS].map(name => ({ name, runtimeStatus: 'starting' }))
        for (const name of order) {
          t.state.listed = t.state.listed.map(s =>
            s.name === name ? { name, runtimeStatus: 'connected' } : s)
          t.startup(name, 'ready')
          if (tickBetween) await t.after(0)
        }
        await t.after(0)
        expect(t.sent).toEqual([])
        expect(t.watch.takeAgentNote()).toBeUndefined()
        await t.after(3_600_000)
        expect(t.reloads()).toBe(1)
      }
    }
  })

  test('слова о ключе в обычной ошибке инструмента не выключают предупреждение', async () => {
    for (const quote of ['auth required', 'is not logged in', 'Invalid or unknown bearer token']) {
      const t = setup()
      t.works(MEMORY)
      const text = `Error calling tool 'write_note': bad title «${quote}» in the note`
      t.toolCall('failed', undefined, MEMORY, text)
      t.fail(MEMORY)
      await t.after(5_000)
      await t.after(30_000)
      expect(t.sent).toEqual([MCP_HUMAN_NOTICE])
    }
  })

  test('ключ не принят, потом моргнула связь: агенту ничего', async () => {
    const t = setup()
    t.toolCall('failed', undefined, MEMORY, BAD_KEY)
    t.fail(MEMORY)
    expect(t.watch.takeAgentNote()).toBeUndefined()
    await t.back(MEMORY)
    expect(t.watch.takeAgentNote()).toBeUndefined()
  })

  test('ключ оказался негодным, пока памяти нет: «снова доступна» не говорим', async () => {
    const t = setup()
    t.fail(MEMORY)
    expect(t.watch.takeAgentNote()).toBe(MCP_NOTE_DOWN)
    t.startup(MEMORY, 'failed', { error: NOT_LOGGED_IN })
    expect(t.watch.takeAgentNote()).toBeUndefined()

    const u = setup()
    u.works(MEMORY)
    u.fail(MEMORY)
    expect(u.watch.takeAgentNote()).toBe(MCP_NOTE_DOWN)
    u.toolCall('failed', undefined, MEMORY, BAD_KEY)
    expect(u.watch.takeAgentNote()).toBeUndefined()
    await u.back(MEMORY)
    expect(u.watch.takeAgentNote()).toBeUndefined()
    u.toolCall('completed')
    expect(u.watch.takeAgentNote()).toBe(MCP_NOTE_UP)
  })

  test('доска задач лежит, память пропала второй раз через час: второе сообщение', async () => {
    const t = setup()
    t.works(MEMORY, TASKS)
    t.fail(MEMORY, TASKS)
    await t.after(5_000)
    await t.after(30_000)
    expect(t.sent).toHaveLength(1)
    await t.back(MEMORY)
    await t.after(3_600_000)
    t.fail(MEMORY)
    for (const pause of [5_000, 30_000, 120_000, 600_000]) await t.after(pause)
    expect(t.sent).toHaveLength(2)
  })

  test('в журнале видно, что дело в ключе и что человек предупреждён', async () => {
    const t = setup()
    t.works(MEMORY)
    t.fail(MEMORY)
    await t.after(5_000)
    t.startup(MEMORY, 'failed', { error: NOT_LOGGED_IN })
    expect(t.logged.filter(line => line.includes('"auth":true'))).toHaveLength(1)
    t.state.listed = [{ name: MEMORY, runtimeStatus: 'authenticationRequired' }]
    await t.after(600_000)
    expect(t.sent).toHaveLength(1)
    const told = t.logged.filter(line => line.includes('человеку сказано'))
    expect(told.join()).toContain(MEMORY)
  })
})

describe('McpWatch: памяти у агента не было', () => {
  const pass = async (t: ReturnType<typeof setup>): Promise<void> => {
    for (const pause of [5_000, 30_000, 120_000, 600_000, 600_000]) await t.after(pause)
  }

  test('ключ не задан: одна запись в журнале, ни сообщений, ни переподключений', async () => {
    const t = setup()
    for (const name of [MEMORY, TASKS]) t.startup(name, 'failed', { error: UNSET })
    await pass(t)
    t.watch.onServerRestart()
    t.startup(MEMORY, 'failed', { error: UNSET })
    expect(t.sent).toEqual([])
    expect(t.reloads()).toBe(0)
    expect(t.watch.takeAgentNote()).toBeUndefined()
    expect(t.logged.filter(line => line.includes('не подключена'))).toHaveLength(2)
  })

  test('сервер отвечает 401 (failureReason null): человеку и агенту ничего', async () => {
    const t = setup()
    t.state.listed = [{ name: MEMORY, runtimeStatus: 'authenticationRequired' }]
    t.startup(MEMORY, 'failed', { error: NOT_LOGGED_IN })
    expect(t.watch.takeAgentNote()).toBeUndefined()
    await pass(t)
    expect(t.sent).toEqual([])
    expect(t.reloads()).toBeLessThanOrEqual(2)
  })

  test('неверный ключ виден только в ответе инструмента: и позже, при сбое связи, тихо', async () => {
    for (const viaError of [true, false]) {
      const t = setup()
      t.works(MEMORY)
      if (viaError) t.toolCall('failed', BAD_KEY)
      else t.toolCall('failed', undefined, MEMORY, BAD_KEY)
      t.startup(MEMORY, 'ready')
      t.fail(MEMORY)
      await pass(t)
      expect(t.sent).toEqual([])
    }
  })

  test('ключ починили: успешный вызов снова делает пропажу памяти сбоем', async () => {
    const t = setup()
    t.toolCall('failed', undefined, MEMORY, BAD_KEY)
    t.toolCall('completed')
    t.fail(MEMORY)
    await pass(t)
    expect(t.sent).toEqual([MCP_HUMAN_NOTICE])
  })

  test('память лежала с запуска: агент знает, человеку не пишем, переподключаем', async () => {
    const t = setup()
    t.fail(MEMORY)
    expect(t.watch.takeAgentNote()).toBe(MCP_NOTE_DOWN)
    await pass(t)
    expect(t.sent).toEqual([])
    expect(t.reloads()).toBe(5)
  })

  test('упала только доска задач: про память человеку не пишем', async () => {
    const t = setup()
    t.works(MEMORY, TASKS)
    t.fail(TASKS)
    await pass(t)
    expect(t.sent).toEqual([])
  })
})

describe('McpWatch: строка агенту и остановка', () => {
  test('по одному разу на инцидент', async () => {
    const t = setup()
    t.fail(MEMORY, TASKS)
    expect(t.watch.takeAgentNote()).toBe(MCP_NOTE_DOWN)
    expect(t.watch.takeAgentNote()).toBeUndefined()
    // Доска задач ещё лежит, но память уже работает.
    await t.back(MEMORY)
    expect(t.watch.takeAgentNote()).toBe(MCP_NOTE_UP)
    await t.back(TASKS)
    expect(t.watch.takeAgentNote()).toBeUndefined()
  })

  test('закрылся раньше, чем забрали, — ничего', async () => {
    const t = setup()
    t.fail(MEMORY)
    await t.back(MEMORY)
    expect(t.watch.takeAgentNote()).toBeUndefined()
  })

  test('после stop тишина', async () => {
    const t = setup()
    t.fail(MEMORY)
    t.watch.stop()
    await t.after(3_600_000)
    expect(t.reloads()).toBe(0)
  })
})
