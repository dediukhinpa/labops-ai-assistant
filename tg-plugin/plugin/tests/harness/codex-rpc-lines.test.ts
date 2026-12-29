// Разбор потока app-server на строки: разделитель только \\n, остальное — содержимое JSON.

import { describe, expect, test } from 'bun:test'
import { PassThrough } from 'stream'

import { AppServerConnection, readLines, spawnAppServer } from '../../src/harness/codex/rpc.js'

const ODD = 'до\u2028между\u2029после\u0085\u000b\u000cконец 😀'

/** Прогнать куски через readLines и вернуть полученные строки. */
async function linesOf(chunks: readonly Buffer[]): Promise<string[]> {
  const stream = new PassThrough()
  const got: string[] = []
  readLines(stream, line => got.push(line))
  const ended = new Promise(resolve => stream.on('end', resolve))
  for (const chunk of chunks) stream.write(chunk)
  stream.end()
  await ended
  return got
}

describe('readLines', () => {
  test('U+2028 и другие разделители Юникода строку не рвут', async () => {
    const message = JSON.stringify({ text: ODD })
    expect(message).toContain('\u2028')
    expect(await linesOf([Buffer.from(`${message}\n{"b":1}\n`)])).toEqual([message, '{"b":1}'])
  })

  test('куски по одному байту: символы и строки целы', async () => {
    const text = `${JSON.stringify({ text: ODD })}\n\n{"b":1}`
    const bytes = [...Buffer.from(text)].map(byte => Buffer.from([byte]))
    expect(await linesOf(bytes)).toEqual(text.split('\n'))
  })

  test('последняя строка без перевода приходит в конце, пустой хвост — нет', async () => {
    expect(await linesOf([Buffer.from('раз\nдва')])).toEqual(['раз', 'два'])
    expect(await linesOf([Buffer.from('раз\n')])).toEqual(['раз'])
  })
})

test('app-server: уведомление и ответ с U+2028 доходят целыми, stderr тоже', async () => {
  const script = `
    const odd = ${JSON.stringify(ODD)}
    process.stderr.write(odd + '\\n')
    process.stdout.write(JSON.stringify({ method: 'item/completed', params: { odd } }) + '\\n')
    process.stdin.once('data', () => {
      process.stdout.write(JSON.stringify({ id: 1, result: { odd } }) + '\\n')
    })
  `
  const errors: string[] = []
  const notes: unknown[] = []
  // stderr — отдельная труба: строка может прийти позже ответа.
  let gotStderr: (line: string) => void = () => undefined
  const stderr = new Promise<string>(resolve => {
    gotStderr = resolve
  })
  const transport = spawnAppServer({
    bin: process.execPath,
    args: ['-e', script],
    cwd: process.cwd(),
    env: process.env,
    onStderr: line => gotStderr(line),
  })
  const connection = new AppServerConnection(transport, message => errors.push(message))
  connection.onNotification((method, params) => notes.push([method, params]))
  try {
    expect(await connection.request('thread/read', {})).toEqual({ odd: ODD })
    expect(notes).toEqual([['item/completed', { odd: ODD }]])
    expect(errors).toEqual([])
    expect(await stderr).toBe(ODD)
  } finally {
    connection.close()
  }
})
