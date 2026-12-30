// Поведение целиком: внедрены часы, отправка и доставка; журнал — настоящий файл.

import { afterEach, beforeEach, describe, expect, test } from 'bun:test'
import { appendFileSync, existsSync, mkdtempSync, rmSync, writeFileSync } from 'fs'
import { tmpdir } from 'os'
import { join } from 'path'

import type { ChannelEvent } from '../../src/channel/notify.js'
import { createLimitManager, type LimitManagerDeps } from '../../src/limits/index.js'
import { loadState, statePath } from '../../src/limits/state.js'
import { createLogger } from '../../src/log.js'
import type { LimitHookRequest } from '../../src/schemas.js'
import {
  apiError,
  blockedStop,
  CHAT,
  endTurn,
  jsonl,
  LIMIT_TEXT,
  replied,
  RESETS_AT_SEC,
  tag,
  user,
} from './fixtures.js'

const RESETS_AT = RESETS_AT_SEC * 1000
const START = RESETS_AT - 100_000
const MINUTE = 60_000
const HOUR = 60 * MINUTE

let root: string
let clock: number
let calls: string[]
let delivered: ChannelEvent[]

beforeEach(() => {
  root = mkdtempSync(join(tmpdir(), 'limit-manager-'))
  clock = START
  calls = []
  delivered = []
})
afterEach(() => { rmSync(root, { recursive: true, force: true }) })

function manager(extra: Partial<LimitManagerDeps> = {}) {
  return createLimitManager({
    stateRoot: root,
    log: createLogger('test-limits'),
    timeZone: 'UTC',
    now: () => clock,
    sleep: async () => {},
    isChatAllowed: (chatId) => chatId === CHAT,
    statusManager: { complete: async (chatId) => { calls.push(`status ${chatId}`) } },
    telegramApi: {
      sendMessage: async (chatId, text) => {
        calls.push(`send ${chatId} ${text}`)
        return { message_id: 1 }
      },
      setMessageReaction: async (chatId, messageId, emoji) => {
        calls.push(`react ${chatId}:${messageId} ${emoji}`)
      },
    },
    deliver: async (event) => {
      delivered.push(event)
      return true
    },
    ...extra,
  })
}

function journal(records: object[], name = 's1'): string {
  const path = join(root, `${name}.jsonl`)
  writeFileSync(path, jsonl(records))
  return path
}

function failure(path: string, extra: Partial<LimitHookRequest> = {}): LimitHookRequest {
  return {
    event: 'StopFailure', session_id: 's1', transcript_path: path,
    error: 'rate_limit', last_assistant_message: LIMIT_TEXT, ...extra,
  }
}

function hook(
  event: 'Stop' | 'UserPromptSubmit',
  sessionId = 's1',
  extra: Partial<LimitHookRequest> = {},
): LimitHookRequest {
  return { event, session_id: sessionId, transcript_path: join(root, `${sessionId}.jsonl`),
    ...extra }
}

const sends = () => calls.filter((c) => c.startsWith('send '))
const reactions = () => calls.filter((c) => c.startsWith('react '))
const interrupted = (id = '7') => journal([user(tag(id, 'вопрос')), apiError()])

