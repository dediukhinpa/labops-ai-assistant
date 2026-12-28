// Цели Codex (/goal): драйвер нити спрашивает здесь, что делать с целью, а сам только начинает,
// принимает и закрывает ходы.
//
// Пока цель активна, app-server начинает ходы сам, через миллисекунды после конца предыдущего.
// Поэтому намерение хранится отдельно от статуса сервера:
//  - want = 'run' — цель должна выполняться. На время чужой работы (сообщение человека, задача с
//    доски, повтор упавшего хода, перезапуск, смена нити) драйвер её придерживает: на сервере она
//    paused, а когда очередь пуста, release() возвращает active;
//  - want = 'stop' — ждём человека (/stop, бюджет, лимит, вопрос) или цель закончена.
//
// Всё, что нужно после перезапуска, лежит в codex-goal.json рядом с состоянием нити.

import { mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from 'fs'
import { dirname } from 'path'

import type { Logger } from '../../log.js'
import { summarizeActions, type TurnTrace } from './turn-retry.js'

/** Предел длины текста цели в app-server 0.171.0, символов. */
export const GOAL_OBJECTIVE_MAX_CHARS = 4_000
/**
 * Бюджет цели по умолчанию: токены входа без кэша плюс выхода, как считает app-server. Это
 * 20–35 обычных ходов и доли процента недельного лимита: лимит ChatGPT общий на весь рой, и
 * забытая цель не должна его съесть.
 */
export const GOAL_BUDGET_DEFAULT_TOKENS = 500_000
/** Переменная окружения: бюджет цели в токенах. */
export const GOAL_BUDGET_ENV = 'LABOPS_CODEX_GOAL_BUDGET'
/** Ход, начатый сервером не позже этого после остановки цели человеком, тоже прерывается. */
export const GOAL_STOP_RACE_MS = 2_000
/** Сколько символов цели показывать в сообщениях и дневнике. */
const OBJECTIVE_PREVIEW_CHARS = 200
/** Предел блока о цели для сводки при смене нити, байт (../CONTRACT: до 4000). */
const HANDOFF_SECTION_MAX_BYTES = 4_000
const TOKENS_IN_THOUSAND = 1_000
const TOKENS_IN_MILLION = 1_000_000
const SECONDS_IN_MINUTE = 60
const MINUTES_IN_HOUR = 60

const HOW_TO_RESUME = 'Продолжить: /goal resume. Снять цель: /goal clear.'

export type GoalStatus =
  | 'active'
  | 'paused'
  | 'blocked'
  | 'usageLimited'
  | 'budgetLimited'
  | 'complete'

const GOAL_STATUSES: ReadonlySet<string> = new Set([
  'active',
  'paused',
  'blocked',
  'usageLimited',
  'budgetLimited',
  'complete',
])

/** Почему меняется нить (../CONTRACT-BC: ThreadChangeReason). */
export type GoalThreadChangeReason = 'budget' | 'limit' | 'reset' | 'identity' | 'lost'

/** Цель и намерение драйвера; пишется в codex-goal.json. */
interface GoalRecord {
  /** Нить, в которой цель стоит на сервере. */
  threadId: string
  /** Чат, где цель поставлена: туда идут итог и вопросы. */
  chatId: string
  objective: string
  status: GoalStatus
  want: 'run' | 'stop'
  tokenBudget: number
  /** Расход по счёту сервера в текущей нити. */
  tokensUsed: number
  /** Расход, которого сервер не видит: остаток хода после того, как драйвер придержал цель. */
  uncounted: number
  /** Расход в прежних нитях. */
  spentBefore: number
  timeUsedSeconds: number
  timeBefore: number
  /** Цель ждёт ответа человека: его следующее сообщение в этом чате продолжит работу. */
  awaitingAnswer: boolean
  /** Действия хода цели с неизвестным исходом: если процесс умрёт, цель сама не продолжится. */
  open: string[]
}

interface GoalFile {
  goal?: GoalRecord
  /** Цель закончилась или встала, а человеку об этом ещё не сказано. */
  outcome?: GoalStatus
  /** Чат последнего сообщения человека: туда идёт ход, начатый сервером не ради цели. */
  lastChatId?: string
}

/** Чем закончился ход: по этому решается, что сказать человеку. */
export interface GoalTurnEnd {
  /** Ход начал сервер ради цели. */
  goalTurn: boolean
  /** В ходе есть вход человека или задачи: его итог нужен отправителю. */
  hasInput: boolean
  status: string
  finalText: string
  /** Этот же текст агент уже отправил инструментом канала. */
  alreadySent: boolean
}

export interface GoalDeps {
  stateFile: string
  /** Бюджет цели по умолчанию, токены. */
  budgetTokens: number
  request: (method: string, params: Record<string, unknown>) => Promise<unknown>
  /** Текущая нить драйвера; пусто — ещё не известна. */
  threadId: () => string
  deliver: (chatId: string, text: string) => Promise<unknown>
  log: Logger
  now: () => number
}

function record(value: unknown): Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {}
}

function num(value: unknown): number {
  return typeof value === 'number' && Number.isFinite(value) ? value : 0
}

function errorText(err: unknown): string {
  return err instanceof Error ? err.message : String(err)
}

function chars(text: string): number {
  return [...text].length
}

