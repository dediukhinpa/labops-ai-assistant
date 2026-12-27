// Out-of-band (OOB) commands handled by the plugin BEFORE a channel
// notification is sent to Claude. Mirrors gateway.py:_OOB_COMMANDS +
// _handle_oob_command + handle_command (status/help/reset/new branches).
//
// Scope A commands: /help, /status, /stop, /reset, /doctor.
// Позже добавлены /provider и /goal (цели, только Codex).
// /new убран 15.09.2026: он дублировал /reset — в Claude Code «новая сессия» и
// «сброс» это одно действие, /clear.
// Explicitly NOT included: /compact, /halt (Scope B per PLAN.md T10).
//
// Parsing rules (gateway.py:3037-3046 + 3366-3370):
//   - Must start with `/`.
//   - Optional `@botname` suffix is stripped when it matches our bot's
//     username (case-insensitive).
//   - Command word is lowercased.
//   - Trailing `force` token in args sets hasForceFlag. /reset его больше не требует
//     (24.11.2026: подтверждение только мешало); «/reset force» принимается как раньше.
//
// Handling notes:
//   - /help and /status reply directly to Telegram and DO NOT wake Claude
//     (no channel notification). Status is a snapshot of plugin-side state
//     only — Claude session lives in the host process and we don't poke it.
//   - /stop acks the user AND emits a channel notification with
//     meta.command=stop. Claude Code: the plugin can't truly interrupt Claude
//     (no public API for that yet); /help documents this limitation. Codex:
//     драйвер ловит meta.command=stop и сразу делает turn/interrupt, поэтому
//     тексты /help и ответа /stop зависят от харнеса (codexHarness()).
//   - /reset, как и /doctor, кладёт заявку. Claude Code: исполняет watchdog
//     набором /clear в панели сессии (плагин живёт внутри неё). Codex: заявку
//     забирает сам плагин (watchResetRequest) и начинает новую нить драйвера.
//     Раньше команда пересылала модели текст «/reset force» и сразу отвечала
//     «сброшено», хотя сброса не было.
//   - /goal. Codex: аргументы как есть (пусто — показать состояние) уходят драйверу с
//     meta.command=goal, отвечает он сам; модели этот текст не пересылается. Claude Code:
//     честный отказ без уведомления канала — его команды разбирает только собственный
//     интерфейс. В /help и меню (botCommands) команда видна только на Codex.

import { existsSync, readFileSync } from 'node:fs'
import { mkdir, writeFile } from 'node:fs/promises'
import { dirname } from 'node:path'

import type { AppConfig } from '../config.js'
import type { Logger } from '../log.js'
import type { TelegramApi } from '../channel/tools.js'
import { inboundSinkActive, sendChannelNotification, type ChannelEvent } from '../channel/notify.js'
import type { Server } from '@modelcontextprotocol/sdk/server/index.js'

export type OobCommandName = 'help' | 'status' | 'stop' | 'reset' | 'doctor' | 'provider' | 'goal'

const KNOWN_COMMANDS = new Set<OobCommandName>([
  'help',
  'status',
  'stop',
  'reset',
  'doctor',
  'provider',
  'goal',
])

export interface ParsedOobCommand {
  name: OobCommandName
  rawText: string
  args: string
  hasForceFlag: boolean
}

