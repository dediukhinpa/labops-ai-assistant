import { afterEach, beforeEach, describe, expect, test } from 'bun:test'

import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

import {
  BOT_COMMANDS,
  botCommands,
  executeOobResult,
  handleOobCommand,
  parseOobCommand,
  resolveDoctorRequestPath,
  resolveResetRequestPath,
  type OobContext,
} from '../../src/commands/oob.js'
import type { AppConfig } from '../../src/config.js'
import type { Logger } from '../../src/log.js'
import type { TelegramApi } from '../../src/channel/tools.js'
import { setInboundSink } from '../../src/channel/notify.js'

function makeConfig(overrides: Partial<AppConfig> = {}): AppConfig {
  return {
    bot_id: 100000002,
    dm_only: true,
    allowed_user_ids: [100000001],
    allowed_chat_ids: [100000001],
    status: { enabled: true, interval_ms: 700, ttl_ms: 300_000, delete_on_complete: true, delete_on_expire: true, suppress_typing_bubble: false, show_activity: true },
    album: { flush_ms: 2000 },
    voice: { provider: 'local', language: 'ru' },
    webhook: { enabled: false, host: '127.0.0.1', port: 0 },
    permission_relay: {
      enabled: true,
      allowed_user_ids: [100000001],
      bash_only_proof: true,
    },
    commands: { help: true, status: true, stop: true, reset: true },
    memory: {
      enabled: false,
      source_tag: 'tg',
      max_active_bytes: 20480,
      trim_keep_lines: 600,
      buffer_ttl_ms: 5 * 60 * 1000,
      buffer_max_entries: 100,
    },
    progress: {
      enabled: true,
      edit_throttle_ms: 3000,
      recent_buffer: 10,
      session_ttl_ms: 600000,
    },
    task_mirror: {
      enabled: true,
      edit_throttle_ms: 3000,
      session_ttl_ms: 600000,
      collapse_completed_after: 5,
    },
    watcher: {
      enabled: true,
      debounce_ms: 10_000,
      busy_threshold_ms: 30_000,
    },
    tmux_mirror: { enabled: false, pane_target: '', poll_interval_ms: 5000, line_count: 50, hide_segments: ['boot_banner', 'inbound_warning', 'footer_hints', 'input_box'], mode: 'latest_inbound_only', max_lines: 14 },
    multichat: { enabled: false },
    ask_user_question: { enabled: false, timeout_ms: 300_000, max_preview_chars: 1000 },
    ...overrides,
  }
}

function makeLogger(): Logger {
  return {
    debug: () => {},
    info: () => {},
    warn: () => {},
    error: () => {},
  }
}

function makeTelegramApi(): TelegramApi {
  // /help and /status tests don't actually invoke handleOobCommand's side
  // effects on the API — the result object carries replyToTelegram and the
  // caller (executeOobResult / handlers.ts) issues sendMessage. We stub
  // every method to throw if accidentally invoked.
  const fail = (name: string) => {
    return (): never => {
      throw new Error(`unexpected TelegramApi call: ${name}`)
    }
  }
  return {
    sendMessage: fail('sendMessage') as TelegramApi['sendMessage'],
    editMessageText: fail('editMessageText') as TelegramApi['editMessageText'],
    setMessageReaction: fail(
      'setMessageReaction',
    ) as TelegramApi['setMessageReaction'],
    sendChatAction: fail('sendChatAction') as TelegramApi['sendChatAction'],
    sendDocument: fail('sendDocument') as TelegramApi['sendDocument'],
    sendPhoto: fail('sendPhoto') as TelegramApi['sendPhoto'],
    downloadFile: fail('downloadFile') as TelegramApi['downloadFile'],
    deleteMessage: fail('deleteMessage') as TelegramApi['deleteMessage'],
  }
}

function makeCtx(overrides: Partial<OobContext> = {}): OobContext {
  return {
    chatId: '100000001',
    senderId: '100000001',
    config: makeConfig(),
    telegramApi: makeTelegramApi(),
    log: makeLogger(),
    botId: 100000002,
    stateDir: '/tmp/state',
    ...overrides,
  }
}

