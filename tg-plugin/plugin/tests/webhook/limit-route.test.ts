// POST /hooks/limit: настоящий HTTP-сервер, вместо менеджера — подставной обработчик.

import { afterEach, beforeEach, describe, expect, test } from 'bun:test'
import { mkdtempSync, rmSync } from 'fs'
import { tmpdir } from 'os'
import { join } from 'path'

import { getStatePaths, loadConfig, type AppConfig, type StatePaths } from '../../src/config.js'
import { createLogger } from '../../src/log.js'
import { ensureStateDirs } from '../../src/state/store.js'
import {
  startWebhookServer,
  type WebhookDeps,
  type WebhookServerHandle,
} from '../../src/webhook/server.js'

const FAKE_TOKEN = '123456789:AAH-fake_test_token_with_at_least_thirty_chars'
const WEBHOOK_TOKEN = 'wh_test_token_32_chars__________'

let stateDir: string
let paths: StatePaths
let baseConfig: AppConfig
let handle: WebhookServerHandle | null = null

beforeEach(() => {
  stateDir = mkdtempSync(join(tmpdir(), 'labops-channel-limit-'))
  const env = { TELEGRAM_BOT_TOKEN: FAKE_TOKEN, TELEGRAM_STATE_DIR: stateDir }
  baseConfig = loadConfig(env)
  paths = getStatePaths(baseConfig, env)
  ensureStateDirs(paths)
})

afterEach(async () => {
  await handle?.close()
  handle = null
  delete process.env.TELEGRAM_WEBHOOK_TOKEN
  rmSync(stateDir, { recursive: true, force: true })
})

async function start(limitHook?: WebhookDeps['limitHook']): Promise<WebhookServerHandle> {
  process.env.TELEGRAM_WEBHOOK_TOKEN = WEBHOOK_TOKEN
  const config: AppConfig = {
    ...baseConfig,
    webhook: { enabled: true, host: '127.0.0.1', port: 0 },
  }
  const h = await startWebhookServer(config, {
    mcpServer: { notification: async () => {} } as never,
    config,
    statePaths: paths,
    log: createLogger('test-limit'),
    ...(limitHook !== undefined ? { limitHook } : {}),
  })
  if (!h) throw new Error('expected handle')
  handle = h
  return h
}

function post(h: WebhookServerHandle, body: unknown, token = WEBHOOK_TOKEN): Promise<Response> {
  return fetch(`http://${h.host}:${h.port}/hooks/limit`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
    body: JSON.stringify(body),
  })
}

const BODY = {
  event: 'UserPromptSubmit', session_id: 's1', transcript_path: '/tmp/s1.jsonl', resumed: true,
}

describe('POST /hooks/limit', () => {
  test('передаёт тело обработчику и возвращает его ответ', async () => {
    const seen: string[] = []
    const h = await start(async (request) => {
      seen.push(`${request.event} ${request.session_id} ${request.resumed}`)
      return { status: 'ok', context: 'список' }
    })
    const res = await post(h, BODY)
    expect(res.status).toBe(200)
    expect(await res.json()).toEqual({ status: 'ok', context: 'список' })
    expect(seen).toEqual(['UserPromptSubmit s1 true'])
  })

  test('чужой токен, неверное тело, ошибка обработчика, модуль не подключён', async () => {
    const h = await start(async () => { throw new Error('disk full') })
    expect((await post(h, BODY, 'wrong')).status).toBe(401)
    expect((await post(h, { ...BODY, event: 'Other' })).status).toBe(400)
    expect((await post(h, BODY)).status).toBe(500)
    await h.close()
    expect((await post(await start(), BODY)).status).toBe(503)
  })
})
