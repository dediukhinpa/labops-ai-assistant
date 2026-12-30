// Вид лимита, время сброса и текст клиенту.

import { describe, expect, test } from 'bun:test'

import {
  formatResetTime,
  isLimitText,
  limitKind,
  limitNotice,
  parseResetTime,
  resolveTimeZone,
  resumeContext,
} from '../../src/limits/message.js'

const NOW = Date.UTC(2026, 11, 30, 20, 3)

describe('вид лимита', () => {
  test('пятичасовой, недельный, модели, неизвестный', () => {
    expect(limitKind('five_hour', '')).toBe('five_hour')
    expect(limitKind('seven_day', '')).toBe('weekly')
    expect(limitKind('seven_day_opus', '')).toBe('model')
    expect(limitKind(undefined, "You've hit your weekly limit")).toBe('weekly')
    expect(limitKind(undefined, "You've hit your Opus limit · resets 8pm")).toBe('model')
    expect(limitKind(undefined, "You've hit your limit")).toBe('unknown')
  })

  test('краткий 429 не похож на лимит подписки', () => {
    expect(isLimitText("You've hit your 5-hour limit · resets 8:05pm (UTC)")).toBe(true)
    expect(isLimitText('API Error: 429 rate_limit_error')).toBe(false)
  })
})

describe('время сброса из текста', () => {
  test('без даты, с датой, в другом поясе, на следующий день', () => {
    expect(parseResetTime('resets 8:05pm (UTC)', NOW)).toBe(Date.UTC(2026, 11, 30, 20, 5))
    expect(parseResetTime('resets Jan 2, 2027, 8:20pm (UTC)', NOW))
      .toBe(Date.UTC(2027, 0, 2, 20, 20))
    expect(parseResetTime('resets Jan 2, 8pm (UTC)', NOW)).toBe(Date.UTC(2027, 0, 2, 20))
    expect(parseResetTime('resets 11:30pm (Europe/Moscow)', NOW))
      .toBe(Date.UTC(2026, 11, 30, 20, 30))
    expect(parseResetTime('resets 1am (UTC)', NOW)).toBe(Date.UTC(2026, 11, 31, 1))
    expect(parseResetTime('resets 12am (UTC)', NOW)).toBe(Date.UTC(2026, 11, 31, 0))
  })

  test('нет времени или пояс неизвестен — null', () => {
    expect(parseResetTime('limit reached', NOW)).toBeNull()
    expect(parseResetTime('resets 8pm (Mars/Base)', NOW)).toBeNull()
  })
})

describe('вид времени и пояс', () => {
  const at = Date.UTC(2026, 11, 30, 21, 10)

  test('тот же день без даты, другой день с датой', () => {
    expect(formatResetTime(at, NOW, 'UTC')).toBe('в 21:10 (UTC)')
    expect(formatResetTime(Date.UTC(2027, 0, 2, 20, 20), NOW, 'UTC'))
      .toBe('2 января в 20:20 (UTC)')
    expect(formatResetTime(at, NOW, 'Europe/Moscow')).toBe('31 декабря в 00:10 (GMT+3)')
  })

  test('неверный или пустой пояс — пояс сервера, без исключения', () => {
    const server = resolveTimeZone(undefined)
    expect(resolveTimeZone('Europe/Moscow')).toBe('Europe/Moscow')
    expect(resolveTimeZone('Nowhere/City')).toBe(server)
    expect(resolveTimeZone('  ')).toBe(server)
  })
})

describe('тексты', () => {
  test('клиенту: вид лимита, время, ответ придёт сам', () => {
    expect(limitNotice('five_hour', Date.UTC(2026, 11, 30, 21, 10), NOW, 'UTC')).toBe(
      'Закончился пятичасовой лимит подписки Claude. Он обновится в 21:10 (UTC). ' +
      'После этого я продолжу сам, присылать сообщение снова не нужно.')
    expect(limitNotice('weekly', null, NOW, 'UTC')).toContain('недельный')
    expect(limitNotice('weekly', null, NOW, 'UTC')).toContain('пока неизвестно')
    expect(limitNotice('model', null, NOW, 'UTC')).toContain('на эту модель')
  })

  test('модели: список message_id и ответить один раз', () => {
    const text = resumeContext([
      { chatId: '1', messageId: '7', answered: false },
      { chatId: '1', messageId: '8', answered: false },
    ])
    expect(text).toContain('message_id=7')
    expect(text).toContain('message_id=8')
    expect(text).toContain('ровно один раз')
  })
})
