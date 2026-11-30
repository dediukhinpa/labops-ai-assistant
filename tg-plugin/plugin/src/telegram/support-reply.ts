// Ответ клиенту поддержки кнопками, без модели.
//
// Зачем: продукт присылает в группу операторов «Запрос в техподдержку #<номер>» и
// «Продолжение диалога #<номер>» от имени этого же бота. Оператор отвечает на такое
// сообщение (Reply), бот показывает точный текст с кнопками «Отправить» / «Отмена», и по
// кнопке делается один POST на эндпоинт продукта. Ни сессии агента, ни инструментов, ни
// памяти на этом пути нет, поэтому он одинаково работает на любом харнесе и не зависит от
// multichat: обработчик стоит до фильтров групп и сам проверяет группу и оператора.
//
// Номер берётся ТОЛЬКО из первой строки сообщения самого бота: её ставит продукт, а текст
// клиента всегда ниже, поэтому подставить чужой номер клиент не может.
//
// Ветка включается четвёркой SUPPORT_REPLY_*. Ни токен, ни текст ответа в журнал не
// попадают: пишутся только номер обращения, оператор и исход.
import { randomBytes } from 'crypto'

import type { Bot } from 'grammy'
import { z } from 'zod'

import type { InlineKeyboardLike, TelegramApi } from '../channel/tools.js'
import type { Logger } from '../log.js'
import type { FetchLike } from './client-relay.js'

/** Предел текста ответа у продукта (SUPPORT_REPLY_MAX_CHARS в web-app). */
export const SUPPORT_REPLY_MAX_CHARS = 3500
/** Таймаут POST: продукт сам ждёт Telegram, иногда двумя попытками подряд. */
export const SUPPORT_REPLY_TIMEOUT_MS = 30_000
/** Сколько живёт черновик: старый нельзя отправить в ответ на новое сообщение клиента. */
export const SUPPORT_REPLY_DRAFT_TTL_MS = 30 * 60_000
export const SUPPORT_REPLY_CALLBACK_PREFIX = 'sup:'

const DRAFT_ID_BYTES = 6
const OPERATOR_NAME_MAX_CHARS = 200
const HTTP_UNAUTHORIZED = 401
const HTTP_NOT_FOUND = 404
const HTTP_BAD_REQUEST = 400
const HTTP_SERVER_ERROR = 500

const REQUEST_HEADER_RE = /^(?:Запрос в техподдержку|Продолжение диалога) #([0-9a-f]{8})$/
const DRAFT_HEADER_RE = /^Отправить клиенту по обращению #[0-9a-f]{8}\?$/
const CARD_LINE_RE = /^Обращение #[0-9a-f]{8}[:.]/m
const CALLBACK_RE = /^sup:([0-9a-f]{12}):(send|cancel)$/
const GROUP_ID_RE = /^-\d+$/
const USER_ID_RE = /^\d+$/

export const TEXT_ONLY_NOTICE = 'Клиенту можно отправить только текст. Ответьте на запрос текстом.'
export const SECRET_NOTICE =
  'Черновик не создан: в тексте есть фрагмент, похожий на ключ, длинный код или IP-адрес. ' +
  'Уберите его и ответьте на запрос ещё раз.'
export const USE_BUTTONS_NOTICE =
  'Ответ на это сообщение клиенту не уйдёт. Черновик подтверждает кнопка под ним, ' +
  'а новый текст пишите ответом на сам запрос.'
export const DRAFT_FAILED_NOTICE =
  'Не получилось показать черновик, клиенту ничего не отправлено. ' +
  'Сократите текст и ответьте на запрос ещё раз.'
export const STALE_DRAFT_NOTICE = 'Черновик устарел. Ответьте на запрос ещё раз.'

const ResponseSchema = z.object({
  ok: z.boolean(),
  error: z.string().optional(),
  maxChars: z.number().optional(),
})

/** Нужные поля сообщения Telegram (структурно совместимы с grammY). */
export interface SupportReplyMessage {
  message_id: number
  chat: { id: number }
  from?: { id: number; first_name: string; last_name?: string | undefined } | undefined
  text?: string | undefined
  reply_to_message?:
    | { from?: { id: number } | undefined; text?: string | undefined }
    | undefined
}

