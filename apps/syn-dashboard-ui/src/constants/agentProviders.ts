// Agent providers a workflow phase can declare. Mirrors the backend
// AgentProvider StrEnum (packages/syn-shared/src/syn_shared/agents.py).
// Kept as one source of truth so no provider string is hard-coded elsewhere.

export const AGENT_PROVIDER = {
  CLAUDE: 'claude',
  CODEX: 'codex',
  ANTIGRAVITY: 'antigravity',
} as const

export type AgentProvider = (typeof AGENT_PROVIDER)[keyof typeof AGENT_PROVIDER]

export interface ProviderOption {
  value: AgentProvider
  label: string
}

export const PROVIDER_OPTIONS: readonly ProviderOption[] = [
  { value: AGENT_PROVIDER.CLAUDE, label: 'Claude' },
  { value: AGENT_PROVIDER.CODEX, label: 'Codex' },
]

// Not offered for choice, because the API refuses to start a phase on it yet.
const NOT_OFFERED: readonly ProviderOption[] = [
  { value: AGENT_PROVIDER.ANTIGRAVITY, label: 'Antigravity' },
]

// What the phase editor lists. A phase that already names a provider that is not
// offered keeps it as a choice; without it the select would show Claude instead.
export function providerOptionsFor(saved: string): readonly ProviderOption[] {
  return [...PROVIDER_OPTIONS, ...NOT_OFFERED.filter((o) => o.value === saved)]
}

// A codex phase with no model gets the server-side codex default (the
// `gpt-sol` alias), never an account default. A Claude alias (e.g. "haiku") is
// rejected by codex, so the phase editor hides the model field for codex and
// sends no override; the server fills in the codex default. The model that
// actually ran is reported per run (ADR-067 D9), not hidden.
export function providerUsesModelField(provider: string): boolean {
  return provider !== AGENT_PROVIDER.CODEX
}

// Human-facing label for a provider value; falls back to the raw value or a
// default when a phase predates provider tracking.
export function providerLabel(provider: string | null | undefined): string {
  if (!provider) return 'Claude'
  const match = [...PROVIDER_OPTIONS, ...NOT_OFFERED].find((o) => o.value === provider)
  return match ? match.label : provider
}