function preview(text: string): string {
  const flat = text.replace(/\s+/g, ' ').trim()
  const all = [...flat]
  if (all.length <= OBJECTIVE_PREVIEW_CHARS) return flat
  return `${all.slice(0, OBJECTIVE_PREVIEW_CHARS).join('')}…`
}

/**
 * Сообщение о сбое хода цели, у которого не было своего входа: повторять просьбу человеку не
 * нужно, продолжение — командой (строку о ней добавляет onTurnGivenUp).
 *
 * @param error Ошибка хода; undefined — исход действия неизвестен, повторять нельзя.
 */
export function goalFailureNotice(
  error: string | undefined,
  attempts: number,
  trace: TurnTrace,
): string {
  const done = trace.done.length > 0 ? `\nДо сбоя выполнено: ${summarizeActions(trace.done)}.` : ''
  if (error === undefined) {
    return (
      '⚠️ Работа над целью прервалась из-за сбоя, и я не знаю, завершилось ли последнее ' +
      `действие: ${summarizeActions(trace.open)}. ` +
      `Проверьте результат, прежде чем продолжать.${done}`
    )
  }
  // Текст ошибки английский и технический: он есть в журнале, человеку не помогает.
  return `⚠️ Работа над целью прервалась из-за сбоя, попыток: ${attempts}.${done}`
}

/** Число токенов коротко: «850», «312 тыс.», «1,2 млн». */
export function formatTokens(tokens: number): string {
  if (tokens < TOKENS_IN_THOUSAND) return String(tokens)
  if (tokens < TOKENS_IN_MILLION) return `${Math.round(tokens / TOKENS_IN_THOUSAND)} тыс.`
  return `${(tokens / TOKENS_IN_MILLION).toFixed(1).replace('.', ',')} млн`
}

function formatDuration(seconds: number): string {
  const minutes = Math.round(seconds / SECONDS_IN_MINUTE)
  if (minutes < 1) return 'меньше минуты'
  if (minutes < MINUTES_IN_HOUR) return `${minutes} мин`
  return `${Math.floor(minutes / MINUTES_IN_HOUR)} ч ${minutes % MINUTES_IN_HOUR} мин`
}

/** Бюджет цели из окружения; пусто, ноль или мусор — умолчание (предел обязателен). */
export function goalBudgetFromEnv(env: NodeJS.ProcessEnv): number {
  const raw = env[GOAL_BUDGET_ENV]?.trim() ?? ''
  const value = /^\d+$/.test(raw) ? Number.parseInt(raw, 10) : 0
  return value > 0 && Number.isSafeInteger(value) ? value : GOAL_BUDGET_DEFAULT_TOKENS
}

/**
 * Цель одной нити: команды человека, придержка на время чужой работы, итоги.
 */
export class GoalController {
  readonly name = 'goal'
  private goal: GoalRecord | undefined
  private lastChat = ''
  /** Идёт смена нити: цель не возобновлять и нить менять не мешать. */
  private frozen = false
  /** Запросы, меняющие цель, — строго по одному. */
  private tail: Promise<void> = Promise.resolve()
  private changes = 0
  /** Когда человек остановил цель (мс эпохи). */
  private stoppedAt = 0
  /** Цель закончилась или встала, человеку об этом ещё не сказано. */
  private outcome: GoalStatus | undefined
  /** Сервер не принял паузу, которую просил человек. */
  private pauseLost = false
  /** Уведомления о снятии цели, которые вызвали мы сами: новую цель они не касаются. */
  private ownClears = 0
  /** Временные сбои ходов цели подряд. */
  private failures = 0

  constructor(private readonly deps: GoalDeps) {
    this.load()
  }

  // ── состояние для драйвера ────────────────────────────────────────

  /** Цель должна выполняться (идёт или придержана драйвером). */
  get running(): boolean {
    return this.goal?.want === 'run'
  }

  /** /stop касается цели: она в работе, ждёт ответа или прошлая пауза не дошла до сервера. */
  get stoppable(): boolean {
    return this.running || this.serverActive || this.pauseLost || this.goal?.awaitingAnswer === true
  }

  /** Сервер сам начнёт следующий ход. */
  get serverActive(): boolean {
    return this.goal?.status === 'active' && this.goal.threadId === this.deps.threadId()
  }

  /** Запрос на смену статуса в пути: ходы не начинать, пока он не закончится. */
  get changing(): boolean {
    return this.changes > 0
  }

  /** Дождаться запросов, которые уже в пути. */
  settled(): Promise<void> {
    return this.tail
  }

  /** Очередь пуста — пора вернуть цель в работу. */
  get releasable(): boolean {
    const g = this.goal
    return (
      g !== undefined &&
      g.want === 'run' &&
      !this.frozen &&
      g.threadId === this.deps.threadId() &&
      (g.status === 'paused' || g.status === 'blocked')
    )
  }

  /** Сколько раз подряд ход цели упал на временном сбое. */
  get transientFailures(): number {
    return this.failures
  }

  /** Чат для хода, который начал сервер. */
  chatForServerTurn(): string {
    return this.serverActive ? (this.goal?.chatId ?? '') : this.lastChat
  }

  /** Человек только что остановил цель, а сервер успел начать ещё один ход. */
  justStopped(): boolean {
    if (this.pauseLost && this.goal?.want === 'stop') return true
    return this.stoppedAt > 0 && this.deps.now() - this.stoppedAt < GOAL_STOP_RACE_MS
  }