// ─────────────────────────────────────────────────────────────────────
// parseOobCommand
// ─────────────────────────────────────────────────────────────────────

describe('parseOobCommand', () => {
  test('returns null on plain text', () => {
    expect(parseOobCommand('hello world')).toBeNull()
    expect(parseOobCommand('not a command')).toBeNull()
  })

  test('parses /help', () => {
    const r = parseOobCommand('/help')
    expect(r).not.toBeNull()
    expect(r!.name).toBe('help')
    expect(r!.args).toBe('')
    expect(r!.hasForceFlag).toBe(false)
  })

  test('parses /status@botname strips suffix', () => {
    const r = parseOobCommand('/status@labopscanarybot', 'labopscanarybot')
    expect(r).not.toBeNull()
    expect(r!.name).toBe('status')
  })

  test('parses /reset force with hasForceFlag=true', () => {
    const r = parseOobCommand('/reset force')
    expect(r).not.toBeNull()
    expect(r!.name).toBe('reset')
    expect(r!.args).toBe('force')
    expect(r!.hasForceFlag).toBe(true)
  })

  test('/new is no longer a command — it duplicated /reset', () => {
    expect(parseOobCommand('/new')).toBeNull()
    expect(parseOobCommand('/new force')).toBeNull()
    expect(BOT_COMMANDS.some((c) => c.command === 'new')).toBe(false)
  })

  test('parses unknown /foo as null', () => {
    expect(parseOobCommand('/foo')).toBeNull()
    expect(parseOobCommand('/compact')).toBeNull()
    expect(parseOobCommand('/halt')).toBeNull()
  })

  test('parses /stop case-insensitively (/STOP)', () => {
    const r = parseOobCommand('/STOP')
    expect(r).not.toBeNull()
    expect(r!.name).toBe('stop')
  })
})

// ─────────────────────────────────────────────────────────────────────
// handleOobCommand
// ─────────────────────────────────────────────────────────────────────

