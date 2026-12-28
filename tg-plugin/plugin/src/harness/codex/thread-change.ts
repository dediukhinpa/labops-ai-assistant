// Смена нити Codex: кто и когда может её отложить и что должен успеть сделать.
//
// Здесь только общий интерфейс и решение «пора ли». Сводку собирает handoff.ts, саму смену
// выполняет driver.ts, а другие модули с привязкой к нити (например, цели) подключаются
// участниками и о внутренностях смены не знают.

import type { Logger } from '../../log.js'

/** Почему меняется нить. */
export type ThreadChangeReason =
  /** Обычный порог ходов или размера: можно отложить. */
  | 'budget'
  /** Двойной порог: откладывать больше нельзя. */
  | 'limit'
  /** /reset человека. */
  | 'reset'
  /** Изменились инструкции агента: можно отложить, новый текст Codex уже дописал в нить. */
  | 'identity'
  /** Старую нить продолжить нельзя: служебного хода не будет. */
  | 'lost'

/** Модуль, у которого есть своё состояние в нити. */
export interface ThreadParticipant {
  name: string
  /** Причина отложить смену; undefined — можно. Спрашивается только при budget и identity. */
  blocksChange?(reason: ThreadChangeReason): string | undefined
  /** До служебного хода со сводкой: остановить всё, что само начинает ходы. */
  beforeChange?(reason: ThreadChangeReason, oldThreadId: string): Promise<void>
  /** Дословный блок в передачу дел: модель его не пересказывает. */
  handoffSection?(): string | undefined
  /** Новая нить создана и сохранена. */
  afterChange?(reason: ThreadChangeReason, oldThreadId: string, newThreadId: string): Promise<void>
  /** Смена не состоялась, нить прежняя. */
  changeAborted?(oldThreadId: string): Promise<void>
}

/** Во сколько раз двойной порог больше обычного: дальше нить не растёт ни при каких условиях. */
export const HARD_LIMIT_FACTOR = 2
/** Сколько ходов подождать после неудачной сводки, прежде чем пробовать снова. */
export const HANDOFF_RETRY_TURNS = 5
/** После стольких неудач подряд на двойном пороге нить меняется без сводки. */
export const MAX_HANDOFF_FAILURES = 3
/** Предел дословного блока одного участника, символов. */
export const PARTICIPANT_SECTION_MAX = 4_000

export interface ThreadBudget {
  turns: number
  bytes: number
  turnsBudget: number
  bytesBudget: number
}

/**
 * Пора ли пересоздать нить (контекст раздулся). Срабатывает по числу ходов ИЛИ по размеру
 * журнала нити — что наступит раньше. Нулевой порог отключает свой сигнал; оба нуля — смена
 * выключена. Чистая функция: решение здесь, а «в простое ли драйвер» проверяет вызывающий.
 */
export function rotationDue(b: ThreadBudget): boolean {
  const byTurns = b.turnsBudget > 0 && b.turns >= b.turnsBudget
  const byBytes = b.bytesBudget > 0 && b.bytes >= b.bytesBudget
  return byTurns || byBytes
}

/** Достигнут ли двойной порог. */
export function hardLimitReached(b: ThreadBudget): boolean {
  return rotationDue({
    ...b,
    turnsBudget: b.turnsBudget * HARD_LIMIT_FACTOR,
    bytesBudget: b.bytesBudget * HARD_LIMIT_FACTOR,
  })
}

export interface ChangeConditions extends ThreadBudget {
  /** Инструкции нити устарели. */
  identityStale: boolean
  /** В очереди ждут входы. */
  queued: boolean
  /** Агент задал вопрос, и человек ещё не ответил. */
  awaitingHuman: boolean
  /** Раньше какого хода нити сводку не повторять (после неудачи). */
  retryAtTurn: number
}

/**
 * Менять ли нить сейчас, между ходами.
 *
 * @param c Состояние нити и очереди.
 * @returns Причина смены или undefined.
 */
export function changeReason(c: ChangeConditions): 'budget' | 'limit' | 'identity' | undefined {
  if (hardLimitReached(c)) return 'limit'
  if (c.queued || c.awaitingHuman || c.turns < c.retryAtTurn) return undefined
  if (rotationDue(c)) return 'budget'
  return c.identityStale ? 'identity' : undefined
}

/**
 * Участники смены нити одним списком. Ошибка участника пишется в журнал и смену не срывает.
 */
export class ThreadParticipants {
  constructor(
    private readonly list: ThreadParticipant[],
    private readonly log: Logger,
  ) {}

  add(participant: ThreadParticipant): void {
    this.list.push(participant)
  }

  /** Первая причина отложить смену: «модуль: причина». */
  blocker(reason: ThreadChangeReason): string | undefined {
    for (const p of this.list) {
      const why = this.guard(p, () => p.blocksChange?.(reason))
      if (why !== undefined) return `${p.name}: ${why}`
    }
    return undefined
  }

  sections(): string[] {
    const out: string[] = []
    for (const p of this.list) {
      const text = this.guard(p, () => p.handoffSection?.())?.trim() ?? ''
      if (text !== '') out.push(text.slice(0, PARTICIPANT_SECTION_MAX))
    }
    return out
  }

  before(reason: ThreadChangeReason, oldId: string): Promise<void> {
    return this.each(p => p.beforeChange?.(reason, oldId))
  }

  after(reason: ThreadChangeReason, oldId: string, newId: string): Promise<void> {
    return this.each(p => p.afterChange?.(reason, oldId, newId))
  }

  aborted(oldId: string): Promise<void> {
    return this.each(p => p.changeAborted?.(oldId))
  }

  private async each(fn: (p: ThreadParticipant) => Promise<void> | undefined): Promise<void> {
    for (const p of this.list) {
      try {
        await fn(p)
      } catch (err) {
        this.warn(p, err)
      }
    }
  }

  private guard<T>(p: ThreadParticipant, fn: () => T | undefined): T | undefined {
    try {
      return fn()
    } catch (err) {
      this.warn(p, err)
      return undefined
    }
  }

  private warn(p: ThreadParticipant, err: unknown): void {
    this.log.warn('codex thread change participant failed (ignored)', {
      participant: p.name,
      error: err instanceof Error ? err.message : String(err),
    })
  }
}