  /** Что записать в дневник как запрос хода, который начал сервер. */
  diaryPrompt(goalTurn: boolean): string {
    if (!goalTurn || this.goal === undefined) return '[ход без сообщения]'
    return `[цель] ${preview(this.goal.objective)}`
  }

  // ── уведомления сервера ───────────────────────────────────────────

  /**
   * Учесть уведомление о цели или расходе.
   *
   * @param turnChat Чат идущего хода: цель от модели принадлежит ему.
   * @param goalTurn Идущий ход начал сервер ради цели.
   */
  onNotification(
    method: string,
    params: Record<string, unknown>,
    turnChat: string,
    goalTurn: boolean,
  ): void {
    if (method === 'thread/goal/updated') {
      this.onUpdated(record(params.goal), typeof params.turnId === 'string', turnChat)
      return
    }
    if (method === 'thread/goal/cleared') {
      if (this.ownClears > 0) this.ownClears -= 1
      else if (this.goal?.threadId === this.deps.threadId()) this.drop()
      return
    }
    // Придержанная цель: сервер остаток её хода не считает, а лимит он тратит.
    const g = this.goal
    if (method !== 'thread/tokenUsage/updated' || g === undefined || !goalTurn) return
    if (g.status !== 'paused' || g.threadId !== this.deps.threadId()) return
    const last = record(record(params.tokenUsage).last)
    const freshInput = Math.max(0, num(last.inputTokens) - num(last.cachedInputTokens))
    g.uncounted += freshInput + num(last.outputTokens)
    this.save()
  }

  private onUpdated(server: Record<string, unknown>, fromTurn: boolean, turnChat: string): void {
    const status = server.status
    if (typeof status !== 'string' || !GOAL_STATUSES.has(status)) return
    const threadId = String(server.threadId ?? this.deps.threadId())
    const known = this.goal
    const replaced =
      known !== undefined &&
      known.threadId === threadId &&
      known.status === 'complete' &&
      status === 'active'
    if (known === undefined || replaced) {
      if (fromTurn && status === 'active') this.adoptModelGoal(server, threadId, turnChat)
      return
    }
    if (known.threadId !== threadId) return
    known.tokensUsed = num(server.tokensUsed)
    known.timeUsedSeconds = num(server.timeUsedSeconds)
    const next = status as GoalStatus
    // Паузу изнутри хода ставит только модель по просьбе человека: это не наша придержка.
    if (fromTurn && next === 'paused') known.want = 'stop'
    if (next !== known.status) {
      known.status = next
      if (next === 'complete' || next === 'budgetLimited' || next === 'usageLimited') {
        known.want = 'stop'
        this.setOutcome(next)
      } else if (next === 'blocked') {
        // Сервер ставит blocked и на упавший ход; что это было, решит конец хода.
        this.setOutcome(next)
      }
    }
    this.save()
  }

  /** Модель сама поставила цель (create_goal): без бюджета её оставлять нельзя. */
  private adoptModelGoal(
    server: Record<string, unknown>,
    threadId: string,
    turnChat: string,
  ): void {
    const chatId = turnChat !== '' ? turnChat : this.lastChat
    const own = num(server.tokenBudget)
    const budget = own > 0 ? Math.min(own, this.deps.budgetTokens) : this.deps.budgetTokens
    this.goal = this.newRecord(threadId, chatId, String(server.objective ?? ''), budget)
    this.goal.status = 'active'
    this.setOutcome(undefined)
    this.failures = 0
    this.save()
    this.deps.log.info('codex goal created by the model', { thread_id: threadId, budget })
    if (own !== budget) {
      void this.change(async () => {
        try {
          await this.set({ tokenBudget: budget, origin: 'automatic' })
        } catch (err) {
          // Без предела цель работать не должна.
          this.deps.log.error('codex goal budget not set — pausing', { error: errorText(err) })
          await this.pauseNow('automatic')
          if (this.goal !== undefined) this.goal.want = 'stop'
          this.save()
        }
      })
    }
    void this.say(
      chatId,
      '🎯 Агент поставил себе цель и будет работать над ней без напоминаний: ' +
        `«${preview(this.goal.objective)}»\n` +
        `Бюджет: ${formatTokens(budget)} токенов. Состояние: /goal, пауза: /stop.`,
    )
  }

  // ── придержка и возобновление ─────────────────────────────────────

  /** Перед чужим ходом: пауза на сервере, намерение прежнее. */
  hold(): Promise<void> {
    if (!this.serverActive) return this.settled()
    return this.change(async () => void (await this.pauseNow('automatic')))
  }

  /** Очередь пуста: вернуть цель в работу. Бюджет уменьшается на то, чего сервер не видел. */
  release(): Promise<void> {
    return this.change(async () => {
      const g = this.goal
      if (g === undefined || !this.releasable) return
      const budget = g.tokenBudget - g.uncounted
      if (budget <= g.tokensUsed) {
        g.want = 'stop'
        g.status = 'budgetLimited'
        this.save()
        await this.say(g.chatId, this.budgetText(g, ''))
        return
      }
      try {
        await this.set({ status: 'active', tokenBudget: budget, origin: 'automatic' })
      } catch (err) {
        this.deps.log.error('codex goal resume failed', { error: errorText(err) })
        g.want = 'stop'
        this.save()
        await this.say(g.chatId, `⚠️ Не удалось продолжить работу над целью. ${HOW_TO_RESUME}`)
      }
    })
  }