describe('StopFailure', () => {
  test('одно сообщение, 😴, статус закрыт (L1, L2, L6)', async () => {
    expect(await manager().handleHook(failure(interrupted()))).toEqual({ status: 'ok' })
    expect(sends().length).toBe(1)
    expect(sends()[0]).toContain('пятичасовой')
    expect(sends()[0]).toContain('в 20:05 (UTC)')
    expect(reactions()).toEqual([`react ${CHAT}:7 😴`])
    expect(calls).toContain(`status ${CHAT}`)
    expect(loadState(root)?.entries[0]).toMatchObject({ sessionId: 's1', content: 'вопрос' })
  })

  test('краткий 429 и другая ошибка ничего не делают (L4)', async () => {
    const text = 'API Error: 429 rate_limit_error'
    const path = journal([user(tag('7', 'x')), {
      type: 'assistant', isApiErrorMessage: true,
      message: { content: [{ type: 'text', text }] },
    }])
    const m = manager()
    expect(await m.handleHook(failure(path, { last_assistant_message: text })))
      .toEqual({ status: 'ignored' })
    expect(await m.handleHook(failure(path, { error: 'authentication_failed' })))
      .toEqual({ status: 'ignored' })
    expect(calls).toEqual([])
    expect(existsSync(statePath(root))).toBe(false)
  })

  test('ход без Telegram и чужой чат: клиенту ничего (L7)', async () => {
    const m = manager()
    await m.handleHook(failure(journal([user('напоминание'), apiError()])))
    await m.handleHook(failure(journal([endTurn(), user(tag('7', 'x', '999')), apiError()])))
    expect(calls).toEqual([])
    expect(loadState(root)?.resetsAt).toBe(RESETS_AT)
  })

  test('запись об ошибке появляется с опозданием: время берётся из неё (F3)', async () => {
    const path = journal([user(tag('7', 'x'))])
    let waited = 0
    await manager({
      sleep: async () => {
        waited += 1
        if (waited === 2) appendFileSync(path, jsonl([apiError()]))
      },
    }).handleHook(failure(path))
    expect(waited).toBe(2)
    expect(loadState(root)?.resetsAt).toBe(RESETS_AT)
  })

  test('записи так и нет: время из текста (L2)', async () => {
    await manager().handleHook(failure(journal([user(tag('7', 'x'))])))
    expect(loadState(root)?.resetsAt).toBe(Date.UTC(2026, 11, 30, 20, 5))
    expect(sends().length).toBe(1)
  })

  test('второго сообщения до сброса нет, и после перезапуска (L5)', async () => {
    await manager().handleHook(failure(interrupted('7')))
    await manager().handleHook(failure(interrupted('8')))
    expect(sends().length).toBe(1)
    expect(reactions().length).toBe(2)
    clock = RESETS_AT + 1
    const later = RESETS_AT_SEC + 5 * 3600
    await manager().handleHook(failure(
      journal([user(tag('9', 'x')), apiError(LIMIT_TEXT, 'five_hour', later)])))
    expect(sends().length).toBe(2)
  })

  test('после пятичасового пришёл недельный: сообщается новый срок (L3)', async () => {
    const m = manager()
    await m.handleHook(failure(interrupted('7')))
    const text = "You've hit your weekly limit · resets Jan 2, 2027, 8:20pm (UTC)"
    await m.handleHook(failure(
      journal([user(tag('8', 'x')), apiError(text, 'seven_day', RESETS_AT_SEC + 259_200)]),
      { last_assistant_message: text }))
    expect(sends().length).toBe(2)
    expect(sends()[1]).toContain('недельный')
  })

  test('без времени сброса: не чаще раза в 5 часов (L2)', async () => {
    const text = "You've hit your usage limit"
    const request = failure(journal([user(tag('7', 'x'))]), { last_assistant_message: text })
    const m = manager()
    await m.handleHook(request)
    expect(sends()[0]).toContain('пока неизвестно')
    clock += 4 * HOUR
    await m.handleHook(request)
    expect(sends().length).toBe(1)
    clock += HOUR
    await m.handleHook(request)
    expect(sends().length).toBe(2)
  })

  test('отправка не удалась: отметка notified снята', async () => {
    const m = manager({
      telegramApi: {
        sendMessage: async () => { throw new Error('down') },
        setMessageReaction: async () => {},
      },
    })
    await m.handleHook(failure(interrupted()))
    expect(loadState(root)?.notified).toEqual([])
  })
})

