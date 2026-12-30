// Тесты scripts/limit-hook.sh: настоящий bash и python, поддельный HTTP-сервер на loopback.
import { afterAll, beforeAll, beforeEach, describe, expect, test } from 'bun:test'
import { chmodSync, existsSync, mkdtempSync, rmSync, writeFileSync } from 'fs'
import { tmpdir } from 'os'
import { join } from 'path'

const HOOK = join(import.meta.dir, '..', '..', 'scripts', 'limit-hook.sh')
const TOKEN = 'secret-webhook-token'
const PROMPT = 'секретный текст пользователя "hook_event_name":"StopFailure"'
const RESUME = "Your claude.ai usage limit has reset. Continue."

interface Seen {
  method: string
  path: string
  auth: string | null
  body: Record<string, unknown>
}

let seen: Seen[] = []
let answer: { status: number; body: string; delayMs: number }
let server: ReturnType<typeof Bun.serve>
let dir: string

beforeAll(() => {
  server = Bun.serve({
    hostname: '127.0.0.1',
    port: 0,
    async fetch(req) {
      seen.push({
        method: req.method,
        path: new URL(req.url).pathname,
        auth: req.headers.get('authorization'),
        body: (await req.json()) as Record<string, unknown>,
      })
      await Bun.sleep(answer.delayMs)
      return new Response(answer.body, { status: answer.status })
    },
  })
})

afterAll(() => {
  server.stop(true)
  rmSync(dir, { recursive: true, force: true })
})

beforeEach(() => {
  if (dir) rmSync(dir, { recursive: true, force: true })
  dir = mkdtempSync(join(tmpdir(), 'limit hook '))
  seen = []
  answer = { status: 200, body: '{"status":"ok","context":"ответь на 5, 7"}', delayMs: 0 }
})

function withState(): void {
  writeFileSync(join(dir, 'limit-state.json'), '{}')
}

/** Подменный python3 в PATH: отмечает запуск, чтобы проверить быстрый выход. */
function pythonSpy(): Record<string, string> {
  const spy = join(dir, 'python3')
  writeFileSync(spy, `#!/bin/sh\ntouch "${join(dir, 'python.ran')}"\n`)
  chmodSync(spy, 0o755)
  return { PATH: `${dir}:${process.env.PATH}` }
}

async function run(
  payload: unknown,
  env: Record<string, string | undefined> = {},
): Promise<{ code: number; out: string; err: string }> {
  const proc = Bun.spawn(['bash', HOOK], {
    stdin: new TextEncoder().encode(
      typeof payload === 'string' ? payload : JSON.stringify(payload),
    ),
    stdout: 'pipe',
    stderr: 'pipe',
    env: {
      PATH: process.env.PATH,
      TELEGRAM_WEBHOOK_PORT: String(server.port),
      TELEGRAM_WEBHOOK_TOKEN: TOKEN,
      TELEGRAM_STATE_DIR: dir,
      // Прокси из окружения использоваться не должен: по этому адресу никто не слушает.
      http_proxy: 'http://127.0.0.1:1',
      HTTP_PROXY: 'http://127.0.0.1:1',
      ...env,
    },
  })
  const [out, err, code] = await Promise.all([
    new Response(proc.stdout).text(),
    new Response(proc.stderr).text(),
    proc.exited,
  ])
  expect(out + err).not.toContain(TOKEN)
  expect(err).toBe('')
  return { code, out, err }
}

const failure = {
  hook_event_name: 'StopFailure',
  session_id: 's1',
  transcript_path: '/t.jsonl',
  prompt_id: 'p1',
  error: 'rate_limit',
  last_assistant_message: "You've hit your 5-hour limit · resets 8:05pm (UTC)",
  cwd: '/x',
}