  /** Сообщение человека: запомнить чат; если цель ждала ответа — после его хода продолжить. */
  onHumanInput(chatId: string): void {
    const g = this.goal
    const resumes = g !== undefined && g.awaitingAnswer && g.chatId === chatId
    if (resumes) {
      g.awaitingAnswer = false
      g.want = 'run'
      this.failures = 0
    }
    if (!resumes && this.lastChat === chatId) return
    this.lastChat = chatId
    this.save()
  }

  /**
   * /stop: пауза раньше прерывания хода, иначе сервер начнёт следующий.
   *
   * @returns Что сказать человеку; undefined — цели в работе не было.
   */
  async stopByHuman(): Promise<string | undefined> {
    const g = this.goal
    if (g === undefined || !this.stoppable) return undefined
    g.want = 'stop'
    // После /stop обычное сообщение — просто разговор, а не ответ на вопрос цели.
    g.awaitingAnswer = false
    this.stoppedAt = this.deps.now()
    this.save()
    const paused = await this.change(() => this.pauseNow('user'))
    this.stoppedAt = this.deps.now()
    this.pauseLost = !paused
    if (!paused) return '⚠️ Не удалось поставить цель на паузу. Пришлите /stop ещё раз.'
    return `⏸ Цель на паузе: «${preview(g.objective)}»\n${HOW_TO_RESUME}`
  }

  // ── итоги ходов ───────────────────────────────────────────────────

  /**
   * Ход закончился без ошибки или прерван: что отправить человеку.
   *
   * @returns Текст; пусто — ничего (промежуточный ход цели, ответ уже отправлен).
   */
  turnFinished(end: GoalTurnEnd): string {
    const own = end.alreadySent ? '' : end.finalText.trim()
    const g = this.goal
    const outcome = this.outcome
    this.setOutcome(undefined)
    this.clearOpen()
    if (end.goalTurn) this.failures = 0
    if (end.status === 'interrupted') {
      if (g !== undefined && outcome === 'budgetLimited') return this.budgetText(g, '')
      if (g !== undefined && outcome === 'complete') return `✅ Цель выполнена. ${this.spentText(g)}`
      // Ход цели прервал не человек (сторож зависания): сервер сам её уже не продолжит.
      if (end.goalTurn && g !== undefined && g.want === 'run') {
        this.stopGoal(g)
        return `⏸ Цель на паузе. ${HOW_TO_RESUME}`
      }
      return ''
    }
    if (g !== undefined && outcome !== undefined) {
      switch (outcome) {
        case 'complete':
          return this.withText(`✅ Цель выполнена. ${this.spentText(g)}`, own)
        case 'budgetLimited':
          return this.budgetText(g, own)
        case 'blocked':
          g.want = 'stop'
          g.awaitingAnswer = true
          this.save()
          return this.withText(
            '❓ Без вас дальше не получается, цель ждёт.',
            own,
            'Ответьте обычным сообщением, и я продолжу. Снять цель: /goal clear.',
          )
        default:
          break
      }
    }
    const quiet = end.goalTurn && !end.hasInput && g !== undefined && g.want === 'run'
    return quiet ? '' : own
  }

  /**
   * Ход остановил лимит подписки: цель встаёт на паузу и сама не возобновится.
   *
   * @returns Строка к сообщению о лимите; пусто — цели в работе не было.
   */
  onUsageLimit(): string {
    const g = this.goal
    const affected = g !== undefined && (g.want === 'run' || this.outcome === 'usageLimited')
    this.setOutcome(undefined)
    this.clearOpen()
    if (!affected) return ''
    this.stopGoal(g)
    const how = 'Когда лимит вернётся: /goal resume.'
    return `⏸ Цель на паузе, сама не возобновится. ${how} ${this.spentText(g)}`
  }

  /** Ход цели упал на временном сбое, драйвер повторит его после паузы. */
  onTransientFailure(goalTurn: boolean): void {
    if (goalTurn) this.failures += 1
    // Конец бюджета или цели сбой не отменяет: о нём скажет повторённый ход.
    if (this.outcome !== 'budgetLimited' && this.outcome !== 'complete') this.setOutcome(undefined)
    this.clearOpen()
  }

  /**
   * Ход упал окончательно или исход его действия неизвестен.
   *
   * @returns Строка к сообщению об ошибке; пусто — цель ни при чём.
   */
  onTurnGivenUp(goalTurn: boolean): string {
    const g = this.goal
    const outcome = this.outcome
    // blocked поставил сервер из-за этого же сбоя, хотя ход мог начать и человек.
    const affected = g !== undefined && (goalTurn || outcome === 'blocked')
    this.setOutcome(undefined)
    this.clearOpen()
    // Бюджет кончился в этом же ходе: человек должен узнать и об этом.
    if (g !== undefined && outcome === 'budgetLimited') return this.budgetText(g, '')
    if (g !== undefined && outcome === 'complete') return `✅ Цель выполнена. ${this.spentText(g)}`
    if (!affected || g.want !== 'run') return ''
    this.failures = 0
    this.stopGoal(g)
    return `⏸ Цель на паузе. ${HOW_TO_RESUME}`
  }

