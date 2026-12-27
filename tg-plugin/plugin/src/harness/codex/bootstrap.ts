// Сборка драйвера Codex из зависимостей плагина (server.ts): Telegram, статус, вопросы
// кнопками, хуки памяти. Здесь только связывание; логика — в driver.ts.

import type { ElicitationRequest, ElicitationResult } from '../../channel/elicitation.js'
import { createHash } from 'crypto'
import { existsSync, readdirSync, readFileSync } from 'fs'
import { dirname, join } from 'path'

import type { Logger } from '../../log.js'
import { ClaudeHookPayloadSchema } from '../../schemas.js'
import {
  CodexDriver,
  CONTEXT_ROTATE_BYTES_ENV,
  CONTEXT_ROTATE_TURNS_ENV,
  DONE_REACTION,
  READ_REACTION,
  ITEM_STALL_ENV,
  TURN_STALL_ENV,
  USAGE_LIMIT_BUFFER_ENV,
  USAGE_LIMIT_FALLBACK_ENV,
  USAGE_LIMIT_TZ_OFFSET_ENV,
  type ElicitationMode,
  type PiiMode,
} from './driver.js'
import { goalBudgetFromEnv } from './goals.js'
import { CHANNEL_SERVER_NAME } from './events.js'
import { CHANNEL_TOKEN_ENV, MCP_HTTP_PATH } from './mcp-http.js'
import { rebuildAgentsMd, runMemoryHook } from './memory-hooks.js'
import { probeHookCommand, REQUIRED_HOOK_ENV } from './required-hook.js'
import { spawnAppServer } from './rpc.js'

/** Переменная окружения: какой харнес у роя (её ставит watchdog из swarm.env). */
export const HARNESS_ENV = 'LABOPS_HARNESS'
/** Путь к бинарю codex (закреплённая версия из установщика); по умолчанию — из PATH. */
export const CODEX_BIN_ENV = 'CODEX_BIN'
/** Файл режима pii-proxy агента (proxy|direct): его путь передаёт session-exec.sh. */
export const PII_MODE_FILE_ENV = 'LABOPS_PII_MODE_FILE'
/** Провайдер модели агента в config.toml (шаблон agent-template/templates/codex). */
export const PII_MODEL_PROVIDER = 'labops-pii'
/**
 * Адрес бэкенда для режима напрямую: туда же ходит сам pii-proxy (его upstream chatgpt.com, путь
 * как есть), вход ChatGPT тот же. Меняется только base_url провайдера, не сам провайдер: Codex
 * не даёт продолжить нить с другим провайдером («Cannot change this thread's model provider …
 * on resume», проверено на 0.171.0), а с тем же id нить продолжается и ходит по новому адресу.
 */
export const DIRECT_BACKEND_URL = 'https://chatgpt.com/backend-api/codex'
/** Секреты плагина, которые не должны попасть в окружение codex (и в его shell-команды). */
export const SECRETS_NOT_FOR_CODEX = [
  'TELEGRAM_BOT_TOKEN',
  'TELEGRAM_WEBHOOK_TOKEN',
  'VOICE_TRANSCRIBER_TOKEN',
  'SUPPORT_FOLLOWUP_TOKEN',
  'SUPPORT_REPLY_TOKEN',
] as const

/** Файлы инструкций, которые Codex читает при создании нити (имя в CODEX_HOME и в cwd). */
export const INSTRUCTION_FILES = ['AGENTS.override.md', 'AGENTS.md'] as const

/**
 * Отпечаток инструкций нити: sha256 по AGENTS.md рабочей папки и глобальным файлам
 * инструкций в CODEX_HOME (каких нет — пропускаются). Сохраняется для старых версий плагина:
 * новая сравнивает только stableInstructionsHash.
 *
 * @param workspace Рабочая папка агента.
 * @param codexHome CODEX_HOME агента; пусто — только рабочая папка.
 * @param normalize Что сделать с текстом файла перед подсчётом.
 */
export function instructionsHash(
  workspace: string,
  codexHome: string,
  normalize: (body: string) => string = body => body,
): string {
  const h = createHash('sha256')
  const files = [
    ...(codexHome !== '' ? INSTRUCTION_FILES.map(name => join(codexHome, name)) : []),
    join(workspace, 'AGENTS.md'),
  ]
  for (const path of files) {
    let body: string
    try {
      body = readFileSync(path, 'utf8')
    } catch {
      continue
    }
    h.update(path).update('\0').update(normalize(body)).update('\0')
  }
  return h.digest('hex')
}

