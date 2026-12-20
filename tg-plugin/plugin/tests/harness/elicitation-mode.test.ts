// Режим запросов MCP elicitation из окружения агента.
import { describe, expect, test } from 'bun:test'

import { ELICITATION_MODE_ENV, elicitationModeFromEnv } from '../../src/harness/codex/bootstrap.js'

describe('elicitationModeFromEnv', () => {
  test('off и strict берутся как есть, пусто и неизвестное — on', () => {
    expect(elicitationModeFromEnv({ [ELICITATION_MODE_ENV]: ' off ' })).toBe('off')
    expect(elicitationModeFromEnv({ [ELICITATION_MODE_ENV]: 'strict' })).toBe('strict')
    expect(elicitationModeFromEnv({})).toBe('on')
    expect(elicitationModeFromEnv({ [ELICITATION_MODE_ENV]: 'да' })).toBe('on')
  })
})
