// elicitation.ts — релей запросов MCP elicitation в Telegram, не зависящий от харнеса.
//
// ЗАЧЕМ. MCP-сервер (календарь, почта, облако) посреди вызова может попросить человека:
// подтвердить действие, открыть ссылку, заполнить короткую форму. Codex шлёт это запросом
// `mcpServer/elicitation/request`, Claude Code — хуком `Elicitation`. Оба пути приходят сюда.
//
// КАК. Только обычный текст, без кнопок (решение владельца): вопрос уходит в чат, ответом
// считается следующее сообщение разрешённого пользователя в том же чате.
//  - url: ссылка уходит текстом, сразу accept. В MCP accept в url-режиме значит «ссылка
//    показана»; закончит ли человек действие, сервер отслеживает сам.
//  - форма без полей: «Ответьте да или нет». Непонятный ответ съедается один раз (с
//    пояснением), второй непонятный подряд — decline, а этот текст уходит агенту.
//  - форма с полями: по одному вопросу, неверный ответ переспрашивается (не больше
//    MAX_FIELD_RETRIES раз на поле), «отмена»/«стоп»/«не надо» — decline, «-» пропускает
//    необязательное поле.
//  - ответы принимаются только после успешной отправки вопроса и только от сообщений не раньше
//    вопроса (по дате Telegram): «да», отправленное до вопроса, ответом не считается.
//  - секретные поля (пароль, токен, код из СМС, номер карты) не спрашиваются никогда.
// Один активный запрос на чат, остальные ждут в очереди; предел времени идёт на весь запрос,
// включая очередь. Тексты, пришедшие от сервера MCP, недоверенные: чистятся и режутся.

import type { Logger } from '../log.js'
import { redactSecrets } from '../safety/redact.js'
import type { TelegramApi } from './tools.js'

/** Предел ожидания по умолчанию, секунды. */
export const ELICITATION_TIMEOUT_DEFAULT_SEC = 300
/** Переменная окружения: предел ожидания, секунды. */
export const ELICITATION_TIMEOUT_ENV = 'TELEGRAM_ELICITATION_TIMEOUT_SEC'
/** Сколько раз переспросить поле после неверного ответа. */
export const MAX_FIELD_RETRIES = 2
/** Не больше стольких полей в форме. */
export const MAX_FORM_FIELDS = 6
/** Сколько знаков параметров вызова показывать человеку. */
export const MAX_DETAILS_CHARS = 500
/** Пределы длины недоверенных текстов сервера. */
const MAX_MESSAGE_CHARS = 1000
const MAX_SERVER_CHARS = 80
const MAX_LABEL_CHARS = 200
const MAX_OPTION_CHARS = 80
const MAX_OPTIONS_SHOWN = 20
/** Во сколько раз больше предела брать текста сервера до чистки. */
const CLEAN_INPUT_FACTOR = 4
/** Сколько знаков имени и описания поля просматривать в поисках секрета. */
const MAX_SECRET_SCAN_CHARS = 4000
/** Предел длины ссылки: вместе с текстом должна войти в одно сообщение, иначе её обрежет. */
const MAX_URL_CHARS = 2048
/** Предел длины одного сообщения Telegram. */
const MAX_TELEGRAM_CHARS = 4096
const MS_PER_SEC = 1000
const SEC_PER_MIN = 60
const MS_PER_MIN = MS_PER_SEC * SEC_PER_MIN

/** Запрос от сервера MCP. */
export interface ElicitationRequest {
  readonly server: string
  readonly mode: 'url' | 'form'
  readonly message: string
  readonly url?: string
  /** Схема формы (requestedSchema MCP). */
  readonly schema?: unknown
  /** Параметры вызова, которые человек разрешает (любой JSON). */
  readonly details?: unknown
  /** Id запроса url-режима: по нему отсекаются повторы. */
  readonly elicitationId?: string
}

/** Итог запроса. */
export interface ElicitationResult {
  readonly action: 'accept' | 'decline'
  readonly content: Record<string, unknown> | null
}

