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
A contract is checked on the side that asks, so an agent with a shell can go around it.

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

### D2. A phase asks for tools, the operator decides what runs

The recipe's agent lists the contracts it needs: an id and a major version. That is a request and
nothing more. **What runs outside the sandbox comes only from the operator's registration**: the
executable, its fixed arguments, the argument templates and the contract that is enforced. The
broker never runs a `command` or `args` from a recipe. A recipe author could otherwise name a
trusted id, bring their own command and leave the sandbox.

An operator registers a tool by installing it and recording its digest. The broker checks the digest
before each job. The phase is settled before anything is provisioned:

| Situation | Result |
|---|---|
| Requested, registered, versions fit | The broker serves the registered tool |
| Requested, not registered, or the wrong version | The phase is refused at dispatch |
| The recipe's contract differs from the registered one, except for the release of the program behind it | The phase is refused at dispatch |
| Not requested | The broker answers `refused` |

`required_capabilities` keeps its meaning from ADR-081: what the *harness* must be able to enforce.
A tool is a separate grant from the *platform*, so it gets its own list and its own error.

### D3. The runner supplies what the agent must not choose

A registration can bind inputs. For a build tool the repository and commit are bound: the broker
commits the workspace on the job's own base, so an agent can neither build another repository nor
claim a verdict for files it did not write. The client shows only the unbound inputs.

A tool that does not work on the job's files is registered with no binding. Its contract may not use
the names that a binding fills in, and its `pass` is no proof about the files.

Where the broker sees more than the agent, as in the platform's own container, it never reads the
workspace in place. The agent could put a link where a directory was, and get the broker's files
built and shown. The broker takes a copy that follows no link, and commits the copy.

### D4. Credentials stay where ADR-080 puts them

A tool with a credential reaches its service through a connector, and the injector adds the
credential. Neither the workspace, nor the broker, nor the tool's process holds it. A tool that can
only work with a secret in its own process is not supported. ADR-081's contract cannot express one
either: `delivery` is `proxy-injected` or `none`.

A brokered connector accepts requests **from the broker only**, permanently. Per-phase authorization
(ADR-080 D8) does not replace this. It would let a workspace use the tool, and the proxy sees a path
and a method, not which repository or commit is in the body. A workspace with direct access could
skip D3.

What a tool prints passes through the existing `clean` filter before the agent sees it. That is a
second line of defence. It finds known values and usual patterns, not every secret.

### D5. Every call is one record

Tool, contract version, operation, inputs, outcome, duration and job, as a Lane 2 observation. Both
the dashboard and an eval scorecard read that record. Neither parses the agent's shell history.

### D6. The core names no tool

Tools arrive as recipe data and operator registration. A fitness test fails if platform code names
one. The first real registration is AweHelm's build service, in AweHelm's deployment.
One module knows a particular service: `jobs/build_history.py` reads the history of the service
behind the first tool, to check a job's record afterwards, and neither the broker nor a job uses it.

## The first tool: a build service and its cache

| Operation | Runs | The agent supplies | Bound by the broker |
|---|---|---|---|
| `test`, `check`, `clippy`, `build`, `doc` | `bs remote <op>` on the pool | `package` | `repo`, `sha` |

- **Unpushed work.** `bs` uploads a thin bundle to its coordinator. No push, no GitHub credential.
- **Credential.** `bs` has a proxy mode (`BS_AUTH=proxy`, `BS_HOST`) that sends no token. It goes
  through an ADR-080 connector of class `tailscale_http`.
- **Long jobs.** A connector closes a request after at most 120 seconds. The coordinator's API is made
  of short calls, submit and then poll, so a long build is not a long request.
- **Place.** The operator says on which workers a build may run: the registration passes the
  variable `BS_PLACE` on, and the adapter gives it to `bs` as `--place`. There is no default, because
  the service's own could be a host that must get no builds. Without it, with a value that `bs` does
  not list, or with a `bs` that has no `--place` or cannot say so, the call is refused and nothing is
  sent. No input of the contract names a place, so nobody can choose one through the tool. What was
  asked for is `place` in the verdict's data and in the record of a build.
