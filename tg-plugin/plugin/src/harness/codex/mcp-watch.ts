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
//
// Человеку пишем, только если пропала память, которая в этом процессе уже работала. Агент без
// ключа памяти — обычная настройка, а не сбой: сообщение о ней человеку ничего не даёт.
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
/** Переменной с ключом нет в окружении: до перезапуска процесса это не изменится. */
const KEY_MISSING = /environment variable \S+ for MCP server .+ is not set/i
/** Сервер отверг ключ при подключении: на 401 codex 0.171.0 присылает failureReason = null. */
const KEY_REJECTED = /is not logged in|auth required/i
/**
 * second-brain с неверным ключом подключается и отказывает уже в вызове. Строка сверяется
 * целиком: те же слова могут быть процитированы в обычной ошибке инструмента.
 */
const KEY_REJECTED_IN_CALL =
  /^\s*(?:(?:Error calling tool '[^']*'|Mcp error: -?\d+): )?Invalid or unknown bearer token\s*$/im
/** Серверы, без которых агент не помнит прошлого; о доске задач и рое человеку не пишем. */
const MEMORY_SERVER = /^second_brain-memory/

export const MCP_NOTE_DOWN =
  'Общая память (second-brain) сейчас недоступна: recall и запись не сработают. Важное '
  + 'запиши в файлы памяти рабочей папки. Если это влияет на ответ, скажи человеку обычными '
  + 'словами, без названий сервисов.'
export const MCP_NOTE_UP = 'Общая память снова доступна.'
/** Сообщение человеку. «Оператор» агента — часто клиент: ни названий сервисов, ни советов. */
export const MCP_HUMAN_NOTICE =
  'Сейчас не могу заглянуть в долгую память, поэтому могу не вспомнить старые договорённости. '
  + 'Если ответ от них зависит, напомните, пожалуйста.'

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
    result: z
      .object({ content: z.array(z.object({ text: z.string().optional() })) })
      .nullish()
      .catch(null),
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
}

interface Attempt {
  startedAt: number
  /** false — только сверка со списком после ready: её неудача попыткой не считается. */
  reload: boolean
  /** Серверы, по которым ещё нет итога. */
  awaiting: Set<string>
}

