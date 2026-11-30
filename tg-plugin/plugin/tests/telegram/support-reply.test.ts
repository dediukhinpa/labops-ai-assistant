// Тесты ответа клиенту кнопками (src/telegram/support-reply.ts).
import { describe, expect, test } from 'bun:test'
import { Bot } from 'grammy'

import type { InlineKeyboardLike } from '../../src/channel/tools.js'
import { SECRETS_NOT_FOR_CODEX } from '../../src/harness/codex/bootstrap.js'
import { createCodexMultichatGuard } from '../../src/harness/codex/multichat-guard.js'
import { createLogger } from '../../src/log.js'
import type { FetchLike } from '../../src/telegram/client-relay.js'
import {
  createSupportReply,
  createSupportReplyFromEnv,
  parseSupportHeader,
  registerSupportReply,
  SECRET_NOTICE,
  STALE_DRAFT_NOTICE,
  SUPPORT_REPLY_DRAFT_TTL_MS,
  SUPPORT_REPLY_MAX_CHARS,
  TEXT_ONLY_NOTICE,
  USE_BUTTONS_NOTICE,
  type SupportReplyMessage,
} from '../../src/telegram/support-reply.js'

const CHAT = -100500
const BOT_ID = 42
const OWNER = 1
const DIANA = 2
const TOKEN = 'secret-support-token'
const URL_ = 'http://127.0.0.1:18080/api/internal/support/agent-reply'
const REQUEST = [
  'Запрос в техподдержку #a1b2c3d4', '', 'Вид: Другое', '', 'Сообщение клиента:', 'Привет',
].join('\n')

interface Card {
  id: number
  text: string
  keyboard: InlineKeyboardLike | undefined
}

const respond = (status: number, body: unknown): FetchLike => async () =>
  new Response(JSON.stringify(body), { status })

function makeHarness(fetchImpl: FetchLike = respond(200, { ok: true }), timeoutMs?: number) {
  const logLines: string[] = []
  const log = createLogger('test', {
    stream: {
      write: (chunk: string) => { logLines.push(chunk); return true },
    } as unknown as NodeJS.WritableStream,
  })
  const cards: Card[] = []
  const requests: Array<{ url: string; init: RequestInit | undefined }> = []
  const state = { now: 1_000, failSend: false, failEdit: false, botId: BOT_ID }
  const telegramApi = {
    sendMessage: async (
      _chat: string, text: string, opts: { reply_markup?: InlineKeyboardLike },
    ) => {
      if (state.failSend) throw new Error('send')
      const card = { id: 100 + cards.length, text, keyboard: opts.reply_markup }
      cards.push(card)
      return { message_id: card.id }
    },
    editMessageText: async (
      _chat: string, id: number, text: string, opts: { reply_markup?: InlineKeyboardLike },
    ) => {
      if (state.failEdit) throw new Error('edit')
      const card = cards.find(c => c.id === id)
      if (card === undefined) throw new Error('no card')
      card.text = text
      card.keyboard = opts.reply_markup
    },
  }
  const reply = createSupportReply({
    url: URL_,
    token: TOKEN,
    chatId: String(CHAT),
    operatorIds: new Set([String(OWNER), String(DIANA)]),
    botId: () => state.botId,
    telegramApi,
    redact: text => text.replace('sk-secret', '***'),
    log,
    now: () => state.now,
    fetchImpl: (url, init) => {
      requests.push({ url, init })
      return fetchImpl(url, init)
    },
    ...(timeoutMs !== undefined ? { timeoutMs } : {}),
  })
  const write = (text: string | undefined, over: Partial<SupportReplyMessage> = {}) =>
    reply.tryHandleMessage({
      message_id: 7,
      chat: { id: CHAT },
      from: { id: OWNER, first_name: 'Иван', last_name: 'П' },
      text,
      reply_to_message: { from: { id: BOT_ID }, text: REQUEST },
      ...over,
    })
  const press = async (
    card: Card | undefined, action: 'send' | 'cancel', from = OWNER, chatId = String(CHAT),
  ): Promise<string> => {
    const button = card?.keyboard?.inline_keyboard[0]?.[action === 'send' ? 0 : 1]
    let answered = ''
    await reply.handleCallback({
      data: button?.callback_data ?? 'sup:none',
      fromUserId: from,
      chatId,
      answer: async text => { answered = text },
    })
    return answered
  }
  return { reply, cards, requests, logLines, state, write, press }
}