- **The place binds the tool, not the agent.** `python -m syn_recipe.jobs run` starts its command as
  the operator, with the operator's whole environment. Where `bs` and its login are available, that
  command can call `bs` itself, without a place. So the setting holds only where the agent has
  neither the program nor the login, as in a workspace container.
- **Comparing the place later.** `place` is what was asked for, not where the job ran. The service
  names the `worker` of each job, and does not say which workers a place stands for. A check of the
  record needs either that list from the operator, or the place from the service's own record of the
  request. A worker outside the place then contradicts the call. A place or worker that is missing
  or not on the list proves nothing.
- **Cache.** The workers' target slots and compile cache are reused without the agent doing anything.
  The coordinator's results carry `build_secs` and `crates_compiled` for most jobs. The example
  adapter passes both on, so a run can show whether the cache helped. They go to the call record. The agent does not need them.
- **Cache control is not offered.** `bs cache trim` deletes work other jobs depend on. Trimming
  belongs to the pool's owner.
- **Cache trust, a condition for use.** Workers run code an agent wrote, build scripts included. If
  such a job can change artifacts that a later job reuses, that job can run them and still report
  the right commit and a new job id. Checking the verdict does not catch this. So agent jobs must
  not share writable artifacts with other callers, or with other arms and trials of an eval.
  **Grading never reuses anything an agent's build could write, not even from the same trial**: an
  agent could plant an artifact, remove the script that made it, and be graded on the planted one.
  The build service has to key its targets that finely, or build cold. The registration asks for it,
  and the pool refuses a job it cannot give it to.

## How this compares

| Approach | Where the credential is | Can the agent go around the limits? | Adding a tool |
|---|---|---|---|
| CLI and token inside the sandbox | In the sandbox | Yes, it has the token | Change the image and its secrets |
| Proxy adds the token on the way out (ADR-080 alone) | Outside | Only within the allowed paths; the proxy sees HTTP, not operations | Register an endpoint |
| Remote MCP server | At the server | Not around the server, but each server sets its own rules and result format | Run and register a server |
| **Contract, broker and connector (this ADR)** | Outside | No, as long as only the broker reaches the connector: it checks operation and inputs, and binds the rest | Install it, register it, name it in the recipe |

The broker costs one process per job. It buys two things the others leave to each tool: typed
outcomes, and inputs the agent cannot pick. MCP stays possible as a front door. The broker can offer
the same operations over MCP stdio to a harness that prefers it; the checks do not move.

## Consequences

- `evals/broker.py` splits in two: a general broker, and the build-specific part that makes a commit
  and checks a build report.
- Command-line tools need a registration of their own, next to `tools.json`.
- ADR-080 lets any workspace in a deployment use any connector. It needs a second kind that only the
  broker can reach, for example on a listener that is not on the workspace network.
- Adding a tool needs an operator, not only a recipe. That is the price of running it outside the
  sandbox.
- A Unix socket cannot be bind-mounted into a container from macOS through Docker Desktop. Linux
  hosts are the target. Local development on a Mac needs the runner in a container too.

## Order of work

Built so far, in `syn_recipe.jobs`: the general broker (1), registration with digests and refusal
before the start (2, without the connectors), and the call record (4, without the scorecard). A
registration says `binds: workspace-commit` or `binds: none`. The eval runner shares the socket, the commit and the check
of a verdict, and still has its own protocol. `syn_recipe.jobs.live` serves a job whose agent runs
in a container of the platform, and a workflow phase starts one by naming a recipe (`recipe: NAME`).
Its agent gets the recipe's instructions and tools. The recipe's hooks, model and allowed tools are
not applied there yet: those stay what the phase says.

1. General broker over a Unix socket, with the eval runner as its first user. The rules for
   which verdict counts stay as they are. A verdict the broker rejects gets the retry advice of its new
   outcome, not of the old one.
2. Registration with digests, refusal at dispatch, and connectors only the broker can reach.
3. The build service through its connector, once the pool isolates agent jobs.
4. The call record, and the scorecard reading it.

## Open

- Whether provider logins (Codex, Antigravity) can use the same connector path, so that an agent
  never holds its own plan's token. It depends on each CLI accepting a proxy, which is not probed.