// Parse a leading `/cmd[@botname] args...` token. Returns null if the text
// is not an OOB command (plain text, unknown command, no leading slash).
export function parseOobCommand(
  text: string,
  botUsername?: string,
): ParsedOobCommand | null {
  if (typeof text !== 'string' || text.length === 0) return null
  const trimmed = text.replace(/^\s+/, '')
  if (!trimmed.startsWith('/')) return null

  // Split on first whitespace run. parts[0] = "/word[@bot]", rest = args.
  const wsIdx = trimmed.search(/\s/)
  const head = wsIdx === -1 ? trimmed : trimmed.slice(0, wsIdx)
  const args = wsIdx === -1 ? '' : trimmed.slice(wsIdx + 1).trim()

  // Strip leading slash, optional @botname suffix.
  let word = head.slice(1)
  const atIdx = word.indexOf('@')
  if (atIdx !== -1) {
    const suffix = word.slice(atIdx + 1)
    word = word.slice(0, atIdx)
    // gateway.py strips ANY @suffix without verifying the bot identity, so we
    // mirror that here. botUsername is accepted for future tightening, but
    // not enforced — stripping any suffix matches gateway.py:3044-3045.
    void suffix
    void botUsername
  }

  const lower = word.toLowerCase() as OobCommandName
  if (!KNOWN_COMMANDS.has(lower)) return null

  const hasForceFlag = /^\s*force\s*$/i.test(args)

  return {
    name: lower,
    rawText: text,
    args,
    hasForceFlag,
  }
}

// ─────────────────────────────────────────────────────────────────────
// Handler context and result shape.
// ─────────────────────────────────────────────────────────────────────

export interface OobContext {
  chatId: string
  senderId: string
  config: AppConfig
  telegramApi: TelegramApi
  log: Logger
  // For /status, pulled lazily so handler stays decoupled from the
  // status manager (T11) and poller/webhook plumbing (T13).
  pollerStatus?: () => { offset: number | undefined; lastError?: string }
  statusManager?: {
    isActive: (chatId: string) => boolean
    cancel: (chatId: string, reason: string) => Promise<void>
  }
  webhookStatus?: () => { enabled: boolean; port: number }
  // Identity bits surfaced by /status.
  botId?: number
  stateDir?: string
  // Путь файла-заявки, которую подхватывает watchdog (см. /doctor). Не задан —
  // значит агент запущен без надзора, и чинить его этой командой некому.
  doctorRequestPath?: string
  // Путь заявки на сброс сессии (/reset force). Пусто — надзора нет.
  resetRequestPath?: string
}

export interface OobResult {
  handled: true
  command: OobCommandName
  notifyChannel?: { content: string; meta: Record<string, string> }
  replyToTelegram?: { text: string; parseMode?: 'HTML' }
  // /doctor и /reset force: файл-заявка для watchdog. Писать её должен
  // исполнитель результата, а не обработчик — тот остаётся чистой функцией.
  writeRequest?: { path: string; chatId: string }
  // Чем ответить, если заявку записать не удалось: обещать проверку, которой не
  // будет, хуже, чем честно сказать, что позвать доктора не вышло.
  replyOnWriteFailure?: { text: string; parseMode?: 'HTML' }
}

// ─────────────────────────────────────────────────────────────────────
// /help text. Lists ONLY Scope A commands. Do not add /compact, /halt
// here — they belong to Scope B and grep checks enforce their absence.
// ─────────────────────────────────────────────────────────────────────

// Рой на Codex: входящие уходят в драйвер app-server (он ставит приёмник), а не в
// канал Claude Code. Этим же признаком тексты команд выбирают формулировку.
function codexHarness(): boolean {
  return inboundSinkActive()
}

function helpText(): string {
  const codex = codexHarness()
  const goalLine = codex
    ? '<code>/goal текст</code> — цель на много шагов; <code>/goal</code> — состояние; '
      + '<code>/goal pause|resume|clear</code>\n'
    : ''
  const stopNote = codex
    ? '<i>примечание: /stop прерывает текущий ход агента сразу.</i>'
    : '<i>примечание: /stop — best-effort: плагин передаёт сигнал остановки через '
      + 'канал, но не может гарантировать прерывание посреди вызова инструмента.</i>'
  return (
    '<b>команды</b>\n\n'
    + '<code>/help</code> — эта справка\n'
    + '<code>/status</code> — снимок плагина и сессии\n'
    + '<code>/doctor</code> — проверить агента и починить, если сломан\n'
    + '<code>/stop</code> — остановить текущую задачу агента\n'
    + goalLine
    + '<code>/reset</code> — начать сессию с чистого контекста, память сохраняется\n'
    + '<code>/provider</code> — на каком ИИ сейчас агенты (Claude или GPT)\n\n'
    + stopNote
  )
}