export interface SupportReplyCallback {
  data: string
  fromUserId: number
  chatId: string | undefined
  answer(text: string): Promise<void>
}

export interface SupportReplyOptions {
  url: string
  token: string
  chatId: string
  operatorIds: ReadonlySet<string>
  /** id бота; до getMe равен 0, тогда сообщения не перехватываются. */
  botId: () => number
  telegramApi: Pick<TelegramApi, 'sendMessage' | 'editMessageText'>
  /** Маскировка секретов, через которую проходит всё исходящее. */
  redact: (text: string) => string
  log: Logger
  fetchImpl?: FetchLike
  timeoutMs?: number
  now?: () => number
}

export interface SupportReply {
  /** Вернуть true, если сообщение обработано и дальше идти не должно. Никогда не бросает. */
  tryHandleMessage(message: SupportReplyMessage): Promise<boolean>
  /** Обработать нажатие кнопки. Отправка клиенту идёт в фоне, см. idle(). */
  handleCallback(callback: SupportReplyCallback): Promise<void>
  /** Дождаться начатых отправок. */
  idle(): Promise<void>
}

interface Draft {
  id: string
  shortId: string
  text: string
  operatorId: number
  operatorName: string
  messageId: number | undefined
  createdAt: number
  sending: boolean
  /** Прошлая попытка закончилась неизвестно чем: ответ мог дойти. */
  uncertain: boolean
}

interface SendOutcome {
  code: string
  note: string
  /** Черновик остаётся с кнопками, можно нажать «Отправить» ещё раз. */
  retry: boolean
  uncertain: boolean
}

/**
 * Номер обращения из сообщения бота.
 *
 * @param text Текст сообщения, на которое ответил оператор.
 * @returns 8 hex-знаков или undefined, если первая строка — не заголовок запроса.
 */
export function parseSupportHeader(text: string | undefined): string | undefined {
  return REQUEST_HEADER_RE.exec(text?.split('\n', 1)[0] ?? '')?.[1]
}

/** Сообщение бота — черновик или карточка с исходом отправки. */
function isOwnCard(text: string | undefined): boolean {
  if (text === undefined) return false
  return DRAFT_HEADER_RE.test(text.split('\n', 1)[0] ?? '') || CARD_LINE_RE.test(text)
}

function finalOutcome(code: string, note: string): SendOutcome {
  return { code, note, retry: false, uncertain: false }
}

function unknownOutcome(code: string): SendOutcome {
  return {
    code,
    note:
      '⚠️ Неизвестно, дошёл ли ответ. Подождите минуту и нажмите «Отправить» ещё раз: ' +
      'если сервер уже отметил ответ, второй раз он его не отправит.',
    retry: true,
    uncertain: true,
  }
}

/** Перевести отказ эндпоинта в понятный оператору исход. */
function describeFailure(
  status: number,
  body: z.infer<typeof ResponseSchema> | undefined,
  draft: Draft,
): SendOutcome {
  const code = body?.error ?? ''
  switch (code) {
    case 'request_not_found':
      return finalOutcome(code, '❌ Не отправлено: обращение с таким номером не найдено.')
    case 'already_answered':
      return finalOutcome(
        code,
        draft.uncertain
          ? 'ℹ️ Сервер уже отметил ответ: скорее всего, дошла предыдущая попытка.'
          : '❌ Не отправлено: на последнее сообщение клиента уже ответили.',
      )
    case 'no_client':
      return finalOutcome(code, '❌ Не отправлено: у клиента не привязан Telegram.')
    case 'text_too_long':
      return finalOutcome(
        code,
        '❌ Не отправлено: нужен текст от 1 до ' +
          `${body?.maxChars ?? SUPPORT_REPLY_MAX_CHARS} символов.`,
      )
    case 'send_failed':
      return {
        code,
        note: '⚠️ Сервер не смог отправить ответ клиенту. Можно нажать «Отправить» ещё раз.',
        retry: true,
        uncertain: draft.uncertain,
      }
  }
  if (status === HTTP_UNAUTHORIZED || status === HTTP_NOT_FOUND) {
    return finalOutcome(
      `http_${status}`,
      `❌ Не отправлено: отправка не настроена на сервере (код ${status}). Сообщите владельцу.`,
    )
  }
  if (status >= HTTP_BAD_REQUEST && status < HTTP_SERVER_ERROR) {
    return finalOutcome(
      `http_${status}`,
      `❌ Не отправлено: сервер отклонил запрос (код ${status}). Сообщите владельцу.`,
    )
  }
  return unknownOutcome(`http_${status}`)
}