/** Файлы памяти, вставленные в AGENTS.md сборщиком codex_workspace.py (строки @core/passive/…). */
const MEMORY_BLOCK = /<!-- begin (core\/passive\/\S+) -->\n[\s\S]*?\n<!-- end \1 -->/g
/** Тот же импорт, пока файла памяти нет: его появление — тоже не смена инструкций. */
const MEMORY_IMPORT = /^@(core\/passive\/\S+)[ \t]*$/gm

/**
 * Отпечаток инструкций без памяти. Решения и предпочтения агент дописывает сам, обычно раз в
 * день: по отпечатку всего AGENTS.md каждый такой перезапуск обрывал разговор.
 *
 * @param workspace Рабочая папка агента.
 * @param codexHome CODEX_HOME агента; пусто — только рабочая папка.
 */
export function stableInstructionsHash(workspace: string, codexHome: string): string {
  return instructionsHash(workspace, codexHome, body =>
    body.replace(MEMORY_BLOCK, '<!-- $1 -->').replace(MEMORY_IMPORT, '<!-- $1 -->'),
  )
}

/**
 * Предел молчания хода из окружения (секунды → мс). Пусто или не положительное целое —
 * undefined (умолчание драйвера).
 */
export function turnStallFromEnv(env: NodeJS.ProcessEnv): number | undefined {
  return secondsFromEnv(env, TURN_STALL_ENV)
}

/** Предел молчания при незавершённом элементе хода из окружения (секунды → мс). */
export function itemStallFromEnv(env: NodeJS.ProcessEnv): number | undefined {
  return secondsFromEnv(env, ITEM_STALL_ENV)
}

/** Запас к времени снятия лимита перед авто-повтором из окружения (секунды → мс). */
export function limitBufferFromEnv(env: NodeJS.ProcessEnv): number | undefined {
  return secondsFromEnv(env, USAGE_LIMIT_BUFFER_ENV)
}

/** Отложенный повтор при неизвестном времени снятия лимита из окружения (секунды → мс). */
export function limitFallbackFromEnv(env: NodeJS.ProcessEnv): number | undefined {
  return secondsFromEnv(env, USAGE_LIMIT_FALLBACK_ENV)
}

/** Смещение пояса (минуты) для разбора «try again at H:MM» из окружения; пусто — undefined. */
export function limitTzOffsetFromEnv(env: NodeJS.ProcessEnv): number | undefined {
  const raw = env[USAGE_LIMIT_TZ_OFFSET_ENV]
  if (raw === undefined || !/^-?\d+$/.test(raw.trim())) return undefined
  return Number.parseInt(raw.trim(), 10)
}

function secondsFromEnv(env: NodeJS.ProcessEnv, name: string): number | undefined {
  const raw = env[name]
  if (raw === undefined || !/^\d+$/.test(raw.trim())) return undefined
  const sec = Number.parseInt(raw.trim(), 10)
  return sec > 0 ? sec * 1000 : undefined
}

/** Неотрицательное целое из окружения; 0 допустим (отключает свой порог ротации). */
function nonNegIntFromEnv(env: NodeJS.ProcessEnv, name: string): number | undefined {
  const raw = env[name]
  if (raw === undefined || !/^\d+$/.test(raw.trim())) return undefined
  return Number.parseInt(raw.trim(), 10)
}

/** Порог ротации нити по числу ходов из окружения (0 — выключить ротацию по ходам). */
export function rotateTurnsFromEnv(env: NodeJS.ProcessEnv): number | undefined {
  return nonNegIntFromEnv(env, CONTEXT_ROTATE_TURNS_ENV)
}

/** Порог ротации нити по размеру журнала (байт) из окружения (0 — выключить ротацию по размеру). */
export function rotateBytesFromEnv(env: NodeJS.ProcessEnv): number | undefined {
  return nonNegIntFromEnv(env, CONTEXT_ROTATE_BYTES_ENV)
}

/** Переменная окружения: режим запросов MCP elicitation (off | on | strict). */
export const ELICITATION_MODE_ENV = 'LABOPS_CODEX_ELICITATION'