export class McpWatch {
  private readonly now: () => number
  private readonly pauses: readonly number[]
  private readonly prefix: string
  /** Упавшие серверы; значение — нужен вход или токен. */
  private readonly down = new Map<string, boolean>()
  /** Серверы, которые в этом процессе уже работали. */
  private readonly worked = new Set<string>()
  /** Серверы без ключа или с непринятым ключом: о них уже есть запись в журнале. */
  private readonly keyless = new Set<string>()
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
        this.onReady(event.name)
        return
      }
      const error = event.error ?? event.status
      const auth = event.failureReason === 'reauthenticationRequired' || KEY_REJECTED.test(error)
      this.markDown(event.name, auth, error)
    } else if (method === 'item/completed') {
      const call = ToolCallSchema.safeParse(params).data
      if (call === undefined || foreign(call.threadId) || !this.watched(call.item.server)) return
      const { server, status, error, result } = call.item
      if (status === 'completed') {
        this.keyless.delete(server)
        this.markUp(server)
        return
      }
      if (status !== 'failed') return
      const message = error?.message ?? ''
      const replies = [message, ...(result?.content ?? []).map(part => part.text ?? '')]
      if (replies.some(text => KEY_REJECTED_IN_CALL.test(text))) {
        // Отказ агент видит в ответе инструмента сам, переподключение ключ не исправит.
        this.noteKeyless(server, 'ключ не принят')
      } else if (TRANSPORT_ERROR.test(message)) {
        this.markDown(server, false, message)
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
        attempt = { startedAt: this.now(), reload: true, awaiting: new Set(this.down.keys()) }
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
    if ([...this.down.keys()].some(name => this.memoryLost(name))) {
      if (this.agentThinksDown) return undefined
      this.agentThinksDown = true
      return MCP_NOTE_DOWN
    }
    if (!this.agentThinksDown || this.memoryUnusable()) return undefined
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

  private newIncident(): Incident {
    const flapping = this.recentlyWarned()
    return { failures: 0, since: this.now(), warned: flapping, suppressed: flapping }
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

  /**
   * После reload codex 0.171.0 присылает ready и серверу, который всё ещё лежит, если тот в
   * этой нити уже работал. Правду показывает только список, поэтому упавший сервер
   * поднявшимся считаем по нему: проверка — в ближайшем tick.
   */
  private onReady(name: string): void {
    if (!this.down.has(name)) {
      this.markUp(name)
      return
    }
    // Сверяются все упавшие: серверы поднимаются по очереди, и первый — ещё не итог.
    this.attempt ??= { startedAt: this.now(), reload: false, awaiting: new Set(this.down.keys()) }
    this.attempt.awaiting.add(name)
  }

  /** Памятью пользоваться нельзя: она лежит или не принимает ключ. */
  private memoryUnusable(): boolean {
    return [...this.down.keys(), ...this.keyless].some(name => MEMORY_SERVER.test(name))
  }

  /** Упавший сервер — это память, которая агенту подключена (а не память без ключа). */
  private memoryLost(name: string): boolean {
    if (!MEMORY_SERVER.test(name)) return false
    return this.worked.has(name) || !(this.keyless.has(name) || this.down.get(name) === true)
  }

  /** Память с ключом, которого нет или который не принят: одна запись в журнал. */
  private noteKeyless(name: string, reason: string): void {
    this.worked.delete(name)
    if (this.keyless.has(name)) return
    this.keyless.add(name)
    this.deps.log.info('память агенту не подключена', { server: name, reason })
  }

  private markDown(name: string, auth: boolean, error: string): void {
    if (KEY_MISSING.test(error)) {
      // Не сбой: переподключать нечем, инцидента нет.
      this.noteKeyless(name, 'ключ не задан')
      this.markUp(name, false)
      return
    }
    this.incident ??= this.newIncident()
    // Второй раз пишем, только если выяснилось, что дело в ключе.
    if (!this.down.has(name) || (auth && this.down.get(name) === false)) {
      this.deps.log.warn('MCP-сервер недоступен', {
        server: name,
        auth,
        error: error.slice(0, ERROR_LOG_MAX_CHARS),
      })
    }
    this.down.set(name, auth || this.down.get(name) === true)
    this.settle(name)
  }

  /** @param works false — сервер просто больше не ждём: он убран или ему не дали ключ. */
  private markUp(name: string, works = true): void {
    if (works && !this.keyless.has(name)) this.worked.add(name)
    if (!this.down.delete(name)) return
    if (this.down.size > 0) {
      this.settle(name)
      // Память вернулась, лежит только остальное: следующая её пропажа — новый сбой.
      const memoryDown = [...this.down.keys()].some(other => MEMORY_SERVER.test(other))
      if (MEMORY_SERVER.test(name) && !memoryDown) this.incident = this.newIncident()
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
    const counts = this.attempt?.reload === true
    this.attempt = undefined
    const incident = this.incident
    if (incident === undefined || !counts) return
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
        if (servers.size > 0) this.markUp(name, false)
        continue
      }
      const status = server.runtimeStatus
      if (status === 'authenticationRequired') this.markDown(name, true, status)
      else if (status === 'failed' || status === 'cancelled') {
        this.markDown(name, false, server.toolsError ?? status)
      } else if (status === 'disabled') this.markUp(name, false)
      else if (status === 'connected') {
        if (server.toolsError == null) this.markUp(name)
        else this.markDown(name, false, server.toolsError)
      }
      // starting, notStarted, null — итога ещё нет: ждём события или следующего тика.
    }
  }

  private warn(incident: Incident): void {
    if (incident.warned || this.stopped) return
    // Память, которая с запуска не работала, — дело журнала: агент мог никогда её не иметь.
    const lost = [...this.down.keys()].some(n => MEMORY_SERVER.test(n) && this.worked.has(n))
    if (!lost) return
    incident.warned = true
    const previous = this.warnedAt
    this.warnedAt = this.now()
    const send = async (): Promise<void> => {
      try {
        await this.deps.notifyOperator(MCP_HUMAN_NOTICE)
        const servers = [...this.down.keys()].sort()
        this.deps.log.info('человеку сказано, что памяти нет', { servers })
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