describe('limit-hook.sh', () => {
  test('StopFailure: POST без файла состояния, заголовок и тело по контракту', async () => {
    const res = await run(failure)
    expect(res).toMatchObject({ code: 0, out: '' })
    expect(seen).toEqual([
      {
        method: 'POST',
        path: '/hooks/limit',
        auth: `Bearer ${TOKEN}`,
        body: {
          event: 'StopFailure',
          session_id: 's1',
          transcript_path: '/t.jsonl',
          prompt_id: 'p1',
          error: 'rate_limit',
          last_assistant_message: failure.last_assistant_message,
          resumed: false, stop_hook_active: false,
        },
      },
    ])
  })

  test('UserPromptSubmit: prompt не передаётся, context печатается', async () => {
    withState()
    const res = await run({
      hook_event_name: 'UserPromptSubmit',
      session_id: 's1',
      prompt: PROMPT,
    })
    expect(res).toMatchObject({ code: 0, out: 'ответь на 5, 7\n' })
    expect(seen[0]?.body).toEqual({
      event: 'UserPromptSubmit', session_id: 's1', resumed: false, stop_hook_active: false,
    })
  })

  test('UserPromptSubmit после сброса лимита: resumed=true', async () => {
    withState()
    await run({ hook_event_name: 'UserPromptSubmit', session_id: 's1', prompt: RESUME })
    expect(seen[0]?.body.resumed).toBe(true)
  })

  test.each(['Stop', 'StopFailure'])('%s: context не печатается', async (event) => {
    withState()
    const res = await run({ ...failure, hook_event_name: event })
    expect(res).toMatchObject({ code: 0, out: '' })
    expect(seen).toHaveLength(1)
  })

  test.each(['Stop', 'UserPromptSubmit'])(
    '%s без файла состояния: ни python, ни сети',
    async (event) => {
      // prompt с именем StopFailure внутри строки быстрый путь не обманывает.
      const res = await run({ hook_event_name: event, prompt: PROMPT }, pythonSpy())
      expect(res).toMatchObject({ code: 0, out: '' })
      expect(existsSync(join(dir, 'python.ran'))).toBe(false)
      expect(seen).toHaveLength(0)
    },
  )

  test('CLAUDE_SDK_CHILD=1: выход без запроса', async () => {
    const res = await run(failure, { CLAUDE_SDK_CHILD: '1' })
    expect(res.code).toBe(0)
    expect(seen).toHaveLength(0)
  })

  test('большой stdin вычитывается и при раннем выходе', async () => {
    const res = await run(
      { hook_event_name: 'Stop', last_assistant_message: 'я'.repeat(1_000_000) },
      { CLAUDE_SDK_CHILD: '1' },
    )
    expect(res.code).toBe(0)
  })

  test('длинный ответ модели на Stop обрезается под предел маршрута', async () => {
    withState()
    await run({ hook_event_name: 'Stop', last_assistant_message: 'я'.repeat(300_000) })
    expect(String(seen[0]?.body.last_assistant_message)).toHaveLength(8192)
  })

  test.each([
    ['401', 401, '{"context":"x"}'],
    ['500', 500, 'oops'],
    ['не JSON', 200, 'oops'],
    ['не объект', 200, '[]'],
  ])('ответ %s: код 0, stdout пуст', async (_name, status, body) => {
    withState()
    answer = { status, body, delayMs: 0 }
    const res = await run({ hook_event_name: 'UserPromptSubmit', prompt: 'hi' })
    expect(res).toMatchObject({ code: 0, out: '' })
  })

  test('сервер недоступен: код 0, молча', async () => {
    const res = await run(failure, { TELEGRAM_WEBHOOK_PORT: '1' })
    expect(res).toMatchObject({ code: 0, out: '' })
  })

  test('сервер молчит: выход по пределу 3 с', async () => {
    withState()
    answer = { ...answer, delayMs: 4500 }
    const started = Date.now()
    const res = await run({ hook_event_name: 'UserPromptSubmit', prompt: 'hi' })
    expect(res).toMatchObject({ code: 0, out: '' })
    expect(Date.now() - started).toBeLessThan(4200)
    await Bun.sleep(1600)
  }, 10_000)

  test.each([
    ['битый JSON', '{"hook_event_name":"StopFailure"', {}],
    ['токен с переводом строки', failure, { TELEGRAM_WEBHOOK_TOKEN: `${TOKEN}\nx` }],
    ['порт не число', failure, { TELEGRAM_WEBHOOK_PORT: 'abc' }],
    ['нет порта', failure, { TELEGRAM_WEBHOOK_PORT: undefined }],
    ['нет токена', failure, { TELEGRAM_WEBHOOK_TOKEN: undefined }],
  ])('%s: код 0, без вывода и запроса', async (_name, payload, env) => {
    const res = await run(payload, env)
    expect(res).toMatchObject({ code: 0, out: '' })
    expect(seen).toHaveLength(0)
  })
})