export function createSupportReply(options: SupportReplyOptions): SupportReply {
  const { chatId, log, operatorIds, telegramApi } = options
  const fetchImpl: FetchLike = options.fetchImpl ?? ((input, init) => fetch(input, init))
  const timeoutMs = options.timeoutMs ?? SUPPORT_REPLY_TIMEOUT_MS
  const now = options.now ?? Date.now
  const drafts = new Map<string, Draft>()
  const inFlight = new Set<Promise<void>>()

  const errorName = (err: unknown): string => (err instanceof Error ? err.name : 'unknown')
  const isExpired = (draft: Draft): boolean =>
    !draft.sending && now() - draft.createdAt > SUPPORT_REPLY_DRAFT_TTL_MS

  function keyboard(draft: Draft): InlineKeyboardLike {
    const button = (text: string, action: 'send' | 'cancel') => ({
      text,
      callback_data: `${SUPPORT_REPLY_CALLBACK_PREFIX}${draft.id}:${action}`,
    })
    return { inline_keyboard: [[button('Отправить', 'send'), button('Отмена', 'cancel')]] }
  }

  async function notify(text: string, replyTo: number): Promise<void> {
    try {
      await telegramApi.sendMessage(chatId, text, { reply_to_message_id: replyTo })
    } catch (err) {
      log.warn('support reply: notice not sent', { error: errorName(err) })
    }
  }

  /** Показать состояние черновика. Если правка не удалась, прислать его новым сообщением. */
  async function show(draft: Draft, note: string, withButtons: boolean): Promise<void> {
    const text = `${note}\n\nОбращение #${draft.shortId}:\n${draft.text}`
    const opts = withButtons ? { reply_markup: keyboard(draft) } : {}
    if (draft.messageId !== undefined) {
      try {
        await telegramApi.editMessageText(chatId, draft.messageId, text, opts)
        return
      } catch (err) {
        log.warn('support reply: draft not edited', {
          short_id: draft.shortId,
          error: errorName(err),
        })
      }
    }
    try {
      // Без текста ответа: слишком длинное сообщение могло и быть причиной сбоя правки.
      const sent = await telegramApi.sendMessage(
        chatId,
        `${note}\n\nОбращение #${draft.shortId}.`,
        opts,
      )
      if (withButtons) draft.messageId = sent.message_id
    } catch (err) {
      log.error('support reply: outcome not shown', {
        short_id: draft.shortId,
        error: errorName(err),
      })
    }
  }

  async function post(draft: Draft): Promise<SendOutcome> {
    try {
      const response = await fetchImpl(options.url, {
        method: 'POST',
        headers: {
          authorization: `Bearer ${options.token}`,
          'content-type': 'application/json',
        },
        body: JSON.stringify({
          shortId: draft.shortId,
          text: draft.text,
          operatorTelegramId: draft.operatorId,
          operatorName: draft.operatorName,
        }),
        // Токен не должен уйти на другой адрес по редиректу.
        redirect: 'error',
        signal: AbortSignal.timeout(timeoutMs),
      })
      const parsed = ResponseSchema.safeParse(await response.json().catch(() => null))
      const body = parsed.success ? parsed.data : undefined
      if (response.ok && body?.ok === true) {
        return finalOutcome('sent', '✅ Отправлено клиенту.')
      }
      return describeFailure(response.status, body, draft)
    } catch (err) {
      return unknownOutcome(errorName(err))
    }
  }

  async function deliver(draft: Draft): Promise<void> {
    const outcome = await post(draft)
    log.info('support reply: outcome', {
      short_id: draft.shortId,
      operator_id: draft.operatorId,
      outcome: outcome.code,
    })
    draft.sending = false
    if (outcome.retry) {
      draft.uncertain = outcome.uncertain
    } else {
      drafts.delete(draft.id)
    }
    await show(draft, outcome.note, outcome.retry)
  }

  async function createDraft(
    message: SupportReplyMessage,
    from: NonNullable<SupportReplyMessage['from']>,
    shortId: string,
    text: string,
  ): Promise<void> {
    for (const draft of [...drafts.values()]) {
      if (isExpired(draft)) {
        drafts.delete(draft.id)
        await show(draft, `⌛ ${STALE_DRAFT_NOTICE}`, false)
        continue
      }
      if (draft.shortId !== shortId) continue
      if (draft.sending) {
        await notify(
          `Ответ по обращению #${shortId} уже отправляется, дождитесь результата.`,
          message.message_id,
        )
        return
      }
      if (draft.operatorId === from.id) {
        drafts.delete(draft.id)
        await show(draft, '✏️ Заменён новым черновиком, клиенту не отправлен.', false)
      }
    }

    const draft: Draft = {
      id: randomBytes(DRAFT_ID_BYTES).toString('hex'),
      shortId,
      text,
      operatorId: from.id,
      operatorName: [from.first_name, from.last_name ?? '']
        .join(' ')
        .trim()
        .slice(0, OPERATOR_NAME_MAX_CHARS),
      messageId: undefined,
      createdAt: now(),
      sending: false,
      uncertain: false,
    }
    // До отправки: кнопку могут нажать раньше, чем вернётся ответ Telegram.
    drafts.set(draft.id, draft)
    try {
      const sent = await telegramApi.sendMessage(
        chatId,
        `Отправить клиенту по обращению #${shortId}?\n\n${text}`,
        { reply_to_message_id: message.message_id, reply_markup: keyboard(draft) },
      )
      draft.messageId = sent.message_id
      log.info('support reply: draft shown', { short_id: shortId, operator_id: from.id })
    } catch (err) {
      drafts.delete(draft.id)
      log.warn('support reply: draft not shown', { short_id: shortId, error: errorName(err) })
      await notify(DRAFT_FAILED_NOTICE, message.message_id)
    }
  }

  return {
    async tryHandleMessage(message) {
      const { from, reply_to_message: replied, text } = message
      if (String(message.chat.id) !== chatId || from === undefined) return false
      if (!operatorIds.has(String(from.id))) return false
      const botId = options.botId()
      if (botId === 0 || replied?.from?.id !== botId) return false

      const shortId = parseSupportHeader(replied.text)
      if (shortId === undefined) {
        // «да» в ответ на карточку не должно уйти агенту: подтверждает только кнопка.
        if (!isOwnCard(replied.text)) return false
        await notify(USE_BUTTONS_NOTICE, message.message_id)
        return true
      }

      if (text === undefined || text.trim() === '') {
        await notify(TEXT_ONLY_NOTICE, message.message_id)
      } else if (Array.from(text).length > SUPPORT_REPLY_MAX_CHARS) {
        await notify(
          `Текст длиннее ${SUPPORT_REPLY_MAX_CHARS} символов. Сократите его и ответьте ещё раз.`,
          message.message_id,
        )
      } else if (options.redact(text) !== text) {
        // Черновик прошёл бы через маскировку и отличался от того, что получит клиент.
        await notify(SECRET_NOTICE, message.message_id)
      } else {
        await createDraft(message, from, shortId, text)
      }
      return true
    },

    async handleCallback(callback) {
      const answer = async (text: string): Promise<void> => {
        try {
          await callback.answer(text)
        } catch (err) {
          log.debug('support reply: callback not answered', { error: errorName(err) })
        }
      }
      const match = CALLBACK_RE.exec(callback.data)
      if (
        match === null || callback.chatId !== chatId
        || !operatorIds.has(String(callback.fromUserId))
      ) {
        await answer('Кнопка доступна только операторам поддержки.')
        return
      }
      const draft = drafts.get(match[1] ?? '')
      if (draft === undefined) {
        await answer(STALE_DRAFT_NOTICE)
        return
      }
      if (draft.operatorId !== callback.fromUserId) {
        await answer('Подтвердить или отменить может только автор ответа.')
        return
      }
      if (draft.sending) {
        await answer('Уже отправляется, дождитесь результата.')
        return
      }
      if (isExpired(draft)) {
        drafts.delete(draft.id)
        await answer(STALE_DRAFT_NOTICE)
        await show(draft, `⌛ ${STALE_DRAFT_NOTICE}`, false)
        return
      }
      if (match[2] === 'cancel') {
        drafts.delete(draft.id)
        await answer('Отменено.')
        await show(
          draft,
          draft.uncertain
            ? '🚫 Повтор отменён. Прошлая попытка могла дойти до клиента.'
            : '🚫 Отменено, клиенту не отправлено.',
          false,
        )
        return
      }
      // Флаг ставится до первого await: двойное нажатие не даст второго запроса.
      draft.sending = true
      await answer('Отправляю…')
      // В фоне: запрос может идти до 30 с, остальные сообщения ждать его не должны.
      const task = deliver(draft).finally(() => inFlight.delete(task))
      inFlight.add(task)
    },

    async idle() {
      await Promise.all([...inFlight])
    },
  }
}

