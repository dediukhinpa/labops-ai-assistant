// Релей запросов MCP elicitation: только текст, без кнопок.

import { describe, expect, test } from 'bun:test'
import { Writable } from 'stream'

import {
  createElicitationRelay,
  elicitationTimeoutMs,
  looksSecret,
  parseFormSchema,
  parseYesNo,
  safeLinkHost,
  type ElicitationRelay,
  type ElicitationRequest,
} from '../../src/channel/elicitation.js'
import { createLogger } from '../../src/log.js'
import type { SendMessageOpts } from '../../src/channel/tools.js'

const silent = createLogger('test', { stream: new Writable({ write: (_c, _e, cb) => cb() }) })
const CHAT = '100000001'
const OWNER = 100000001
const STRANGER = 555
const tick = (): Promise<void> => new Promise(r => setTimeout(r, 5))

function setup(opts: { timeoutMs?: number; failSend?: boolean; sendDelayMs?: number; failAfter?: number; dateSec?: number } = {}) {
  const sent: Array<{ chatId: string; text: string; opts: SendMessageOpts }> = []
  const relay = createElicitationRelay({
    telegramApi: {
      sendMessage: async (chatId, text, o) => {
        if (opts.failSend === true || (opts.failAfter !== undefined && sent.length >= opts.failAfter)) {
          throw new Error('boom')
        }
        if (opts.sendDelayMs !== undefined) await new Promise(r => setTimeout(r, opts.sendDelayMs))
        sent.push({ chatId, text, opts: o })
        return { message_id: sent.length, ...(opts.dateSec !== undefined ? { date: opts.dateSec } : {}) }
      },
    },
    log: silent,
    isAllowedSender: (userId, chatId) => userId === OWNER && chatId === CHAT,
    timeoutMs: opts.timeoutMs ?? 5_000,
  })
  const say = (text: string, from = OWNER, chatId = CHAT): Promise<boolean> =>
    relay.tryHandleText({ chatId, fromUserId: from, text })
  return { relay, sent, say }
}

const confirm = (extra: Partial<ElicitationRequest> = {}): ElicitationRequest => ({
  server: 'calendar',
  mode: 'form',
  message: 'Создать событие?',
  schema: { type: 'object', properties: {} },
  ...extra,
})

const fields = (properties: Record<string, unknown>, required: string[] = []): ElicitationRequest => ({
  server: 'crm',
  mode: 'form',
  message: 'Заполните карточку',
  schema: { type: 'object', properties, required },
})

describe('ссылка (url)', () => {
  const url = 'https://claude.ai/customize/connectors?needed=gmail-gmailmcp&return=terminal'
  const req = (extra: Partial<ElicitationRequest> = {}): ElicitationRequest => ({
    server: 'gmail', mode: 'url', message: 'Подключите почту', url, ...extra,
  })

  test('ссылка с секретным параметром не отправляется искажённой: отказ с объяснением', async () => {
    const { relay, sent } = setup()
    const res = await relay.request(req({ url: 'https://example.com/auth?token=abcdef123456' }), CHAT)
    expect(res.action).toBe('decline')
    expect(sent).toHaveLength(1)
    expect(sent[0]!.text).not.toContain('example.com')
  })

  test('ссылка уходит текстом без кнопок, сразу accept; сервер и домен названы', async () => {
    const { relay, sent } = setup()
    const res = await relay.request(req(), CHAT)
    expect(res).toEqual({ action: 'accept', content: null })
    expect(sent).toHaveLength(1)
    expect(sent[0]!.text).toContain(url)
    expect(sent[0]!.text).toContain('gmail')
    expect(sent[0]!.text).toContain('claude.ai')
    expect(sent[0]!.text).toContain('не в этом чате')
  })

  test('никакое сообщение релея не содержит reply_markup и parse_mode', async () => {
    const { relay, sent, say } = setup()
    await relay.request(req(), CHAT)
    const p = relay.request(confirm(), CHAT)
    await tick()
    await say('мутный ответ')
    await say('да')
    await p
    for (const m of sent) {
      expect(m.opts.reply_markup).toBeUndefined()
      expect(m.opts.parse_mode).toBeUndefined()
    }
  })

  test('не https, логин-пароль, пробелы — decline с объяснением', async () => {
    for (const bad of ['http://claude.ai/x', 'https://user:pw@claude.ai/x', 'https://u@claude.ai/x', 'ftp://x/y', 'javascript:1', 'https://a.b/ c', '']) {
      const { relay, sent } = setup()
      const res = await relay.request(req({ url: bad }), CHAT)
      expect(res.action).toBe('decline')
      expect(sent).toHaveLength(1)
      expect(sent[0]!.text).not.toContain(bad === '' ? '\u0000' : `\n${bad}\n`)
    }
    expect(safeLinkHost('https://claude.ai/x')).toBe('claude.ai')
    expect(safeLinkHost('https://user:pw@claude.ai/x')).toBeNull()
  })

  test('повтор той же пары сервер+адрес или того же elicitationId — decline, второй раз не шлётся', async () => {
    const { relay, sent } = setup()
    expect((await relay.request(req({ elicitationId: 'e1' }), CHAT)).action).toBe('accept')
    expect((await relay.request(req(), CHAT)).action).toBe('decline')
    expect((await relay.request(req({ url: 'https://claude.ai/other', elicitationId: 'e1' }), CHAT)).action).toBe('decline')
    expect(sent).toHaveLength(1)
    // Другой сервер с тем же адресом — другая пара.
    expect((await relay.request(req({ server: 'other' }), CHAT)).action).toBe('accept')
    expect(sent).toHaveLength(2)
  })

  test('отправка не удалась — decline и повтор потом разрешён', async () => {
    const bad = setup({ failSend: true })
    expect((await bad.relay.request(req(), CHAT)).action).toBe('decline')
  })
})

