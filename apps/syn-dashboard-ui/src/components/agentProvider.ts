/**
 * Agent-provider label vocabulary - the single source for "which agent" names.
 *
 * Keyed by the domain provider value (syn_shared/agents.py AgentProvider).
 * Kept separate from AgentBadge.tsx so the component file exports only a
 * component (react-refresh/only-export-components).
 */

// Keep in sync with AgentProvider in packages/syn-shared/src/syn_shared/agents.py.
export const AGENT_PROVIDER_LABELS: Record<string, string> = {
  claude: 'Claude',
  codex: 'Codex',
  antigravity: 'Antigravity',
}

export function agentProviderLabel(provider: string | null): string | null {
  if (!provider) return null
  return AGENT_PROVIDER_LABELS[provider.toLowerCase()] ?? provider
}

// CSS custom property per provider, so the hue lives in the theme rather than
// in component markup. An unrecognised provider falls back to the theme accent
// instead of picking an arbitrary colour.
const AGENT_PROVIDER_ACCENTS: Record<string, string> = {
  claude: 'var(--color-agent-claude)',
  codex: 'var(--color-agent-codex)',
}

const DEFAULT_AGENT_ACCENT = 'var(--color-accent)'

export function agentProviderAccent(provider: string | null): string {
  if (!provider) return DEFAULT_AGENT_ACCENT
  return AGENT_PROVIDER_ACCENTS[provider.toLowerCase()] ?? DEFAULT_AGENT_ACCENT
}
