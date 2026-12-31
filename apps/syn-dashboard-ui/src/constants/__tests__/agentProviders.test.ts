import { describe, expect, it } from 'vitest'

import { providerLabel, providerOptionsFor } from '../agentProviders'

describe('a phase on antigravity', () => {
  it('is shown with its own name', () => {
    expect(providerLabel('antigravity')).toBe('Antigravity')
  })

  it('keeps its provider in the editor, where no other phase can choose it', () => {
    expect(providerOptionsFor('antigravity').map((o) => o.value)).toContain('antigravity')
    for (const other of ['claude', 'codex', '']) {
      expect(providerOptionsFor(other).map((o) => o.value)).toEqual(['claude', 'codex'])
    }
  })
})