  /** Записать незавершённые действия хода цели: процесс может умереть посреди них. */
  recordOpen(open: readonly string[]): void {
    const g = this.goal
    if (g === undefined || (g.open.length === 0 && open.length === 0)) return
    g.open = [...open]
    this.save()
  }

  // ── команда /goal ─────────────────────────────────────────────────

  /**
   * Выполнить команду человека.
   *
   * @param chatId Чат команды.
   * @param args Текст после /goal.
   * @param limited Действует лимит подписки: начинать работу бессмысленно.
   * @returns Ответ человеку.
   */
  async command(chatId: string, args: string, limited: boolean): Promise<string> {
    const text = args.trim()
    const word = text.toLowerCase()
    try {
      if (word === '') return await this.statusText()
      if (word === 'pause') return await this.pauseCommand()
      if (word === 'clear') return await this.clearCommand()
      // Нить меняется: работа началась бы в старой, и её ходы остались бы без присмотра.
      if (this.frozen) {
        return 'Сейчас начинается новый разговор. Повторите команду через пару минут.'
      }
      if (limited) return 'Сейчас исчерпан лимит подписки. Повторите команду, когда он вернётся.'
      if (word === 'resume') return await this.resumeCommand(chatId)
      return await this.setCommand(chatId, text)
    } catch (err) {
      const error = errorText(err)
      this.deps.log.warn('codex goal command failed', { error })
      if (/goals feature is disabled/i.test(error)) {
        return 'Цели у этого агента выключены.'
      }
      return '⚠️ Не удалось выполнить команду /goal. Попробуйте ещё раз через минуту.'
    }
  }

  private async setCommand(chatId: string, objective: string): Promise<string> {
    const length = chars(objective)
    if (length > GOAL_OBJECTIVE_MAX_CHARS) {
      return (
        `Цель слишком длинная: ${length} символов, можно до ${GOAL_OBJECTIVE_MAX_CHARS}. ` +
        'Сократите текст или пришлите подробности отдельным сообщением, а в цели оставьте суть.'
      )
    }
    const old = this.goal
    if (old !== undefined && old.status !== 'complete') {
      return (
        `Уже есть незавершённая цель: «${preview(old.objective)}»\n` +
        'Сначала снимите её: /goal clear. Либо продолжите: /goal resume.'
      )
    }
    const budget = this.deps.budgetTokens
    await this.change(async () => {
      const threadId = this.deps.threadId()
      // Выполненная цель на сервере осталась бы с прежним расходом.
      if (old !== undefined) await this.clearOnServer('automatic')
      this.goal = this.newRecord(threadId, chatId, objective, budget)
      this.setOutcome(undefined)
      this.failures = 0
      this.stoppedAt = 0
      try {
        await this.set({ objective, status: 'active', tokenBudget: budget, origin: 'user' })
      } catch (err) {
        this.drop()
        throw err
      }
    })
    return (
      `🎯 Цель принята: «${preview(objective)}»\n` +
      `Работаю, пока не выполню. Бюджет: ${formatTokens(budget)} токенов. Промежуточные шаги не ` +
      'присылаю, напишу итог или вопрос.\n' +
      'Состояние: /goal, пауза: /stop или /goal pause, снять: /goal clear.'
    )
  }

  private async statusText(): Promise<string> {
    await this.settled()
    const g = this.goal
    if (g === undefined) return 'Цели нет. Поставить: /goal и текст цели.'
    const left = Math.max(0, g.tokenBudget - this.spentHere(g))
    return [
      `🎯 «${preview(g.objective)}»`,
      `Состояние: ${this.stateLabel(g)}.`,
      `${this.spentText(g)} Осталось в бюджете: ${formatTokens(left)}.`,
      g.status === 'complete'
        ? 'Новая цель: /goal и текст.'
        : g.want === 'run'
          ? 'Пауза: /goal pause. Снять: /goal clear.'
          : HOW_TO_RESUME,
    ].join('\n')
  }

  private stateLabel(g: GoalRecord): string {
    if (g.want === 'run') {
      return g.status === 'active' ? 'в работе' : 'в работе, сейчас ждёт своей очереди'
    }
    if (g.awaitingAnswer) return 'ждёт вашего ответа'
    if (g.status === 'complete') return 'выполнена'
    // После переноса в новую нить сервер знает только паузу, а бюджет уже кончился.
    if (this.spentHere(g) >= g.tokenBudget) return 'на паузе, бюджет исчерпан'
    switch (g.status) {
      case 'budgetLimited':
        return 'на паузе, бюджет исчерпан'
      case 'usageLimited':
        return 'на паузе, исчерпан лимит подписки'
      default:
        return 'на паузе'
    }
  }

  private async pauseCommand(): Promise<string> {
    const g = this.goal
    if (g === undefined || g.status === 'complete') return 'Активной цели нет.'
    if (!this.stoppable) return `Цель уже на паузе. ${HOW_TO_RESUME}`
    g.want = 'stop'
    g.awaitingAnswer = false
    this.save()
    this.pauseLost = !(await this.change(() => this.pauseNow('user')))
    if (this.pauseLost) {
      return '⚠️ Не удалось поставить цель на паузу. Пришлите /stop.'
    }
    return `⏸ Цель на паузе. Начатый шаг закончится, новых не будет.\n${HOW_TO_RESUME}`
  }