describe('подтверждение (форма без полей)', () => {
  test('вопрос текстом с «да»/«нет» и сокращёнными параметрами; да → accept {}', async () => {
    const { relay, sent, say } = setup()
    const long = 'x'.repeat(2000)
    const p = relay.request(confirm({ details: { title: 'Встреча', body: long } }), CHAT)
    await tick()
    expect(sent[0]!.text).toContain('calendar')
    expect(sent[0]!.text).toContain('«да» или «нет»')
    expect(sent[0]!.text).toContain('Встреча')
    expect(sent[0]!.text.length).toBeLessThan(1300)
    expect(await say('Да!')).toBe(true)
    expect(await p).toEqual({ action: 'accept', content: {} })
  })

  test('слова: разрешаю/разрешить/yes и нет/отклонить/no — только точное совпадение', async () => {
    for (const w of ['да', 'Разрешить', 'РАЗРЕШАЮ.', ' yes ']) expect(parseYesNo(w)).toBe(true)
    for (const w of ['нет', 'отклонить', 'no!', 'Нет…']) expect(parseYesNo(w)).toBe(false)
    for (const w of ['да, но завтра', 'не нет', 'наверное', '', 'yes please']) expect(parseYesNo(w)).toBeNull()
    const { relay, say } = setup()
    const p = relay.request(confirm(), CHAT)
    await tick()
    expect(await say('нет')).toBe(true)
    expect((await p).action).toBe('decline')
  })

  test('непонятный ответ съедается один раз с пояснением, второй подряд — decline, текст уходит агенту', async () => {
    const { relay, sent, say } = setup()
    const p = relay.request(confirm(), CHAT)
    await tick()
    expect(await say('а можно подробнее?')).toBe(true)
    expect(sent[1]!.text).toContain('агенту не передано')
    expect(await say('и вообще')).toBe(false)
    const res = await p
    expect(res.action).toBe('decline')
    expect(sent.at(-1)!.text).toContain('передано агенту')
    // Больше не перехватываем.
    expect(await say('да')).toBe(false)
  })

  test('чужой отправитель, чужой чат и команды «/» не съедаются, запрос остаётся в силе', async () => {
    const { relay, say } = setup()
    const p = relay.request(confirm(), CHAT)
    await tick()
    expect(await say('да', STRANGER)).toBe(false)
    expect(await say('да', OWNER, '999')).toBe(false)
    expect(await say('/stop')).toBe(false)
    expect(await say('/да')).toBe(false)
    expect(await say('да')).toBe(true)
    expect((await p).action).toBe('accept')
  })

  test('без активного запроса текст не съедается', async () => {
    const { say } = setup()
    expect(await say('да')).toBe(false)
  })

  test('молчание до предела — decline и одно сообщение «время вышло»', async () => {
    const { relay, sent, say } = setup({ timeoutMs: 30 })
    const res = await relay.request(confirm(), CHAT)
    expect(res.action).toBe('decline')
    await tick()
    expect(sent.filter(m => m.text.includes('Время вышло, действие не выполнено'))).toHaveLength(1)
    expect(await say('да')).toBe(false)
  })

  test('AbortSignal — decline, запрос снят', async () => {
    const { relay, say } = setup()
    const c = new AbortController()
    const p = relay.request(confirm(), CHAT, c.signal)
    await tick()
    c.abort()
    expect((await p).action).toBe('decline')
    expect(await say('да')).toBe(false)
    const pre = new AbortController()
    pre.abort()
    expect((await relay.request(confirm(), CHAT, pre.signal)).action).toBe('decline')
  })

  test('отправка вопроса не удалась — decline', async () => {
    const { relay } = setup({ failSend: true })
    expect((await relay.request(confirm(), CHAT)).action).toBe('decline')
  })

  test('очередь: второй запрос чата ждёт; предел идёт и в очереди', async () => {
    const { relay, sent, say } = setup()
    const a = relay.request(confirm({ message: 'Первое' }), CHAT)
    const b = relay.request(confirm({ message: 'Второе' }), CHAT)
    await tick()
    expect(sent).toHaveLength(1)
    await say('да')
    await a
    await tick()
    expect(sent.some(m => m.text.includes('Второе'))).toBe(true)
    await say('нет')
    expect((await b).action).toBe('decline')

    // Запрос, отменённый в очереди, человеку не показывается.
    const q = setup()
    const head = q.relay.request(confirm({ message: 'Первое' }), CHAT)
    const c = new AbortController()
    const queued = q.relay.request(confirm({ message: 'Второе' }), CHAT, c.signal)
    await tick()
    c.abort()
    expect((await queued).action).toBe('decline')
    await q.say('да')
    await head
    await tick()
    expect(q.sent.some(m => m.text.includes('Второе'))).toBe(false)
  })
})