describe('Stop и UserPromptSubmit', () => {
  test('продолжение: список сообщений модели один раз, после Stop 👌 (L6, L9)', async () => {
    const m = manager()
    await m.handleHook(failure(interrupted('7')))
    await m.handleHook(failure(interrupted('8')))
    const first = await m.handleHook(hook('UserPromptSubmit', 's1', { resumed: true }))
    expect(first.context).toContain('message_id=7')
    expect(first.context).toContain('message_id=8')
    expect((await m.handleHook(hook('UserPromptSubmit', 's1', { resumed: true }))).context)
      .toBeUndefined()
    await m.noteReply(CHAT)
    await m.handleHook(hook('Stop'))
    expect(reactions()).toContain(`react ${CHAT}:7 👌`)
    expect(reactions()).toContain(`react ${CHAT}:8 👌`)
    expect(loadState(root)?.entries).toEqual([])
  })

  test('после срока сброса контекст даётся и без пометки resumed (L9)', async () => {
    const m = manager()
    await m.handleHook(failure(interrupted()))
    clock = RESETS_AT
    expect((await m.handleHook(hook('UserPromptSubmit'))).context).toContain('message_id=7')
  })

  test('лимит сняли раньше срока: список получает первый же ход (L9)', async () => {
    const m = manager()
    await m.handleHook(failure(interrupted()))
    expect((await m.handleHook(hook('UserPromptSubmit'))).context).toContain('message_id=7')
  })

  test('продолжение упало на другой ошибке: сообщение выдаётся заново (L10)', async () => {
    const m = manager()
    const path = interrupted()
    await m.handleHook(failure(path))
    await m.handleHook(hook('UserPromptSubmit', 's1', { resumed: true }))
    expect((await m.handleHook(failure(path, { error: 'server_error' }))).status).toBe('ignored')
    expect(sends().length).toBe(1)
    clock = Math.max(RESETS_AT + 3 * MINUTE, START + 5 * MINUTE)
    await m.tick()
    expect(delivered.length).toBe(1)
  })

  test('краткий 429 при продолжении: сообщение снова ждёт', async () => {
    const m = manager()
    const path = interrupted()
    await m.handleHook(failure(path))
    clock = RESETS_AT + MINUTE
    await m.handleHook(hook('UserPromptSubmit', 's1', { resumed: true }))
    await m.handleHook(failure(path, { last_assistant_message: 'API Error: 429' }))
    await m.handleHook(hook('Stop'))
    expect(reactions().some((r) => r.endsWith('👌'))).toBe(false)
    clock += 5 * MINUTE
    await m.tick()
    expect(delivered.length).toBe(1)
  })

  test('уже отвеченное: модели не велят отвечать снова, в выдаче об этом сказано', async () => {
    const m = manager()
    await m.handleHook(failure(journal([user(tag('7', 'вопрос')), ...replied(), apiError()])))
    const { context } = await m.handleHook(hook('UserPromptSubmit', 's1', { resumed: true }))
    expect(context).toContain('Ответ уже уходил: message_id=7')
    expect(context).not.toContain('Без ответа')
    clock = RESETS_AT + 10 * MINUTE
    await manager().tick()
    clock += 10 * MINUTE
    await manager().tick()
    expect(delivered[0]?.content).toContain('первый ответ человеку уже ушёл')
  })

  test('Stop без ответа: ждём reply_guard, потом выдаём заново', async () => {
    const m = manager()
    await m.handleHook(failure(interrupted()))
    clock = RESETS_AT + MINUTE
    await m.handleHook(hook('UserPromptSubmit', 's1', { resumed: true }))
    await m.handleHook(hook('Stop'))
    expect(loadState(root)?.entries.length).toBe(1)
    clock += 9 * MINUTE
    await m.tick()
    expect(delivered).toEqual([])
    clock += MINUTE
    await m.tick()
    expect(delivered.length).toBe(1)
  })

  test('reply_guard вернул ход и ответ ушёл: 👌 без повторной выдачи', async () => {
    const m = manager()
    await m.handleHook(failure(interrupted()))
    clock = RESETS_AT + MINUTE
    await m.handleHook(hook('UserPromptSubmit', 's1', { resumed: true }))
    await m.handleHook(hook('Stop'))
    await m.noteReply(CHAT)
    clock += 11 * MINUTE
    await m.tick()
    expect(delivered).toEqual([])
    expect(reactions()).toContain(`react ${CHAT}:7 👌`)
  })

  test('лимит после возврата хода хуком Stop: клиент узнаёт о лимите (L1)', async () => {
    await manager().handleHook(failure(
      journal([
        user(tag('7', 'вопрос')), endTurn(), endTurn(), { type: 'mode' }, blockedStop(), apiError()])))
    expect(sends().length).toBe(1)
    expect(loadState(root)?.entries.length).toBe(1)
  })

  test('срок сброса в прошлом: одно сообщение без времени, выдачи с паузой', async () => {
    const m = manager()
    clock = RESETS_AT + HOUR
    const path = interrupted()
    for (let i = 0; i < 3; i += 1) {
      await m.handleHook(failure(path))
      await m.tick()
      clock += MINUTE
    }
    expect(sends().length).toBe(1)
    expect(sends()[0]).toContain('пока неизвестно')
    expect(delivered).toEqual([])
    clock += 13 * MINUTE
    await m.tick()
    expect(delivered.length).toBe(1)
    await m.handleHook(failure(path))
    expect(sends().length).toBe(1)
  })

  test('без успешного хода запись живёт сутки после сброса', async () => {
    const m = manager()
    await m.handleHook(failure(interrupted()))
    clock = RESETS_AT + 3 * MINUTE
    await m.tick()
    clock = RESETS_AT + 24 * HOUR - 1
    await m.tick()
    expect(existsSync(statePath(root))).toBe(true)
    clock += 1
    await m.tick()
    expect(existsSync(statePath(root))).toBe(false)
    expect(delivered.length).toBe(1)
  })

  test('Stop другой сессии чужие сообщения не снимает (L12)', async () => {
    const m = manager()
    await m.handleHook(failure(interrupted()))
    await m.handleHook(hook('Stop', 's2'))
    expect(loadState(root)?.entries.length).toBe(1)
    expect(reactions().some((r) => r.endsWith('👌'))).toBe(false)
  })

  test('Stop без состояния ничего не делает', async () => {
    expect(await manager().handleHook(hook('Stop'))).toEqual({ status: 'ok' })
    expect(calls).toEqual([])
  })
})

