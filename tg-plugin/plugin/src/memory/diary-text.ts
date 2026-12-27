// Текст просьбы человека для дневника (episodic.md, verbose-*.jsonl).
//
// Модель получает вложения тегом <media kind="…" file_id="…" …/> (telegram/media.ts). В дневник
// такой тег не годится: file_id бесполезен и занимает всю обрезку, а расшифровка голосового до
// записи не доживает. Здесь тег заменяется понятным текстом. Те же строки пишет
// agent-template/scripts/active-writer.sh для просьб из журнала Claude — менять вместе.

/**
 * Тег вложения плагина: «>» внутри значений экранирован, поэтому до первого «>». Незакрытый
 * тег съедается до конца; «<media …» без kind человек набрал сам — это его слова.
 */
const MEDIA_TAG = /<media\s+(kind=[^>]*)(?:>|$)/g
const ATTRIBUTE = /([a-z_]+)="([^"]*)"/g
/** Служебная обёртка канала: одна на сообщение, слов человека в ней нет. */
const CHANNEL_TAG = /<\/?channel\b[^>]*>/g
/**
 * Цитата и прочие метаданные: это не слова самого человека. Тело — одна строка JSON без
 * экранирования «<», поэтому закрывающий тег ищется в начале строки, а не внутри цитаты.
 */
const METADATA_BLOCK = /<untrusted_metadata\b[^>]*>[\s\S]*?\n<\/untrusted_metadata>/g

const ENTITIES: Record<string, string> = {
  '&lt;': '<',
  '&gt;': '>',
  '&quot;': '"',
  '&#39;': "'",
  '&#x27;': "'",
  '&amp;': '&',
}

function unescapeAttr(value: string): string {
  return value.replace(/&(?:lt|gt|quot|amp|#39|#x27);/g, m => ENTITIES[m] ?? m)
}

function named(label: string, name: string): string {
  return name === '' ? `[${label}]` : `[${label} ${name}]`
}

function describeMedia(rawAttrs: string): string {
  const attrs = new Map<string, string>()
  for (const m of rawAttrs.matchAll(ATTRIBUTE)) attrs.set(m[1]!, unescapeAttr(m[2]!).trim())
  const get = (key: string): string => attrs.get(key) ?? ''
  switch (get('kind')) {
    case 'voice': {
      const transcript = get('transcript')
      return transcript === '' ? '[голосовое без расшифровки]' : `[голосовое] ${transcript}`
    }
    case 'photo':
      return '[фото]'
    case 'document':
      return named('файл', get('name'))
    case 'audio':
      return named('аудио', get('title') || get('name'))
    case 'video':
      return named('видео', get('name'))
    case 'video_note':
      return '[видеосообщение]'
    case 'sticker':
      return '[стикер]'
    default:
      return '[вложение]'
  }
}

/**
 * Просьба человека понятным текстом: без обёртки канала, цитат и тегов вложений.
 *
 * @param text Входящее в том виде, в каком его получает модель.
 * @returns Текст для дневника; file_id и пути к файлам в него не попадают.
 */
export function diaryText(text: string): string {
  // Теги media заменяются последними: расшифровка — слова человека, её разбирать нельзя.
  return text
    .replace(METADATA_BLOCK, ' ')
    .replace(CHANNEL_TAG, ' ')
    .replace(MEDIA_TAG, (_tag, attrs: string) => ` ${describeMedia(attrs)} `)
    .replace(/[ \t]+/g, ' ')
    .replace(/ ?\n ?/g, '\n')
    .trim()
}
