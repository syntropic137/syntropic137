import { describe, expect, it } from 'vitest'

import { PROVIDER_OPTIONS, providerLabel, providerOptionsFor } from '../agentProviders'

describe('a phase on antigravity', () => {
  it('is shown with its own name', () => {
    expect(providerLabel('antigravity')).toBe('Antigravity')
  })

  it('keeps its provider in the editor, where no other phase can choose it', () => {
    expect(providerOptionsFor('antigravity').map((o) => o.value)).toContain('antigravity')
    expect(providerOptionsFor('claude')).toEqual(PROVIDER_OPTIONS)
    expect(providerOptionsFor('')).toEqual(PROVIDER_OPTIONS)
  })
})