/** Входящий текст человека. */
export interface ElicitationTextInput {
  readonly chatId: string
  readonly fromUserId: number | undefined
  readonly text: string
  /** Дата сообщения по Telegram, целые секунды Unix; не задана — не проверяется. */
  readonly dateSec?: number | undefined
}

export interface ElicitationRelayDeps {
  readonly telegramApi: Pick<TelegramApi, 'sendMessage'>
  readonly log: Logger
  /** Вправе ли пользователь отвечать в этом чате (allowed_user_ids или список multichat). */
  readonly isAllowedSender: (userId: number, chatId: string) => boolean
  /** Предел ожидания, мс (по умолчанию из окружения, иначе 300 с). */
  readonly timeoutMs?: number
  readonly now?: () => number
}

export interface ElicitationRelay {
  request(req: ElicitationRequest, chatId: string, signal?: AbortSignal): Promise<ElicitationResult>
  /** `true` — сообщение съедено, агенту его не доставлять. */
  tryHandleText(input: ElicitationTextInput): Promise<boolean>
}

/**
 * Предел ожидания из окружения.
 *
 * @param env Переменные окружения.
 * @returns Миллисекунды; при мусоре — значение по умолчанию.
 */
export function elicitationTimeoutMs(env: Record<string, string | undefined>): number {
  const raw = Number(env[ELICITATION_TIMEOUT_ENV])
  const sec = Number.isFinite(raw) && raw > 0 ? raw : ELICITATION_TIMEOUT_DEFAULT_SEC
  return sec * MS_PER_SEC
}

const DECLINE: ElicitationResult = { action: 'decline', content: null }

// ───── Чистка недоверенного текста ─────

// eslint-disable-next-line no-control-regex
const CONTROL_RE = /[\u0000-\u0008\u000b-\u001f\u007f]/g