describe('handleOobCommand', () => {
  test('/help returns HTML reply listing commands, no channel notify', async () => {
    const parsed = parseOobCommand('/help')!
    const result = await handleOobCommand(parsed, makeCtx())
    expect(result.handled).toBe(true)
    expect(result.command).toBe('help')
    expect(result.notifyChannel).toBeUndefined()
    expect(result.replyToTelegram).toBeDefined()
    const text = result.replyToTelegram!.text
    expect(result.replyToTelegram!.parseMode).toBe('HTML')
    // Lists all 5 Scope A commands.
    expect(text).toContain('/help')
    expect(text).toContain('/status')
    expect(text).toContain('/stop')
    expect(text).toContain('/reset')
    expect(text).not.toContain('/new')
    // Scope B commands explicitly absent.
    expect(text).not.toContain('/compact')
    expect(text).not.toContain('/halt')
  })

  test('/status includes bot_id state_dir allowed_user', async () => {
    const parsed = parseOobCommand('/status')!
    const result = await handleOobCommand(
      parsed,
      makeCtx({
        botId: 100000002,
        stateDir: '/var/lib/canary',
        senderId: '100000001',
      }),
    )
    expect(result.notifyChannel).toBeUndefined()
    expect(result.replyToTelegram).toBeDefined()
    const text = result.replyToTelegram!.text
    expect(text).toContain('100000002')
    expect(text).toContain('/var/lib/canary')
    expect(text).toContain('100000001')
  })

  test('/status includes status_manager and webhook info when supplied', async () => {
    const parsed = parseOobCommand('/status')!
    const result = await handleOobCommand(
      parsed,
      makeCtx({
        statusManager: {
          isActive: (cid: string) => cid === '100000001',
          cancel: async () => {},
        },
        webhookStatus: () => ({ enabled: true, port: 8089 }),
        pollerStatus: () => ({ offset: 42 }),
      }),
    )
    const text = result.replyToTelegram!.text
    expect(text).toContain('active')
    expect(text).toContain('on:8089')
    expect(text).toContain('42')
  })

  test('/stop emits channel notification with meta.command=stop', async () => {
    const parsed = parseOobCommand('/stop')!
    const result = await handleOobCommand(parsed, makeCtx())
    expect(result.command).toBe('stop')
    expect(result.notifyChannel).toBeDefined()
    expect(result.notifyChannel!.meta.command).toBe('stop')
    expect(result.notifyChannel!.meta.chat_id).toBe('100000001')
    expect(result.notifyChannel!.meta.source).toBe('telegram')
    expect(result.replyToTelegram).toBeDefined()
  })

  // Раньше /reset force слал модели текст и сразу отвечал «сброшена», хотя
  // сброса не было. Теперь это заявка для watchdog, который набирает /clear.
  test('/reset force files a request for the watchdog and does not wake Claude', async () => {
    const parsed = parseOobCommand('/reset force')!
    const result = await handleOobCommand(
      parsed,
      makeCtx({ resetRequestPath: '/tmp/reset.request' }),
    )
    expect(result.command).toBe('reset')
    expect(result.notifyChannel).toBeUndefined()
    expect(result.writeRequest).toEqual({ path: '/tmp/reset.request', chatId: '100000001' })
    // Ответ обещает сброс, но не утверждает, что он уже случился.
    expect(result.replyToTelegram!.text).not.toContain('сброшена')
  })

  test('/reset force without a supervisor says so instead of pretending', async () => {
    const parsed = parseOobCommand('/reset force')!
    const result = await handleOobCommand(parsed, makeCtx())
    expect(result.writeRequest).toBeUndefined()
    expect(result.notifyChannel).toBeUndefined()
    expect(result.replyToTelegram!.text).toContain('без надзора')
  })

  // С 24.11.2026 подтверждение не нужно: /reset сразу кладёт ту же заявку, что /reset force.
  test('/reset without force files the reset request right away, no channel notify', async () => {
    const result = await handleOobCommand(parseOobCommand('/reset')!, makeCtx({ resetRequestPath: '/tmp/x/reset.request' }))
    expect(result.command).toBe('reset')
    expect(result.notifyChannel).toBeUndefined()
    expect(result.writeRequest).toEqual({ path: '/tmp/x/reset.request', chatId: '100000001' })
    expect(result.replyToTelegram!.text).not.toContain('force')
  })

  test('/reset force still works the same way', async () => {
    const result = await handleOobCommand(parseOobCommand('/reset force')!, makeCtx({ resetRequestPath: '/tmp/x/reset.request' }))
    expect(result.writeRequest).toEqual({ path: '/tmp/x/reset.request', chatId: '100000001' })
  })

  test('help and bot menu no longer ask for force', async () => {
    const help = await handleOobCommand(parseOobCommand('/help')!, makeCtx())
    expect(help.replyToTelegram!.text).not.toContain('/reset force')
    expect(BOT_COMMANDS.find((c) => c.command === 'reset')!.description).not.toContain('force')
  })
})

// ─────────────────────────────────────────────────────────────────────
// /doctor — единственная команда, которую плагин НЕ исполняет сам.
// Плагин живёт внутри сессии агента; починка может её перезапустить, и
// тогда отвечать оператору будет уже некому. Поэтому плагин лишь кладёт
// заявку, а выполняет и отчитывается watchdog.
// ─────────────────────────────────────────────────────────────────────

describe('/doctor', () => {
  test('parses /doctor and /doctor@botname', () => {
    expect(parseOobCommand('/doctor')!.name).toBe('doctor')
    expect(parseOobCommand('/doctor@christopher_coderbot')!.name).toBe('doctor')
  })

  test('files a request for the watchdog and acks immediately', async () => {
    const parsed = parseOobCommand('/doctor')!
    const result = await handleOobCommand(
      parsed,
      makeCtx({ doctorRequestPath: '/tmp/doctor.request' }),
    )
    expect(result.command).toBe('doctor')
    expect(result.writeRequest).toBeDefined()
    expect(result.writeRequest!.path).toBe('/tmp/doctor.request')
    // chat_id уходит в заявку, чтобы watchdog ответил в тот же чат.
    expect(result.writeRequest!.chatId).toBe('100000001')
    expect(result.replyToTelegram).toBeDefined()
  })

  test('does NOT wake Claude — the command is about the agent, not for it', async () => {
    const parsed = parseOobCommand('/doctor')!
    const result = await handleOobCommand(
      parsed,
      makeCtx({ doctorRequestPath: '/tmp/doctor.request' }),
    )
    expect(result.notifyChannel).toBeUndefined()
  })

  test('says so plainly when there is no supervisor to ask', async () => {
    const parsed = parseOobCommand('/doctor')!
    const result = await handleOobCommand(parsed, makeCtx())
    expect(result.writeRequest).toBeUndefined()
    expect(result.replyToTelegram!.text).toContain('без надзора')
  })

  test('is listed in /help and in the bot command menu', async () => {
    const parsed = parseOobCommand('/help')!
    const result = await handleOobCommand(parsed, makeCtx())
    expect(result.replyToTelegram!.text).toContain('/doctor')
    expect(BOT_COMMANDS.some((c) => c.command === 'doctor')).toBe(true)
  })
})

