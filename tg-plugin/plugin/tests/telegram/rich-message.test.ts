// Сообщения с форматированием (Message.rich_message) приходят без text. До фикса плагин
// их молча терял: клиент присылал описание со списками, а агент отвечал «пришли описание».

import { afterEach, describe, expect, test } from 'bun:test'
import { mkdtempSync, rmSync } from 'fs'
import { matchFilter, type Context } from 'grammy'
import { tmpdir } from 'os'
import { join } from 'path'

import type { AppConfig } from '../../src/config.js'
import { createLogger } from '../../src/log.js'
import { isAddressedToBot } from '../../src/telegram/addressing.js'
import { handleInboundText, type HandlerDeps } from '../../src/telegram/handlers.js'
import { messageText, richMessageToText } from '../../src/telegram/rich-message.js'

const USER_ID = 100000001
const BOT_ID = 100000002

const paragraph = (text: unknown): unknown => ({ type: 'paragraph', text })

// Форма как на скриншоте клиента: абзац, заголовок и список с жирным началом пункта.
const DESCRIPTION = {
  blocks: [
    paragraph([{ type: 'bold', text: 'Шрифты' }, ' — близкие аналоги:']),
    { type: 'heading', size: 2, text: 'Элементы дизайна' },
    {
      type: 'list',
      items: [
        { label: '•', blocks: [paragraph([{ type: 'bold', text: 'Цены' }, ' — Montserrat Bold'])] },
        { label: '•', blocks: [paragraph('Сливочный текст')] },
      ],
    },
  ],
}
const DESCRIPTION_TEXT =
  'Шрифты — близкие аналоги:\n\n## Элементы дизайна\n\n• Цены — Montserrat Bold\n• Сливочный текст'

describe('richMessageToText', () => {
  test('абзац, заголовок и список', () => {
    expect(richMessageToText(DESCRIPTION)).toBe(DESCRIPTION_TEXT)
  })

  test('таблица, цитата, чек-лист, вложенный список, код, разделитель', () => {
    const inner = { type: 'list', items: [{ label: '1.', blocks: [paragraph('вложенный')] }] }
    const text = richMessageToText({
      blocks: [
        { type: 'table', cells: [[{ text: 'Услуга' }, { text: 'Цена' }], [{ text: 'Массаж' }, {}]] },
        { type: 'blockquote', blocks: [paragraph('раз'), paragraph('два')], credit: 'Автор' },
        {
          type: 'list',
          items: [{ label: '', has_checkbox: true, is_checked: true, blocks: [paragraph('готово'), inner] }],
        },
        { type: 'pre', text: 'a = 1' },
        { type: 'divider' },
      ],
    })
    expect(text).toBe(
      'Услуга | Цена\nМассаж | \n\n> раз\n> два\n> Автор\n\n• [x] готово\n  1. вложенный\n\na = 1\n\n---',
    )
  })

  test('ссылка сохраняет скрытый адрес, видимый не повторяет', () => {
    const link = (text: string): unknown => ({ type: 'url', text, url: 'https://a.ru' })
    expect(richMessageToText({ blocks: [paragraph([link('прайс'), ' ', link('https://a.ru')])] }))
      .toBe('прайс (https://a.ru) https://a.ru')
  })

  test('вложение помечается, подпись сохраняется', () => {
    expect(richMessageToText({ blocks: [{ type: 'photo', photo: [], caption: { text: 'Референс' } }] }))
      .toBe('[фото]\nРеференс')
  })

  test('незнакомый тип блока отдаёт вложенный текст, мусор не роняет', () => {
    expect(richMessageToText({ blocks: [{ type: 'novyj', blocks: [paragraph('внутри')] }] })).toBe('внутри')
    for (const junk of [undefined, null, 'x', 5, [], {}, { blocks: 'x' }, { blocks: [null, 7, {}] }]) {
      expect(richMessageToText(junk)).toBe('')
    }
  })
})

test('messageText: обычный text важнее; без содержимого — undefined', () => {
  expect(messageText({ text: 'обычный', rich_message: DESCRIPTION })).toBe('обычный')
  expect(messageText({ rich_message: DESCRIPTION })).toBe(DESCRIPTION_TEXT)
  expect(messageText({ rich_message: { blocks: [] } })).toBeUndefined()
  expect(messageText(undefined)).toBeUndefined()
})

describe('доставка агенту', () => {
  const roots: string[] = []
  afterEach(() => {
    for (const root of roots.splice(0)) rmSync(root, { recursive: true, force: true })
  })

  function makeDeps(sent: string[]): HandlerDeps {
    const root = mkdtempSync(join(tmpdir(), 'rich-message-'))
    roots.push(root)
    return {
      server: {
        notification: async (msg: { params: { content: string } }) => {
          sent.push(msg.params.content)
        },
      },
      config: {
        bot_id: BOT_ID,
        dm_only: true,
        allowed_user_ids: [USER_ID],
        allowed_chat_ids: [USER_ID],
        permission_relay: { enabled: false, allowed_user_ids: [] },
      } as unknown as AppConfig,
      statePaths: { root, inbox: join(root, 'inbox') },
      telegramApi: { setMessageReaction: async () => undefined },
      log: createLogger('test', { stream: { write: () => true } as unknown as NodeJS.WritableStream }),
      bot: { id: BOT_ID, username: 'canarybot' },
      botApi: { api: {} },
      botToken: 'fake-token',
      env: {},
    } as unknown as HandlerDeps
  }

  function makeCtx(message: Record<string, unknown>, chatType = 'private'): Context {
    const chat = { id: USER_ID, type: chatType }
    const from = { id: USER_ID, is_bot: false, first_name: 'x' }
    const full = { message_id: 42, date: 1700000000, chat, from, ...message }
    return {
      chat, from, message: full, update: { update_id: 1, message: full }, me: { username: 'canarybot' },
    } as unknown as Context
  }

  test('grammY направляет такое сообщение в message:rich_message, а не в message:text', () => {
    const ctx = makeCtx({ rich_message: DESCRIPTION })
    expect(matchFilter('message:rich_message')(ctx)).toBe(true)
    expect(matchFilter('message:text')(ctx)).toBe(false)
  })

  test('форматированное сообщение доходит целиком', async () => {
    const sent: string[] = []
    await handleInboundText(makeCtx({ rich_message: DESCRIPTION }), makeDeps(sent))
    expect(sent.length).toBe(1)
    expect(sent[0]).toContain(DESCRIPTION_TEXT)
  })

  test('ответ «Вот описание» на форматированное сообщение несёт его текст', async () => {
    const sent: string[] = []
    const reply = {
      message_id: 41, date: 1700000000, from: { id: USER_ID, is_bot: false }, rich_message: DESCRIPTION,
    }
    await handleInboundText(makeCtx({ text: 'Вот описание', reply_to_message: reply }), makeDeps(sent))
    expect(sent.length).toBe(1)
    expect(sent[0]).toContain('Вот описание')
    expect(sent[0]).toContain('Montserrat Bold')
  })

  test('в группе упоминание бота внутри форматированного текста считается обращением', () => {
    const mention = { blocks: [paragraph(['Привет ', { type: 'mention', text: '@canarybot', username: 'canarybot' }])] }
    expect(isAddressedToBot(makeCtx({ rich_message: mention }, 'supergroup'))).toBe(true)
    expect(isAddressedToBot(makeCtx({ rich_message: DESCRIPTION }, 'supergroup'))).toBe(false)
  })
})