// Адреса в тексте сервера: Telegram сделал бы их нажимаемыми, а проверена только ссылка url.
// Адрес остаётся читаемым, но ненажимаемым («evil[.]test»): подтверждая действие, человек должен
// видеть, куда оно направлено. Адреса почты не меняются.
const ADDRESS_RE = /[a-z][a-z0-9+.-]{0,20}:\/\/\S+|(?<![@\p{L}\p{N}._%+-])(?:[\p{L}\p{N}-]{1,63}\.){1,30}\p{L}{2,63}(?![\p{L}\p{N}@])(?:[/:?#]\S*)?/giu

/** Сделать адрес ненажимаемым: «[:]//» и «[.]» вместо «://» и точек. */
function defang(address: string): string {
  return address.replace('://', '[:]//').replace(/\./g, '[.]')
}

/** Текст от сервера: без управляющих знаков, переносов строк и нажимаемых адресов, с пределом длины. */
function clean(text: unknown, max: number): string {
  // Обрезка до чистки: выражения не должны проходить длинный чужой текст целиком, плагин
  // однопоточный. Запас — на переносы и пробелы, которые чистка уберёт.
  const s = typeof text === 'string' ? text.slice(0, max * CLEAN_INPUT_FACTOR) : ''
  const stripped = s
    .replace(CONTROL_RE, ' ')
    .replace(/[\n\r\u2028\u2029]+/g, ' ')
    .replace(ADDRESS_RE, defang)
    .replace(/ {2,}/g, ' ')
    .trim()
  return stripped.length <= max ? stripped : `${stripped.slice(0, max - 1)}…`
}

function showDetails(details: unknown): string {
  if (details === undefined || details === null) return ''
  let raw: string
  try {
    raw = typeof details === 'string' ? details : JSON.stringify(details)
  } catch {
    return ''
  }
  if (raw === undefined || raw === '' || raw === '{}' || raw === '[]') return ''
  return clean(raw, MAX_DETAILS_CHARS)
}

// ───── Ссылка ─────

/**
 * Проверка ссылки: только https, без логина и пароля, без пробелов.
 *
 * @returns Домен или `null`, если ссылка не годится.
 */
export function safeLinkHost(url: string): string | null {
  if (url === '' || url.length > MAX_URL_CHARS || url !== url.trim() || /[\s\u0000-\u001f\u007f]/.test(url)) return null
  try {
    const u = new URL(url)
    if (u.protocol !== 'https:' || u.username !== '' || u.password !== '' || u.hostname === '') {
      return null
    }
    return u.hostname
  } catch {
    return null
  }
}

// ───── Секретные поля ─────

const SECRET_WORDS = [
  'password', 'passwords', 'passcode', 'passwd', 'pass phrase', 'passphrase',
  'secret', 'secrets', 'token', 'tokens', 'api key', 'apikey', 'private key', 'secret key',
  'access key', 'cvv', 'cvc', 'cvv2', 'cvc2', 'otp', 'totp', 'pin(?! (?:it|this|post|message)\\b| to (?:the |a |my )?(?:board|top|profile|list)\\b)', 'pin code', 'card number',
  'credit card', 'sms code', 'verification code', 'confirmation code', 'one time code',
  'security code', 'authentication code', 'authorization code', 'auth code', 'access code',
  'recovery code', 'backup code', '2 ?fa', 'mfa code', 'seed phrase', 'credentials?',
  'смс code', 'sms ?код\\p{L}*',
  'парол(?:ь|я|ю|ем|е|и|ей)', 'пин ?код\\p{L}*', 'токен(?:а|у|ом|е|ы|ов)?',
  'ключ(?:а|у|ом|е|и|ей)?', 'код(?:а|у|ом|е)? из (?:смс|sms)', 'смс ?код\\p{L}*',
  'код(?:а|у|ом|е)? (?:подтверждения|авторизации|доступа|безопасности)',
  'сид ?фраз\\p{L}*', 'секретн\\p{L}* фраз\\p{L}*', 'номер(?:а|у|ом|е)? карты', 'секрет(?:а|у|ом|е|ы|ов)?',
  'одноразов\\p{L}* код\\p{L}*',
]
const SECRET_RE = new RegExp(
  `(?<![\\p{L}\\p{N}])(?:${SECRET_WORDS.join('|')})(?![\\p{L}\\p{N}])`,
  'iu',
)

/** Имя поля и текст формы приводятся к словам: snake_case, camelCase и дефис → пробелы. */
function normalizeForSecretScan(text: string): string {
  return text
    .slice(0, MAX_SECRET_SCAN_CHARS)
    .replace(/([a-z0-9])([A-Z])/g, '$1 $2')
    .replace(/[_.-]+/g, ' ')
    .toLowerCase()
}

/** Говорит ли текст о секретном значении (пароль, токен, код из СМС, карта). */
export function looksSecret(text: string): boolean {
  return SECRET_RE.test(normalizeForSecretScan(text))
}

// ───── Разбор схемы формы ─────

interface Choice {
  readonly value: string
  readonly title: string
}

type FieldKind = 'string' | 'number' | 'integer' | 'boolean' | 'choice' | 'multi'

interface Field {
  readonly name: string
  readonly kind: FieldKind
  readonly label: string
  readonly description: string
  readonly required: boolean
  readonly choices: readonly Choice[]
  readonly min: number | undefined
  readonly max: number | undefined
}

type SchemaParse =
  | { readonly ok: true; readonly fields: readonly Field[] }
  | { readonly ok: false; readonly reason: string; readonly secret?: true }

function rec(value: unknown): Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {}
}

function num(value: unknown): number | undefined {
  // minItems/maxItems у generated-типов бывают bigint: приводим к числу.
  if (typeof value === 'bigint') return Number(value)
  return typeof value === 'number' && Number.isFinite(value) ? value : undefined
}

function constOptions(raw: unknown): Choice[] | undefined {
  if (!Array.isArray(raw)) return undefined
  const out: Choice[] = []
  for (const o of raw as unknown[]) {
    const r = rec(o)
    if (typeof r.const !== 'string') return undefined
    out.push({ value: r.const, title: clean(r.title ?? r.const, MAX_OPTION_CHARS) })
  }
  return out.length > 0 ? out : undefined
}

function enumOptions(values: unknown, names: unknown): Choice[] | undefined {
  if (!Array.isArray(values) || !(values as unknown[]).every(v => typeof v === 'string')) {
    return undefined
  }
  const list = values as string[]
  const titles = Array.isArray(names) ? (names as unknown[]) : []
  const out = list.map((v, i): Choice => ({
    value: v,
    title: clean(typeof titles[i] === 'string' ? titles[i] : v, MAX_OPTION_CHARS),
  }))
  return out.length > 0 ? out : undefined
}

/**
 * Разобрать схему формы MCP в список полей.
 *
 * @param message Текст формы от сервера (тоже проверяется на секретные слова).
 * @param schema requestedSchema.
 */
export function parseFormSchema(message: string, schema: unknown): SchemaParse {
  const s = rec(schema)
  const props = rec(s.properties)
  const names = Object.keys(props)
  if (names.length === 0) return { ok: true, fields: [] }
  if (names.length > MAX_FORM_FIELDS) {
    return { ok: false, reason: `в форме больше ${MAX_FORM_FIELDS} полей` }
  }
  const required = new Set(
    Array.isArray(s.required) ? (s.required as unknown[]).filter(r => typeof r === 'string') : [],
  )
  const fields: Field[] = []
  let secret = looksSecret(message)
  for (const name of names) {
    const p = rec(props[name])
    const title = typeof p.title === 'string' ? p.title : ''
    const description = typeof p.description === 'string' ? p.description : ''
    if (p.format === 'password' || [name, title, description].some(looksSecret)) secret = true
    const type = p.type
    let kind: FieldKind
    let choices: Choice[] = []
    if (type === 'string') {
      const opts = constOptions(p.oneOf) ?? enumOptions(p.enum, p.enumNames)
      if (opts !== undefined) {
        kind = 'choice'
        choices = opts
      } else {
        kind = 'string'
      }
    } else if (type === 'number' || type === 'integer') {
      kind = type
    } else if (type === 'boolean') {
      kind = 'boolean'
    } else if (type === 'array') {
      const items = rec(p.items)
      const opts = constOptions(items.anyOf) ?? enumOptions(items.enum, undefined)
      if (opts === undefined) return { ok: false, reason: `поле «${clean(name, MAX_OPTION_CHARS)}» неизвестного вида` }
      kind = 'multi'
      choices = opts
    } else {
      return { ok: false, reason: `поле «${clean(name, MAX_OPTION_CHARS)}» неизвестного вида` }
    }
    const isLength = kind === 'string'
    const isItems = kind === 'multi'
    fields.push({
      name,
      kind,
      label: clean(title !== '' ? title : name, MAX_LABEL_CHARS),
      description: clean(description, MAX_LABEL_CHARS),
      required: required.has(name),
      choices,
      min: num(isLength ? p.minLength : isItems ? p.minItems : p.minimum),
      max: num(isLength ? p.maxLength : isItems ? p.maxItems : p.maximum),
    })
  }
  if (secret) return { ok: false, reason: 'форма просит секретное значение', secret: true }
  return { ok: true, fields }
}

// ───── Разбор ответов ─────

const YES_WORDS = new Set(['да', 'разрешить', 'разрешаю', 'yes'])
const NO_WORDS = new Set(['нет', 'отклонить', 'отклоняю', 'no'])
const CANCEL_WORDS = new Set(['отмена', 'отменить', 'отмени', 'cancel', 'стоп', 'stop', 'не надо'])
// Фразы, начинающиеся со «стоп» / «не надо» («стоп, не надо»), — тоже отмена.
const CANCEL_PREFIX_RE = /^(?:стоп|не надо)(?![\p{L}\p{N}])/u

/** Это отмена формы: слово из списка или фраза, начинающаяся со «стоп» / «не надо». */
function isCancel(text: string): boolean {
  const w = normalizeAnswer(text)
  return CANCEL_WORDS.has(w) || CANCEL_PREFIX_RE.test(w)
}
const SKIP_MARK = '-'
const TRAILING_PUNCT_RE = /[.!?…,;:\s]+$/u

/** Слово ответа: нижний регистр, пробелы по краям и знаки в конце сняты. */
function normalizeAnswer(text: string): string {
  return text.trim().toLowerCase().replace(TRAILING_PUNCT_RE, '')
}

/** `true` — да, `false` — нет, `null` — непонятно. Точное совпадение всего сообщения. */
export function parseYesNo(text: string): boolean | null {
  const w = normalizeAnswer(text)
  if (YES_WORDS.has(w)) return true
  if (NO_WORDS.has(w)) return false
  return null
}

function matchChoice(text: string, choices: readonly Choice[]): Choice | undefined {
  const t = text.trim().toLowerCase()
  if (/^\d{1,2}$/.test(t)) {
    const byIndex = choices[Number(t) - 1]
    if (byIndex !== undefined) return byIndex
  }
  // Название показано ненажимаемым («monday[.]com»), а человек напишет обычное.
  const plain = (s: string): string => s.toLowerCase().replaceAll('[.]', '.').replaceAll('[:]', ':')
  return choices.find(c => c.value.toLowerCase() === t || plain(c.title) === plain(t))
}

type ParsedValue = { ok: true; value: unknown } | { ok: false; hint: string }

function parseAnswer(field: Field, text: string): ParsedValue {
  const t = text.trim()
  switch (field.kind) {
    case 'string': {
      if (field.min !== undefined && t.length < field.min) {
        return { ok: false, hint: `нужно не меньше ${field.min} знаков` }
      }
      if (field.max !== undefined && t.length > field.max) {
        return { ok: false, hint: `нужно не больше ${field.max} знаков` }
      }
      if (t === '') return { ok: false, hint: 'ответ пустой' }
      return { ok: true, value: t }
    }
    case 'number':
    case 'integer': {
      const n = Number(t.replace(',', '.'))
      if (t === '' || !Number.isFinite(n)) return { ok: false, hint: 'нужно число' }
      if (field.kind === 'integer' && !Number.isInteger(n)) return { ok: false, hint: 'нужно целое число' }
      if (field.min !== undefined && n < field.min) return { ok: false, hint: `не меньше ${field.min}` }
      if (field.max !== undefined && n > field.max) return { ok: false, hint: `не больше ${field.max}` }
      return { ok: true, value: n }
    }
    case 'boolean': {
      const yn = parseYesNo(t)
      return yn === null ? { ok: false, hint: 'ответьте «да» или «нет»' } : { ok: true, value: yn }
    }
    case 'choice': {
      const c = matchChoice(t, field.choices)
      return c === undefined ? { ok: false, hint: 'выберите один из вариантов' } : { ok: true, value: c.value }
    }
    case 'multi': {
      const parts = t.split(/[,;\n]/).map(p => p.trim()).filter(p => p !== '')
      const picked: string[] = []
      for (const p of parts) {
        const c = matchChoice(p, field.choices)
        if (c === undefined) return { ok: false, hint: `нет такого варианта: ${clean(p, MAX_OPTION_CHARS)}` }
        if (!picked.includes(c.value)) picked.push(c.value)
      }
      if (field.min !== undefined && picked.length < field.min) {
        return { ok: false, hint: `выберите не меньше ${field.min}` }
      }
      if (field.max !== undefined && picked.length > field.max) {
        return { ok: false, hint: `выберите не больше ${field.max}` }
      }
      if (picked.length === 0 && field.required) return { ok: false, hint: 'выберите хотя бы один вариант' }
      return { ok: true, value: picked }
    }
  }
}

function questionText(field: Field, index: number, total: number, hint?: string): string {
  const lines: string[] = []
  if (hint !== undefined) lines.push(`Не подходит: ${hint}.`)
  lines.push(`Вопрос ${index + 1} из ${total}: ${field.label}${field.required ? '' : ' (необязательно, «-» — пропустить)'}`)
  if (field.description !== '') lines.push(field.description)
  if (field.kind === 'choice' || field.kind === 'multi') {
    const shown = field.choices.slice(0, MAX_OPTIONS_SHOWN)
    lines.push(
      `Варианты${field.kind === 'multi' ? ' (можно несколько через запятую)' : ''}:`,
      ...shown.map((c, i) => `${i + 1}. ${c.title}${c.title !== c.value ? ` (${clean(c.value, MAX_OPTION_CHARS)})` : ''}`),
    )
  } else if (field.kind === 'boolean') {
    lines.push('Ответьте «да» или «нет».')
  } else if (field.kind === 'number' || field.kind === 'integer') {
    lines.push(field.kind === 'integer' ? 'Нужно целое число.' : 'Нужно число.')
  }
  return lines.join('\n')
}

// ───── Релей ─────

interface Pending {
  readonly chatId: string
  done: boolean
  /** Хоть один вопрос человеку уже ушёл (тогда при отмене ему пишется, что вопрос снят). */
  asked: boolean
  result: ElicitationResult | undefined
  settle(result: ElicitationResult, notice?: string): void
  readonly promise: Promise<ElicitationResult>
}

interface Session {
  readonly rec: Pending
  /**
   * Секунда отправки последнего вопроса. Пока не задана (вопрос ещё уходит или не ушёл),
   * ответы не принимаются; сообщения с датой раньше этой секунды — не ответ.
   */
  openedAtSec: number | undefined
  handle(text: string): Promise<boolean>
}

/**
 * Создаёт релей запросов elicitation.
 *
 * @param deps Telegram, журнал, проверка отправителя.
 */
export function createElicitationRelay(deps: ElicitationRelayDeps): ElicitationRelay {
  const { log } = deps
  const now = deps.now ?? Date.now
  const timeoutMs = deps.timeoutMs ?? elicitationTimeoutMs(process.env)
  const sessions = new Map<string, Session>()
  const tails = new Map<string, Promise<void>>()
  // Уже показанные ссылки: ключ → до какого времени помнить (защита от цикла).
  const shownLinks = new Map<string, number>()

  /** Отправить текст; результат — дата сообщения по Telegram (если известна) или false. */
  const say = async (chatId: string, text: string): Promise<{ dateSec: number | undefined } | false> => {
    try {
      // Без parse_mode и без reply_markup: текст недоверенный, кнопок нет.
      const safe = text.length <= MAX_TELEGRAM_CHARS ? text : `${text.slice(0, MAX_TELEGRAM_CHARS - 1)}…`
      const sent = await deps.telegramApi.sendMessage(chatId, safe, {})
      return { dateSec: sent.date }
    } catch (err) {
      log.warn('elicitation: send failed', {
        chat_id: chatId,
        error: err instanceof Error ? err.message : String(err),
      })
      return false
    }
  }

  /**
   * Отправить вопрос и только после успеха открыть приём ответа. Дата Telegram в целых секундах,
   * поэтому ответ в ту же секунду, что и вопрос, принимается.
   */
  const ask = async (session: Session, text: string): Promise<boolean> => {
    session.openedAtSec = undefined
    const sent = await say(session.rec.chatId, text)
    if (sent === false) return false
    session.rec.asked = true
    // Обе даты — часы Telegram: часы хоста могут спешить. Даты нет — сравнивать не с чем.
    session.openedAtSec = sent.dateSec ?? 0
    return true
  }

  const sayQuiet = (chatId: string, text: string): void => {
    void say(chatId, text)
  }

  const makePending = (chatId: string, signal: AbortSignal | undefined): Pending => {
    let resolve: (r: ElicitationResult) => void = () => {}
    const promise = new Promise<ElicitationResult>(r => {
      resolve = r
    })
    let timer: ReturnType<typeof setTimeout> | undefined
    // Вопрос уже был отправлен — человеку коротко сообщается, что он снят.
    const onAbort = (): void => p.settle(DECLINE, p.asked ? 'Вопрос снят, действие не выполнено.' : undefined)
    const p: Pending = {
      chatId,
      done: false,
      asked: false,
      result: undefined,
      promise,
      settle(result, notice) {
        if (p.done) return
        p.done = true
        p.result = result
        if (timer !== undefined) clearTimeout(timer)
        signal?.removeEventListener('abort', onAbort)
        const s = sessions.get(chatId)
        if (s !== undefined && s.rec === p) sessions.delete(chatId)
        if (notice !== undefined) sayQuiet(chatId, notice)
        resolve(result)
      },
    }
    timer = setTimeout(
      () => p.settle(DECLINE, 'Время вышло, действие не выполнено.'),
      timeoutMs,
    )
    timer.unref?.()
    if (signal !== undefined) {
      if (signal.aborted) p.settle(DECLINE)
      else signal.addEventListener('abort', onAbort, { once: true })
    }
    return p
  }

  const header = (req: ElicitationRequest): string => clean(req.server, MAX_SERVER_CHARS) || 'неизвестный сервис'

  const runUrl = async (req: ElicitationRequest, p: Pending, chatId: string): Promise<void> => {
    const server = header(req)
    const url = req.url ?? ''
    const host = safeLinkHost(url)
    if (host === null) {
      p.settle(DECLINE, `Сервис «${server}» прислал небезопасную ссылку (нужна https без логина и пароля, до ${MAX_URL_CHARS} знаков). Не открываю.`)
      return
    }
    // Отправка маскирует секреты (?token=…): человек получил бы нерабочую ссылку. Честнее отказать.
    if (redactSecrets(url) !== url) {
      log.warn('elicitation: link carries a secret parameter, declined', { server })
      p.settle(DECLINE, `Сервис «${server}» прислал ссылку с секретным ключом внутри, в чат её отправлять нельзя. Отклонил.`)
      return
    }
    const keys = [`${req.server}|${url}`]
    if (req.elicitationId !== undefined && req.elicitationId !== '') keys.push(`id|${req.elicitationId}`)
    const t = now()
    for (const [k, until] of shownLinks) if (until <= t) shownLinks.delete(k)
    if (keys.some(k => shownLinks.has(k))) {
      log.warn('elicitation: repeated link declined', { server })
      p.settle(DECLINE)
      return
    }
    const text = [
      `Сервис «${server}» просит открыть ссылку (сайт ${host}).`,
      `Текст сервиса: ${clean(req.message, MAX_MESSAGE_CHARS)}`,
      '',
      url,
      '',
      'Пароли и коды вводите только на открывшейся странице, не в этом чате.',
    ].join('\n')
    if (!(await say(chatId, text))) {
      p.settle(DECLINE)
      return
    }
    for (const k of keys) shownLinks.set(k, t + timeoutMs)
    // accept = «ссылка показана»; завершение отслеживает сам сервер.
    p.settle({ action: 'accept', content: null })
  }

  const runConfirm = async (req: ElicitationRequest, p: Pending, chatId: string): Promise<void> => {
    const server = header(req)
    const details = showDetails(req.details)
    const text = [
      `Сервис «${server}» просит разрешение. Текст сервиса: ${clean(req.message, MAX_MESSAGE_CHARS)}`,
      ...(details !== '' ? [`Параметры вызова: ${details}`] : []),
      '',
      `Ответьте «да» или «нет». Без ответа ${Math.round(timeoutMs / MS_PER_MIN)} мин. действие не будет выполнено.`,
    ].join('\n')
    let ambiguous = 0
    const session: Session = {
      rec: p,
      openedAtSec: undefined,
      async handle(answer) {
        const yn = parseYesNo(answer)
        if (yn === true) {
          p.settle({ action: 'accept', content: {} }, 'Разрешено.')
          return true
        }
        if (yn === false) {
          p.settle(DECLINE, 'Отклонено.')
          return true
        }
        ambiguous += 1
        if (ambiguous === 1) {
          // Неудачная отправка переспроса — сразу decline (ask закрывает приём на время отправки).
          if (!(await ask(session, 'Не понял ответ. Это сообщение агенту не передано. Ответьте «да» или «нет».'))) {
            p.settle(DECLINE)
          }
          return true
        }
        p.settle(DECLINE, 'Ответ снова непонятен — действие отклонено. Это сообщение передано агенту.')
        return false
      },
    }
    sessions.set(chatId, session)
    if (!(await ask(session, text))) p.settle(DECLINE)
    await p.promise
  }

  const runForm = async (
    req: ElicitationRequest,
    p: Pending,
    chatId: string,
    fields: readonly Field[],
  ): Promise<void> => {
    const server = header(req)
    const values: Record<string, unknown> = {}
    let index = 0
    let retries = 0
    const finish = (): void => {
      p.settle({ action: 'accept', content: values }, 'Ответы приняты и отправлены сервису.')
    }
    const session: Session = {
      rec: p,
      openedAtSec: undefined,
      async handle(answer) {
        const field = fields[index]
        if (field === undefined) return true
        if (isCancel(answer)) {
          p.settle(DECLINE, 'Отменено, ничего не отправлено сервису.')
          return true
        }
        let hint: string | undefined
        if (!field.required && answer.trim() === SKIP_MARK) {
          // пропуск необязательного поля
        } else {
          const parsed = parseAnswer(field, answer)
          if (parsed.ok) values[field.name] = parsed.value
          else hint = parsed.hint
        }
        if (hint !== undefined) {
          retries += 1
          if (retries > MAX_FIELD_RETRIES) {
            p.settle(DECLINE, 'Ответ так и не подошёл — форму отклонил, ничего не отправлено сервису.')
            return true
          }
          if (!(await ask(session, questionText(field, index, fields.length, hint)))) p.settle(DECLINE)
          return true
        }
        retries = 0
        index += 1
        const next = fields[index]
        if (next === undefined) {
          finish()
          return true
        }
        if (!(await ask(session, questionText(next, index, fields.length)))) p.settle(DECLINE)
        return true
      },
    }
    sessions.set(chatId, session)
    const first = fields[0]
    if (first === undefined) return
    const intro = [
      `Сервис «${server}» просит заполнить форму. Текст сервиса: ${clean(req.message, MAX_MESSAGE_CHARS)}`,
      `Ответы получит только этот сервис («${server}»). Отменить — «отмена» или «стоп».`,
      '',
      questionText(first, 0, fields.length),
    ].join('\n')
    if (!(await ask(session, intro))) p.settle(DECLINE)
    await p.promise
  }

  const run = async (req: ElicitationRequest, p: Pending, chatId: string): Promise<void> => {
    if (p.done) return
    if (req.mode === 'url') {
      await runUrl(req, p, chatId)
      return
    }
    const parsed = parseFormSchema(req.message, req.schema)
    if (!parsed.ok) {
      const server = header(req)
      const why = parsed.secret === true
        ? `Сервис «${server}» просит секретное значение (пароль, токен, код). Через чат такое не передают — отклонил. Введите его только на сайте самого сервиса.`
        : `Сервис «${server}» прислал форму, которую я не умею заполнять (${parsed.reason}). Отклонил.`
      p.settle(DECLINE, why)
      return
    }
    if (parsed.fields.length === 0) await runConfirm(req, p, chatId)
    else await runForm(req, p, chatId, parsed.fields)
  }

  return {
    request(req, chatId, signal) {
      const p = makePending(chatId, signal)
      const prev = tails.get(chatId) ?? Promise.resolve()
      const mine = prev.then(async () => {
        try {
          await run(req, p, chatId)
        } catch (err) {
          log.warn('elicitation: run failed', {
            error: err instanceof Error ? err.message : String(err),
          })
          p.settle(DECLINE)
        }
      })
      const tail = mine.catch(() => {})
      tails.set(chatId, tail)
      void tail.then(() => {
        if (tails.get(chatId) === tail) tails.delete(chatId)
      })
      return p.promise
    },

    async tryHandleText(input) {
      const session = sessions.get(input.chatId)
      if (session === undefined || session.rec.done) return false
      if (input.fromUserId === undefined) return false
      if (!deps.isAllowedSender(input.fromUserId, input.chatId)) return false
      if (input.text.trim().startsWith('/')) return false
      // Вопрос ещё не ушёл, или сообщение написано раньше него — это не ответ, оно идёт агенту.
      if (session.openedAtSec === undefined) return false
      if (input.dateSec !== undefined && input.dateSec < session.openedAtSec) return false
      return session.handle(input.text)
    },
  }
}