// На каком ИИ сейчас работают агенты и как переключить. Отчёт, а не исполнение:
// переключение останавливает и перезапускает ВСЕХ агентов (включая сессию, где живёт
// этот плагин) и может требовать интерактивного входа в подписку — запускать его из
// бота нельзя, он убил бы собственную сессию. Текст — для нетехнического клиента:
// значения Claude/GPT, без слов «харнес»/«рой». Текущий ИИ читаем из того же признака,
// что и /help//stop (активный приёмник драйвера ⇒ GPT/codex).
// Откуда root собирает копию роя (пишет install.sh, читать может любой).
const RUNTIME_CONF = '/etc/labops/runtime.conf'
const SWITCH_SCRIPT = 'orchestration/switch-harness.sh'
// Путь и id попадают в команду для терминала: только то, что не требует кавычек.
const SAFE_PATH_RE = /^\/[A-Za-z0-9._/-]+$/
const AGENT_ID_RE = /^[a-z0-9][a-z0-9-]*$/

function readTextOrEmpty(path: string): string {
  try {
    return readFileSync(path, 'utf8')
  } catch {
    return ''
  }
}

/**
 * Каталог agent-architecture, из которого сработает switch-harness.sh; пусто — не найден.
 * Сначала полный checkout из runtime.conf: в копии /opt нет pii-proxy, и перевод на codex
 * оттуда падает, если маскирование ещё не ставили. Затем каталог, из которого запущен агент
 * (LABOPS_AGENT_ARCH_DIR из session-exec.sh), — для серверов без копии.
 */
export function resolveSwitchDir(env: NodeJS.ProcessEnv = process.env): string {
  const conf = readTextOrEmpty(env.LABOPS_RUNTIME_CONF ?? RUNTIME_CONF)
  const source = [...conf.matchAll(/^SOURCE="?([^"\n]*)"?$/gm)].at(-1)?.[1] ?? ''
  const candidates = [
    source.length > 0 ? `${source}/agent-architecture` : '',
    env.LABOPS_AGENT_ARCH_DIR ?? '',
  ]
  return candidates.find(
    (dir) => SAFE_PATH_RE.test(dir) && existsSync(`${dir}/${SWITCH_SCRIPT}`),
  ) ?? ''
}

/**
 * id агента, если переводить надо только его, иначе пусто. Пока в swarm.env у кого-то есть
 * свой харнес (HARNESS_AGENT_<ID>), перевод всего роя switch-harness.sh отклоняет.
 */
function resolveSwitchAgent(env: NodeJS.ProcessEnv): string {
  const id = (env.AGENT_ID ?? '').toLowerCase()
  const lab = resolveLabDir(env)
  if (lab.length === 0 || !AGENT_ID_RE.test(id)) return ''
  const swarmEnv = readTextOrEmpty(`${lab}/shared/swarm.env`)
  return /^[ \t]*HARNESS_AGENT_[A-Z0-9_]+=/m.test(swarmEnv) ? id : ''
}

// Короткий вид пути для команды: ~ раскроет сама оболочка.
function shortenHome(dir: string, env: NodeJS.ProcessEnv): string {
  const home = env.HOME ?? ''
  return home.length > 0 && dir.startsWith(`${home}/`) ? `~${dir.slice(home.length)}` : dir
}