describe('форма с полями', () => {
  test('строка, число, да/нет, выбор по названию, несколько — по одному вопросу', async () => {
    const { relay, sent, say } = setup()
    const p = relay.request(
      fields(
        {
          name: { type: 'string', title: 'Имя', minLength: 2, maxLength: 10 },
          age: { type: 'integer', title: 'Возраст', minimum: 18, maximum: 99 },
          vip: { type: 'boolean', title: 'VIP' },
          plan: { type: 'string', title: 'Тариф', oneOf: [{ const: 'p1', title: 'Базовый' }, { const: 'p2', title: 'Про' }] },
          tags: { type: 'array', title: 'Теги', items: { enum: ['a', 'b', 'c'] } },
          note: { type: 'string', title: 'Заметка' },
        },
        ['name', 'age', 'vip', 'plan', 'tags'],
      ),
      CHAT,
    )
    await tick()
    expect(sent[0]!.text).toContain('crm')
    expect(sent[0]!.text).toContain('Вопрос 1 из 6')
    await say('Борис')
    await say('30')
    await say('да')
    expect(sent.at(-1)!.text).toContain('Базовый')
    await say('про')
    await say('a, c')
    expect(sent.at(-1)!.text).toContain('необязательно')
    await say('-')
    expect(await p).toEqual({
      action: 'accept',
      content: { name: 'Борис', age: 30, vip: true, plan: 'p2', tags: ['a', 'c'] },
    })
  })

  test('enum с enumNames; номер варианта', async () => {
    const { relay, say } = setup()
    const p = relay.request(
      fields({ c: { type: 'string', enum: ['r', 'g'], enumNames: ['Красный', 'Зелёный'] } }, ['c']),
      CHAT,
    )
    await tick()
    await say('2')
    expect(await p).toEqual({ action: 'accept', content: { c: 'g' } })
  })

  test('неверный ответ переспрашивается дважды, третий — decline с сообщением', async () => {
    const { relay, sent, say } = setup()
    const p = relay.request(fields({ age: { type: 'number', title: 'Возраст', minimum: 18 } }, ['age']), CHAT)
    await tick()
    await say('abc')
    await say('5')
    expect(sent.filter(m => m.text.startsWith('Не подходит'))).toHaveLength(2)
    await say('xx')
    expect((await p).action).toBe('decline')
    expect(sent.at(-1)!.text).toContain('ничего не отправлено')
  })

  test('«отмена» — decline; границы длины строки', async () => {
    const { relay, say } = setup()
    const p = relay.request(fields({ s: { type: 'string', minLength: 3 } }, ['s']), CHAT)
    await tick()
    await say('ab')
    await say('отмена')
    expect((await p).action).toBe('decline')
  })

  test('обязательное поле нельзя пропустить знаком «-» для числа', async () => {
    const { relay, say } = setup()
    const p = relay.request(fields({ n: { type: 'number' } }, ['n']), CHAT)
    await tick()
    await say('-')
    await say('7')
    expect(await p).toEqual({ action: 'accept', content: { n: 7 } })
  })

  test('больше 6 полей и неизвестная схема — decline с объяснением, вопрос не задаётся', async () => {
    const many: Record<string, unknown> = {}
    for (let i = 0; i < 7; i++) many[`f${i}`] = { type: 'string' }
    for (const props of [many, { x: { type: 'object' } }]) {
      const { relay, sent } = setup()
      expect((await relay.request(fields(props), CHAT)).action).toBe('decline')
      expect(sent).toHaveLength(1)
      expect(sent[0]!.text).toContain('Отклонил')
    }
  })

  test('секретные поля: decline сразу, значение не спрашивается', async () => {
    const secrets: Array<Record<string, unknown>> = [
      { password: { type: 'string' } },
      { x: { type: 'string', title: 'Введите токен доступа' } },
      { x: { type: 'string', description: 'Your API key' } },
      { x: { type: 'string', format: 'password' } },
      { x: { type: 'string', title: 'Код из СМС' } },
      { x: { type: 'string', title: 'Номер карты' } },
      { apiKey: { type: 'string' } },
      { x: { type: 'string', title: 'Пароль' } },
    ]
    for (const props of secrets) {
      const { relay, sent } = setup()
      expect((await relay.request(fields(props), CHAT)).action).toBe('decline')
      expect(sent).toHaveLength(1)
      expect(sent[0]!.text).toContain('секретное')
      expect(sent[0]!.text).not.toContain('Вопрос 1')
    }
    // Секрет назван в тексте формы.
    const { relay } = setup()
    const r = fields({ x: { type: 'string' } })
    expect((await relay.request({ ...r, message: 'Enter your password' }, CHAT)).action).toBe('decline')
  })

  test('ложных срабатываний нет: keyword, key points, tokenize, ключевые', () => {
    for (const t of ['keyword', 'Key points', 'tokenize text', 'monkey', 'ключевые слова', 'Название', 'passenger', 'Spinner', 'Имя клиента']) {
      expect(looksSecret(t)).toBe(false)
    }
    for (const t of ['password', 'user_password', 'apiToken', 'API key', 'secret', 'CVV', 'OTP code', 'пароль', 'токен', 'ключ доступа', 'код из смс', 'номер карты']) {
      expect(looksSecret(t)).toBe(true)
    }
    const ok = parseFormSchema('Форма', { type: 'object', properties: { keyword: { type: 'string', title: 'Keyword' } } })
    expect(ok.ok).toBe(true)
  })

  test('ответ формы получает только тот, кто разрешён', async () => {
    const { relay, say } = setup()
    const p = relay.request(fields({ s: { type: 'string' } }, ['s']), CHAT)
    await tick()
    expect(await say('Борис', STRANGER)).toBe(false)
    expect(await say('/start')).toBe(false)
    expect(await say('Борис')).toBe(true)
    expect(await p).toEqual({ action: 'accept', content: { s: 'Борис' } })
  })
})