/** Режим запросов MCP elicitation из окружения; пусто или неизвестное значение — off. */
export function elicitationModeFromEnv(env: NodeJS.ProcessEnv): ElicitationMode {
  const raw = env[ELICITATION_MODE_ENV]?.trim()
  return raw === 'on' || raw === 'strict' ? raw : 'off'
}

/** Рой работает на Codex. */
export function codexHarnessEnabled(env: NodeJS.ProcessEnv = process.env): boolean {
  return env[HARNESS_ENV] === 'codex'
}

/** Инструкции MCP-сервера канала для Codex: ответ — финальное сообщение хода. */
export const CODEX_CHANNEL_INSTRUCTIONS = [
  'Messages from Telegram arrive as turns: <channel source="telegram" chat_id="..." message_id="..." user="..." ts="...">.',
  'Your final message of the turn is delivered to that chat automatically — that is the answer.',
  'Use reply (pass chat_id back) only for progress notes during long work and for files (files: ["/abs/path"]);',
  'do not repeat in the final message what reply already sent. Photos arrive as <media kind="photo" local_path="...">',
  '— read the file. Other attachments: call download_attachment with file_id and chat_id, then read the returned path.',
  'Telegram exposes no history — ask the user to paste earlier context if you need it.',
  'When you need something from the operator, ask in a plain message — never as buttons or a menu. List any',
  'choices in words in that message. The operator answers in their own words as the next message. Ask one',
  'thing at a time and wait for the reply before continuing; do not use request_user_input tools to present',
  'choices as buttons.',
].join('\n')

/** Выключатель прямого подключения сервисов (значение off). */
export const DIRECT_CONNECT_ENV = 'LABOPS_DIRECT_CONNECT'
/** Метка для агента: в сессии есть мост прямого подключения. */
export const DIRECT_BRIDGE_ENV = 'LABOPS_DIRECT_BRIDGE'
/** Имя MCP-сервера моста в настройках codex. */
export const DIRECT_BRIDGE_SERVER = 'connect'
/** Путь моста внутри рабочей папки агента. */
const DIRECT_BRIDGE_REL = join('skills', 'connect-service', 'scripts', 'direct_bridge.py')
/** Подпуть папки с ключами прямых подключений (в рабочей папке и в общей части роя). */
const DIRECT_SECRETS_DIR = 'connect-direct'

/** Запуск моста: команда и аргументы для `mcp_servers.connect`. */
export interface BridgeSpec {
  command: string
  args: string[]
}

/** Папка роя: CLAUDE_LAB, иначе два уровня вверх от рабочей папки (`<lab>/<agent>/.claude`). */
export function labDir(workspace: string, env: NodeJS.ProcessEnv): string {
  const fromEnv = env.CLAUDE_LAB
  if (fromEnv !== undefined && fromEnv !== '') return fromEnv
  return dirname(dirname(workspace))
}

/** Есть ли в папке хотя бы один файл `*.json`; ошибка чтения — нет. */
function hasJsonConnection(dir: string): boolean {
  try {
    return readdirSync(dir).some(name => name.endsWith('.json'))
  } catch {
    return false
  }
}

/**
 * Умеет ли эта сессия мост: файл моста есть и выключатель не off. Подключений ещё может не быть:
 * по этому признаку агент решает, предлагать ли прямой путь для первого сервиса.
 *
 * @param workspace Рабочая папка агента.
 * @param env Окружение плагина.
 */
export function directBridgeAvailable(workspace: string, env: NodeJS.ProcessEnv): boolean {
  return env[DIRECT_CONNECT_ENV] !== 'off' && existsSync(join(workspace, DIRECT_BRIDGE_REL))
}

/**
 * Нужен ли мост прямого подключения: файл моста есть, выключатель не off и есть хоть одно
 * подключение (личное или общее). Проверка идёт при каждом вызове: после подключения сервиса
 * app-server перезапускается, и мост должен появиться. Истёкшее подключение тоже считается:
 * мост сообщит о новой ссылке. Любой сбой чтения — моста нет.
 *
 * @param workspace Рабочая папка агента.
 * @param env Окружение плагина.
 * @returns Описание запуска моста или undefined.
 */
