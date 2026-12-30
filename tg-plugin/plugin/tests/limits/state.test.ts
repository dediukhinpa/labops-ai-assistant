// limit-state.json: права, атомарность, уборка пустого, испорченный файл.

import { afterEach, beforeEach, describe, expect, test } from 'bun:test'
import { existsSync, mkdtempSync, readdirSync, rmSync, statSync, writeFileSync } from 'fs'
import { tmpdir } from 'os'
import { join } from 'path'

import {
  deadlineOf,
  loadState,
  saveState,
  statePath,
  UNKNOWN_RESET_MS,
  type LimitState,
} from '../../src/limits/state.js'

let root: string
beforeEach(() => { root = mkdtempSync(join(tmpdir(), 'limit-state-')) })
afterEach(() => { rmSync(root, { recursive: true, force: true }) })

const STATE: LimitState = {
  version: 1, resetsAt: 2000, limitedAt: 1000, kind: 'five_hour', notified: ['1'], entries: [],
}

describe('limit-state.json', () => {
  test('пишется с правами 0600 без временных файлов и читается обратно', () => {
    saveState(root, STATE, 1500)
    expect(statSync(statePath(root)).mode & 0o777).toBe(0o600)
    expect(readdirSync(root)).toEqual(['limit-state.json'])
    expect(loadState(root)).toEqual(STATE)
  })

  test('пустое и прошедшее состояние удаляется', () => {
    saveState(root, STATE, 1500)
    saveState(root, STATE, 2000)
    expect(existsSync(statePath(root))).toBe(false)
  })

  test('испорченный файл — как отсутствующий', () => {
    writeFileSync(statePath(root), '{"version":2}')
    expect(loadState(root)).toBeNull()
  })

  test('без времени сброса срок — 5 часов от ошибки', () => {
    expect(deadlineOf({ ...STATE, resetsAt: null })).toBe(1000 + UNKNOWN_RESET_MS)
  })
})