describe('executeOobResult writes the doctor request', () => {
  test('writes chat_id to the request path before replying', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'doctor-req-'))
    const reqPath = join(dir, 'nested', 'doctor.request')
    const sent: string[] = []
    const api = makeTelegramApi()
    api.sendMessage = (async (_chat: string, text: string) => {
      sent.push(text)
      return { message_id: 1 }
    }) as TelegramApi['sendMessage']

    const ctx = makeCtx({ telegramApi: api, doctorRequestPath: reqPath })
    const parsed = parseOobCommand('/doctor')!
    const result = await handleOobCommand(parsed, ctx)
    await executeOobResult(result, ctx, {} as never)

    expect(readFileSync(reqPath, 'utf8')).toBe('100000001')
    expect(sent).toHaveLength(1)
    rmSync(dir, { recursive: true, force: true })
  })

  test('an unwritable path is admitted, not papered over with a false ack', async () => {
    const sent: string[] = []
    const api = makeTelegramApi()
    api.sendMessage = (async (_chat: string, text: string) => {
      sent.push(text)
      return { message_id: 1 }
    }) as TelegramApi['sendMessage']

    // Путь внутри файла — создать каталог невозможно.
    const dir = mkdtempSync(join(tmpdir(), 'doctor-req-'))
    const blocker = join(dir, 'blocker')
    writeFileSync(blocker, 'x')
    const ctx = makeCtx({
      telegramApi: api,
      doctorRequestPath: join(blocker, 'doctor.request'),
    })
    const parsed = parseOobCommand('/doctor')!
    const result = await handleOobCommand(parsed, ctx)
    await executeOobResult(result, ctx, {} as never)

    expect(sent).toHaveLength(1)
    expect(sent[0]).toContain('Не смог позвать доктора')
    rmSync(dir, { recursive: true, force: true })
  })
})

describe('executeOobResult writes the reset request', () => {
  test('writes chat_id to reset.request before acking', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'reset-req-'))
    const reqPath = join(dir, 'state', 'reset.request')
    const sent: string[] = []
    const api = makeTelegramApi()
    api.sendMessage = (async (_chat: string, text: string) => {
      sent.push(text)
      return { message_id: 1 }
    }) as TelegramApi['sendMessage']

    const ctx = makeCtx({ telegramApi: api, resetRequestPath: reqPath })
    const result = await handleOobCommand(parseOobCommand('/reset force')!, ctx)
    await executeOobResult(result, ctx, {} as never)

    expect(readFileSync(reqPath, 'utf8')).toBe('100000001')
    expect(sent).toHaveLength(1)
    rmSync(dir, { recursive: true, force: true })
  })
})

describe('resolveResetRequestPath', () => {
  test('mirrors reset_request_path in lib/session-reset.sh', () => {
    expect(
      resolveResetRequestPath({ AGENT_ID: 'Developer', CLAUDE_LAB: '/lab' } as NodeJS.ProcessEnv),
    ).toBe('/lab/shared/state/developer/reset.request')
    expect(resolveResetRequestPath({ HOME: '/home/x' } as NodeJS.ProcessEnv)).toBe('')
  })
})

