// POST /hooks/elicitation: контракт хука Elicitation Claude Code.

import { afterEach, beforeEach, describe, expect, test } from 'bun:test'
import { mkdtempSync, rmSync } from 'fs'
import { tmpdir } from 'os'
import { join } from 'path'

import type { ElicitationRelay, ElicitationRequest } from '../../src/channel/elicitation.js'
import { getStatePaths, loadConfig, type AppConfig, type StatePaths } from '../../src/config.js'
import { createLogger } from '../../src/log.js'
import { ensureStateDirs } from '../../src/state/store.js'
import { startWebhookServer, type WebhookServerHandle } from '../../src/webhook/server.js'

const FAKE_TOKEN = '123456789:AAH-fake_test_token_with_at_least_thirty_chars'
const WEBHOOK_TOKEN = 'wh_test_token_32_chars__________'
const OPERATOR_ID = '100000001'

let stateDir: string
let paths: StatePaths
let baseConfig: AppConfig
let handle: WebhookServerHandle | null

beforeEach(() => {
  stateDir = mkdtempSync(join(tmpdir(), 'labops-channel-elicit-'))
  process.env.TELEGRAM_WEBHOOK_TOKEN = WEBHOOK_TOKEN
  const env = {
    TELEGRAM_BOT_TOKEN: FAKE_TOKEN,
    TELEGRAM_STATE_DIR: stateDir,
    TELEGRAM_ALLOWED_CHAT_IDS: OPERATOR_ID,
  }
  baseConfig = loadConfig(env)
  paths = getStatePaths(baseConfig, env)
  ensureStateDirs(paths)
  handle = null
})

afterEach(async () => {
  if (handle) await handle.close()
  handle = null
  delete process.env.TELEGRAM_WEBHOOK_TOKEN
  rmSync(stateDir, { recursive: true, force: true })
})

interface Seen {
  req: ElicitationRequest
  chatId: string
  signal: AbortSignal | undefined
}

async function start(relay: ElicitationRelay | undefined): Promise<WebhookServerHandle> {
  const config: AppConfig = { ...baseConfig, webhook: { enabled: true, host: '127.0.0.1', port: 0 } }
  const h = await startWebhookServer(config, {
    mcpServer: { server: { notification: async () => {} } } as never,
    config,
    statePaths: paths,
    log: createLogger('test-elicit'),
    ...(relay !== undefined ? { elicitation: relay } : {}),
  })
  if (!h) throw new Error('no handle')
  handle = h
  return h
}

function post(h: WebhookServerHandle, body: unknown, token: string | null = WEBHOOK_TOKEN, signal?: AbortSignal): Promise<Response> {
  return fetch(`http://${h.host}:${h.port}/hooks/elicitation`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...(token ? { Authorization: `Bearer ${token}` } : {}) },
    body: JSON.stringify(body),
    ...(signal !== undefined ? { signal } : {}),
  })
}

const valid = { chat_id: OPERATOR_ID, server: 'gmail', mode: 'url', message: 'm', url: 'https://claude.ai/x' }

describe('POST /hooks/elicitation', () => {
  test('ответ релея возвращается как есть; запрос разобран по контракту', async () => {
    const seen: Seen[] = []
    const h = await start({
      request: async (req, chatId, signal) => {
        seen.push({ req, chatId, signal })
        return { action: 'accept', content: { a: 1 } }
      },
      tryHandleText: async () => false,
    })
    const resp = await post(h, { ...valid, mode: 'form', requested_schema: { type: 'object', properties: {} } })
    expect(resp.status).toBe(200)
    expect(await resp.json()).toEqual({ action: 'accept', content: { a: 1 } })
    expect(seen[0]!.chatId).toBe(OPERATOR_ID)
    expect(seen[0]!.req).toMatchObject({ server: 'gmail', mode: 'form', message: 'm' })
    expect(seen[0]!.req.schema).toEqual({ type: 'object', properties: {} })
  })

  test('релей не подключён — 503; без токена — 401; чат не из списка — 403; кривое тело — 400', async () => {
    const none = await start(undefined)
    expect((await post(none, valid)).status).toBe(503)
    await none.close()
    handle = null
    const h = await start({ request: async () => ({ action: 'decline', content: null }), tryHandleText: async () => false })
    expect((await post(h, valid, null)).status).toBe(401)
    expect((await post(h, { ...valid, chat_id: '999' })).status).toBe(403)
    expect((await post(h, { ...valid, mode: 'weird' })).status).toBe(400)
    expect((await post(h, { chat_id: OPERATOR_ID })).status).toBe(400)
  })

  test('тело больше 64 КБ — 413', async () => {
    const h = await start({ request: async () => ({ action: 'decline', content: null }), tryHandleText: async () => false })
    expect((await post(h, { ...valid, message: 'x'.repeat(70_000) })).status).toBe(413)
  })

  test('релей получает AbortSignal (обрыв клиента ловится слушателями close; в Bun node:http их не шлёт — тогда спасает предел релея)', async () => {
    let signal: AbortSignal | undefined
    const h = await start({
      request: async (_r, _c, s) => {
        signal = s
        return { action: 'decline', content: null }
      },
      tryHandleText: async () => false,
    })
    expect((await post(h, valid)).status).toBe(200)
    expect(signal).toBeDefined()
    expect(signal?.aborted).toBe(false)
  })
})