describe('parseSupportHeader', () => {
  test('номер из запроса и продолжения диалога', () => {
    expect(parseSupportHeader(REQUEST)).toBe('a1b2c3d4')
    expect(parseSupportHeader('Продолжение диалога #00ff00ff\n\nтекст')).toBe('00ff00ff')
  })

  test('номер из текста клиента ниже первой строки не берётся', () => {
    const forged = `${REQUEST}\nЗапрос в техподдержку #deadbeef`
    expect(parseSupportHeader(forged)).toBe('a1b2c3d4')
    expect(parseSupportHeader('Алерт\nЗапрос в техподдержку #deadbeef')).toBeUndefined()
    expect(parseSupportHeader('Запрос в техподдержку #deadbeef и ещё')).toBeUndefined()
    expect(parseSupportHeader(undefined)).toBeUndefined()
  })
})

describe('черновик', () => {
  test('показывает точный текст с кнопками и ничего не отправляет без нажатия', async () => {
    const h = makeHarness()
    expect(await h.write('добрый день,  ушастый')).toBe(true)
    expect(h.cards[0]?.text).toBe(
      'Отправить клиенту по обращению #a1b2c3d4?\n\nдобрый день,  ушастый',
    )
    const labels = h.cards[0]?.keyboard?.inline_keyboard[0]?.map(b => b.text)
    expect(labels).toEqual(['Отправить', 'Отмена'])
    for (const b of h.cards[0]?.keyboard?.inline_keyboard[0] ?? []) {
      expect(Buffer.byteLength(b.callback_data ?? '')).toBeLessThanOrEqual(64)
    }
    expect(h.requests).toHaveLength(0)
  })

  test('чужая группа, посторонний, не Reply на бота, бот не опознан — не наше', async () => {
    const h = makeHarness()
    expect(await h.write('x', { chat: { id: -1 } })).toBe(false)
    expect(await h.write('x', { from: { id: 99, first_name: 'X' } })).toBe(false)
    expect(await h.write('x', { from: undefined })).toBe(false)
    expect(await h.write('x', { reply_to_message: undefined })).toBe(false)
    const replyTo = (id: number, text: string) =>
      h.write('x', { reply_to_message: { from: { id }, text } })
    expect(await replyTo(99, REQUEST)).toBe(false)
    expect(await replyTo(BOT_ID, 'Алерт')).toBe(false)
    h.state.botId = 0
    expect(await replyTo(0, REQUEST)).toBe(false)
    expect(h.cards).toHaveLength(0)
  })

  test('не текст, слишком длинный текст и похожее на секрет черновика не создают', async () => {
    const h = makeHarness()
    expect(await h.write(undefined)).toBe(true)
    expect(await h.write('я'.repeat(SUPPORT_REPLY_MAX_CHARS + 1))).toBe(true)
    expect(await h.write('ключ sk-secret')).toBe(true)
    expect(h.cards.map(c => c.keyboard)).toEqual([undefined, undefined, undefined])
    expect(h.cards[0]?.text).toBe(TEXT_ONLY_NOTICE)
    expect(h.cards[1]?.text).toContain(String(SUPPORT_REPLY_MAX_CHARS))
    expect(h.cards[2]?.text).toBe(SECRET_NOTICE)
  })

  test('«да» в ответ на черновик или карточку с ошибкой не уходит дальше', async () => {
    const h = makeHarness(respond(502, { ok: false, error: 'send_failed' }))
    await h.write('текст')
    const replyToCard = () =>
      h.write('да', { reply_to_message: { from: { id: BOT_ID }, text: h.cards[0]?.text } })
    expect(await replyToCard()).toBe(true)
    await h.press(h.cards[0], 'send')
    await h.reply.idle()
    expect(await replyToCard()).toBe(true)
    expect(h.cards.slice(1).map(c => c.text)).toEqual([USE_BUTTONS_NOTICE, USE_BUTTONS_NOTICE])
    expect(h.requests).toHaveLength(1)
  })

  test('новый черновик того же автора отключает прежний', async () => {
    const h = makeHarness()
    await h.write('первый')
    const old: Card = { ...(h.cards[0] as Card) }
    await h.write('второй')
    expect(h.cards[0]?.text).toContain('Заменён новым черновиком')
    expect(h.cards[0]?.keyboard).toBeUndefined()
    expect(await h.press(old, 'send')).toBe(STALE_DRAFT_NOTICE)
    await h.press(h.cards[1], 'send')
    await h.reply.idle()
    expect(h.requests).toHaveLength(1)
    expect(JSON.parse(String(h.requests[0]?.init?.body)).text).toBe('второй')
  })

  test('черновик не показался — отправить нечего', async () => {
    const h = makeHarness()
    h.state.failSend = true
    expect(await h.write('текст')).toBe(true)
    expect(h.cards).toHaveLength(0)
    expect(h.requests).toHaveLength(0)
  })
})