describe('resolveDoctorRequestPath', () => {
  test('mirrors the bash contract: <lab>/shared/state/<agent>/doctor.request', () => {
    expect(
      resolveDoctorRequestPath({ AGENT_ID: 'developer', CLAUDE_LAB: '/lab' } as NodeJS.ProcessEnv),
    ).toBe('/lab/shared/state/developer/doctor.request')
  })

  test('falls back to $HOME/.claude-lab, like the bash side', () => {
    expect(
      resolveDoctorRequestPath({ AGENT_ID: 'developer', HOME: '/home/x' } as NodeJS.ProcessEnv),
    ).toBe('/home/x/.claude-lab/shared/state/developer/doctor.request')
  })

  test('empty when the agent is unknown — the command then reports it honestly', () => {
    expect(resolveDoctorRequestPath({ HOME: '/home/x' } as NodeJS.ProcessEnv)).toBe('')
  })
})

// Тексты /help и /stop зависят от харнеса: на Codex драйвер сразу прерывает ход
// (turn/interrupt), а не ждёт, пока Claude прочтёт канал. Признак Codex — активный
// приёмник входящих драйвера (setInboundSink).
describe('oob texts per harness', () => {
  const codexOn = (): void => setInboundSink(async () => true)
  const codexOff = (): void => setInboundSink(undefined)

  test('claude (default): /stop keeps the best-effort wording', async () => {
    codexOff()
    const stop = await handleOobCommand(parseOobCommand('/stop')!, makeCtx())
    expect(stop.replyToTelegram!.text).toContain('Claude увидит')
    const help = await handleOobCommand(parseOobCommand('/help')!, makeCtx())
    expect(help.replyToTelegram!.text).toContain('best-effort')
  })

  test('codex: /stop and /help promise an immediate interrupt, no Claude', async () => {
    codexOn()
    try {
      const stop = await handleOobCommand(parseOobCommand('/stop')!, makeCtx())
      expect(stop.replyToTelegram!.text).toContain('прерываю текущий ход')
      expect(stop.replyToTelegram!.text).not.toContain('Claude')
      expect(stop.notifyChannel!.meta.command).toBe('stop')
      const help = await handleOobCommand(parseOobCommand('/help')!, makeCtx())
      expect(help.replyToTelegram!.text).toContain('прерывает текущий ход агента сразу')
      // На codex в справке нет claude-варианта заметки про /stop. ('Claude' теперь
      // легитимно встречается в строке /provider, поэтому проверяем именно заметку.)
      expect(help.replyToTelegram!.text).not.toContain('best-effort')
    } finally {
      codexOff()
    }
  })

  test('bot menu: only /provider names the AIs, others stay neutral', () => {
    for (const c of BOT_COMMANDS) {
      if (c.command === 'provider') continue
      expect(c.description).not.toContain('Claude')
      expect(c.description).not.toContain('GPT')
    }
    const provider = BOT_COMMANDS.find((c) => c.command === 'provider')!
    expect(provider.description).toContain('Claude')
    expect(provider.description).toContain('GPT')
  })
})

