// Разбор журнала: записи повторяют настоящие (Claude Code 2.1.358), без личных данных.

import { describe, expect, test } from 'bun:test'

import {
  findInterruptedTurn,
  hasMessage,
  parseChannelTag,
  parseJournal,
} from '../../src/limits/journal.js'
import {
  apiError,
  endTurn,
  jsonl,
  LIMIT_TEXT,
  queued,
  tag,
  replied, user,
} from './fixtures.js'

const turn = (records: object[], promptId?: string) =>
  findInterruptedTurn(parseJournal(jsonl(records)), LIMIT_TEXT, promptId)

describe('parseChannelTag', () => {
  test('мета и текст; не Telegram и без номера — null', () => {
    const message = parseChannelTag(tag('11', 'привет\nмир'))
    expect(message).toMatchObject({ chatId: '1001', messageId: '11', content: 'привет\nмир' })
    expect(message?.meta.source).toBe('telegram')
    expect(parseChannelTag(tag('11', 'x').replace('source="telegram"', 'source="webhook"')))
      .toBeNull()
    expect(parseChannelTag(tag('11', 'x').replace(' message_id="11"', ''))).toBeNull()
    expect(parseChannelTag('напоминание')).toBeNull()
  })
})

describe('findInterruptedTurn', () => {
  test('берёт сообщения после конца хода: user и queued_command, без субагентов', () => {
    const result = turn([
      user(tag('1', 'старое')),
      endTurn(),
      user(tag('2', 'первое'), 'p-2'),
      { ...user(tag('9', 'субагент')), isSidechain: true },
      queued(tag('3', 'второе')),
      apiError(),
    ], 'p-2')
    expect(result.messages.map((m) => m.messageId)).toEqual(['2', '3'])
    expect(result.error).toEqual({
      apiError: 'usage_limit_reached',
      status: 'rejected',
      resetsAt: 1_798_661_113_000,
      rateLimitType: 'five_hour',
    })
  })

  test('прошлая ошибка тоже граница хода', () => {
    const result = turn([user(tag('1', 'a'), 'p-1'), apiError(), user(tag('2', 'b'), 'p-2'),
      apiError()], 'p-2')
    expect(result.messages.map((m) => m.messageId)).toEqual(['2'])
  })

  test('записи об ошибке ещё нет: ошибка прошлого хода с тем же текстом не годится', () => {
    const records = [user(tag('1', 'a'), 'p-1'), apiError(), user(tag('2', 'b'), 'p-2')]
    for (const promptId of ['p-2', undefined]) {
      const result = turn(records, promptId)
      expect(result.error).toBeNull()
      expect(result.messages.map((m) => m.messageId)).toEqual(['2'])
    }
  })

  test('ответ после сообщения отмечается, неудачный и более ранний — нет', () => {
    const answered = (records: object[]) =>
      turn([...records, apiError()]).messages.map((m) => m.answered)
    expect(answered([user(tag('1', 'a')), ...replied()])).toEqual([true])
    expect(answered([user(tag('1', 'a')), ...replied('1001', true)])).toEqual([false])
    expect(answered([user(tag('1', 'a')), ...replied('999')])).toEqual([false])
    expect(answered([user(tag('1', 'a')), ...replied(), user(tag('2', 'b'))]))
      .toEqual([true, false])
  })

  test('ход без сообщения из Telegram пуст', () => {
    const result = turn([user(tag('1', 'a')), endTurn(), user('напоминание'), apiError()])
    expect(result.messages).toEqual([])
  })

  test('недописанная строка пропускается; hasMessage видит сообщение', () => {
    const records = parseJournal(`${jsonl([
      { ...user(tag('5', 'a')), timestamp: '2026-12-30T20:00:00.000Z' }])}{"type":"us`)
    const at = Date.parse('2026-12-30T20:00:00.000Z')
    expect(records.length).toBe(1)
    expect(hasMessage(records, '1001', '5', at)).toBe(true)
    expect(hasMessage(records, '1001', '5', at + 1)).toBe(false)
    expect(hasMessage(records, '1001', '6', at)).toBe(false)
  })
})