export function directBridgeSpec(
  workspace: string,
  env: NodeJS.ProcessEnv,
): BridgeSpec | undefined {
  if (!directBridgeAvailable(workspace, env)) return undefined
  const bridge = join(workspace, DIRECT_BRIDGE_REL)
  const lab = labDir(workspace, env)
  const found =
    hasJsonConnection(join(workspace, 'secrets', DIRECT_SECRETS_DIR)) ||
    hasJsonConnection(join(lab, 'shared', 'secrets', DIRECT_SECRETS_DIR))
  if (!found) return undefined
  return { command: 'python3', args: [bridge, '--workspace', workspace, '--lab', lab] }
}

/**
 * Окружение для codex app-server: без секретов плагина, с токеном MCP канала. Метка моста
 * ставится, когда сессия его умеет (directBridgeAvailable), иначе унаследованная убирается.
 */
export function codexChildEnv(
  env: NodeJS.ProcessEnv,
  channelToken: string,
  bridgeAvailable = false,
): NodeJS.ProcessEnv {
  const out: NodeJS.ProcessEnv = { ...env }
  for (const key of SECRETS_NOT_FOR_CODEX) delete out[key]
  out[CHANNEL_TOKEN_ENV] = channelToken
  delete out[DIRECT_BRIDGE_ENV]
  if (bridgeAvailable) out[DIRECT_BRIDGE_ENV] = '1'
  return out
}

/**
 * Аргументы app-server: MCP канала по HTTP на внутреннем порту плагина. Через прокси (норма)
 * аргументы прежние; напрямую — плюс адрес бэкенда вместо pii-proxy для провайдера агента.
 */
export function appServerArgs(
  host: string,
  port: number,
  mode: PiiMode = 'proxy',
  bridge?: BridgeSpec,
): string[] {
  const url = `http://${host}:${port}${MCP_HTTP_PATH}`
  const args = [
    'app-server',
    '-c',
    `mcp_servers.${CHANNEL_SERVER_NAME}.url=${JSON.stringify(url)}`,
    '-c',
    `mcp_servers.${CHANNEL_SERVER_NAME}.bearer_token_env_var=${JSON.stringify(CHANNEL_TOKEN_ENV)}`,
  ]
  if (mode === 'direct') {
    const key = `model_providers.${PII_MODEL_PROVIDER}.base_url`
    args.push('-c', `${key}=${JSON.stringify(DIRECT_BACKEND_URL)}`)
  }
  if (bridge !== undefined) {
    const base = `mcp_servers.${DIRECT_BRIDGE_SERVER}`
    args.push('-c', `${base}.command=${JSON.stringify(bridge.command)}`)
    args.push('-c', `${base}.args=${JSON.stringify(bridge.args)}`)
  }
  return args
}

/**
 * Читатель режима pii-proxy из файла агента. Файла нет или в нём не direct — через прокси:
 * обход прокси включается только явной записью watchdog/start-agent.
 *
 * @param path Путь файла режима; пусто — режим всегда «через прокси».
 */
export function piiModeReader(path: string): () => PiiMode {
  return () => {
    if (path === '') return 'proxy'
    try {
      return readFileSync(path, 'utf8').trim() === 'direct' ? 'direct' : 'proxy'
    } catch {
      return 'proxy'
    }
  }
}

export interface CodexBootstrapDeps {
  workspace: string
  stateRoot: string
  webhookHost: string
  webhookPort: number
  channelToken: string
  log: Logger
  /** Событие хука → статус/прогресс/память (dispatchHookPayload). */
  dispatchHook: (payload: ReturnType<typeof ClaudeHookPayloadSchema.parse>) => Promise<void>
  /** Отправка текста оператору тем же путём, что инструмент reply. */
  sendReply: (chatId: string, text: string) => Promise<void>
  react: (chatId: string, messageId: number, emoji: string) => Promise<void>
  /** Релей запросов MCP elicitation; не задан — запросы отклоняются. */
  elicit?: (req: ElicitationRequest, chatId: string, signal: AbortSignal) => Promise<ElicitationResult>
  /** Личка оператора для предупреждений драйвера; не задана — только журнал. */
  operatorChatId?: string
  env?: NodeJS.ProcessEnv
}

/**
 * Собрать драйвер Codex.
 */
