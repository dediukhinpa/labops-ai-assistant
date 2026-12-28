// Наблюдение за MCP-серверами общей памяти (second-brain) под Codex.
//
// Зачем: если сервер лежал при старте нити, Codex 0.171 сам его не вернёт, и агент молча
// работает без памяти до конца нити. Помогает только config/mcpServer/reload: он подключает
// сервер в ту же нить. Сервер, упавший в живой нити, числится connected, но отдаёт
// toolsError, а вызовы его инструментов кончаются транспортной ошибкой.
//
// Инцидент один на все серверы second-brain: открывается первым упавшим и закрывается, когда
// упавших не осталось. reload идёт только между ходами, с растущими паузами. Класс не
// импортирует драйвер (чтобы не было цикла) и никогда не бросает.
import { z } from 'zod'

import type { Logger } from '../../log.js'

/** Паузы перед переподключениями; последняя повторяется. */
export const MCP_RELOAD_PAUSES_MS: readonly number[] = [5_000, 30_000, 120_000, 600_000]
/** Префикс имён MCP-серверов общей памяти. */
export const MCP_SERVER_PREFIX = 'second_brain'
/** После стольких неудачных переподключений подряд предупреждается оператор. */
export const MCP_WARN_AFTER_FAILURES = 2
/** Инцидент, открывшийся раньше этого срока после предупреждения, — мигание: молчим. */
export const MCP_FLAP_WINDOW_MS = 30 * 60_000
/** Сколько ждать итога reload; дольше — попытка неудачна, иначе она зависнет навсегда. */
export const MCP_ATTEMPT_TIMEOUT_MS = 120_000
/** Сколько символов ошибки сервера писать в журнал. */
const ERROR_LOG_MAX_CHARS = 200
/** Предел страниц mcpServerStatus/list: защита от зацикливания на курсоре. */
const LIST_MAX_PAGES = 10

/** Признаки того, что вызов не дошёл до сервера (а не ошибка самого инструмента). */
const TRANSPORT_ERROR = /transport send error|transport closed|error sending request/i

export const MCP_NOTE_DOWN =
  'Общая память (second-brain) сейчас недоступна: recall и запись не сработают. Важное '
  + 'запиши в файлы памяти рабочей папки, человеку скажи, если это влияет на ответ.'
export const MCP_NOTE_UP = 'Общая память снова доступна.'

const StartupSchema = z.object({
  threadId: z.string().nullable(),
  name: z.string(),
  status: z.enum(['starting', 'ready', 'failed', 'cancelled']),
  error: z.string().nullish(),
  failureReason: z.string().nullish(),
})
const ToolCallSchema = z.object({
  threadId: z.string().nullish(),
  item: z.object({
    type: z.literal('mcpToolCall'),
    server: z.string(),
    status: z.string(),
    error: z.object({ message: z.string() }).nullish(),
  }),
})
const StatusListSchema = z.object({
  data: z.array(
    z.object({
      name: z.string(),
      runtimeStatus: z.string().nullish(),
      toolsError: z.string().nullish(),
    }),
  ),
  nextCursor: z.string().nullish(),
})

type ServerStatus = z.infer<typeof StatusListSchema>['data'][number]

export interface McpWatchDeps {
  /** JSON-RPC запрос к app-server. */
  request: (method: string, params: unknown) => Promise<unknown>
  /** true — нить готова и ход не идёт. */
  canReload: () => boolean
  notifyOperator: (text: string) => Promise<void>
  log: Logger
  now?: () => number
  pausesMs?: readonly number[]
  serverPrefix?: string
}

interface Incident {
  /** Неудачных переподключений подряд. */
  failures: number
  /** От этого момента отсчитывается пауза до следующего reload. */
  since: number
  /** Оператор уже предупреждён (или предупреждение подавлено как мигание). */
  warned: boolean
  /** Подавлено как мигание: если сбой затянулся дольше окна, предупредить всё же нужно. */
  suppressed: boolean
  /** Агент уже получил строку о недоступности. */
  noteTaken: boolean
}

interface Attempt {
  startedAt: number
  /** Серверы, по которым ещё нет итога этого reload. */
  awaiting: Set<string>
}