  private async clearCommand(): Promise<string> {
    if (this.goal === undefined) return 'Цели нет.'
    await this.change(async () => {
      await this.clearOnServer('user')
      this.stoppedAt = this.deps.now()
      this.drop()
    })
    return 'Цель снята.'
  }

  private async resumeCommand(chatId: string): Promise<string> {
    const g = this.goal
    if (g === undefined || g.status === 'complete') {
      return 'Продолжать нечего: незавершённой цели нет.'
    }
    if (g.want === 'run') return 'Цель уже в работе. Состояние: /goal.'
    const spent = this.spentHere(g)
    // Бюджет исчерпан — человек явно разрешает ещё одну порцию.
    if (spent >= g.tokenBudget) g.tokenBudget = spent + this.deps.budgetTokens
    g.chatId = chatId
    g.awaitingAnswer = false
    g.open = []
    g.want = 'run'
    this.pauseLost = false
    this.failures = 0
    this.stoppedAt = 0
    this.setOutcome(undefined)
    try {
      await this.change(() =>
        this.set({ status: 'active', tokenBudget: g.tokenBudget - g.uncounted, origin: 'user' }),
      )
    } catch (err) {
      g.want = 'stop'
      this.save()
      throw err
    }
    const left = formatTokens(g.tokenBudget - spent)
    return (
      `▶️ Продолжаю работу над целью: «${preview(g.objective)}»\n` +
      `Осталось в бюджете: ${left} токенов.`
    )
  }

  // ── перезапуск и смена нити ───────────────────────────────────────

  /**
   * До thread/resume: придержать цель на сервере. Иначе он начнёт ход раньше, чем проверен
   * обязательный хук и разобрана очередь.
   *
   * @returns Сообщение человеку, если цель сама продолжаться не должна.
   */
  async beforeResume(threadId: string): Promise<{ chatId: string; text: string } | undefined> {
    let server: Record<string, unknown>
    try {
      server = record(record(await this.deps.request('thread/goal/get', { threadId })).goal)
      if (server.status === 'active') {
        const params = { threadId, status: 'paused', origin: 'automatic' }
        await this.deps.request('thread/goal/set', params)
      }
    } catch (err) {
      // Цели выключены или app-server их не знает: сам он ход не начнёт.
      this.deps.log.info('codex goal state unavailable before resume', { error: errorText(err) })
      // Нити может уже не быть, но прерванное действие и незаданный вопрос записаны у нас.
      return this.goal === undefined ? undefined : this.restartNotice(this.goal)
    }
    const g = this.goal
    if (typeof server.status !== 'string') {
      if (g !== undefined && g.threadId === threadId) this.drop()
      return undefined
    }
    if (g === undefined || g.threadId !== threadId) return this.adoptForgotten(server, threadId)
    g.tokensUsed = num(server.tokensUsed)
    g.timeUsedSeconds = num(server.timeUsedSeconds)
    g.status = server.status === 'active' ? 'paused' : (server.status as GoalStatus)
    return this.restartNotice(g)
  }

  /**
   * Что процесс не успел сказать или доделать до смерти. Записи разбираются один раз.
   *
   * @returns Сообщение человеку; undefined — цель может продолжаться.
   */
  private restartNotice(g: GoalRecord): { chatId: string; text: string } | undefined {
    const { chatId, open } = g
    const outcome = this.outcome
    const ended =
      g.status === 'complete' || g.status === 'budgetLimited' || g.status === 'usageLimited'
    const untold = ended && (g.want === 'run' || outcome !== undefined)
    // Запись blocked стирается, если его поставил временный сбой: осталась — ход не разобран.
    const asked = outcome === 'blocked' && g.want === 'run'
    if (ended || asked || open.length > 0) g.want = 'stop'
    if (asked) g.awaitingAnswer = true
    g.open = []
    this.outcome = undefined
    this.save()
    if (untold) return { chatId, text: this.endedBeforeRestart(g) }
    if (open.length > 0) {
      return {
        chatId,
        text:
          `⏸ Цель на паузе: агент перезапустился посреди действия (${summarizeActions(open)}), ` +
          `и я не знаю, завершилось ли оно. Проверьте результат. ${HOW_TO_RESUME}`,
      }
    }
    if (!asked) return undefined
    return {
      chatId,
      text:
        `❓ Работа над целью остановилась: «${preview(g.objective)}». Агент перезапустился ` +
        'раньше, чем объяснил, что мешает. Напишите обычным сообщением, и он ответит и ' +
        'продолжит. Снять цель: /goal clear.',
    }
  }

  /** Цель закончилась перед самым перезапуском, и итоговый текст хода пропал. */
  private endedBeforeRestart(g: GoalRecord): string {
    if (g.status === 'budgetLimited') return this.budgetText(g, '')
    if (g.status === 'usageLimited') {
      return `⏸ Лимит подписки исчерпан, цель на паузе. ${HOW_TO_RESUME}`
    }
    return (
      `✅ Цель выполнена: «${preview(g.objective)}». ${this.spentText(g)}\n` +
      'Агент перезапустился раньше, чем прислал итог. Спросите о результате обычным сообщением.'
    )
  }

