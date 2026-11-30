#!/usr/bin/env bun
// Подтвердить обязательный защитный хук Codex (CODEX_REQUIRED_HOOK).
//
// Запускает ВЛАДЕЛЕЦ после проверки hooks.json и самого скрипта хука, не агент. Без --yes
// только показывает состояние. Доверие относится к записи в hooks.json: после её правки
// подтвердить нужно заново. Правку самого скрипта хука Codex не отслеживает.
//
//   CODEX_HOME=… AGENT_WORKSPACE=… CODEX_REQUIRED_HOOK=… \
//     bun scripts/codex-hook-trust.ts [--yes]
import {
  hookProblem,
  matchingHooks,
  REQUIRED_HOOK_ENV,
} from '../src/harness/codex/required-hook.js'
import { AppServerConnection, spawnAppServer } from '../src/harness/codex/rpc.js'

const CLIENT_INFO = { name: 'labops-hook-trust', title: 'LabOps hook trust', version: '1' }

function requiredEnv(name: string): string {
  const value = process.env[name]?.trim() ?? ''
  if (value === '') throw new Error(`не задана переменная ${name}`)
  return value
}

async function main(): Promise<number> {
  const command = requiredEnv(REQUIRED_HOOK_ENV)
  const workspace = requiredEnv('AGENT_WORKSPACE')
  requiredEnv('CODEX_HOME')
  const transport = spawnAppServer({
    bin: process.env.CODEX_BIN || 'codex',
    args: ['app-server'],
    cwd: workspace,
    env: process.env,
  })
  const conn = new AppServerConnection(transport)
  const list = async () =>
    matchingHooks(await conn.request('hooks/list', { cwds: [workspace] }), command)
  try {
    await conn.request('initialize', { clientInfo: CLIENT_INFO, capabilities: null })
    conn.notify('initialized')
    const hooks = await list()
    const [hook] = hooks
    if (hook === undefined || hooks.length > 1) {
      console.error(
        `Нужен ровно один хук PreToolUse с командой «${command}», ` +
          `найдено ${hooks.length}.`,
      )
      return 1
    }
    console.log(`Хук: ${hook.key}\nКоманда: ${command}\nСостояние: ${hook.trustStatus}`)
    const problem = hookProblem(hook)
    if (problem === undefined) {
      console.log('Хук подтверждён, делать ничего не нужно.')
      return 0
    }
    // С «trusted» остаются только ошибки самого хука: подтверждение их не исправит.
    const broken = hookProblem({ ...hook, trustStatus: 'trusted' })
    if (broken !== undefined) {
      console.error(`Сначала исправьте hooks.json: ${broken}.`)
      return 1
    }
    if (!process.argv.includes('--yes')) {
      console.log('Проверьте hooks.json и скрипт хука, затем повторите с --yes.')
      return 1
    }
    await conn.request('config/batchWrite', {
      edits: [
        {
          keyPath: 'hooks.state',
          mergeStrategy: 'upsert',
          value: { [hook.key]: { trusted_hash: hook.currentHash } },
        },
      ],
      reloadUserConfig: true,
    })
    const after = (await list())[0]
    const left = after === undefined ? 'хук пропал из списка' : hookProblem(after)
    console.log(left === undefined ? 'Готово: хук подтверждён.' : `Не получилось: ${left}.`)
    return left === undefined ? 0 : 1
  } finally {
    transport.kill()
  }
}

main().then(
  code => process.exit(code),
  (err: unknown) => {
    console.error(err instanceof Error ? err.message : String(err))
    process.exit(1)
  },
)
