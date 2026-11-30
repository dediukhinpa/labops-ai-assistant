// Проверка обязательного защитного хука Codex (src/harness/codex/required-hook.ts).
import { describe, expect, test } from 'bun:test'
import { mkdtempSync, writeFileSync } from 'fs'
import { tmpdir } from 'os'
import { join } from 'path'

import {
  clearHookNotice,
  findRequiredHookProblem,
  HOOK_NOTICE_INTERVAL_MS,
  hookNoticeDue,
  markHookNotice,
  matchingHooks,
  probeHookCommand,
} from '../../src/harness/codex/required-hook.js'

const good = {
  key: 'k', currentHash: 'h', eventName: 'preToolUse', enabled: true, trustStatus: 'trusted',
  handlerType: 'command', command: 'guard --strict', async: false, matcher: '',
}
const listed = (...hooks: object[]) => ({ data: [{ cwd: '/w', errors: [], warnings: [], hooks }] })
const check = (response: unknown, code: number | null = 2, stderr = 'запрещено') => {
  let probes = 0
  const hook = {
    command: 'guard --strict',
    probe: async () => { probes += 1; return { code, stderr } },
  }
  return findRequiredHookProblem(hook, async () => response).then(problem => ({ problem, probes }))
}

describe('findRequiredHookProblem', () => {
  const accepted: object[] = [
    good, { ...good, trustStatus: 'managed' },
    { ...good, matcher: null }, { ...good, matcher: '*' },
  ]
  test.each(accepted)('подходит: %j', async hook => {
    expect((await check(listed(hook))).problem).toBeUndefined()
  })

  const rejected: Array<[object, string]> = [
    [{ ...good, trustStatus: 'untrusted' }, 'не подтверждён'],
    [{ ...good, trustStatus: 'modified' }, 'не подтверждён'],
    [{ ...good, trustStatus: 'что-то новое' }, 'не подтверждён'],
    [{ ...good, enabled: false }, 'выключен'],
    [{ ...good, async: true }, 'асинхронный'],
    [{ ...good, matcher: 'Bash' }, 'не все инструменты'],
    [{ ...good, command: 'guard' }, 'не загружен'],
    [{ ...good, command: 'guard --strict; true' }, 'не загружен'],
    [{ ...good, eventName: 'postToolUse' }, 'не загружен'],
    [{ ...good, handlerType: 'prompt' }, 'не загружен'],
  ]
  test.each(rejected)('не подходит: %j', async (hook, reason) => {
    const { problem, probes } = await check(listed(hook))
    expect(problem).toContain(reason)
    expect(probes).toBe(0)
  })

  test('нет хуков, чужой формат ответа, ошибка запроса — отказ', async () => {
    expect((await check(listed())).problem).toContain('не загружен')
    expect((await check({ hooks: [] })).problem).toContain('не вернул список')
    const failing = { command: 'x', probe: async () => ({ code: 2, stderr: 'нет' }) }
    const problem = await findRequiredHookProblem(failing, () => Promise.reject(new Error('no')))
    expect(problem).toContain('не вернул список')
  })

  test.each([0, 1, 127, null])('проверочный запуск с кодом %p — отказ', async code => {
    expect((await check(listed(good), code)).problem).toContain('не отказал')
  })

  // Настоящий Codex такой отказ не исполняет.
  test.each(['', ' \n\t'])('код 2 без причины в stderr (%j) — отказ', async err => {
    expect((await check(listed(good), 2, err)).problem).toContain('без причины в stderr')
  })

  test('хватает одного исправного хука среди одинаковых', async () => {
    expect((await check(listed({ ...good, enabled: false }, good))).problem).toBeUndefined()
    expect(matchingHooks(listed(good, good), 'guard --strict')).toHaveLength(2)
  })
})

describe('probeHookCommand', () => {
  const dir = mkdtempSync(join(tmpdir(), 'codex-hook-'))
  const run = (command: string, timeoutMs?: number) =>
    probeHookCommand(command, {
      cwd: dir, env: process.env, ...(timeoutMs !== undefined ? { timeoutMs } : {}),
    })

  test('возвращает код и причину хука, подаёт ему непонятный вход', async () => {
    const script = join(dir, 'guard.sh')
    writeFileSync(script, 'read -r line; [ "$line" = "[]" ] && { echo no >&2; exit 2; }; exit 0\n')
    expect(await run(`sh ${script}`)).toEqual({ code: 2, stderr: 'no\n' })
  })

  test('сбой хука не похож на отказ, зависший хук прерывается', async () => {
    expect((await run('exit 1')).code).toBe(1)
    expect((await run('/no/such/guard')).code).toBe(127)
    expect((await run('exec sleep 5', 50)).code).toBeNull()
  })
})

describe('предупреждение оператору', () => {
  test('раз в интервал на причину, после исправления — снова сразу', () => {
    const file = join(mkdtempSync(join(tmpdir(), 'codex-hook-')), 'state', 'notice.json')
    expect(hookNoticeDue(file, 'a', 0)).toBe(true)
    markHookNotice(file, 'a', 0)
    expect(hookNoticeDue(file, 'a', HOOK_NOTICE_INTERVAL_MS - 1)).toBe(false)
    expect(hookNoticeDue(file, 'b', 1)).toBe(true)
    expect(hookNoticeDue(file, 'a', HOOK_NOTICE_INTERVAL_MS)).toBe(true)
    clearHookNotice(file)
    expect(hookNoticeDue(file, 'a', 1)).toBe(true)
    writeFileSync(file, '{битый')
    expect(hookNoticeDue(file, 'a', 1)).toBe(true)
  })
})
