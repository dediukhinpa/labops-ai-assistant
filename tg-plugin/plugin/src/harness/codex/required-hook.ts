// Обязательный защитный хук Codex (PreToolUse).
//
// Зачем: недоверенный или изменённый хук Codex пропускает МОЛЧА. Доверенный останавливает
// команду, только если вышел с кодом 2 И написал причину в stderr: другой код или пустая
// причина команду пропускают (проверено на Codex 0.171). Агент, чьи запреты держатся на хуке,
// без этой проверки работал бы вообще без запретов. Если задана переменная
// CODEX_REQUIRED_HOOK, драйвер не начинает ходы, пока не убедится, что хук загружен в нить,
// доверен, проверяет все инструменты и отказывает на непонятном входе.
//
// Проверяется список хуков загруженной нити (hooks/list с threadId), а не hooks.json: Codex
// 0.171 запоминает хуки при загрузке нити, и правка файла во время работы их не меняет.
//
// Чего проверка НЕ даёт: write_stdin не вызывает PreToolUse, поэтому команды, введённые в уже
// открытую интерактивную оболочку, хук не видит. Запускать такие оболочки запрещает сам хук.
import { spawn } from 'child_process'
import { mkdirSync, readFileSync, rmSync, writeFileSync } from 'fs'
import { dirname } from 'path'

import { z } from 'zod'

/** Команда обязательного хука, ровно как в hooks.json. Не задана — проверки нет. */
export const REQUIRED_HOOK_ENV = 'CODEX_REQUIRED_HOOK'
/** Код выхода, которым PreToolUse останавливает инструмент (вместе с причиной в stderr). */
export const HOOK_DENY_EXIT_CODE = 2
/** Непонятный вход: исправный защитный хук обязан на нём отказать. */
export const HOOK_PROBE_INPUT = '[]\n'
export const HOOK_PROBE_TIMEOUT_MS = 10_000
const PROBE_STDERR_MAX_CHARS = 4096
/** Не чаще раза в 6 часов об одной и той же причине: watchdog перезапускает драйвер по кругу. */
export const HOOK_NOTICE_INTERVAL_MS = 6 * 60 * 60_000

const TRUSTED_STATUSES: ReadonlySet<string> = new Set(['trusted', 'managed'])
const MATCH_ALL: ReadonlySet<string> = new Set(['', '*', '.*'])

const HookSchema = z.object({
  key: z.string(),
  currentHash: z.string(),
  eventName: z.string(),
  enabled: z.boolean(),
  trustStatus: z.string(),
  handlerType: z.string(),
  command: z.string().optional(),
  async: z.boolean().optional(),
  matcher: z.string().nullish(),
})
const HooksListSchema = z.object({ data: z.array(z.object({ hooks: z.array(HookSchema) })) })
const NoticeSchema = z.object({ problem: z.string(), at: z.number() })

export type ListedHook = z.infer<typeof HookSchema>

export interface HookProbeResult {
  /** Код выхода; null — хук не запустился, убит или завис. */
  code: number | null
  stderr: string
}

export interface RequiredHook {
  /** Команда хука, ровно как в hooks.json. */
  command: string
  /** Запустить хук на HOOK_PROBE_INPUT. */
  probe(): Promise<HookProbeResult>
}

/**
 * Хуки PreToolUse с нужной командой из ответа hooks/list.
 *
 * @throws Если ответ не похож на hooks/list этой версии Codex.
 */
export function matchingHooks(response: unknown, command: string): ListedHook[] {
  return HooksListSchema.parse(response)
    .data.flatMap(entry => entry.hooks)
    .filter(
      hook =>
        hook.eventName === 'preToolUse'
        && hook.handlerType === 'command'
        && hook.command === command,
    )
}

/**
 * Почему хук не может останавливать инструменты. Доверие проверяется последним, чтобы
 * скрипт подтверждения мог отличить «осталось подтвердить» от ошибки в самом хуке.
 *
 * @returns Причина или undefined, если хук в порядке.
 */
export function hookProblem(hook: ListedHook): string | undefined {
  if (!hook.enabled) return 'хук выключен'
  if (hook.async === true) return 'хук асинхронный и не может остановить команду'
  if (!MATCH_ALL.has(hook.matcher ?? '')) return 'хук проверяет не все инструменты (matcher)'
  if (!TRUSTED_STATUSES.has(hook.trustStatus)) return `хук не подтверждён (${hook.trustStatus})`
  return undefined
}

/**
 * Проверить обязательный хук целиком.
 *
 * @param hook Требуемый хук.
 * @param listHooks Запрос hooks/list для загруженной нити.
 * @returns Причина отказа или undefined, если хук защищает нить.
 */
export async function findRequiredHookProblem(
  hook: RequiredHook,
  listHooks: () => Promise<unknown>,
): Promise<string | undefined> {
  let hooks: ListedHook[]
  try {
    hooks = matchingHooks(await listHooks(), hook.command)
  } catch {
    return 'Codex не вернул список хуков'
  }
  const problems = hooks.map(hookProblem)
  // Достаточно одного исправного: он остановит команду независимо от остальных.
  if (!problems.includes(undefined)) return problems[0] ?? 'хук не загружен в нить'
  const { code, stderr } = await hook.probe()
  if (code !== HOOK_DENY_EXIT_CODE) {
    return `хук не отказал на проверочном входе (код ${String(code)})`
  }
  return stderr.trim() === ''
    ? 'хук отказал без причины в stderr, такой отказ Codex не исполняет'
    : undefined
}

/** Запустить хук на проверочном входе так же, как Codex: через оболочку. */
export function probeHookCommand(
  command: string,
  opts: { cwd: string; env: NodeJS.ProcessEnv; timeoutMs?: number },
): Promise<HookProbeResult> {
  return new Promise(resolve => {
    const child = spawn('/bin/sh', ['-c', command], {
      cwd: opts.cwd,
      env: opts.env,
      stdio: ['pipe', 'ignore', 'pipe'],
    })
    let stderr = ''
    child.stderr.on('data', (chunk: Buffer) => {
      if (stderr.length < PROBE_STDERR_MAX_CHARS) stderr += chunk.toString('utf8')
    })
    const timer = setTimeout(() => {
      child.kill('SIGKILL')
      resolve({ code: null, stderr })
    }, opts.timeoutMs ?? HOOK_PROBE_TIMEOUT_MS)
    const finish = (code: number | null): void => {
      clearTimeout(timer)
      resolve({ code, stderr })
    }
    child.on('error', () => finish(null))
    // close, а не exit: к этому моменту stderr дочитан целиком.
    child.on('close', code => finish(code))
    child.stdin.on('error', () => undefined)
    child.stdin.end(HOOK_PROBE_INPUT)
  })
}

/** Пора ли предупредить оператора об этой причине. */
export function hookNoticeDue(file: string, problem: string, now: number): boolean {
  try {
    const last = NoticeSchema.parse(JSON.parse(readFileSync(file, 'utf8')))
    return last.problem !== problem || now - last.at >= HOOK_NOTICE_INTERVAL_MS
  } catch {
    return true
  }
}

/** Запомнить, что оператор предупреждён. */
export function markHookNotice(file: string, problem: string, now: number): void {
  mkdirSync(dirname(file), { recursive: true })
  writeFileSync(file, JSON.stringify({ problem, at: now }), { mode: 0o600 })
}

/** Хук снова в порядке: следующий сбой — повод предупредить сразу. */
export function clearHookNotice(file: string): void {
  rmSync(file, { force: true })
}