function providerText(env: NodeJS.ProcessEnv = process.env): string {
  const codex = codexHarness()
  const currentName = codex ? 'GPT' : 'Claude'
  const targetName = codex ? 'Claude' : 'GPT'
  const targetArg = codex ? 'claude' : 'codex'    // аргумент скрипта остаётся техническим
  const head = `сейчас: <code>${currentName}</code>\n\n`
  const dir = resolveSwitchDir(env)
  if (dir.length === 0) {
    return head + `переключение на <code>${targetName}</code> на этом сервере не установлено.`
  }
  const agent = resolveSwitchAgent(env)
  const agentArg = agent.length > 0 ? ` --agent ${agent}` : ''
  const restartNote = agent.length > 0
    ? 'команда переводит только этого агента и перезапускает его.'
    : 'смена перезапускает агентов, включая этого.'
  return (
    head
    + `переключить на <code>${targetName}</code> — одной командой:\n`
    + `<pre>cd ${shortenHome(dir, env)}\nbash ${SWITCH_SCRIPT} ${targetArg}${agentArg}</pre>\n\n`
    + '<i>настройки и память агентов сохраняются; переписка начнётся заново. '
    + `Отсюда не переключаю: ${restartNote}</i>`
  )
}

// Public so server.ts can feed the SAME list to bot.api.setMyCommands and
// Telegram autocomplete stays in sync with what the parser actually accepts.
export interface BotCommandSpec {
  command: string
  description: string
}
export const BOT_COMMANDS: ReadonlyArray<BotCommandSpec> = [
  { command: 'help', description: 'справка по командам' },
  { command: 'status', description: 'снимок плагина и сессии' },
  { command: 'doctor', description: 'проверить и починить агента' },
  { command: 'stop', description: 'остановить текущую задачу агента' },
  { command: 'reset', description: 'очистить контекст сессии' },
  { command: 'provider', description: 'на каком ИИ сейчас агенты (Claude или GPT)' },
]

const CODEX_BOT_COMMANDS: ReadonlyArray<BotCommandSpec> = [
  { command: 'goal', description: 'цель на много шагов: задать, пауза, состояние' },
]

/**
 * Меню команд бота для харнеса.
 *
 * @param codex - Агент работает на Codex.
 * @returns BOT_COMMANDS, на Codex дополненный /goal.
 */
export function botCommands(codex: boolean): ReadonlyArray<BotCommandSpec> {
  return codex ? [...BOT_COMMANDS, ...CODEX_BOT_COMMANDS] : BOT_COMMANDS
}

function statusText(ctx: OobContext): string {
  const lines: string[] = ['<b>статус</b>']
  if (ctx.botId !== undefined) {
    lines.push(`bot_id: <code>${escapeHtml(String(ctx.botId))}</code>`)
  }
  if (ctx.stateDir) {
    lines.push(`state_dir: <code>${escapeHtml(ctx.stateDir)}</code>`)
  }
  lines.push(`allowed_user: <code>${escapeHtml(ctx.senderId)}</code>`)

  if (ctx.pollerStatus) {
    const ps = ctx.pollerStatus()
    const off = ps.offset === undefined ? '—' : String(ps.offset)
    lines.push(`update_offset: <code>${escapeHtml(off)}</code>`)
    if (ps.lastError) {
      lines.push(`poller_error: <code>${escapeHtml(ps.lastError)}</code>`)
    }
  }

  if (ctx.statusManager) {
    const active = ctx.statusManager.isActive(ctx.chatId) ? 'active' : 'idle'
    lines.push(`status_manager: <code>${active}</code>`)
  }

  if (ctx.webhookStatus) {
    const ws = ctx.webhookStatus()
    const w = ws.enabled ? `on:${ws.port}` : 'off'
    lines.push(`webhook: <code>${w}</code>`)
  }

  return lines.join('\n')
}

// Путь файла-заявки для watchdog. ДОЛЖЕН совпадать с _doctor_state_dir из
// agent-architecture/orchestration/lib/doctor-request.sh — контракт живёт в двух
// языках, и расхождение сделало бы /doctor тихо неработающим (заявка легла бы
// туда, куда никто не смотрит). Пусто ⇒ команда недоступна.
export function resolveDoctorRequestPath(
  env: NodeJS.ProcessEnv = process.env,
): string {
  return resolveStateRequestPath('doctor.request', env)
}