export class McpWatch {
  private readonly now: () => number
  private readonly pauses: readonly number[]
  private readonly prefix: string
  /** Упавшие серверы; значение — нужен вход или токен. */
  private readonly down = new Map<string, boolean>()
  private incident: Incident | undefined
  private attempt: Attempt | undefined
  private warnedAt: number | undefined
  /** Агенту сказано, что памяти нет, а о восстановлении ещё нет. */
  private agentThinksDown = false
  private ticking = false
  private stopped = false

  constructor(private readonly deps: McpWatchDeps) {
    this.now = deps.now ?? Date.now
    this.pauses = deps.pausesMs ?? MCP_RELOAD_PAUSES_MS
    this.prefix = deps.serverPrefix ?? MCP_SERVER_PREFIX
  }

  /**
   * Разобрать уведомление app-server; чужие методы и нити пропускаются.
   *
   * @param threadId Текущая нить драйвера; undefined — ещё неизвестна.
   */
  onNotification(method: string, params: unknown, threadId: string | undefined): void {
    if (this.stopped) return
    const foreign = (id: string | null | undefined): boolean =>
      id != null && threadId !== undefined && id !== threadId
    if (method === 'mcpServer/startupStatus/updated') {
      const event = StartupSchema.safeParse(params).data
      if (event === undefined || foreign(event.threadId) || !this.watched(event.name)) return
      if (event.status === 'starting') return
      if (event.status === 'ready') {
        this.markUp(event.name)
        return
      }
      const auth = event.failureReason === 'reauthenticationRequired'
      this.markDown(event.name, auth, event.error ?? event.status)
    } else if (method === 'item/completed') {
      const call = ToolCallSchema.safeParse(params).data
      if (call === undefined || foreign(call.threadId) || !this.watched(call.item.server)) return
      const { server, status, error } = call.item
      if (status === 'completed') this.markUp(server)
      else if (status === 'failed' && TRANSPORT_ERROR.test(error?.message ?? '')) {
        this.markDown(server, false, error?.message ?? '')
      }
    }
  }

  /** Переподключить, если пора, и проверить итог начатого переподключения. */
  async tick(threadId: string): Promise<void> {
    const incident = this.incident
    if (this.stopped || this.ticking || incident === undefined) return
    this.ticking = true
    try {
      let attempt = this.attempt
      if (attempt === undefined) {
        if (this.now() - incident.since < this.pauseMs(incident) || !this.deps.canReload()) return
        // Попытка заводится до запроса: события reload могут прийти раньше его ответа.
        attempt = { startedAt: this.now(), awaiting: new Set(this.down.keys()) }
        this.attempt = attempt
        try {
          await this.deps.request('config/mcpServer/reload', undefined)
        } catch (err) {
          this.logFailure('переподключение MCP не удалось', err)
          if (this.attempt === attempt) this.failAttempt()
          return
        }
      }
      if (this.attempt !== attempt) return
      try {
        await this.checkStatus(threadId, attempt)
      } catch (err) {
        // Срок попытки проверяется и без списка, иначе она зависнет.
        this.logFailure('проверка MCP не удалась', err)
      }
      if (this.attempt === attempt && this.now() - attempt.startedAt >= MCP_ATTEMPT_TIMEOUT_MS) {
        this.failAttempt()
      }
    } catch (err) {
      this.logFailure('проверка MCP не удалась', err)
    } finally {
      this.ticking = false
    }
  }

  /** Новый процесс app-server: прежние итоги не в счёт, инцидент остаётся до подтверждения. */
  onServerRestart(): void {
    this.attempt = undefined
    if (this.incident !== undefined) this.incident.since = this.now()
  }

  /** Служебная строка для следующего хода; каждая отдаётся один раз. */
  takeAgentNote(): string | undefined {
    if (this.incident !== undefined) {
      if (this.incident.noteTaken) return undefined
      this.incident.noteTaken = true
      this.agentThinksDown = true
      return MCP_NOTE_DOWN
    }
    if (!this.agentThinksDown) return undefined
    this.agentThinksDown = false
    return MCP_NOTE_UP
  }

  stop(): void {
    this.stopped = true
    this.attempt = undefined
  }

  private watched(name: string): boolean {
    return name.startsWith(this.prefix)
  }

  private recentlyWarned(): boolean {
    return this.warnedAt !== undefined && this.now() - this.warnedAt < MCP_FLAP_WINDOW_MS
  }

  private allNeedAuth(): boolean {
    return [...this.down.values()].every(Boolean)
  }

