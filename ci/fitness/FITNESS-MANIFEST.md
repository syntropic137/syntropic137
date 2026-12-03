# Fitness Manifest

Maps architectural principles (from `docs/architecture/architectural-fitness.md`)
to CI-enforced tests. Every principle should have at least one automated check.
If a principle has no test, it is a gap.

Standard: [ADR-062](../../docs/adrs/ADR-062-architectural-fitness-function-standard.md)

Two toolchains enforce fitness:
- **APSS** (`fitness.toml`): Declarative thresholds for complexity, LOC, coupling
- **pytest** (`ci/fitness/`): Structural invariant tests using AST analysis

Run both: `just fitness`

## Quick Reference

| # | Principle | Tests | Config | Status |
|---|-----------|-------|--------|--------|
| 1 | Single Ownership | test_event_ownership, test_event_sourcing_patterns | fitness_exceptions.toml `[event_sourcing_handle_command]` | Enforced |
| 2 | Separation of Concerns | test_layer_separation, test_dependency_direction, test_bounded_context_isolation | fitness_exceptions.toml `[layer_separation, bounded_context_isolation]` | Enforced |
| 3 | Replay Safety | test_esp_fitness (projection purity), test_aggregate_purity | fitness_exceptions.toml `[projection_purity]` | Enforced |
| 4 | Idempotency | test_dedup_durability (F3) | - | Enforced |
| 5 | Startup Contract | test_restart_safety (F2) | - | Enforced |
| 6 | Temporal Clarity | test_projection_wiring (subscriptions) | - | Enforced |
| 7 | Cost Boundaries | test_cost_ceiling (F7) | - | Enforced |
| 8 | Boundary Clarity | test_layer_separation, test_dependency_direction | fitness_exceptions.toml `[layer_separation]` | Enforced |
| 9 | Scalability | test_in_memory_state_audit, test_in_memory_adapters_are_guarded | fitness_exceptions.toml `[in_memory_state, in_memory_adapters_guarded]` | Enforced |
| 10 | Declaration Integrity | test_phase_schema_fields_apply_or_refuse | declared tables in the test | Enforced |
| 11 | Typed Boundaries | test_typed_cross_context_boundaries, test_typed_projection_handlers | fitness_exceptions.toml `[typed_cross_context_boundaries, typed_projection_handlers]` | Enforced |
| 12 | Request Contract Honesty | test_unknown_query_params_rejected | routes discovered from the live app | Enforced |
| 13 | Pointer Reachability | test_submodule_pointer_is_reachable_from_its_default_branch | submodules discovered from .gitmodules | Enforced |
| 14 | Answer Honesty | test_unknown_has_a_representation | fitness_exceptions.toml `[unknown_has_a_representation]` | Enforced |
| 15 | Harness Format Boundary (#1398) | test_harness_format_boundary | fitness_exceptions.toml `[harness_format_boundary]` | Enforced |
| 16 | Codex Sandbox Stays On (#1398) | test_no_codex_sandbox_bypass | no exemptions | Enforced |
| 17 | Cross-Generation Event Compatibility | test_orchestration_event_schema_snapshot (ADR-072 D9) | snapshots/orchestration_events.epoch-<N>.json; release-time half is `just check-event-compat` | Enforced |
| 18 | Tests Exercise Reality (#1984) | test_integration_skips_declared | fitness_exceptions.toml `[integration_skips]` (exact ratchet) | Enforced |
| 19 | One Home Per Release Number (#1389) | test_no_hardcoded_version_literals | fitness_exceptions.toml `[hardcoded_version_literals]` (submodule paths only, exact count) | Enforced |

### 19. One Home Per Release Number (#1389)

A release number written into source is a second home for it, and it drifts
the first time a bump misses it (`event_sourcing.__version__` said 0.1.0 at
ESP 0.18.0). Rejected, as an AST match over every tracked `*.py` in this repo
and its checked-out submodules (tests excluded): a module-scope `__version__`
bound to a string literal (through any compound statement, not into function
or class bodies), and a literal `version=` passed to `fastapi.FastAPI` or a
subclass, resolved through imports, aliases, renames and subclassing. Detector:
`scripts/check_version_literals.py`, pinned by
`scripts/tests/test_check_version_literals.py`. Read the version from
`importlib.metadata` instead, or delete a dunder nothing reads. Exceptions are
exact counts, only for paths inside a submodule (fixed upstream, removed with
the gitlink bump); a lower count, or a file gone from a checked-out submodule,
fails as stale.

### 18. Tests Exercise Reality (#1984, PC-192/PC-193)

A skipped test reports neither pass nor fail. Three PRs in one week carried
integration tests that skipped on a clean runner (an image defaulted to
`:latest`, a store was not provisioned, an env var was unset), and only the
mutation-evidence runner noticed, because a skip voids its baseline.

A test marked `integration` that can reach a skip - a `skip`/`skipif` marker,
`pytest.skip`/`importorskip` in its body or in a same-module helper it calls, or
a fixture that skips, followed through `conftest.py` and through the fixtures
that fixture requests, or an xunit setup hook of its class that skips
(`setup_method`/`setup_class` on any class unless the name is a fixture,
`setUp`/`setUpClass` only on a `unittest.TestCase` under any import alias,
found along the class's MRO) - must carry
`@pytest.mark.may_skip(reason="...", issue="#N")`. Marks given by
`pytest.param(..., marks=...)` count per parameter leg, so a declaration on one
leg does not cover another. The census reads the AST
(`scripts/check_integration_skips.py`) and resolves names in the scope pytest
does (class fixtures and `self.` methods stay in their class), following
`from x import name` into first-party helpers and fixtures. It cannot see a
skip reached through `import x` then `x.helper()`, a plugin fixture or a
dynamically built mark, and it charges a skip in a parametrized fixture's body
to every integration leg of that fixture. A malformed `may_skip` has no budget. The undeclared
count is an exact ratchet: lower it when it drops.

### 17. Cross-Generation Event Compatibility (#1310, ADR-072 D9)

An Executor claims only runs whose `writer_epoch` is no higher than its own
`ORCHESTRATION_EVENT_EPOCH`, so the guard is only as honest as the epoch. The
test compares the `event_type`, `schema_version`, `@event` version string and
validation schema of every orchestration `@event` class with
the snapshot recorded for the current epoch and fails on any difference. A
snapshot is written once per epoch and the generator refuses to overwrite it,
so the only way to green after a schema change is a bump. A bump whose snapshot
equals the previous epoch's also fails: it would strand queued work for nothing.
The release-time half, `just check-event-compat`, parses real payloads with the
previous release's own models.

### 16. Codex Sandbox Stays On (#1398)

Delegated Codex runs through `syn-delegate codex` with its own sandbox on; the
workspace supplies the seccomp/AppArmor policy bubblewrap needs
(`docs/deployment/apparmor-codex-sandbox.md`). The sandbox-and-approvals bypass
flag was once the documented workaround in a shipped workflow prompt, which
agents copy verbatim. The check scans every file tracked by this repository
(not submodules) for any spelling of that flag and has no exemptions; a planted
copy in a scratch repository proves the scan catches it.

### 15. Harness Format Boundary (#1398)

Harness formats change when a vendor ships a CLI; the domain must not. Vendor
transcript parsing and harness-format imports stay behind
`syn_adapters.session_inventory.native_evidence` (agentic-workspace readers).
The check forbids vendor record keys/format literals in the API, clients and
agent_sessions context; `agentic_isolation` / vendor stream imports there and in
replication modules; adapter or I/O imports in the inventory domain services;
any import of those services outside the reconcile slice (duplicated
inference); and harness-name literals in resolver, inventory slices, the
inventory route and replication modules. Exemptions are exact counts and fail
when stale. Its own parametrized mutation tests plant each violation class in a
copy of the tree and assert it is caught. Companion contract:
`apps/syn-api/tests/test_1398_fake_third_harness_contract.py`.

### 14. Answer Honesty (#1341)

A value that can be unknown needs a way to say so. #1341 was three defects
from separate reviews with one cause: unknown was represented with a token
that already means something real - `0`, `[]` - so "we could not find out"
reached the reader as a measurement, and every collapse pointed the unsafe
way. The sharpest: the telemetry query behind the stall detector returns `[]`
when it raises, so the feature built to tell "busy" from "stuck" reports
*stuck* whenever its own telemetry breaks - and "stuck" is the verdict that
tells an operator not to spend money retrying.

The gate reads ignorance from a broad `except` handler, then asks whether the
value it returns is a real answer of that type. `list`, `dict`, `set`, `tuple`
and the numbers spend their entire vocabulary on answers, so there is nothing
left over to mean "I did not find out".

**The question is asked of the returned value, not the signature.** Widening
`list[Row]` to `list[Row] | None` and leaving `return []` in place changes the
declaration and nothing else, so the half-fix stays flagged - that loophole
was found by mutating the gate's own union handling and is pinned by
`test_widening_the_type_but_still_returning_empty_is_not_a_fix`. A whole fix
returns something the answer domain does not contain.

**The gate is narrower than #1341's own wording, on measurements, and says
so.** A rule with a bad false-positive rate gets an exception entry rather
than a fix, so three wider shapes were counted against this repo and rejected,
each with a test pinning that the gate does not see it:

| Shape | Measured | Why it is out |
|---|---|---|
| `except ...: return False` | 10 sites, 1 genuine | Nine are a function reporting on its own attempt (`delete`, `health_check`), where the exception IS the answer |
| `except ...: return ''` | 1 site, 0 genuine | Whether `''` is a real answer is a domain fact, not a type fact; the one site uses it as a documented sentinel |
| `if <source> is None: return <zero>` | 91 sites | Mostly `if not ids: return []`, where empty in means empty out. Even narrowed to non-parameter subjects, 15 remain and a quarter are correct |

That last exclusion has a cost worth stating: **the gate cannot see one of
#1341's own three sites.** `AgentExecutionHandler._detect_exit_code` turns a
`None` exit code into `0`, so an externally removed container reads as clean
success - with no `except` block at all, by falling through past a nullable
local. Catching it needs dataflow, not pattern matching. It is fixed on PR
#1330 (#1319), and `test_the_gate_does_not_see_a_fallthrough_zero` pins that
this gate is not what caught it. #1341's third site, the health endpoint's
`lag`, was already fixed by #1172 before #1341 was filed.

Seeded with the 11 sites live on `main` when it landed - three tracked to
#1262 (PR #1332), eight found by the gate on its first run and tracked to
#1341. The table is the whole budget: `test_no_stale_seeded_sites` requires
the entry to go in the diff that fixes the site.

### 11. Typed Boundaries (#1268, ADR-063)

A boundary that carries domain meaning must declare its structure. Two gates,
two boundaries: `test_typed_cross_context_boundaries` covers Protocol/ABC
signatures crossing a context line, `test_typed_projection_handlers` covers the
event handlers a projection dispatches.

#1268 was handler parameters reading by string key from events that type every
field. **Most were a bare `dict`, which the per-package ratchet in
`fitness-exceptions.toml` scores as zero by design** - so they were not budgeted
debt, they were unmeasured, and `syn-domain` could have doubled its untyped
handlers without moving 440.

The gate grandfathers what is there and refuses the next one. It is a table
rather than a number, and `test_no_stale_grandfathered_handlers` is what makes
that table ratchet: typing a handler requires deleting its key in the same diff,
so a fixed site cannot leave standing permission to break again. Three waivers
in `fitness-exceptions.toml` had gone stale exactly that way before anything
reported it.

Scope is **every production file**, with no filename filter at all. The gate
first scoped itself to `contexts/*/slices/*/projection.py`, then widened to
"is a projection module" when nine sites turned out to sit one directory
outside - and review then found `projection_adapters.py`, which the gate's own
docstring names as where the dispatch flattens the event and which no spelling
of a filename filter had ever opened. A scope named after a path excuses code
for where it is filed; a scope named after a filename excuses it for what it is
called. What a file is named says nothing, so it is not asked: the population
of files is wide and uninteresting, and the population of *functions* inside
them - decided by the dispatch mechanism - is what the rule is about.

**A gate can be narrower than the claim it makes, and #1281 was both halves of
that at once.** Independent review refused the first head on two findings, and
the lesson generalises past this gate:

- **The population was a list of name prefixes.** `on_`, `_apply_`,
  `_accumulate_` - and not `_on_`, which is what `TriggerQueryProjection` calls
  its five live handlers. Adding `_on_` closes one spelling; the defect is that
  a population decided by what handlers are *called* is evaded by any other
  valid convention, silently. It is now derived from the dispatch mechanisms:
  the protocol entry point, `AutoDispatchProjection`'s `on_*` lookup, any
  function the module names somewhere other than a call site, and the closure
  over anything a handler hands a piece of its own payload to.
- **The rule was a list of rejected spellings, and it contradicted its own
  failure message.** The message says a `TypedDict` is not an acceptable fix;
  converting a parameter to one made the gate green, and three `TypedDict`
  payloads were already live. `object`, `dict[str, str]` and an absent
  annotation were missed the same way. The accepted boundary is now named
  positively - a payload read by attribute that declares its fields - and the
  three ways to fail it are categorical, so there is no list left to be
  incomplete.

That re-baselined the table from 110 to 171. Every one of the 61 was always
this defect; the gate could not see it. Same rule as #1188 and #1248: measured
correctly, never relaxed, down only from here.

**A third finding said the remaining defect was the population, not the
count.** A gate that reports zero over code it never read is worse than no
gate, and cannot be checked by its number. Six more dispatch shapes were
constructed against the head; five are now closed - the filename scope above,
a table holding the function instead of its name (live: nine `_dedup_*`
extractors on the GitHub event pipeline), that table inlined as a local, a
name built from a literal prefix, and `__getattribute__`. That took the table
from 173 to 211 (+38, none removed; 171 above plus the two the binding-form
fix had already added), and retyping the two `TriggerHistoryAdapter` payloads
rather than grandfathering them took `untyped-dicts` `syn-adapters` from 208
to 206.

Three shapes stay open and are now **stated in the gate's docstring with a
test each pinning that it does not see them**: a handler registered by a
decorator, a dispatch table in another module, and anything under `lib/`
(`checkpoint.py`, which defines the `on_*` contract, is in the
event-sourcing-platform submodule and is out of `_PRODUCTION_DIRS` by
construction). The claim the gate makes was narrowed to match: not that the
population is complete, but that *within one production module*, a function
reached by the four mechanisms has every annotated parameter checked. A
documented hole gets fixed; a hole certified as closed does not.

### 10. Declaration Integrity (ADR-069 D5)

A phase schema field may exist only if some code path applies or refuses it.

#1039 was four fields - `input_artifacts`, `allowed_tools`, `execution_type`,
`argument_hint` - validated, persisted, projected, re-exported as YAML, and
dropped before execution. `ExecutablePhase` has one production construction
site, so a field not passed there is inert by construction. Every one of them
had a default, so omitting it was legal Python and legal pyright, and nothing
failed: phases ran, the dashboard rendered the values, the declarations meant
nothing.

The gate classifies every field as applied, refused, or validated, and checks
the classification against the AST rather than against a comment. Both halves
were verified by reintroducing the real defect: an earlier substring-based
version PASSED with #1039 restored, because the command builder mentions
`allowed_tools` whether or not the handler ever sets it. It now asserts the
keyword is passed at the constructor call.

### 13. Pointer Reachability (#1336)

A submodule pointer recorded in this repo must already be merged into that
submodule's own default branch.

Nothing asked before. CI checks the submodule out by SHA, finds it, builds and
goes green whether or not that SHA lives only on a feature branch of the
submodule repo; `check-submodules` asks whether the submodule is initialized and
at its recorded commit, which it is. Merging such a PR leaves main pointing into
an unmerged branch, and every fresh clone breaks as soon as that branch is
deleted or rebased. #1329 is the live instance: green, and unmergeable for
exactly this reason.

**This gate uses the network, and that is the decision, not an accident.** The
property is "has the submodule change landed upstream", and only upstream knows.
Every offline spelling of it interrogates the local clone, which was populated by
the commit under test, so it would report green over precisely the state #1336
describes. There is no honest offline version, only a reassuring one -- see the
ADR-062 amendment.

It is affordable because `fitness-invariants` runs inside `just preflight`, and
preflight already pulls the pinned workspace image and queries the registry. In
CI the owner is the `architectural-fitness` job, which checks out with
`submodules: true` and runs `just preflight`.

**There is deliberately no skip.** An unreachable remote is a FAILED test
carrying git's own stderr. A gate that goes quiet exactly when it cannot see is
the failure mode the issue was filed about, and it would be this one.

The failure message is most of the value: it names the submodule, the SHA, and
the branches that do contain it, so the reader learns "your submodule PR has not
merged yet" rather than "something is wrong". Three shapes are distinguished --
on another branch, on no branch at all (never pushed), and absent from the remote
(rebased away and collected).

**The fetch is not a detail (#1337).** The gate's first revision asked a plain
`git fetch origin` and then for ancestry, and failed all four pointers on its own
CI run while every one was merged. `actions/checkout` runs
`git submodule update --depth=1`, which is shallow *and* single-branch, and takes
the branch tip before the pointer -- so that fetch transfers nothing, the shallow
boundary stands, and tip and pointer sit in two fragments with no path between
them. Ancestry is then not false, it is unanswerable; and with only the default
branch in the refspec, `branch -r --contains` had nothing to name, so the message
degraded to "it has not been pushed" about a commit that was pushed. The fetch
therefore names a full refspec and unshallows, and a guard reports a graph it
could not repair as a gate bug rather than as a verdict. Condition 2 of the
ADR-062 amendment, applied to the local graph: "cannot tell" must not reach a
reader as "no".

### 12. Request Contract Honesty (#1313)

A request that asks for something the server does not implement must be told
so. FastAPI drops an undeclared query parameter rather than refusing it, so a
filter that does not exist read as a filter that matched everything: 200 and an
UNFILTERED page, with nothing in the response to distrust. The failure is
directional -- always MORE rows than asked for, always looking successful --
which is why an agent narrowing to one execution silently got every execution.

`syn_api.strict_query.reject_unknown_query_params` is registered once, as a
global dependency in `create_app()`, and answers 422 naming the unknown key and
listing the accepted ones.

**Why this is a fitness function and not a test beside the fix.** #1263 and
#1306 were both this defect, and both were closed by adding the one missing
parameter to the one endpoint someone had complained about. Neither could catch
the next endpoint. The property is "every route, including the ones not written
yet", so the test DISCOVERS its subjects from the live app instead of listing
them -- a hand-maintained list would have the same half-life as those two
fixes.

**Why this one boots the app.** Every other gate here is static AST analysis.
This property is "the running app answers 4xx", and whether a parameter is
declared is decided by FastAPI's dependency graph at route-construction time,
not by anything visible in a source file. Reading the source could only
re-implement `get_dependant` and would drift from it silently.

## Configuration Surfaces

### 1. `fitness.toml` (APSS declarative thresholds)

Controls complexity, size, and coupling budgets evaluated by `aps run fitness validate .`.

| Rule | Threshold | Level |
|------|-----------|-------|
| Cognitive complexity (function) | <= 15 | error |
| Cyclomatic complexity (function) | <= 10 | error |
| LOC per function | <= 100 | warning |
| LOC per file | <= 750 | error |
| Fan-out per module | <= 30 | error |

Exceptions in `fitness-exceptions.toml` (APSS format, separate from the pytest one).

### 2. `ci/fitness/fitness_exceptions.toml` (pytest structural checks)

Grandfathered violations and registries for pytest-based fitness tests.
Every entry MUST reference a GitHub issue. Budgets are ratchets - they
can only decrease, never increase.

Sections:
- `[layer_separation]` - domain files importing from adapters
- `[bounded_context_isolation]` - files exceeding context import limits
- `[event_sourcing_handle_command]` - direct _handle_command() calls
- `[event_construction_outside_aggregate]` - DomainEvent construction outside aggregates
- `[projection_purity]` - project-specific allowed import prefixes
- `[in_memory_state]` - registry of in-memory state requiring classification
- `[in_memory_adapters_guarded]` - classes matching the in-memory adapter rule that are not guarded (ADR-060). A non-adapter carries a `reason`; a real violation carries a `reason` and an `issue`. Stale entries fail the test

### 3. Inline in test files (being migrated to TOML)

Legacy: some tests define config inline. Being consolidated into
`fitness_exceptions.toml` for single-source-of-truth.

## Test Inventory

### Event Sourcing (`ci/fitness/event_sourcing/`)

| Test | What it enforces | Principle |
|------|------------------|-----------|
| test_aggregate_purity | Aggregates: no IO, no async, no infra imports | 3, 8 |
| test_esp_fitness | Projection purity (whitelist), ProcessManager structure | 3 |
| test_event_ownership | Events only constructed in aggregate_*/ dirs | 1 |
| test_event_sourcing_patterns | @command_handler used, not _handle_command() | 1 |
| test_projection_data_flow | Projections declare subscriptions, have names, valid versions | 6 |
| test_projection_registry | Coordinator and manager registry consistent | 6 |
| test_projection_wiring | Correct projection count, unique names, handlers exist | 6 |
| test_aggregate_guards | @command_handler methods have precondition guards before _apply() | 1 |
| test_restart_safety | Catch-up replay produces zero process_pending() calls | 3, 5 |
| test_orchestration_event_schema_snapshot | Orchestration event types, versions and schemas equal the current Event Epoch's snapshot | 17 |
| test_dedup_durability | Pipeline uses durable, content-based dedup; dedup port is wired | 4 |

### Code Quality (`ci/fitness/code_quality/`)

| Test | What it enforces | Principle |
|------|------------------|-----------|
| test_bounded_context_isolation | Max N foreign context imports per file | 2, 8 |
| test_dependency_direction | Package hierarchy: shared -> domain -> adapters -> api | 2, 8 |
| test_layer_separation | Domain doesn't import adapters/API at runtime | 2, 8 |
| test_error_propagation | No silent except: pass handlers | 2 |
| test_in_memory_state_audit | Every in-memory state var is classified | 9 |
| test_in_memory_adapters_are_guarded | No in-memory adapter is constructible in production (ADR-060) | 9 |
| test_harness_format_boundary | Vendor formats only in adapters; one inference owner; no harness branches | 15 |
| test_no_hardcoded_version_literals | No literal `__version__` or `fastapi.FastAPI(version=...)` (aliases resolved) in this repo or its submodules | 19 |

### API (`ci/fitness/api/`)

| Test | What it enforces | Principle |
|------|------------------|-----------|
| test_background_task_safety | BackgroundTasks closures handle errors | 2 |
| test_cost_query_separation | Cost routes use query services, not projection stores | 8 |
| test_prefix_resolver_coverage | GET /{id} endpoints use resolve_or_raise() | 8 |
| test_cost_ceiling | Dispatch chain has rate limit + budget check wired, config bounded | 7 |
| test_unknown_query_params_rejected | Every route refuses a query parameter it does not declare | 12 |

### Infrastructure (`ci/fitness/infrastructure/`)

| Test | What it enforces | Principle |
|------|------------------|-----------|
| test_compose_consistency | Docker Compose valid, build args match Dockerfiles | 8 |
| test_phase_definition_roundtrip | PhaseDefinition serialization is lossless | 8 |
| test_proxy_hostname_agreement | Envoy/injector/proxy URL configs agree | 8 |
| test_workspace_settings_consumed | Every SYN_WORKSPACE_* / SYN_SECURITY_* setting has a production consumer (#1805) | 8 |
| test_collector_owns_no_schema | The collector has no DDL path; the API is the only observability schema owner (#2412) | 8 |

## Writing New Fitness Tests

Every fitness test file follows this contract:

1. **One file per invariant.** Don't combine unrelated checks.
2. **Config in TOML.** Whitelists, registries, and exceptions go in `fitness_exceptions.toml`.
3. **Reference the principle.** Docstring names which of the 9 principles it enforces.
4. **Actionable failures.** Messages explain HOW to fix, not just WHAT failed.
5. **Use `@pytest.mark.architecture`** on every test class.
6. **Static over dynamic.** Prefer AST analysis. Integration tests get `@pytest.mark.integration`.

```python
"""Fitness function: <name>.

<What invariant this enforces.>
Principle: <N>. <Name> (docs/architecture/architectural-fitness.md)
"""

import pytest
from ci.fitness.conftest import repo_root, production_files, load_exceptions, rel_path

@pytest.mark.architecture
class TestMyInvariant:
    def test_the_thing(self) -> None:
        """<What this checks.>"""
        # ... AST analysis, import checking, grep, etc.
        if violations:
            pytest.fail(
                f"Found {len(violations)} violation(s):\n"
                f"  {joined}\n\n"
                "To fix: <specific instructions>"
            )
```

## Shared Helpers (`ci/fitness/conftest.py`)

- `repo_root()` - repository root Path
- `production_files(root)` - all .py files under apps/*/src and packages/*/src
- `load_exceptions(root)` - full fitness_exceptions.toml as dict
- `rel_path(path, root)` - normalize path for exception key lookup

## Shared Utilities

- `ci/fitness/_imports.py` - AST-based import analysis (ImportInfo, extract_imports, runtime_imports)
- `ci/fitness/_event_discovery.py` - scan domain/events/ for @event-decorated classes
- `ci/fitness/event_sourcing/conftest.py` - aggregate_files() discovery
