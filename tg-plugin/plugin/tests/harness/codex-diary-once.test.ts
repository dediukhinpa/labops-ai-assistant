// Дневник на Codex: одна запись на ход. Её пишет stop-hook.sh рабочей папки; MemoryWriter
// плагина получил бы от драйвера событие без текста запроса и добавил вторую, пустую.

import { expect, test } from 'bun:test'
import { readFileSync } from 'fs'
import { join } from 'path'

test('server.ts не отдаёт memoryWriter событиям драйвера Codex', () => {
  const source = readFileSync(join(import.meta.dir, '../../src/server.ts'), 'utf8')
  const start = source.indexOf('codexDriver = createCodexDriver({')
  const wiring = source.slice(start, source.indexOf('sendReply: sendFinalReply', start))
  expect(start).toBeGreaterThan(0)
  expect(wiring).toContain('dispatchHookPayload')
  // Комментарий рядом объясняет отсутствие — в нём имя встречаться может.
  expect(wiring.replace(/\/\/.*$/gm, '')).not.toContain('memoryWriter')
})