  private pauseMs(incident: Incident): number {
    const last = this.pauses.length - 1
    // Без входа reload не поможет: пробуем редко, пока нет других упавших серверов.
    const index = this.allNeedAuth() ? last : Math.min(incident.failures, last)
    return this.pauses[index] ?? 0
  }

  private markDown(name: string, auth: boolean, error: string): void {
    const flapping = this.recentlyWarned()
    this.incident ??= {
      failures: 0,
      since: this.now(),
      warned: flapping,
      suppressed: flapping,
      noteTaken: false,
    }
    if (!this.down.has(name)) {
      this.deps.log.warn('MCP-сервер недоступен', {
        server: name,
        error: error.slice(0, ERROR_LOG_MAX_CHARS),
      })
    }
    this.down.set(name, auth || this.down.get(name) === true)
    if (auth) this.warn(this.incident)
    this.settle(name)
  }

  private markUp(name: string): void {
    if (!this.down.delete(name)) return
    if (this.down.size > 0) {
      this.settle(name)
      return
    }
    this.incident = undefined
    this.attempt = undefined
    this.deps.log.info('MCP-серверы общей памяти снова доступны')
  }

  /** По серверу есть итог; получены все — значит reload не помог. */
  private settle(name: string): void {
    if (this.attempt === undefined) return
    this.attempt.awaiting.delete(name)
    if (this.attempt.awaiting.size === 0) this.failAttempt()
  }

  private failAttempt(): void {
    this.attempt = undefined
    const incident = this.incident
    if (incident === undefined) return
    incident.failures += 1
    incident.since = this.now()
    if (incident.suppressed && !this.recentlyWarned()) {
      incident.suppressed = false
      incident.warned = false
    }
    if (incident.failures >= MCP_WARN_AFTER_FAILURES) this.warn(incident)
  }

  private async checkStatus(threadId: string, attempt: Attempt): Promise<void> {
    const servers = new Map<string, ServerStatus>()
    let cursor: string | undefined
    for (let page = 0; page < LIST_MAX_PAGES; page += 1) {
      const response = await this.deps.request('mcpServerStatus/list', {
        threadId,
        detail: 'toolsAndAuthOnly',
        ...(cursor === undefined ? {} : { cursor }),
      })
      const parsed = StatusListSchema.parse(response)
      for (const server of parsed.data) servers.set(server.name, server)
      cursor = parsed.nextCursor ?? undefined
      if (cursor === undefined) break
    }
    for (const name of [...attempt.awaiting]) {
      // Пока шёл запрос, событие могло закрыть попытку.
      if (this.stopped || this.attempt !== attempt) return
      const server = servers.get(name)
      if (server === undefined) {
        // Сервера нет в непустом списке — его убрали из настроек, ждать нечего.
        if (servers.size > 0) this.markUp(name)
        continue
      }
      const status = server.runtimeStatus
      if (status === 'authenticationRequired') this.markDown(name, true, status)
      else if (status === 'failed' || status === 'cancelled') {
        this.markDown(name, false, server.toolsError ?? status)
      } else if (status === 'disabled') this.markUp(name)
      else if (status === 'connected') {
        if (server.toolsError == null) this.markUp(name)
        else this.markDown(name, false, server.toolsError)
      }
      // starting, notStarted, null — итога ещё нет: ждём события или следующего тика.
    }
  }

  private warn(incident: Incident): void {
    if (incident.warned || this.stopped) return
    incident.warned = true
    const names = [...this.down.keys()].sort().join(', ')
    const needAuth = [...this.down.values()].some(Boolean)
    const text = needAuth
      ? `Общей памяти (second-brain) нужен вход или новый токен: ${names}. Переподключение `
        + 'само не поможет, проверьте авторизацию.'
      : `Общая память (second-brain) недоступна: ${names}. Переподключения не помогли, `
        + 'попытки продолжаются.'
    const previous = this.warnedAt
    this.warnedAt = this.now()
    const send = async (): Promise<void> => {
      try {
        await this.deps.notifyOperator(text)
      } catch (err) {
        // Не дошло — повторим при следующей неудаче.
        incident.warned = false
        this.warnedAt = previous
        this.logFailure('не удалось предупредить оператора о MCP', err)
      }
    }
    void send()
  }

  private logFailure(message: string, err: unknown): void {
    const error = err instanceof Error ? err.message : String(err)
    this.deps.log.warn(message, { error: error.slice(0, ERROR_LOG_MAX_CHARS) })
  }
}