export function createCodexDriver(deps: CodexBootstrapDeps): CodexDriver {
  const env = deps.env ?? process.env
  const bin = env[CODEX_BIN_ENV] !== undefined && env[CODEX_BIN_ENV] !== '' ? env[CODEX_BIN_ENV] : 'codex'
  const modeFile = env[PII_MODE_FILE_ENV] ?? ''
  const turnStallMs = turnStallFromEnv(env)
  const itemStallMs = itemStallFromEnv(env)
  const limitRetryBufferMs = limitBufferFromEnv(env)
  const limitRetryFallbackMs = limitFallbackFromEnv(env)
  const limitTzOffsetMin = limitTzOffsetFromEnv(env)
  const rotateEveryTurns = rotateTurnsFromEnv(env)
  const rotateAtBytes = rotateBytesFromEnv(env)
  const codexHome = env.CODEX_HOME ?? ''
  const childEnv = codexChildEnv(env, deps.channelToken)
  const hookCommand = env[REQUIRED_HOOK_ENV]?.trim() ?? ''
  let driver: CodexDriver | undefined
  driver = new CodexDriver({
    workspace: deps.workspace,
    stateFile: join(deps.stateRoot, 'codex-thread.json'),
    queueFile: join(deps.stateRoot, 'codex-queue.json'),
    log: deps.log,
    identityHash: () => stableInstructionsHash(deps.workspace, codexHome),
    fullIdentityHash: () => instructionsHash(deps.workspace, codexHome),
    elicitationMode: elicitationModeFromEnv(env),
    ...(hookCommand !== ''
      ? {
          requiredHook: {
            command: hookCommand,
            probe: () =>
              probeHookCommand(hookCommand, { cwd: deps.workspace, env: childEnv }),
          },
        }
      : {}),
    ...(turnStallMs !== undefined ? { turnStallMs } : {}),
    ...(itemStallMs !== undefined ? { itemStallMs } : {}),
    ...(limitRetryBufferMs !== undefined ? { limitRetryBufferMs } : {}),
    ...(limitRetryFallbackMs !== undefined ? { limitRetryFallbackMs } : {}),
    ...(limitTzOffsetMin !== undefined ? { limitTzOffsetMin } : {}),
    ...(rotateEveryTurns !== undefined ? { rotateEveryTurns } : {}),
    ...(rotateAtBytes !== undefined ? { rotateAtBytes } : {}),
    goalBudgetTokens: goalBudgetFromEnv(env),
    ...(modeFile !== '' ? { piiMode: piiModeReader(modeFile) } : {}),
    connect: mode => {
      // Мост проверяется при каждом запуске app-server: после подключения сервиса он
      // перезапускается, и мост должен появиться (или пропасть при выключателе).
      const bridge = directBridgeSpec(deps.workspace, env)
      return spawnAppServer({
        bin,
        args: appServerArgs(deps.webhookHost, deps.webhookPort, mode, bridge),
        cwd: deps.workspace,
        env: codexChildEnv(
          env,
          deps.channelToken,
          directBridgeAvailable(deps.workspace, env),
        ),
        onStderr: line => deps.log.debug('codex', { line: line.slice(0, 500) }),
      })
    },
    effects: {
      status: async payload => {
        const parsed = ClaudeHookPayloadSchema.safeParse(payload)
        if (!parsed.success) {
          deps.log.debug('codex status event rejected by schema', { hook: String(payload.hook_event_name) })
          return
        }
        await deps.dispatchHook(parsed.data)
      },
      deliverFinal: (chatId, text) => deps.sendReply(chatId, text),
      memory: (hook, payload) => runMemoryHook(deps.workspace, hook, payload, childEnv),
      rebuildIdentity: async () => {
        if (!(await rebuildAgentsMd(deps.workspace, childEnv))) {
          deps.log.warn('codex identity script missing — AGENTS.md left as installed')
        }
      },
      ...(deps.elicit !== undefined ? { elicit: deps.elicit } : {}),
      markRead: (chatId, messageId) => deps.react(chatId, messageId, READ_REACTION),
      markDone: (chatId, messageId) => deps.react(chatId, messageId, DONE_REACTION),
      notifyOperator: async text => {
        if (deps.operatorChatId === undefined) {
          deps.log.warn('codex operator notice skipped: no operator chat', { text: text.slice(0, 200) })
          return
        }
        await deps.sendReply(deps.operatorChatId, text)
      },
    },
  })
  return driver
}