  /** Незавершённая цель есть на сервере, а у драйвера о ней записи нет: решает человек. */
  private adoptForgotten(
    server: Record<string, unknown>,
    threadId: string,
  ): { chatId: string; text: string } | undefined {
    // Запись о цели прежней нити важнее: её перенесёт attach().
    if (this.goal !== undefined || server.status === 'complete') return undefined
    const objective = String(server.objective ?? '')
    const g = this.newRecord(threadId, this.lastChat, objective, this.deps.budgetTokens)
    g.status = server.status === 'active' ? 'paused' : (server.status as GoalStatus)
    g.want = 'stop'
    g.tokensUsed = num(server.tokensUsed)
    g.tokenBudget = Math.max(num(server.tokenBudget), g.tokensUsed + this.deps.budgetTokens)
    this.goal = g
    this.save()
    return {
      chatId: g.chatId,
      text: `⏸ Осталась незавершённая цель: «${preview(g.objective)}»\n${HOW_TO_RESUME}`,
    }
  }

  /**
   * Перенести цель в текущую нить, если она записана за другой: после смены нити, потери старой
   * или падения процесса между ними. На сервере цель встаёт на паузу, в работу её вернёт release().
   */
  async attach(): Promise<void> {
    const threadId = this.deps.threadId()
    const g = this.goal
    if (g === undefined || g.threadId === threadId) return
    if (g.status === 'complete') {
      this.drop()
      return
    }
    const spent = this.spentHere(g)
    const left = g.tokenBudget - spent
    // Бюджет на сервере обязан быть положительным, но новую порцию разрешает только человек.
    const exhausted = left <= 0
    const budget = exhausted ? this.deps.budgetTokens : left
    const interrupted = this.restartNotice(g)
    const untold = exhausted && g.want === 'run'
    if (exhausted) g.want = 'stop'
    try {
      await this.deps.request('thread/goal/set', {
        threadId,
        objective: g.objective,
        status: 'paused',
        tokenBudget: budget,
        origin: 'automatic',
      })
    } catch (err) {
      this.deps.log.error('codex goal not carried to the new thread', { error: errorText(err) })
      const chatId = g.chatId
      const text =
        `⚠️ Начат новый разговор, перенести цель не удалось: «${preview(g.objective)}»\n` +
        'Поставьте её заново.'
      this.drop()
      await this.say(chatId, text)
      return
    }
    this.goal = {
      ...g,
      threadId,
      status: 'paused',
      tokenBudget: exhausted ? 0 : budget,
      tokensUsed: 0,
      uncounted: 0,
      spentBefore: g.spentBefore + spent,
      timeUsedSeconds: 0,
      timeBefore: g.timeBefore + g.timeUsedSeconds,
    }
    this.save()
    const details = { thread_id: threadId, budget, exhausted }
    this.deps.log.info('codex goal carried to the new thread', details)
    if (interrupted !== undefined) await this.say(interrupted.chatId, interrupted.text)
    if (untold) await this.say(g.chatId, this.budgetText(this.goal, ''))
  }

  /** Почему нить сейчас менять нельзя; undefined — можно. */
  blocksChange(_reason: GoalThreadChangeReason): string | undefined {
    return this.running && !this.frozen ? 'идёт работа над целью' : undefined
  }

  /** Перед сменой нити: новых ходов цели не начинать. */
  async beforeChange(): Promise<void> {
    this.frozen = true
    await this.hold()
  }

  /** Новая нить создана: перенести цель и снять придержку. */
  async afterChange(): Promise<void> {
    await this.attach()
    this.frozen = false
  }

  /** Смена не состоялась: цель продолжится в прежней нити, когда очередь опустеет. */
  changeAborted(): Promise<void> {
    this.frozen = false
    return Promise.resolve()
  }

  /** Дословный блок о цели для сводки при смене нити. */
  handoffSection(): string | undefined {
    const g = this.goal
    if (g === undefined || g.status === 'complete') return undefined
    const head =
      `Цель (${this.stateLabel(g)}). ${this.spentText(g)} Чат: ${g.chatId}. ` +
      'Драйвер переносит её в новую нить сам, заново ставить не нужно. Текст цели:\n'
    const room = HANDOFF_SECTION_MAX_BYTES - Buffer.byteLength(head)
    let body = ''
    let size = 0
    for (const ch of g.objective) {
      size += Buffer.byteLength(ch)
      if (size > room) break
      body += ch
    }
    return head + body
  }

  // ── внутреннее ────────────────────────────────────────────────────

  private newRecord(
    threadId: string,
    chatId: string,
    objective: string,
    tokenBudget: number,
  ): GoalRecord {
    return {
      threadId,
      chatId,
      objective,
      status: 'paused',
      want: 'run',
      tokenBudget,
      tokensUsed: 0,
      uncounted: 0,
      spentBefore: 0,
      timeUsedSeconds: 0,
      timeBefore: 0,
      awaitingAnswer: false,
      open: [],
    }
  }

  private spentHere(g: GoalRecord): number {
    return g.tokensUsed + g.uncounted
  }

  private spentText(g: GoalRecord): string {
    const spent = formatTokens(g.spentBefore + this.spentHere(g))
    return `Потрачено: ${spent} токенов, ${formatDuration(g.timeBefore + g.timeUsedSeconds)}.`
  }