// Заявка на сброс сессии. ДОЛЖНА совпадать с reset_request_path из
// agent-architecture/orchestration/lib/session-reset.sh.
export function resolveResetRequestPath(
  env: NodeJS.ProcessEnv = process.env,
): string {
  return resolveStateRequestPath('reset.request', env)
}

function resolveLabDir(env: NodeJS.ProcessEnv): string {
  return env.CLAUDE_LAB ?? (env.HOME !== undefined ? `${env.HOME}/.claude-lab` : '')
}

function resolveStateRequestPath(file: string, env: NodeJS.ProcessEnv): string {
  const id = env.AGENT_ID ?? env.TELEGRAM_MEMORY_AGENT_LABEL ?? ''
  if (id.length === 0) return ''
  const lab = resolveLabDir(env)
  if (lab.length === 0) return ''
  return `${lab}/shared/state/${id.toLowerCase()}/${file}`
}

function escapeHtml(s: string): string {
  return s
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
}

// ─────────────────────────────────────────────────────────────────────
// Main dispatcher. Pure data — caller actually issues sendMessage and
// channel notification calls based on the OobResult. This keeps the
// function trivially testable.
// ─────────────────────────────────────────────────────────────────────

export async function handleOobCommand(
  parsed: ParsedOobCommand,
  ctx: OobContext,
): Promise<OobResult> {
  const baseMeta: Record<string, string> = {
    source: 'telegram',
    chat_id: ctx.chatId,
    user_id: ctx.senderId,
    ts: new Date().toISOString(),
    command: parsed.name,
  }

  switch (parsed.name) {
    case 'help': {
      ctx.log.info('oob /help', { chat_id: ctx.chatId })
      return {
        handled: true,
        command: 'help',
        replyToTelegram: { text: helpText(), parseMode: 'HTML' },
      }
    }

    case 'status': {
      ctx.log.info('oob /status', { chat_id: ctx.chatId })
      return {
        handled: true,
        command: 'status',
        replyToTelegram: { text: statusText(ctx), parseMode: 'HTML' },
      }
    }

    case 'doctor': {
      ctx.log.info('oob /doctor', { chat_id: ctx.chatId })
      // Сами не диагностируем и тем более не чиним: плагин живёт ВНУТРИ сессии
      // агента, а починка может её перезапустить — тогда ответ отправлять будет
      // уже некому. Кладём заявку, исполняет и отвечает watchdog (внешний
      // супервизор). Claude при этом не будим: команда про агента, не для него.
      if (ctx.doctorRequestPath === undefined || ctx.doctorRequestPath === '') {
        return {
          handled: true,
          command: 'doctor',
          replyToTelegram: {
            text: 'Проверять некому: агент запущен без надзора.',
            parseMode: 'HTML',
          },
        }
      }
      return {
        handled: true,
        command: 'doctor',
        writeRequest: { path: ctx.doctorRequestPath, chatId: ctx.chatId },
        replyToTelegram: { text: '🩺 Проверяю агента, скоро отвечу.' },
        replyOnWriteFailure: { text: 'Не смог позвать доктора — надзор недоступен.' },
      }
    }

    case 'stop': {
      ctx.log.info('oob /stop', { chat_id: ctx.chatId })
      // Cancel any active status — the user explicitly asked to halt, so
      // leaving "Печатает..." pulsing while we wait for Claude to notice
      // the channel event would be confusing. Best-effort: errors in cancel
      // are swallowed inside the manager.
      if (ctx.statusManager && ctx.statusManager.isActive(ctx.chatId)) {
        try {
          await ctx.statusManager.cancel(ctx.chatId, 'user stop')
        } catch (err) {
          ctx.log.warn('oob /stop status cancel failed', {
            chat_id: ctx.chatId,
            error: err instanceof Error ? err.message : String(err),
          })
        }
      }
      return {
        handled: true,
        command: 'stop',
        replyToTelegram: {
          text: codexHarness()
            ? '<b>stop</b> — прерываю текущий ход агента.'
            : '<b>stop</b> — запрос принят. Claude увидит сигнал остановки при следующем чтении канала.',
          parseMode: 'HTML',
        },
        notifyChannel: {
          content: '/stop',
          meta: baseMeta,
        },
      }
    }

    case 'goal': {
      // Текст цели в журнал не пишем: в нём может быть что угодно.
      ctx.log.info('oob /goal', { chat_id: ctx.chatId })
      if (!codexHarness()) {
        return {
          handled: true,
          command: 'goal',
          replyToTelegram: {
            text: '<b>goal</b> — из Telegram на Claude не поддерживается: команды Claude Code '
              + 'разбирает только его собственный интерфейс, а сюда приходит обычный текст. '
              + 'Опишите задачу обычным сообщением.',
            parseMode: 'HTML',
          },
        }
      }
      // Без ответа здесь: состояние цели знает только драйвер, он и отвечает.
      return {
        handled: true,
        command: 'goal',
        notifyChannel: { content: parsed.args, meta: baseMeta },
      }
    }

    case 'reset': {
      // Без подтверждения: /reset и /reset force делают одно и то же.
      ctx.log.info('oob /reset', { chat_id: ctx.chatId })
      // Модель не будим: команда про сессию, а не для неё. «Сброшено» ответит
      // watchdog после фактического /clear, здесь только подтверждаем приём.
      if (ctx.resetRequestPath === undefined || ctx.resetRequestPath === '') {
        return {
          handled: true,
          command: 'reset',
          replyToTelegram: { text: 'Сбросить некому: агент запущен без надзора.' },
        }
      }
      return {
        handled: true,
        command: 'reset',
        writeRequest: { path: ctx.resetRequestPath, chatId: ctx.chatId },
        replyToTelegram: {
          text: '🔄 Сброшу сессию, как только агент закончит текущий ответ, и напишу.',
        },
        replyOnWriteFailure: { text: 'Не смог передать сброс — надзор недоступен.' },
      }
    }

    case 'provider': {
      ctx.log.info('oob /provider', { chat_id: ctx.chatId })
      // Чистый отчёт: не будим модель и ничего не исполняем (см. providerText).
      return {
        handled: true,
        command: 'provider',
        replyToTelegram: { text: providerText(), parseMode: 'HTML' },
      }
    }
  }
}

