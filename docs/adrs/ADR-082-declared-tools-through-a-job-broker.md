# ADR-082: Declared Tools Through a Broker per Job

- **Status**: Proposed
- **Date**: 2026-12-28
- **Issue**: [#2453](https://github.com/syntropic137/syntropic137/issues/2453)
- **Related**:
  - [ADR-080-external-tool-connectors.md](ADR-080-external-tool-connectors.md) (tool credentials stay in the proxy)
  - [ADR-081-recipe-hooks-and-tool-contracts.md](ADR-081-recipe-hooks-and-tool-contracts.md) (what a tool contract says)
  - [ADR-024-setup-phase-secrets.md](ADR-024-setup-phase-secrets.md) (secrets and the workspace)

## Context

We want an agent in a workspace to use a real tool, such as a build service with a shared cache,
and we want to add the next tool without changing the platform. Three pieces exist:

- **Contracts** (ADR-081): `tools/<ref>/tool.yaml` lists the operations, the legal inputs and what
  each exit code means. `syn_recipe.tools.call` enforces it.
- **Connectors** (ADR-080): Envoy and the token injector add a tool's credential to an HTTP request,
  so the workspace never holds it.
- **One broker** (`syn_recipe.evals.broker`): the eval runner builds an agent's uncommitted files.
  The agent sends only the name of an operation. The runner makes the commit, picks the inputs and
  calls the tool.

They do not fit together yet. The broker knows only builds and only evals. A connector limits paths
and methods, but any workspace can use any connector, and it does not know what an operation means.
A contract is checked in the same process that asks, so an agent with a shell can go around it.

## Decision

### D1. One broker per job, outside the sandbox

The runner starts a broker for each job and mounts its Unix socket into that job's workspace. The
agent runs a small client:

```sh
tool build-service test package=syn-shared
```

The broker checks the request against the contract, runs the operation outside the sandbox and
returns the ADR-081 result (`pass`, `fail`, `refused`, `no-verdict` or `unknown`, plus retry advice).

A socket, not a port: nothing to scan or guess, no address on the workspace network, and file
permissions decide who may connect. The socket is the job's identity, so a request carries no token.
It goes away with the job.

### D2. A phase gets the tools it declares, and no others

The recipe's agent lists its tools. The platform resolves each against what the operator has
registered, by contract id, major version and implementation commit, before it provisions anything:

| Situation | Result |
|---|---|
| Declared, registered, versions fit | The broker serves it |
| Declared, not registered, or the wrong version | The phase is refused at dispatch |
| Not declared | The broker answers `refused` |

`required_capabilities` keeps its meaning from ADR-081: what the *harness* must be able to enforce.
A tool is a separate grant from the *platform*, so it gets its own list and its own error.

### D3. The runner supplies what the agent must not choose

A registration can bind inputs. For a build tool the repository and commit are bound: the broker
commits the workspace on the job's own base, so an agent can neither build another repository nor
claim a verdict for files it did not write. The client shows only the unbound inputs.

### D4. Credentials stay where ADR-080 puts them

- An HTTP tool is reached through its connector. The broker sends no credential.
- A command-line tool runs beside the broker. If it can use a proxy it does, and holds nothing.
  Otherwise its secret goes to that one process from a file, never to the workspace.

What a tool prints passes through the existing `clean` filter before the agent sees it. That is a
second line of defence, not the reason the secret is safe.

### D5. Every call is one record

Tool, contract version, operation, inputs, outcome, duration and job, as a Lane 2 observation. Both
the dashboard and an eval scorecard read that record. Neither parses the agent's shell history.

### D6. The core names no tool

Tools arrive as recipe data and operator registration. A fitness test fails if platform code names
one. The first real registration is AweHelm's build service, in AweHelm's deployment.

## The first tool: a build service and its cache

| Operation | Runs | The agent supplies | Bound by the broker |
|---|---|---|---|
| `test`, `check`, `clippy`, `build`, `doc` | `bs remote <op>` on the pool | `package` | `repo`, `sha` |

- **Unpushed work.** `bs` uploads a thin bundle to its coordinator. No push, no GitHub credential.
- **Credential.** `bs` has a proxy mode (`BS_AUTH=proxy`, `BS_HOST`) that sends no token. It goes
  through an ADR-080 connector of class `tailscale_http`.
- **Long jobs.** A connector closes a request after at most 120 seconds and a build can take longer.
  The broker has to submit and then poll. Whether `bs remote` already does so within that limit has
  to be measured first.
- **Cache.** The workers' target slots and compile cache are reused without the agent doing anything.
  The broker reports `build_secs`, `crates_compiled` and `fetch_skipped` from the result, so a run
  shows whether the cache helped.
- **Cache control is not offered.** `bs cache trim` deletes work other jobs depend on. Trimming
  belongs to the pool's owner.
- **Trust.** Pool workers compile code an agent wrote, and share a cache between jobs. A cache entry
  must never be readable as a verdict: the broker keeps today's rule that a verdict counts only if it
  names this commit and comes from a job id not used before.

## How this compares

| Approach | Where the credential is | Can the agent go around the limits? | Adding a tool |
|---|---|---|---|
| CLI and token inside the sandbox | In the sandbox | Yes, it has the token | Change the image and its secrets |
| Proxy adds the token on the way out (ADR-080 alone) | Outside | Only within the allowed paths; the proxy sees HTTP, not operations | Register an endpoint |
| Remote MCP server | At the server | No, but each server sets its own rules and result format | Run and register a server |
| **Contract, broker and connector (this ADR)** | Outside | No: the broker checks operation and inputs, and binds the rest | Add `tool.yaml` and register it |

The broker costs one process per job. It buys two things the others leave to each tool: typed
outcomes, and inputs the agent cannot pick. MCP stays possible as a front door. The broker can offer
the same operations over MCP stdio to a harness that prefers it; the checks do not move.

## Consequences

- `evals/broker.py` splits in two: a general broker, and the build-specific part that makes a commit
  and checks a build report.
- `tools.json` needs a registration for command-line tools as well as HTTP ones.
- A workspace that can reach the connector directly can still skip the broker. Until ADR-080's
  per-phase authorization exists (its D8), a brokered tool must be reachable from the broker only.
- A Unix socket cannot be bind-mounted into a container from macOS through Docker Desktop. Linux
  hosts are the target. Local development on a Mac needs the runner in a container too.

## Order of work

1. General broker over a Unix socket, with the eval runner as its first user. The verdict rules and
   their tests stay as they are.
2. Registration, and refusal at dispatch.
3. The build service through its connector, measured for jobs longer than 120 seconds.
4. The call record, and the scorecard reading it.

## Open

- Whether provider logins (Codex, Antigravity) can use the same connector path, so that an agent
  never holds its own plan's token. It depends on each CLI accepting a proxy, which is not probed.
