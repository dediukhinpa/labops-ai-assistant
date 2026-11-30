// POST /hooks/reply: досылка ответа, который агент не отправил через reply.
// Настоящий HTTP-сервер, вместо Telegram - подставная sendReply.

import { afterEach, beforeEach, describe, expect, test } from 'bun:test'
import { mkdtempSync, rmSync } from 'fs'
import { tmpdir } from 'os'
import { join } from 'path'

import { getStatePaths, loadConfig, type AppConfig, type StatePaths } from '../../src/config.js'
import { createLogger } from '../../src/log.js'
import { ensureStateDirs } from '../../src/state/store.js'
import { startWebhookServer, type WebhookDeps, type WebhookServerHandle } from '../../src/webhook/server.js'

const FAKE_TOKEN = '123456789:AAH-fake_test_token_with_at_least_thirty_chars'
const WEBHOOK_TOKEN = 'wh_test_token_32_chars__________'
const OPERATOR_ID = '100000001'
const GROUP_ID = '-1003784643974'

let stateDir: string
let paths: StatePaths
let baseConfig: AppConfig
let handle: WebhookServerHandle | null

interface StubMcp {
  server: { notification: () => Promise<void> }
}
function makeMcpStub(): StubMcp {
  return { server: { notification: async () => { /* noop */ } } }
}

beforeEach(() => {
  stateDir = mkdtempSync(join(tmpdir(), 'labops-channel-reply-'))
  delete process.env.TELEGRAM_WEBHOOK_TOKEN
  const env = {
    TELEGRAM_BOT_TOKEN: FAKE_TOKEN,
    TELEGRAM_STATE_DIR: stateDir,
    TELEGRAM_ALLOWED_CHAT_IDS: `${OPERATOR_ID},${GROUP_ID}`,
  }
  baseConfig = loadConfig(env)
  paths = getStatePaths(baseConfig, { TELEGRAM_BOT_TOKEN: FAKE_TOKEN, TELEGRAM_STATE_DIR: stateDir })
  ensureStateDirs(paths)
  handle = null
})

afterEach(async () => {
  if (handle) {
    await handle.close()
    handle = null
  }
  delete process.env.TELEGRAM_WEBHOOK_TOKEN
  rmSync(stateDir, { recursive: true, force: true })
})

type SendReply = NonNullable<WebhookDeps['sendReply']>

async function start(sendReply?: SendReply): Promise<WebhookServerHandle> {
  process.env.TELEGRAM_WEBHOOK_TOKEN = WEBHOOK_TOKEN
  const config: AppConfig = { ...baseConfig, webhook: { enabled: true, host: '127.0.0.1', port: 0 } }
  const h = await startWebhookServer(config, {
    mcpServer: makeMcpStub().server as never,
    config,
    statePaths: paths,
    log: createLogger('test-reply'),
    ...(sendReply !== undefined ? { sendReply } : {}),
  })
  if (!h) throw new Error('expected handle')
  handle = h
  return h
}

function post(h: WebhookServerHandle, body: unknown, token: string = WEBHOOK_TOKEN): Promise<Response> {
  return fetch(`http://${h.host}:${h.port}/hooks/reply`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
    body: JSON.stringify(body),
  })
}

const MESSAGE = { chat_id: OPERATOR_ID, message_id: '11142', text: 'Да, на связи' }

describe('POST /hooks/reply', () => {
  test('delivers the text once, a repeated request does not send it again', async () => {
    const sent: string[] = []
    const h = await start(async (chatId, text) => { sent.push(`${chatId}:${text}`) })
    expect((await post(h, MESSAGE)).status).toBe(200)
    expect((await post(h, MESSAGE)).status).toBe(200)
    expect(sent).toEqual([`${OPERATOR_ID}:Да, на связи`])
    expect((await post(h, { ...MESSAGE, message_id: '11143' })).status).toBe(200)
    expect(sent).toHaveLength(2)
  })

  test('failed delivery answers 502 and can be retried', async () => {
    let attempts = 0
    const h = await start(async () => {
      attempts += 1
      if (attempts === 1) throw new Error('telegram is down')
    })
    expect((await post(h, MESSAGE)).status).toBe(502)
    expect((await post(h, MESSAGE)).status).toBe(200)
    expect(attempts).toBe(2)
  })

  test('a retry while the first delivery is in flight gets 409', async () => {
    let finish: () => void = () => {}
    let started: () => void = () => {}
    const inFlight = new Promise<void>(resolve => { started = resolve })
    let calls = 0
    const h = await start(() => {
      calls += 1
      started()
      return new Promise<void>(resolve => { finish = resolve })
    })
    const first = post(h, MESSAGE)
    await inFlight
    expect((await post(h, MESSAGE)).status).toBe(409)
    finish()
    expect((await first).status).toBe(200)
    expect(calls).toBe(1)
  })

  test('rejects a foreign chat, a wrong token, an empty text and a missing capability', async () => {
    const sent: string[] = []
    const h = await start(async (_chatId, text) => { sent.push(text) })
    expect((await post(h, { ...MESSAGE, chat_id: '999' })).status).toBe(403)
    expect((await post(h, MESSAGE, 'wrong')).status).toBe(401)
    expect((await post(h, { ...MESSAGE, text: '' })).status).toBe(400)
    expect(sent).toEqual([])
    await h.close()
    handle = null
    expect((await post(await start(), MESSAGE)).status).toBe(503)
  })
})