// /provider — отчёт, на каком ИИ (Claude/GPT) сейчас работают агенты и как переключить.
// Плагин НИЧЕГО не исполняет и не будит модель: переключение останавливает/перезапускает
// всех агентов (включая эту сессию) и может требовать интерактивного входа — запускать его
// из бота нельзя. Текущий ИИ берётся из того же признака, что /help и /stop. Текст — для
// нетехнического клиента: значения Claude/GPT, без слов «харнес»/«рой».
describe('/provider', () => {
  const ENV_KEYS = [
    'HOME', 'CLAUDE_LAB', 'AGENT_ID', 'LABOPS_RUNTIME_CONF', 'LABOPS_AGENT_ARCH_DIR',
  ] as const
  const saved = new Map<string, string | undefined>()
  let home = ''

  // Заглушка вместо switch-harness.sh: печатает, откуда и с чем её вызвали.
  const addScript = (archDir: string): string => {
    mkdirSync(join(archDir, 'orchestration'), { recursive: true })
    writeFileSync(
      join(archDir, 'orchestration', 'switch-harness.sh'),
      'echo "$PWD|$*"\n',
    )
    return archDir
  }
  const setHarness = (codex: boolean): void =>
    setInboundSink(codex ? async () => true : undefined)
  const providerReply = async (): Promise<string> => {
    const result = await handleOobCommand(parseOobCommand('/provider')!, makeCtx())
    expect(result.command).toBe('provider')
    // Отчёт, не действие: модель не будим и заявку не кладём.
    expect(result.notifyChannel).toBeUndefined()
    expect(result.writeRequest).toBeUndefined()
    expect(result.replyToTelegram!.parseMode).toBe('HTML')
    return result.replyToTelegram!.text
  }
  const commandOf = (text: string): string => /<pre>([^<]+)<\/pre>/.exec(text)?.[1] ?? ''
  // Как у оператора: вставить обе строки в терминал, находясь в посторонней папке.
  const runCommand = (command: string): string => {
    const res = Bun.spawnSync(['bash', '-c', command], { cwd: '/', env: { ...process.env } })
    expect(res.exitCode).toBe(0)
    return res.stdout.toString().trim()
  }

  beforeEach(() => {
    for (const key of ENV_KEYS) saved.set(key, process.env[key])
    home = mkdtempSync(join(tmpdir(), 'oob-provider-'))
    process.env.HOME = home
    process.env.AGENT_ID = 'tony'
    process.env.LABOPS_RUNTIME_CONF = join(home, 'runtime.conf')
    delete process.env.CLAUDE_LAB
    process.env.LABOPS_AGENT_ARCH_DIR = addScript(join(home, 'repo', 'agent-architecture'))
    setHarness(false)
  })

  afterEach(() => {
    setHarness(false)
    for (const key of ENV_KEYS) {
      const value = saved.get(key)
      if (value === undefined) delete process.env[key]
      else process.env[key] = value
    }
    rmSync(home, { recursive: true, force: true })
  })

  test('parses /provider and /provider@botname', () => {
    expect(parseOobCommand('/provider')!.name).toBe('provider')
    expect(parseOobCommand('/provider@christopher_coderbot')!.name).toBe('provider')
  })

  test.each([
    { codex: false, now: 'Claude', target: 'GPT', arg: 'codex' },
    { codex: true, now: 'GPT', target: 'Claude', arg: 'claude' },
  ])('now $now: the shown command switches to $target and runs from any folder', async (c) => {
    setHarness(c.codex)
    const text = await providerReply()
    expect(text).toStartWith(`сейчас: <code>${c.now}</code>\n\n`)
    expect(text).toContain(`переключить на <code>${c.target}</code>`)
    const command = commandOf(text)
    expect(command).toBe(
      `cd ~/repo/agent-architecture\nbash orchestration/switch-harness.sh ${c.arg}`,
    )
    expect(runCommand(command)).toBe(`${join(home, 'repo', 'agent-architecture')}|${c.arg}`)
    // Клиентский текст без технического жаргона.
    expect(text).not.toContain('харнес')
    expect(text).not.toContain('рантайм')
  })

  test('prefers the full checkout from runtime.conf over the running copy', async () => {
    addScript(join(home, 'checkout', 'agent-architecture'))
    writeFileSync(join(home, 'runtime.conf'), `# c\nSOURCE=${home}/checkout\nOWNER=x\n`)
    expect(commandOf(await providerReply())).toContain('cd ~/checkout/agent-architecture\n')
  })

  test('falls back to the running copy when the recorded checkout is gone', async () => {
    writeFileSync(join(home, 'runtime.conf'), `SOURCE=${home}/removed\n`)
    expect(commandOf(await providerReply())).toContain('cd ~/repo/agent-architecture\n')
  })

  test('keeps an absolute path outside HOME', async () => {
    process.env.HOME = join(home, 'other')
    const dir = join(home, 'repo', 'agent-architecture')
    expect(commandOf(await providerReply())).toStartWith(`cd ${dir}\n`)
  })

  test('targets only this agent while swarm.env has per-agent choices', async () => {
    const shared = join(home, '.claude-lab', 'shared')
    mkdirSync(shared, { recursive: true })
    writeFileSync(join(shared, 'swarm.env'), 'HARNESS=claude\nHARNESS_AGENT_TONY=codex\n')
    setHarness(true)
    const text = await providerReply()
    expect(runCommand(commandOf(text))).toEndWith('|claude --agent tony')
    expect(text).toContain('только этого агента')
  })

  test('switches the whole swarm when swarm.env has no per-agent choices', async () => {
    const shared = join(home, '.claude-lab', 'shared')
    mkdirSync(shared, { recursive: true })
    writeFileSync(join(shared, 'swarm.env'), 'HARNESS=codex\n')
    expect(commandOf(await providerReply())).not.toContain('--agent')
  })

  test.each(['/nonexistent/agent-architecture', 'relative/dir', '/tmp/x; echo pwned', ''])(
    'shows no command when the script cannot be resolved: %p',
    async (dir) => {
      process.env.LABOPS_AGENT_ARCH_DIR = dir
      const text = await providerReply()
      expect(text).toContain('сейчас: <code>Claude</code>')
      expect(text).toContain('не установлено')
      expect(text).not.toContain('switch-harness.sh')
      expect(text).not.toContain('pwned')
    },
  )

  test('is listed in /help and in the bot command menu', async () => {
    const help = await handleOobCommand(parseOobCommand('/help')!, makeCtx())
    expect(help.replyToTelegram!.text).toContain('/provider')
    expect(BOT_COMMANDS.some((c) => c.command === 'provider')).toBe(true)
  })
})