// ─────────────────────────────────────────────────────────────────────
// Convenience side-effect runner used by handlers.ts. Keeps the wiring
// in one place: send the Telegram reply (if any) and emit the channel
// notification (if any). Errors during the Telegram send are logged but
// never thrown — a /help send-failure must not crash the update loop.
// ─────────────────────────────────────────────────────────────────────

export async function executeOobResult(
  result: OobResult,
  ctx: OobContext,
  server: Server,
): Promise<void> {
  // Заявка пишется ПЕРЕД ответом: иначе оператор получил бы «скоро отвечу» на
  // проверку, которая не запустилась.
  let reply = result.replyToTelegram
  if (result.writeRequest) {
    const { path: reqPath, chatId } = result.writeRequest
    try {
      await mkdir(dirname(reqPath), { recursive: true })
      await writeFile(reqPath, chatId, 'utf8')
    } catch (err) {
      ctx.log.warn('watchdog request write failed', {
        command: result.command,
        error: err instanceof Error ? err.message : String(err),
      })
      reply = result.replyOnWriteFailure ?? reply
    }
  }
  if (reply) {
    try {
      await ctx.telegramApi.sendMessage(ctx.chatId, reply.text, {
        ...(reply.parseMode !== undefined
          ? { parse_mode: reply.parseMode }
          : {}),
      })
    } catch (err) {
      ctx.log.warn('oob reply send failed', {
        command: result.command,
        error: err instanceof Error ? err.message : String(err),
      })
    }
  }
  if (result.notifyChannel) {
    const event: ChannelEvent = {
      content: result.notifyChannel.content,
      meta: result.notifyChannel.meta,
    }
    await sendChannelNotification(server, event, ctx.log)
  }
}