describe('кнопки', () => {
  test('«Отправить» делает один точный запрос и убирает кнопки', async () => {
    const h = makeHarness()
    await h.write('  ответ <b>&\nвторая строка')
    expect(await h.press(h.cards[0], 'send')).toBe('Отправляю…')
    await h.reply.idle()
    expect(h.requests).toHaveLength(1)
    const { url, init } = h.requests[0] ?? { url: '', init: undefined }
    expect(url).toBe(URL_)
    expect(init?.method).toBe('POST')
    expect(init?.redirect).toBe('error')
    expect(new Headers(init?.headers).get('authorization')).toBe(`Bearer ${TOKEN}`)
    expect(JSON.parse(String(init?.body))).toEqual({
      shortId: 'a1b2c3d4',
      text: '  ответ <b>&\nвторая строка',
      operatorTelegramId: OWNER,
      operatorName: 'Иван П',
    })
    expect(h.cards[0]?.text).toStartWith('✅ Отправлено клиенту.')
    expect(h.cards[0]?.keyboard).toBeUndefined()
  })

  test('двойное нажатие — один запрос; обработка не ждёт ответа сервера', async () => {
    let release: (r: Response) => void = () => undefined
    const h = makeHarness(() => new Promise<Response>(resolve => { release = resolve }))
    await h.write('текст')
    const card: Card = { ...(h.cards[0] as Card) }
    expect(await h.press(card, 'send')).toBe('Отправляю…')
    expect(await h.press(card, 'send')).toContain('Уже отправляется')
    expect(await h.press(card, 'cancel')).toContain('Уже отправляется')
    expect(await h.write('новый')).toBe(true)
    expect(h.cards[1]?.text).toContain('уже отправляется')
    release(new Response('{"ok":true}'))
    await h.reply.idle()
    expect(h.requests).toHaveLength(1)
  })

  test('подтверждает только автор, в своей группе и из списка операторов', async () => {
    const h = makeHarness()
    await h.write('текст')
    expect(await h.press(h.cards[0], 'send', DIANA)).toContain('только автор')
    expect(await h.press(h.cards[0], 'send', 99)).toContain('только операторам')
    expect(await h.press(h.cards[0], 'send', OWNER, '-1')).toContain('только операторам')
    await h.reply.idle()
    expect(h.requests).toHaveLength(0)
  })

  test('«Отмена» и просроченный черновик ничего не отправляют', async () => {
    const h = makeHarness()
    await h.write('текст')
    const cancelled: Card = { ...(h.cards[0] as Card) }
    expect(await h.press(cancelled, 'cancel')).toBe('Отменено.')
    expect(await h.press(cancelled, 'send')).toBe(STALE_DRAFT_NOTICE)
    await h.write('второй')
    const expired: Card = { ...(h.cards[1] as Card) }
    h.state.now += SUPPORT_REPLY_DRAFT_TTL_MS + 1
    expect(await h.press(expired, 'send')).toBe(STALE_DRAFT_NOTICE)
    expect(h.cards[1]?.keyboard).toBeUndefined()
    await h.reply.idle()
    expect(h.requests).toHaveLength(0)
  })

  test('ошибка правки карточки не прячет исход', async () => {
    const h = makeHarness()
    await h.write('текст')
    h.state.failEdit = true
    await h.press(h.cards[0], 'send')
    await h.reply.idle()
    expect(h.cards[1]?.text).toBe('✅ Отправлено клиенту.\n\nОбращение #a1b2c3d4.')
  })
})

