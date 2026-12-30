// Состояние лимита на диске (limit-state.json): переживает перезапуск плагина. Наличие
// файла читает limit-hook.sh, поэтому пустое состояние удаляется.

import { chmodSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { z } from 'zod'

const STATE_FILE = 'limit-state.json'
const STATE_MODE = 0o600
/** Срок ожидания, когда время сброса неизвестно. */
export const UNKNOWN_RESET_MS = 5 * 60 * 60 * 1000

const EntrySchema = z.object({
  chatId: z.string(),
  messageId: z.string(),
  sessionId: z.string(),
  content: z.string(),
  meta: z.record(z.string()),
  /** Человеку уже отвечали до сбоя (например, «делаю»): доводим до конца, а не отвечаем снова. */
  answered: z.boolean(),
  /** Сессия продолжает ход сама. */
  resuming: z.boolean(),
  /** Выдано сессии заново. */
  redelivered: z.boolean(),
  /** Когда выдано заново, мс. */
  redeliveredAt: z.number(),
  /** В текущей попытке ответ уже ушёл. */
  replied: z.boolean(),
  /** Сколько раз пробовали ответить после лимита: от этого зависит пауза. */
  attempts: z.number(),
  /** Раньше этого времени, мс, заново не выдавать. */
  notBefore: z.number(),
  /** Ход кончился без ответа: после notBefore выдать заново, хотя запись числится в работе. */
  stoppedSilent: z.boolean(),
})
export type LimitEntry = z.infer<typeof EntrySchema>

const StateSchema = z.object({
  version: z.literal(1),
  resetsAt: z.number().nullable(),
  /** Первая ошибка этого лимита, мс: отсчёт, когда время сброса неизвестно. */
  limitedAt: z.number(),
  kind: z.enum(['five_hour', 'weekly', 'model', 'unknown']),
  notified: z.array(z.string()),
  entries: z.array(EntrySchema),
})
export type LimitState = z.infer<typeof StateSchema>

/** Когда лимит считается прошедшим. */
export function deadlineOf(state: LimitState): number {
  return state.resetsAt ?? state.limitedAt + UNKNOWN_RESET_MS
}

export function statePath(root: string): string {
  return join(root, STATE_FILE)
}

/** `null` — файла нет или он испорчен. */
export function loadState(root: string): LimitState | null {
  try {
    const parsed = StateSchema.safeParse(JSON.parse(readFileSync(statePath(root), 'utf8')))
    return parsed.success ? parsed.data : null
  } catch {
    return null
  }
}

/** Атомарно пишет состояние; пустое и прошедшее — удаляет. Бросает при ошибке записи. */
export function saveState(root: string, state: LimitState, now: number): void {
  const path = statePath(root)
  if (state.entries.length === 0 && now >= deadlineOf(state)) {
    rmSync(path, { force: true })
    return
  }
  const tmp = `${path}.tmp`
  writeFileSync(tmp, JSON.stringify(state), { mode: STATE_MODE })
  chmodSync(tmp, STATE_MODE)
  renameSync(tmp, path)
}