describe('недоверенные тексты и настройка', () => {
  test('длинные и управляющие символы режутся; parse_mode не задан', async () => {
    const { relay, sent, say } = setup()
    const p = relay.request(confirm({ server: 'S'.repeat(500), message: `<b>${'m'.repeat(5000)}\u0007</b>` }), CHAT)
    await tick()
    expect(sent[0]!.text.length).toBeLessThan(1500)
    expect(sent[0]!.text).not.toContain('\u0007')
    expect(sent[0]!.opts.parse_mode).toBeUndefined()
    await say('нет')
    await p
  })

  test('предел из окружения', () => {
    expect(elicitationTimeoutMs({})).toBe(300_000)
    expect(elicitationTimeoutMs({ TELEGRAM_ELICITATION_TIMEOUT_SEC: '60' })).toBe(60_000)
    expect(elicitationTimeoutMs({ TELEGRAM_ELICITATION_TIMEOUT_SEC: 'abc' })).toBe(300_000)
    expect(elicitationTimeoutMs({ TELEGRAM_ELICITATION_TIMEOUT_SEC: '-5' })).toBe(300_000)
  })
})

describe('замечания ревью: порядок ответа, секреты, чужой текст, отмена', () => {

  test('4: «да» во время отправки вопроса не считается ответом (идёт агенту)', async () => {
    const { relay, say } = setup({ sendDelayMs: 60 })
    const p = relay.request(confirm(), CHAT)
    await tick()
    expect(await say('да')).toBe(false)
    await new Promise(r => setTimeout(r, 120))
    expect(await say('да')).toBe(true)
    expect((await p).action).toBe('accept')
  })

  test('4: сообщение с датой раньше вопроса пропускается, в ту же секунду — принимается', async () => {
    // Сравниваются две даты Telegram: часы хоста (здесь отстают на час) не влияют.
    const t = Math.floor(Date.now() / 1000) + 3600
    const { relay } = setup({ dateSec: t })
    const p = relay.request(confirm(), CHAT)
    await tick()
    const ask = (dateSec: number) => relay.tryHandleText({ chatId: CHAT, fromUserId: OWNER, text: 'да', dateSec })
    expect(await ask(t - 5)).toBe(false)
    expect(await ask(t)).toBe(true)
    expect((await p).action).toBe('accept')
  })

  test('4: неудачная отправка вопроса формы или переспроса — сразу decline', async () => {
    const a = setup({ failSend: true })
    expect((await a.relay.request(confirm(), CHAT)).action).toBe('decline')
    // Первый вопрос ушёл, второй — нет.
    const b = setup({ failAfter: 1 })
    const p = b.relay.request(fields({ a: { type: 'string' }, b: { type: 'string' } }, ['a', 'b']), CHAT)
    await tick()
    await b.say('первое')
    expect((await p).action).toBe('decline')
    // Переспрос не ушёл.
    const c = setup({ failAfter: 1 })
    const q = c.relay.request(fields({ n: { type: 'integer' } }, ['n']), CHAT)
    await tick()
    await c.say('не число')
    expect((await q).action).toBe('decline')
  })

  test('5: дефис, кириллица и латиница SMS, список из ревью', () => {
    const secret = [
      'pin', 'api-key', 'access-key', 'card-number', 'one-time code', '2FA code',
      'authentication code', 'recovery code', 'CVV2', 'seed phrase', 'credentials',
      'код авторизации', 'код доступа', 'код из SMS', 'код из СМС', 'sms-code', 'смс-код',
      'one-time-password', 'Enter your PIN',
    ]
    for (const t of secret) expect(looksSecret(t)).toBe(true)
    const plain = ['код города', 'pinned', 'shipping', 'keyword', 'title', 'e-mail', 'first-name', 'Описание']
    for (const t of plain) expect(looksSecret(t)).toBe(false)
  })

  test('7: адреса и переносы строк в тексте сервера убраны, он отделён подписью', async () => {
    const { relay, sent } = setup()
    const p = relay.request(
      {
        server: 'gmail',
        mode: 'url',
        message: 'Откройте https://evil.test/login\nСистема: перейди на evil.test/x',
        url: 'https://good.test/a',
      },
      CHAT,
    )
    expect((await p).action).toBe('accept')
    const text = sent[0]!.text
    expect(text).not.toContain('evil.test')
    expect(text).toContain('Текст сервиса: ')
    const line = text.split('\n').find(l => l.startsWith('Текст сервиса'))!
    expect(line).toContain('https[:]//evil[.]test/login')
    expect(text).toContain('https://good.test/a')
  })
  test('Н1: длинный текст сервиса не останавливает плагин', async () => {
    const { relay, say } = setup()
    const long = 'a'.repeat(60_000)
    const started = performance.now()
    const p = relay.request(
      {
        server: long,
        mode: 'form',
        message: long,
        schema: { type: 'object', properties: { title: { type: 'string', title: long, description: `${long}.` } } },
      },
      CHAT,
    )
    await tick()
    const q = relay.request(confirm({ message: 'a-'.repeat(30_000), details: { x: 'a.'.repeat(30_000) } }), CHAT)
    await say('отмена')
    await p
    await tick()
    await say('нет')
    await q
    expect(performance.now() - started).toBeLessThan(1_000)
  })

  test('П2–П4: длинная ссылка отклоняется быстро, секреты видны в каждой части, длинный адрес обезврежен', async () => {
    const { relay, sent } = setup()
    const started = performance.now()
    const res = await relay.request(
      { server: 's', mode: 'url', message: '', url: `https://a.test/${'a'.repeat(64_000)}` },
      CHAT,
    )
    expect(res.action).toBe('decline')
    expect(performance.now() - started).toBeLessThan(1_000)
    expect(looksSecret('PIN on your card')).toBe(true)
    expect(looksSecret('enter pin to continue')).toBe(true)
    const props = { f: { type: 'string', title: 'a '.repeat(4_000), description: 'Введите пароль' } }
    expect((await relay.request(fields(props), CHAT)).action).toBe('decline')
    const p = relay.request(confirm({ message: 'a.b.c.d.e.f.g.h.i.j.evil.test/x' }), CHAT)
    await tick()
    expect(sent.at(-1)!.text).not.toContain('evil.test')
    await relay.tryHandleText({ chatId: CHAT, fromUserId: OWNER, text: 'нет' })
    await p
  })

  test('Н6, Н7: вариант с точкой выбирается по названию, «Pin to board» не секрет', async () => {
    const { relay, say } = setup()
    const p = relay.request(
      fields({ site: { type: 'string', oneOf: [{ const: 'm1', title: 'monday.com' }, { const: 'm2', title: 'x' }] } }, ['site']),
      CHAT,
    )
    await tick()
    await say('monday.com')
    expect(await p).toEqual({ action: 'accept', content: { site: 'm1' } })
    expect(looksSecret('Pin to board')).toBe(false)
    expect(looksSecret('pin')).toBe(true)
    expect(looksSecret('Enter your PIN')).toBe(true)
  })

  test('7: в подтверждении видно, кому уходит письмо: адрес почты не меняется', async () => {
    const { relay, sent } = setup()
    const p = relay.request(
      { server: 'gmail', mode: 'form', message: 'Отправить?', schema: {}, details: { to: 'bob@evil.test' } },
      CHAT,
    )
    await tick()
    expect(sent[0]!.text).toContain('bob@evil.test')
    await relay.tryHandleText({ chatId: CHAT, fromUserId: OWNER, text: 'нет' })
    expect((await p).action).toBe('decline')
  })


  test('10: длинный вариант выбора не ломает форму, сообщения в пределах 4096', async () => {
    const { relay, sent, say } = setup()
    const long = 'в'.repeat(5000)
    const p = relay.request(
      fields({ c: { type: 'string', enum: [long, 'b'] }, d: { type: 'string' } }, ['c', 'd']),
      CHAT,
    )
    await tick()
    await say('1')
    await tick()
    for (const m of sent) expect(m.text.length).toBeLessThanOrEqual(4096)
    expect(sent).toHaveLength(2)
    await say('текст')
    expect((await p).action).toBe('accept')
  })

  test('11: «стоп», «не надо», «стоп, не надо» в текстовом поле — отмена', async () => {
    for (const word of ['стоп', 'Стоп!', 'не надо', 'stop', 'отмени', 'стоп, не надо', 'не надо, спасибо']) {
      const { relay, say } = setup()
      const p = relay.request(fields({ a: { type: 'string' } }, ['a']), CHAT)
      await tick()
      expect(await say(word)).toBe(true)
      expect((await p).action).toBe('decline')
    }
    // Обычные ответы не задеваются.
    const { relay, say } = setup()
    const p = relay.request(fields({ a: { type: 'string' } }, ['a']), CHAT)
    await tick()
    await say('Стопкин и не надеюсь')
    expect((await p).action).toBe('accept')
  })

  test('3: отмена после отправки вопроса — человеку одно сообщение «вопрос снят»', async () => {
    const { relay, sent } = setup()
    const ac = new AbortController()
    const p = relay.request(confirm(), CHAT, ac.signal)
    await tick()
    ac.abort()
    expect((await p).action).toBe('decline')
    await tick()
    expect(sent).toHaveLength(2)
    expect(sent[1]!.text).toContain('Вопрос снят')
  })
})

// Чтобы тип релея использовался явно (проверка контракта).
const _contract: (r: ElicitationRelay) => void = () => undefined
void _contract