describe('ответы сервера', () => {
  const finals: Array<[number, unknown, string]> = [
    [404, { ok: false, error: 'request_not_found' }, 'не найдено'],
    [409, { ok: false, error: 'already_answered' }, 'уже ответили'],
    [409, { ok: false, error: 'no_client' }, 'не привязан Telegram'],
    [400, { ok: false, error: 'text_too_long', maxChars: 10 }, 'от 1 до 10'],
    [401, { ok: false, error: 'недействительный токен' }, 'код 401'],
    [404, { ok: false, error: 'не найдено' }, 'не настроена'],
    [400, { ok: false, error: 'некорректное тело запроса' }, 'код 400'],
  ]
  test.each(finals)('%d %j — отказ без повтора', async (status, body, expected) => {
    const h = makeHarness(respond(status, body))
    await h.write('текст')
    await h.press(h.cards[0], 'send')
    await h.reply.idle()
    expect(h.cards[0]?.text).toContain(expected)
    expect(h.cards[0]?.keyboard).toBeUndefined()
  })

  test('send_failed оставляет кнопки, повтор — только по нажатию', async () => {
    const answers = [respond(502, { ok: false, error: 'send_failed' }), respond(200, { ok: true })]
    const h = makeHarness((url, init) => (answers.shift() as FetchLike)(url, init))
    await h.write('текст')
    await h.press(h.cards[0], 'send')
    await h.reply.idle()
    expect(h.requests).toHaveLength(1)
    expect(h.cards[0]?.keyboard).toBeDefined()
    await h.press(h.cards[0], 'send')
    await h.reply.idle()
    expect(h.cards[0]?.text).toStartWith('✅')
  })

  const unknowns: Array<[string, FetchLike]> = [
    ['сеть', async () => { throw new TypeError('network') }],
    ['200 без ok', respond(200, { hello: 1 })],
    ['504 не JSON', async () => new Response('<html>', { status: 504 })],
  ]
  test.each(unknowns)('%s — исход неизвестен, «уже ответили» объясняется', async (_name, first) => {
    const answers = [first, respond(409, { ok: false, error: 'already_answered' })]
    const h = makeHarness((url, init) => (answers.shift() as FetchLike)(url, init))
    await h.write('текст')
    await h.press(h.cards[0], 'send')
    await h.reply.idle()
    expect(h.cards[0]?.text).toContain('Неизвестно, дошёл ли ответ')
    await h.press(h.cards[0], 'send')
    await h.reply.idle()
    expect(h.cards[0]?.text).toContain('дошла предыдущая попытка')
  })

  test('таймаут обрывает запрос, исход неизвестен', async () => {
    const hang: FetchLike = (_url, init) =>
      new Promise((_resolve, reject) => {
        init?.signal?.addEventListener('abort', () => reject(init.signal?.reason))
      })
    const h = makeHarness(hang, 20)
    await h.write('текст')
    await h.press(h.cards[0], 'send')
    await h.reply.idle()
    expect(h.cards[0]?.text).toContain('Неизвестно, дошёл ли ответ')
    expect(h.logLines.join('')).toContain('TimeoutError')
  })

  test('ни токен, ни текст ответа не попадают в журнал', async () => {
    const h = makeHarness(async () => { throw new Error(`boom ${TOKEN}`) })
    await h.write('личный текст клиенту')
    await h.press(h.cards[0], 'send')
    await h.reply.idle()
    const all = h.logLines.join('')
    expect(all).toContain('a1b2c3d4')
    expect(all).not.toContain(TOKEN)
    expect(all).not.toContain('личный текст')
  })
})