// /goal — цели Codex. Плагин только передаёт аргументы драйверу; на Claude честно отказывает.
describe('/goal', () => {
  afterEach(() => setInboundSink(undefined))
  const codexOn = (): void => setInboundSink(async () => true)
  const run = async (text: string) => handleOobCommand(parseOobCommand(text)!, makeCtx())
  const helpReply = async (): Promise<string> => (await run('/help')).replyToTelegram!.text

  test('parses /goal and /goal@bot with text', () => {
    expect(parseOobCommand('/goal')!.args).toBe('')
    const parsed = parseOobCommand('/goal@christopher_coderbot починить тесты')!
    expect(parsed.name).toBe('goal')
    expect(parsed.args).toBe('починить тесты')
  })

  test('keeps inner line breaks, trims only the edges', () => {
    const body = 'починить тесты:\n  1. unit\n\n  2. e2e'
    expect(parseOobCommand(`/goal ${body}  \n`)!.args).toBe(body)
    expect(parseOobCommand(`/goal\n${body}`)!.args).toBe(body)
  })

  test.each([
    { text: '/goal', content: '' },
    { text: '/goal pause', content: 'pause' },
    { text: '/goal@somebot первая строка\nвторая', content: 'первая строка\nвторая' },
  ])('codex: $text goes to the driver without a plugin reply', async ({ text, content }) => {
    codexOn()
    const result = await run(text)
    expect(result.command).toBe('goal')
    expect(result.replyToTelegram).toBeUndefined()
    expect(result.writeRequest).toBeUndefined()
    expect(result.notifyChannel!.content).toBe(content)
    expect(result.notifyChannel!.meta.command).toBe('goal')
    expect(result.notifyChannel!.meta.chat_id).toBe('100000001')
    expect(result.notifyChannel!.meta.source).toBe('telegram')
  })

  test.each(['/goal', '/goal починить тесты'])(
    'claude: %p is answered honestly and the model is not woken',
    async (text) => {
      const result = await run(text)
      expect(result.notifyChannel).toBeUndefined()
      expect(result.writeRequest).toBeUndefined()
      expect(result.replyToTelegram!.text).toContain('не поддерживается')
      expect(result.replyToTelegram!.text).toContain('обычным сообщением')
    },
  )

  test('/help mentions /goal only on codex', async () => {
    expect(await helpReply()).not.toContain('/goal')
    codexOn()
    expect(await helpReply()).toContain('/goal pause|resume|clear')
  })

  test('bot menu has /goal only on codex', () => {
    expect(botCommands(false)).toEqual(BOT_COMMANDS)
    expect(BOT_COMMANDS.some((c) => c.command === 'goal')).toBe(false)
    expect(botCommands(true).map((c) => c.command)).toEqual(
      [...BOT_COMMANDS.map((c) => c.command), 'goal'],
    )
  })
})