type SupportReplyEnvDeps = Pick<
  SupportReplyOptions,
  'botId' | 'telegramApi' | 'redact' | 'log' | 'fetchImpl'
>

function isHttpUrl(value: string): boolean {
  try {
    return ['http:', 'https:'].includes(new URL(value).protocol)
  } catch {
    return false
  }
}

/**
 * Собрать обработчик из окружения.
 *
 * @returns undefined, если не заданы или некорректны любые из четырёх переменных.
 */
export function createSupportReplyFromEnv(
  env: NodeJS.ProcessEnv,
  deps: SupportReplyEnvDeps,
): SupportReply | undefined {
  const url = env.SUPPORT_REPLY_URL?.trim() ?? ''
  const token = env.SUPPORT_REPLY_TOKEN?.trim() ?? ''
  const chatId = env.SUPPORT_REPLY_CHAT_ID?.trim() ?? ''
  const operators = (env.SUPPORT_REPLY_USER_IDS ?? '')
    .split(',')
    .map(id => id.trim())
    .filter(id => id !== '')
  if (url === '' && token === '' && chatId === '' && operators.length === 0) return undefined

  const invalid = [
    ...(isHttpUrl(url) ? [] : ['SUPPORT_REPLY_URL']),
    ...(token !== '' ? [] : ['SUPPORT_REPLY_TOKEN']),
    ...(GROUP_ID_RE.test(chatId) ? [] : ['SUPPORT_REPLY_CHAT_ID']),
    ...(operators.length > 0 && operators.every(id => USER_ID_RE.test(id))
      ? []
      : ['SUPPORT_REPLY_USER_IDS']),
  ]
  if (invalid.length > 0) {
    deps.log.warn('support reply disabled: missing or invalid settings', { settings: invalid })
    return undefined
  }
  return createSupportReply({ url, token, chatId, operatorIds: new Set(operators), ...deps })
}

/**
 * Подключить обработчик к боту. Вызывать ДО фильтра групп Codex, обработчиков сообщений и
 * общего обработчика кнопок: до них сообщения группы на Codex не доходят.
 */
export function registerSupportReply(bot: Bot, supportReply: SupportReply): void {
  bot.on('message', async (ctx, next) => {
    if (!(await supportReply.tryHandleMessage(ctx.message))) await next()
  })
  bot.on('callback_query:data', async (ctx, next) => {
    if (!ctx.callbackQuery.data.startsWith(SUPPORT_REPLY_CALLBACK_PREFIX)) {
      await next()
      return
    }
    await supportReply.handleCallback({
      data: ctx.callbackQuery.data,
      fromUserId: ctx.from.id,
      chatId: ctx.chat?.id !== undefined ? String(ctx.chat.id) : undefined,
      answer: async text => {
        await ctx.answerCallbackQuery({ text })
      },
    })
  })
}
