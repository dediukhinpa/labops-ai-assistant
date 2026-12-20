// Режим запросов MCP elicitation из окружения агента.
import { describe, expect, test } from 'bun:test'

import { ELICITATION_MODE_ENV, elicitationModeFromEnv } from '../../src/harness/codex/bootstrap.js'

describe('elicitationModeFromEnv', () => {
  test('on и strict берутся как есть, пусто и неизвестное — off', () => {
    expect(elicitationModeFromEnv({ [ELICITATION_MODE_ENV]: ' on ' })).toBe('on')
    expect(elicitationModeFromEnv({ [ELICITATION_MODE_ENV]: 'strict' })).toBe('strict')
    expect(elicitationModeFromEnv({})).toBe('off')
    expect(elicitationModeFromEnv({ [ELICITATION_MODE_ENV]: 'да' })).toBe('off')
  })
})