  private budgetText(g: GoalRecord, text: string): string {
    const more = formatTokens(this.deps.budgetTokens)
    return this.withText(
      `⏸ Бюджет цели исчерпан, цель на паузе. ${this.spentText(g)}`,
      text,
      `Продолжить (ещё ${more} токенов): /goal resume. Снять цель: /goal clear.`,
    )
  }

  private withText(head: string, text: string, foot = ''): string {
    return [head, text, foot].filter(part => part !== '').join('\n\n')
  }

  /** Остановить цель до решения человека; на сервере — пауза, если он ещё считает её активной. */
  private stopGoal(g: GoalRecord): void {
    g.want = 'stop'
    this.save()
    if (this.serverActive) void this.change(() => this.pauseNow('automatic'))
  }

  private async clearOnServer(origin: 'user' | 'automatic'): Promise<void> {
    this.ownClears += 1
    try {
      const params = { threadId: this.deps.threadId(), origin }
      const res = record(await this.deps.request('thread/goal/clear', params))
      // Снимать было нечего — уведомления не будет.
      if (res.cleared === false) this.ownClears -= 1
    } catch (err) {
      this.ownClears -= 1
      throw err
    }
  }

  /**
   * Поставить паузу на сервере. Не вышло — для очереди считаем, что стоит: ждать её вечно хуже.
   *
   * @returns false — сервер отказал.
   */
  private async pauseNow(origin: 'user' | 'automatic'): Promise<boolean> {
    const g = this.goal
    if (g === undefined || (g.status !== 'active' && origin === 'automatic')) return true
    try {
      await this.set({ status: 'paused', origin })
      return true
    } catch (err) {
      this.deps.log.warn('codex goal pause failed', { error: errorText(err) })
      if (this.goal === g && g.status === 'active') g.status = 'paused'
      this.save()
      return false
    }
  }

  private async set(params: Record<string, unknown>): Promise<void> {
    const g = this.goal
    const full = { threadId: this.deps.threadId(), ...params }
    const res = record(await this.deps.request('thread/goal/set', full))
    const status = record(res.goal).status
    // Пока ответ шёл, цель могли снять или заменить.
    if (g === undefined || this.goal !== g) return
    if (typeof status !== 'string' || !GOAL_STATUSES.has(status)) return
    g.status = status as GoalStatus
    this.save()
  }

  private change<T>(fn: () => Promise<T>): Promise<T> {
    this.changes += 1
    const run = this.tail.then(fn).finally(() => {
      this.changes -= 1
    })
    this.tail = run.then(
      () => undefined,
      () => undefined,
    )
    return run
  }

  private setOutcome(outcome: GoalStatus | undefined): void {
    if (this.outcome === outcome) return
    this.outcome = outcome
    this.save()
  }

  private clearOpen(): void {
    if (this.goal === undefined || this.goal.open.length === 0) return
    this.goal.open = []
    this.save()
  }

  private async say(chatId: string, text: string): Promise<void> {
    if (chatId === '') return
    await this.deps.deliver(chatId, text)
  }

  private drop(): void {
    this.pauseLost = false
    this.goal = undefined
    this.setOutcome(undefined)
    this.save()
  }

  private load(): void {
    let data: GoalFile
    try {
      data = JSON.parse(readFileSync(this.deps.stateFile, 'utf8')) as GoalFile
    } catch {
      return
    }
    if (typeof data.lastChatId === 'string') this.lastChat = data.lastChatId
    const g = record(data.goal)
    if (typeof g.threadId !== 'string' || typeof g.objective !== 'string') return
    if (typeof g.status !== 'string' || !GOAL_STATUSES.has(g.status)) return
    this.goal = {
      threadId: g.threadId,
      chatId: typeof g.chatId === 'string' ? g.chatId : this.lastChat,
      objective: g.objective,
      status: g.status as GoalStatus,
      want: g.want === 'run' ? 'run' : 'stop',
      // Ноль — исчерпан до переноса в эту нить: пополнит его /goal resume.
      tokenBudget: typeof g.tokenBudget === 'number' ? num(g.tokenBudget) : this.deps.budgetTokens,
      tokensUsed: num(g.tokensUsed),
      uncounted: num(g.uncounted),
      spentBefore: num(g.spentBefore),
      timeUsedSeconds: num(g.timeUsedSeconds),
      timeBefore: num(g.timeBefore),
      awaitingAnswer: g.awaitingAnswer === true,
      open: Array.isArray(g.open) ? g.open.map(String) : [],
    }
    if (typeof data.outcome === 'string' && GOAL_STATUSES.has(data.outcome)) {
      this.outcome = data.outcome
    }
  }

  private save(): void {
    const { stateFile } = this.deps
    try {
      if (this.goal === undefined && this.lastChat === '') {
        rmSync(stateFile, { force: true })
        return
      }
      mkdirSync(dirname(stateFile), { recursive: true })
      const data: GoalFile = {
        ...(this.goal !== undefined ? { goal: this.goal } : {}),
        ...(this.goal !== undefined && this.outcome !== undefined ? { outcome: this.outcome } : {}),
        ...(this.lastChat !== '' ? { lastChatId: this.lastChat } : {}),
      }
      const tmp = `${stateFile}.tmp`
      writeFileSync(tmp, `${JSON.stringify(data)}\n`, { mode: 0o600 })
      renameSync(tmp, stateFile)
    } catch (err) {
      this.deps.log.warn('codex goal state not saved', { error: errorText(err) })
    }
  }
}
