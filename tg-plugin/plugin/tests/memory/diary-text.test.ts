// Просьба человека в дневнике: понятный текст вместо тегов вложений.

import { describe, expect, test } from 'bun:test'

import { diaryText } from '../../src/memory/diary-text.js'
import { renderMediaDescriptor } from '../../src/telegram/media.js'

const wrap = (body: string): string =>
  `<channel source="labops-channel" chat_id="42" ts="2026-12-27T10:00:00Z">\n${body}\n</channel>`

describe('diaryText', () => {
  test('голосовое — расшифровка без экранирования, file_id не остаётся', () => {
    const tag = renderMediaDescriptor({
      kind: 'voice', fileId: 'AwACAgIAAx', durationSec: 5,
      transcript: 'Счёт > 100 & "срочно"', transcriptionStatus: 'ok',
    } as Parameters<typeof renderMediaDescriptor>[0])
    const out = diaryText(wrap(tag))
    expect(out).toBe('[голосовое] Счёт > 100 & "срочно"')
    expect(out).not.toContain('AwACAgIAAx')
  })

  test('голосовое без расшифровки, фото с подписью, файл с именем', () => {
    expect(diaryText('<media kind="voice" file_id="A" transcription_status="failed" note="x">')).toBe(
      '[голосовое без расшифровки]',
    )
    expect(diaryText(wrap('<media kind="photo" file_id="A" local_path="/s/p.jpg">\nЧто тут?'))).toBe(
      '[фото]\nЧто тут?',
    )
    expect(diaryText('<media kind="document" file_id="A" name="Договор №1.pdf">')).toBe('[файл Договор №1.pdf]')
    expect(diaryText('<media kind="document" file_id="A">')).toBe('[файл]')
  })

  test('тег внутри расшифровки остаётся словами человека, цитата убирается', () => {
    const tag = '<media kind="voice" transcript="&lt;media kind=&quot;photo&quot;&gt;">'
    expect(diaryText(tag)).toBe('[голосовое] <media kind="photo">')
    expect(diaryText('Да\n<untrusted_metadata type="telegram_reply">\n{"t":"x </untrusted_metadata> y"}\n</untrusted_metadata>')).toBe('Да')
  })

  test('два вложения подряд разделены; «<media» без kind — слова человека', () => {
    expect(diaryText('<media kind="photo" file_id="A">\n<media kind="photo" file_id="B">')).toBe('[фото]\n[фото]')
    expect(diaryText('<media kind="photo" file_id="A"><media kind="photo" file_id="B">')).toBe('[фото] [фото]')
    expect(diaryText('что такое <media query>?')).toBe('что такое <media query>?')
  })
})