describe('createSupportReplyFromEnv', () => {
  const full = {
    SUPPORT_REPLY_URL: URL_,
    SUPPORT_REPLY_TOKEN: TOKEN,
    SUPPORT_REPLY_CHAT_ID: String(CHAT),
    SUPPORT_REPLY_USER_IDS: '1,2',
  }
  const build = (env: NodeJS.ProcessEnv) => {
    const lines: string[] = []
    const log = createLogger('test', {
      stream: {
        write: (c: string) => { lines.push(c); return true },
      } as unknown as NodeJS.WritableStream,
    })
    const reply = createSupportReplyFromEnv(env, {
      botId: () => BOT_ID,
      telegramApi: {
        sendMessage: async () => ({ message_id: 1 }),
        editMessageText: async () => {},
      },
      redact: text => text,
      log,
    })
    return { reply, out: lines.join('') }
  }

  test('без настроек выключено молча, с полными — включено', () => {
    expect(build({})).toEqual({ reply: undefined, out: '' })
    expect(build(full).reply).toBeDefined()
  })

  const broken: Array<[string, string]> = [
    ['SUPPORT_REPLY_URL', 'ftp://x/y'],
    ['SUPPORT_REPLY_TOKEN', ' '],
    ['SUPPORT_REPLY_CHAT_ID', '123456789'],
    ['SUPPORT_REPLY_USER_IDS', '1,@diana'],
    ['SUPPORT_REPLY_USER_IDS', ''],
  ]
  test.each(broken)('%s=%j — выключено, в журнале имя без токена', (name, value) => {
    const { reply, out } = build({ ...full, [name]: value })
    expect(reply).toBeUndefined()
    expect(out).toContain(name)
    expect(out).not.toContain(TOKEN)
  })

  test('токен не передаётся в окружение Codex', () => {
    expect(SECRETS_NOT_FOR_CODEX).toContain('SUPPORT_REPLY_TOKEN')
  })
})

describe('registerSupportReply', () => {
  test('работает перед фильтром групп Codex, остальное пропускает дальше', async () => {
    const h = makeHarness()
    const bot = new Bot('1:test', {
      botInfo: {
        id: BOT_ID, is_bot: true, first_name: 'b', username: 'b_bot', can_join_groups: true,
        can_read_all_group_messages: false, supports_inline_queries: false,
      } as unknown as NonNullable<ConstructorParameters<typeof Bot>[1]>['botInfo'] & object,
    })
    bot.api.config.use(async () => ({ ok: true, result: true }) as never)
    const passed: string[] = []
    const guardConfig = {
      allowed_user_ids: [OWNER], multichat: { enabled: true },
    } as unknown as Parameters<typeof createCodexMultichatGuard>[0]
    const log = createLogger('test', {
      stream: { write: () => true } as unknown as NodeJS.WritableStream,
    })
    registerSupportReply(bot, h.reply)
    bot.on('callback_query:data', ctx => { passed.push(ctx.callbackQuery.data) })
    bot.use(createCodexMultichatGuard(guardConfig, log))
    bot.on('message', ctx => { passed.push(ctx.message.text ?? '') })

    const from = { id: OWNER, is_bot: false, first_name: 'Иван' }
    const chat = { id: CHAT, type: 'supergroup', title: 'g' }
    const send = (update: unknown) =>
      bot.handleUpdate(update as Parameters<typeof bot.handleUpdate>[0])
    const message = (text: string, extra: object = {}) => ({
      update_id: 1, message: { message_id: 5, date: 1, chat, from, text, ...extra },
    })
    const callback = (data: string) => ({
      update_id: 2,
      callback_query: {
        id: 'q', from, chat_instance: 'c', data, message: { message_id: 100, date: 1, chat },
      },
    })

    await send(message('ответ клиенту', {
      reply_to_message: {
        message_id: 4, date: 1, chat, text: REQUEST,
        from: { id: BOT_ID, is_bot: true, first_name: 'b' },
      },
    }))
    await send(message('обычное сообщение группы'))
    await send({
      update_id: 3,
      message: {
        message_id: 6, date: 1, chat: { id: OWNER, type: 'private' }, from, text: 'личка',
      },
    })
    await send(callback('perm:allow:x'))
    await send(callback(h.cards[0]?.keyboard?.inline_keyboard[0]?.[0]?.callback_data ?? ''))
    await h.reply.idle()

    expect(h.requests).toHaveLength(1)
    expect(h.cards[0]?.text).toStartWith('✅')
    expect(passed).toEqual(['личка', 'perm:allow:x'])
  })
})
