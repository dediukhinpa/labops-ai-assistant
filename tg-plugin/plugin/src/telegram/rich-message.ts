// Текст «богатых» сообщений Telegram (Message.rich_message).
//
// Сообщение с заголовками, списками или таблицами (например, вставленный из другого
// чата ответ ИИ) Telegram присылает БЕЗ полей text/caption: содержимое лежит деревом
// блоков в rich_message. Пока плагин читал только text, такие сообщения пропадали
// молча: ни реакции, ни ответа, а в цитате агент видел пустоту.
//
// Дерево приходит из сети и типы блоков со временем добавляются, поэтому обход идёт по
// форме узла, а не по закрытому списку типов: незнакомый блок отдаёт вложенный текст.

/** Глубже не спускаемся: предел самого Telegram — 16 уровней, запас на обёртки RichText. */
const MAX_DEPTH = 64
const MAX_HEADING_LEVEL = 6
const LIST_INDENT = '  '

/** Что показать агенту вместо вложения: файлы из rich_message плагин не скачивает. */
const MEDIA_LABELS: Readonly<Record<string, string>> = {
  photo: '[фото]',
  video: '[видео]',
  animation: '[анимация]',
  audio: '[аудио]',
  voice_note: '[голосовое]',
  map: '[карта]',
}

type Node = Readonly<Record<string, unknown>>

/** Поля сообщения, из которых берётся текст. */
export interface TextSource {
  readonly text?: string | undefined
  readonly rich_message?: unknown
}

function isNode(value: unknown): value is Node {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function asArray(value: unknown): readonly unknown[] {
  return Array.isArray(value) ? value : []
}

/** Строчный RichText: строка, массив или узел с вложенным text. */
function inlineText(value: unknown, depth: number): string {
  if (typeof value === 'string') return value
  if (depth > MAX_DEPTH) return ''
  if (Array.isArray(value)) return value.map((v) => inlineText(v, depth + 1)).join('')
  if (!isNode(value)) return ''
  if (typeof value.alternative_text === 'string') return value.alternative_text
  if (typeof value.expression === 'string') return value.expression
  const text = inlineText(value.text, depth + 1)
  // Адрес скрытой ссылки иначе потерялся бы; видимый адрес не повторяем.
  if (value.type === 'url' && typeof value.url === 'string' && value.url !== text) {
    return `${text} (${value.url})`
  }
  return text
}

function captionText(value: unknown, depth: number): string {
  // У таблицы подпись — RichText, у остальных блоков — { text, credit }.
  if (!isNode(value) || value.type !== undefined) return inlineText(value, depth)
  return joinLines([inlineText(value.text, depth), inlineText(value.credit, depth)])
}

function joinLines(parts: readonly string[]): string {
  return parts.filter((p) => p.length > 0).join('\n')
}

function listItemText(value: unknown, depth: number): string {
  if (!isNode(value)) return ''
  const label = typeof value.label === 'string' && value.label.length > 0 ? value.label : '•'
  const checkbox = value.has_checkbox === true ? (value.is_checked === true ? '[x] ' : '[ ] ') : ''
  const body = joinLines(asArray(value.blocks).map((b) => blockText(b, depth + 1)))
  return `${label} ${checkbox}${body.replaceAll('\n', `\n${LIST_INDENT}`)}`
}

function tableText(rows: readonly unknown[], depth: number): string {
  return rows
    .map((row) =>
      asArray(row)
        .map((cell) => (isNode(cell) ? inlineText(cell.text, depth + 1) : ''))
        .join(' | '),
    )
    .join('\n')
}

function headingPrefix(size: unknown): string {
  const level = typeof size === 'number' && size >= 1 ? Math.min(size, MAX_HEADING_LEVEL) : 1
  return `${'#'.repeat(level)} `
}

function blockText(value: unknown, depth: number): string {
  if (!isNode(value) || depth > MAX_DEPTH) return ''
  const type = typeof value.type === 'string' ? value.type : ''
  if (type === 'divider') return '---'
  if (type === 'list') {
    return joinLines(asArray(value.items).map((item) => listItemText(item, depth + 1)))
  }

  const nested = asArray(value.blocks).map((b) => blockText(b, depth + 1))
  const text = inlineText(value, depth + 1)
  const body = joinLines([
    MEDIA_LABELS[type] ?? '',
    inlineText(value.summary, depth + 1),
    type === 'heading' && text.length > 0 ? headingPrefix(value.size) + text : text,
    ...nested,
    tableText(asArray(value.cells), depth + 1),
    captionText(value.caption, depth + 1),
    inlineText(value.credit, depth + 1),
  ])
  return type === 'blockquote' && body.length > 0 ? `> ${body.replaceAll('\n', '\n> ')}` : body
}

/**
 * Переводит rich_message в обычный текст с лёгкой разметкой (#, списки, цитаты).
 *
 * @param rich Значение Message.rich_message как пришло из Bot API.
 * @returns Текст; пустая строка, если содержимого нет или форма незнакома.
 */
export function richMessageToText(rich: unknown): string {
  if (!isNode(rich)) return ''
  return asArray(rich.blocks)
    .map((b) => blockText(b, 0))
    .filter((t) => t.length > 0)
    .join('\n\n')
}

/**
 * Текст сообщения независимо от того, обычное оно или «богатое».
 *
 * @param message Сообщение Telegram (или цитируемое сообщение).
 * @returns Текст или undefined, если текста в сообщении нет.
 */
export function messageText(message: TextSource | undefined): string | undefined {
  if (message?.text !== undefined) return message.text
  const rich = richMessageToText(message?.rich_message)
  return rich.length > 0 ? rich : undefined
}