describe('повторная выдача', () => {
  test('через 3 минуты после сброса, один раз, с пометкой (L10, L11)', async () => {
    const m = manager()
    await m.handleHook(failure(interrupted()))
    clock = RESETS_AT + 3 * MINUTE - 1
    await m.tick()
    expect(delivered).toEqual([])
    clock += 1
    await m.tick()
    await m.tick()
    await manager().tick()
    expect(delivered.length).toBe(1)
    expect(delivered[0]?.content).toContain('прерван лимитом')
    expect(delivered[0]?.content.endsWith('\nвопрос')).toBe(true)
    expect(delivered[0]?.meta).toMatchObject({ chat_id: CHAT, message_id: '7' })
  })

  test('отметка на диске до выдачи; неудача её снимает (L11)', async () => {
    const seen: (boolean | undefined)[] = []
    let ok = false
    const m = manager({
      deliver: async () => {
        seen.push(loadState(root)?.entries[0]?.redelivered)
        return ok
      },
    })
    await m.handleHook(failure(interrupted()))
    clock = RESETS_AT + 3 * MINUTE
    await m.tick()
    expect(loadState(root)?.entries[0]?.redelivered).toBe(false)
    ok = true
    await m.tick()
    await m.tick()
    expect(seen).toEqual([true, true])
  })

  test('продолжающиеся не выдаются; перезапуск плагина снимает resuming', async () => {
    const m = manager()
    await m.handleHook(failure(interrupted()))
    await m.handleHook(hook('UserPromptSubmit', 's1', { resumed: true }))
    clock = RESETS_AT + 3 * MINUTE
    await m.tick()
    expect(delivered).toEqual([])
    // Новый процесс: сперва даём сессии с --continue продолжить самой.
    const next = manager()
    await next.tick()
    expect(delivered).toEqual([])
    clock += 3 * MINUTE
    await next.tick()
    expect(delivered.length).toBe(1)
  })

  test('перезапуск после «делаю»: работа выдаётся снова с пометкой об ответе', async () => {
    const m = manager()
    await m.handleHook(failure(interrupted('7')))
    clock = RESETS_AT + 3 * MINUTE
    await m.tick()
    // Хук сообщает менеджеру журнал, где выданное уже видно.
    journal([{ ...user(tag('7', 'вопрос')), timestamp: new Date(clock).toISOString() }])
    await m.handleHook(hook('UserPromptSubmit'))
    await m.noteReply(CHAT)
    const next = manager()
    clock += 3 * MINUTE
    await next.tick()
    expect(delivered.length).toBe(2)
    expect(delivered[1]?.content).toContain('первый ответ человеку уже ушёл')
    expect(reactions().some((r) => r.endsWith('👌'))).toBe(false)
  })

  test('два сообщения чата выдаются по одному; ответ на первое не закрывает второе', async () => {
    const m = manager()
    await m.handleHook(failure(journal([user(tag('7', 'а')), user(tag('8', 'б')), apiError()])))
    clock = RESETS_AT + 3 * MINUTE
    await m.tick()
    await m.tick()
    expect(delivered.map((e) => e.meta.message_id)).toEqual(['7'])
    journal([{ ...user(tag('7', 'а')), timestamp: new Date(clock).toISOString() }])
    await m.noteReply(CHAT)
    await m.handleHook(hook('Stop'))
    expect(delivered.map((e) => e.meta.message_id)).toEqual(['7', '8'])
    // Ответ до того, как сессия увидела 8, к нему не относится.
    await m.noteReply(CHAT)
    await m.handleHook(hook('Stop'))
    expect(reactions().filter((r) => r.endsWith('👌'))).toEqual([`react ${CHAT}:7 👌`])
    const next = manager()
    clock += 3 * MINUTE
    await next.tick()
    expect(delivered[2]?.meta.message_id).toBe('8')
    expect(delivered[2]?.content).not.toContain('уже ушёл')
  })

  test('застрявшее выданное не держит следующее дольше 10 минут', async () => {
    const m = manager()
    await m.handleHook(failure(journal([user(tag('7', 'а')), user(tag('8', 'б')), apiError()])))
    clock = RESETS_AT + 3 * MINUTE
    await m.tick()
    clock += 10 * MINUTE
    await m.tick()
    expect(delivered.map((e) => e.meta.message_id)).toEqual(['7', '8'])
  })

  test('чужие ходы не сдвигают выдачу после молчаливого Stop и не закрывают её', async () => {
    const m = manager()
    await m.handleHook(failure(interrupted()))
    clock = RESETS_AT + MINUTE
    await m.handleHook(hook('UserPromptSubmit', 's1', { resumed: true }))
    await m.handleHook(hook('Stop'))
    for (let i = 0; i < 2; i += 1) {
      clock += 4 * MINUTE
      await m.handleHook(hook('UserPromptSubmit'))
      await m.noteReply(CHAT)
      await m.handleHook(hook('Stop'))
      await m.tick()
    }
    expect(delivered).toEqual([])
    expect(loadState(root)?.entries.length).toBe(1)
    clock += 2 * MINUTE
    await m.tick()
    expect(delivered.length).toBe(1)
  })

  test('выданное упало на другой ошибке: чужой Stop не закрывает, пауза растёт', async () => {
    const m = manager()
    await m.handleHook(failure(interrupted()))
    clock = RESETS_AT + 3 * MINUTE
    for (const pause of [5, 10, 20]) {
      await m.tick()
      const count = delivered.length
      const path = journal([{ ...user(tag('7', 'вопрос')),
        timestamp: new Date(clock).toISOString() }])
      await m.handleHook(failure(path, { error: 'server_error' }))
      await m.handleHook(hook('Stop'))
      clock += pause * MINUTE - 1
      await m.tick()
      expect(delivered.length).toBe(count)
      clock += 1
    }
    expect(delivered.length).toBe(3)
    expect(reactions().some((r) => r.endsWith('👌'))).toBe(false)
  })

  test('повторно выданное снова упёрлось в лимит: ждёт заново', async () => {
    const m = manager()
    await m.handleHook(failure(interrupted()))
    clock = RESETS_AT + 3 * MINUTE
    await m.tick()
    const later = RESETS_AT_SEC + 5 * 3600
    const again = tag('7', delivered[0]?.content ?? '')
    await m.handleHook(failure(
      journal([user(again), apiError(LIMIT_TEXT, 'five_hour', later)], 's2'),
      { session_id: 's2' }))
    expect(loadState(root)?.entries).toMatchObject(
      [{ sessionId: 's2', redelivered: false, content: 'вопрос' }])
  })

  test('новая сессия ответила на выданное: запись снята, 👌 (L10)', async () => {
    const m = manager()
    await m.handleHook(failure(interrupted()))
    clock = RESETS_AT + 3 * MINUTE
    await m.tick()
    journal([user('задача'), endTurn()], 's2')
    await m.handleHook(hook('Stop', 's2'))
    expect(loadState(root)?.entries.length).toBe(1)
    // Старая запись о том же сообщении не считается: выдано заново оно позже.
    journal([{ ...user(tag('7', 'вопрос')), timestamp: new Date(clock - 1).toISOString() }], 's2')
    await m.handleHook(hook('Stop', 's2'))
    expect(loadState(root)?.entries.length).toBe(1)
    journal([{ ...user(tag('7', 'вопрос')), timestamp: new Date(clock).toISOString() }], 's2')
    await m.handleHook(hook('Stop', 's2'))
    expect(reactions()).toContain(`react ${CHAT}:7 👌`)
    expect(existsSync(statePath(root))).toBe(false)
  })

  test('пустое состояние после сброса убирается тактом', async () => {
    const m = manager()
    await m.handleHook(failure(journal([user('напоминание'), apiError()])))
    clock = RESETS_AT + 3 * MINUTE
    await m.tick()
    expect(existsSync(statePath(root))).toBe(false)
  })
})
