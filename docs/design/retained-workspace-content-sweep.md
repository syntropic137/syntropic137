# Content proof: reclaiming a retained workspace whose content is on the remote (#2321, part 2)

**Status:** design, revision 1. Nothing here is built. Checked against
`origin/main` @ `e2e02e794` on 2026-11-29. Every `file:line` below was read at
that revision. Claims not read there are labelled **Assumption**.

## The ask, and what it really covers

#2321 part 2: *"a sweep that compares blobs, not SHAs, against the remote. It
deletes only directories whose every changed and untracked file exists on the
remote, and keeps and reports everything else. The guard's refusal to delete
unproven work stays as it is."*

The issue's motivating case is "a dangling commit in no ref can still be
byte-identical to `main`". On main today that case is **not** kept by the SHA
proof. It is kept earlier, by the store-risk check:

| What holds the commit | Which clause keeps the directory | Where |
|---|---|---|
| no ref and no reflog (truly dangling) | `_store_risk` → `UNREACHABLE_OBJECTS` (`git fsck --unreachable`) | `orphaned_workspace.py:303`, `:309-322`; adapter `stale_dirs.py:504-516` |
| a reflog entry or a local ref only | `_unproven` → `UNPUSHED_UNPROVEN` | `orphaned_workspace.py:306`, `:325-351`; adapter `stale_dirs.py:482-502` (`--reflog` at `:501`) |

So a design that never overturns store risk does not fix the case #2321 names.
The design below overturns `UNREACHABLE_OBJECTS`. It never overturns
`SUBMODULE_STORE_UNPROVEN`, and the reason for that split is the answer to Q1.

The vocabulary used here:

- **Content proof**: the proof that every piece of content a directory holds,
  and no ref the remote advertises already covers, is an object the remote
  serves. Content means trees and blobs. It does not mean commit or tag objects.
- **Served objects**: every object id reachable from the refs a named remote
  advertises, read from a store that holds only what that remote sent.
- **Commit envelope**: what a commit object holds besides its tree, which is
  the message, author, committer, dates and parents. A content proof does not
  preserve it. See open question 1.

## 1. Where it lives

### Decision: a second judgment, composed after the guard, never inside it

`guard_stale_workspace_dir` (`orphaned_workspace.py:267-306`) is unchanged. The
issue fixes that as an owner constraint: "The guard's refusal to delete
unproven work stays as it is." A new domain function judges again only the
directories the guard kept for an overturnable reason:

```python
async def prove_content_on_remote(
    stale: StaleWorkspaceDir, kept: Retained, content: WorkspaceContent, served: ServedContent
) -> ReclaimableDir | Retained: ...
```

It returns `kept` unchanged, apart from a more specific `detail`, whenever it
cannot prove everything.

It is composed in exactly one place, the reclaimer's `_guarded`
(`workspace_dir_reclaim.py:305-317`). That is the only caller of the guard
(`:314`), and every later judgment goes back through it: the claimed look
(`_judge_claimed` → `_guarded`, `:480`) and the marked, final look before the
delete (`_judge_marked` → `_judge_claimed`, `:501`, used at `:365` and on
resume at `:404`, #2378/#2393). Composing it there means the claim, the second
look and the final judgment all apply the same composed verdict without any
extra code. A directory the first look reclaims by content can therefore never
be put back by a second look that only knows the SHA proof.

The startup orphan guard (`OrphanedWorkspace`, #1560) is out of scope. Its
containers are still running, so it is not judging stale directories.

### Why not a new clause inside the guard, after `_unproven`

- The owner constraint above rules it out.
- The guard stops at the first proof that fails (`:276-306`). A `DIRTY` keep at
  `:285` never ran the store-risk or unpushed checks. So a content proof cannot
  just "overturn the reason it was given". It has to take its own full
  inventory of everything the directory holds. That is a different operation
  from the guard's fail-fast walk, and it costs a network fetch the guard must
  not pay for every directory. Keeping the two apart keeps the guard cheap,
  and it keeps "proven by SHA" and "proven by content" separate in the logs.

### Which keeps it may overturn

| Guard reason | Overturn? | Why |
|---|---|---|
| `UNPUSHED_UNPROVEN` (`:325-351`) | **Yes** | Commits held by a local ref or reflog. Their trees and blobs are content. Only the commit envelope is lost (open question 1). |
| `UNREACHABLE_OBJECTS` (`:318-322`) | **Yes** | The case #2321 names. Every unreachable tree and blob must be served. An unreachable commit or tag is proven through its tree. |
| `DIRTY` (`:283-286`) | **Yes, with limits** | Every changed, staged or untracked regular file must be a served blob. A deletion or a mode-only change carries no blob and keeps the directory (see Q3 and open question 4). |
| `UNVERSIONED` (`:291-299`) | **Yes** | Each file is hashed as a blob and checked. This rarely helps in practice: ignored build output is almost never committed anywhere. **Assumption:** most `UNVERSIONED` keeps stay kept. |
| `STASH` (`:279-281`) | **Never** | Proving a stash's content would be easy. But a stash is an explicit act that says "keep this", and the guard checks it first for that reason. Deleting it on the grounds that the bytes exist elsewhere overrides an intent the agent stated. See open question 3. |
| `SUBMODULE_STORE_UNPROVEN` (`:312-315`) | **Never** | A submodule's objects belong to a remote the Execution does not name. `OwnerExecution.repositories` (`:161-162`) lists only the superproject's clones. There is no pinned URL to prove them against, and proving them against any other URL would let the agent pick its own remote (Q3). |
| `UNREADABLE` (`:288-290`) | **Never** | "I could not look" never counts as "nothing is there". |
| `UNOWNED`, and every pre-guard reason (`NOT_TERMINAL`, `MOUNTED`, `CAPTURE_UNKNOWN`, `IDENTITY_CHANGED`, `DELETE_FAILED`) | **Never** | They say nothing about the work. Most never reach the guard (`_judge_owner`, `workspace_dir_reclaim.py:271-303`). |

Because the guard stops early, the content proof starts by re-checking the
never-overturn clauses it may have skipped: no stash, no submodule store, and
every repository readable. It uses the existing `HostWorkspaceGit` methods for
this (`has_stash`, `has_submodule_store`, `orphaned_workspace.py:212-256`). If
any of them fails, it returns `kept`.

## 2. What "provably on the remote" means for blobs

### The proof

Let **I**, the inventory, be the content the directory holds that no
advertised tip already covers:

1. every tree and blob reachable from an unproven commit, i.e. the commits the
   adapter counts at `stale_dirs.py:497-502`, with each commit replaced by
   its root tree;
2. every unreachable object from `git fsck --unreachable` (`:504-516`), with
   commits and tags replaced by the trees they name;
3. every changed, staged or untracked regular file of each non-bare
   repository, hashed as a blob (the files `is_dirty` detects, `:459-480`);
4. every file from `unversioned_paths` (`:548`), hashed as a blob.

The directory is reclaimable by content when **I ⊆ S**, where **S** is the
served objects of the URLs in `stale.remote_urls`.

Trees are included because they record paths and modes. An unproven commit
whose root tree is served is proven by that single id, so the motivating case
costs one lookup. A tree that is not served is opened, and its entries are
checked one by one.

### Getting S without trusting local state

`git ls-remote`, which is how `GitLsRemote` works (`remote_refs.py:39-97`),
returns ref tips only (`parse_ls_remote`, `:100-110`), so it cannot list blobs. The workspace's own
store cannot be used either. It is the agent's to write, and a tip it holds
says nothing about what the remote holds (the existing rule is at
`orphaned_workspace.py:249-256` and in `_held_commits`, `stale_dirs.py:536-546`).

Proposal: keep one **scratch store** per remote URL. It is a bare repository
in a host directory owned by the API's uid, outside every workspace and never
mounted into one. It receives only what that remote sends:

```
git -c protocol.ext.allow=never -C <scratch> fetch --filter=blob:none --no-tags \
    --refmap= -- <url> '+refs/heads/*:refs/served/heads/*' '+refs/tags/*:refs/served/tags/*'
git -C <scratch> rev-list --objects --missing=print --all     # trees + blob ids, no blob bodies
```

- `--filter=blob:none` fetches commits and trees only. Trees name every blob
  id, so the full set of blob ids is known without downloading a single blob.
  **Assumption:** every remote we support implements partial-clone filters.
  GitHub does. If a remote does not, the fetch fails and the directory is kept.
- `rev-list --missing=print` lists blob ids that are named but absent, and does
  not fetch them. Never ask the scratch store about an object by
  `cat-file`: in a partial clone that triggers a lazy fetch from the promisor
  remote. `GIT_NO_LAZY_FETCH=1` also prevents that, but it needs git ≥ 2.44.
  **Assumption:** the API image's git version has not been checked. This
  workspace has 2.39.5, so the design must not depend on that variable.
- `git fetch` checks every object it receives against its id (`index-pack`),
  so S holds what the remote actually sent. **Assumption:** this relies on
  git's SHA-1 collision detection (sha1dc). It is the same trust the SHA
  proof already places in object ids.
- The scratch store's object format must match the remote's, and every blob
  hash in items 3 and 4 is computed in that format, not the workspace's. A
  mismatch keeps the directory.

### Which refs count

Branches and tags, i.e. `refs/heads/*` and `refs/tags/*`, across their full
history.

- **Not the default branch only.** Squash-merges and deleted PR branches mean
  content often sits on a release branch or a tag. Limiting S to one branch
  keeps more directories and secures nothing more, because every advertised
  ref is equally "on the remote".
- **Not only the tips.** A PR that was squash-merged and then edited on `main`
  leaves its blobs in `main`'s history, not in its tip tree. Fetching history
  costs trees and commits, never blobs.
- **`refs/pull/*` is excluded in revision 1**, although the SHA proof counts it
  today (`ls-remote` with no pattern, `remote_refs.py:70-80`). On a public
  repository, anyone who can open a PR writes those refs. GitHub keeps them,
  but nothing in our model owns them. See open question 2.

### Cost

**Assumption:** all figures below are estimates and have not been measured.
Slice 3 must measure them before the defaults are fixed.

| | First fetch of a repo | Later passes | Per directory |
|---|---|---|---|
| Network | commits and trees of full history. **Assumption:** tens of MB for a repository like this one, more for large monorepos | incremental fetch, usually KB to a few MB | **none**: the proof is local |
| Disk | that blobless store, once per repository | grows with history | none beyond the hashing pass |
| Time | **Assumption:** tens of seconds | **Assumption:** seconds per repository | one `rev-list` over the dir's unproven objects plus hashing of changed files. Bounded by the dir's own size. |

The cost scales with **distinct repositories**, not executions. At the
1,000-execution north star the executions run against a small set of
repositories (**Assumption**). That means a few hundred MB of scratch stores
and one incremental fetch per repository per pass. If each directory paid a
fetch of its own, the cost would scale with executions, and the design avoids
that. S is computed once per URL per pass and shared by every directory and
every re-judgment in that pass, and it is never written to the event store.
It is process-local cache, rebuilt from the remote. Losing it on restart costs
one fetch, never a wrong deletion.

**Proposed throttle:** run the content proof only when `disk_pressure` reports
low or critical, the trigger that already wakes the reclaimer
(`workspace_dir_reclaim.py:9`, `:897-902`). Do not run it on every tick. See
open question 6.

## 3. Security

### The URL is already pinned, so reuse it

The remote is never read from `.git/config`. `StaleWorkspaceDir.remote_urls`
(`orphaned_workspace.py:195-210`) is filled from the Execution's read-model
record: `OwnerExecution.repositories` (`:161-162`), set from `row.repos` in
`ReclaimReadModels.execution_record` (`workspace_dir_reclaim.py:742-755`, ADR-058),
and passed at `:302`. The content proof takes the URLs from the same field and
from nowhere else. `RepositoryRef` (`contexts/_shared/repository_ref.py:25`)
is how a GitHub URL is normalized. The scratch store is keyed by
`RepositoryRef.https_url` when the URL parses as one. Any other URL is used
verbatim and must not start with `-`, the same rule as `remote_refs.py:57`.

### Credentials: reuse `github_app_credential`, keep the env discipline

`github_app_credential` (`remote_refs.py:144-165`) mints a read-only
(`contents: read`) installation token scoped to one repository. `GitLsRemote`
passes it as `http.extraHeader` through `GIT_CONFIG_COUNT/KEY/VALUE` env
entries (`:60-68`), never through argv or disk. The fetch follows the same
rules:

- The token is minted per fetch and never written into the scratch store's
  config. The fetch names the URL directly, so no `remote.*` section exists
  to hold a header.
- It uses the same environment as `_ls_remote_env` (`remote_refs.py:113-123`): no system or global
  config, `HOME=/nonexistent`, no terminal prompt, plus
  `protocol.ext.allow=never` (`:73`). It also sets
  `GIT_ALLOW_PROTOCOL=https` for GitHub URLs, so a recorded URL cannot point
  the fetch at `file://` or `ssh://`. **Assumption:** non-GitHub URLs are read
  anonymously, as `github_app_credential` returns None for them (`:150-152`).
- A token that cannot be minted raises, and the directory is kept (`:147-148`).

### Nothing local reaches the remote

The fetch negotiates from the scratch store, which holds only objects the
remote sent. The workspace's store is never an alternate of it and never a
source of `have` lines. So the proof sends no local object id, path or
content to the network. Hashing the workspace's files happens on the host.

### Symlinks, hard links, modes: equal content, or only an equal id?

A blob id names the bytes of a file and nothing else.

- **Symlinks.** git hashes a symlink as a blob of its target string. A blob
  match therefore cannot tell a symlink from a regular file with those bytes.
  Revision 1 proves **regular files only**. A changed, untracked or unversioned
  symlink, gitlink, socket or device stays unproven and keeps the directory.
  The walk never follows a link. It reads the link itself, as
  `_unversioned_under` already lists symlinks as members
  (`stale_dirs.py:770-788`). So a link cannot make the proof hash a file
  outside the workspace.
- **Hard links.** Deleting a hard link unlinks one name and leaves the inode
  for any other name, so a match on bytes is a match on content. A hard link to
  a file outside the workspace is hashed but never sent anywhere (see above).
- **Modes.** Trees carry modes, so items 1 and 2 of the inventory prove them:
  a tree is served only with the same entries and modes. Items 3 and 4 do
  not. A working-tree file proven by its blob loses its executable bit if the
  remote only holds it as `100644`. Revision 1 accepts that loss for regular
  files. See open question 4.
- **Filters.** Working-tree files are hashed raw (`git hash-object
  --no-filters`), so `.gitattributes`, which the agent writes, cannot shape
  the hash. A CRLF file then does not match its LF blob, and the directory is
  kept. Keeping is the safe direction: hashing with filters would let an `eol`
  rule make different bytes look proven.
- **The workspace's own objects.** Items 1 and 2 read trees out of an object
  store the agent could have edited by hand. The inventory requires `git
  fsck` to exit 0 (it already runs for `unreachable_objects`, `stale_dirs.py:511`), so an
  object whose bytes do not hash to its name stops the proof.
  **Assumption:** `fsck` verifies loose and packed object hashes by default.

## 4. Failure modes

The content proof fails closed everywhere, with the same rule as the guard
(`orphaned_workspace.py:271-273`): it never raises, and any failure returns
`kept`.

| Failure | Outcome |
|---|---|
| Some of I is not in S | keep, reason unchanged, `detail` says `N object(s)/file(s) not on <url>, e.g. <path>` |
| Fetch fails, times out, or exceeds a byte budget | keep. S for that URL is unknown for the rest of the pass, so no directory naming it is proven |
| Token cannot be minted | keep (the same as `remote_refs.py:147-148`) |
| Scratch store unreadable or corrupt | keep. Discard the store, and the next pass refetches |
| A file changes while it is being hashed | the second and final judgments hash again; a mismatch keeps |
| A never-overturn clause appears (stash, submodule store, unreadable) | keep, with that reason |
| Mixed object formats | keep |

**The race with the final re-judgment (#2378, #2393).** The final judgment
before the delete (`_judge_marked`, `workspace_dir_reclaim.py:485-505`) goes
through `_guarded`, so it re-runs the content proof in full. The re-run
re-hashes the directory and re-reads its object store. The one input it does
not refresh is S, which is cached for the pass. To cover that, the final
judgment re-reads `ls-remote` for each URL, which the guard does anyway
(`orphaned_workspace.py:336-338`). The proof is valid only if every tip
whose history built S is still advertised. A tip that moved or vanished
keeps the directory until a later pass refetches.

**The window that remains.**

- A branch deleted or force-pushed on the remote after the final judgment.
  The SHA proof has the same exposure today.
- A writer that already holds a file descriptor inside the directory, as
  stated in the reclaimer's docstring (`workspace_dir_reclaim.py:30-37`).

The content proof closes neither of these and must not claim to.

## 5. Reporting

**Now: no new field and no new event.** A keep the content proof could not
overturn keeps the guard's reason and gets a more specific `detail`, e.g.
`3 file(s) not on https://github.com/o/r, e.g. src/a.py`. That `detail` already
flows to:

- the reclaimer's per-pass log line (`_log_outcome`, `workspace_dir_reclaim.py:624`)
  and the /health counts per reason;
- `PhaseWorkspaceRetained.detail`, which is free text
  (`PhaseWorkspaceRetainedEvent.py`), through `record_reclaim_keeps`
  (`reclaim_keeps.py:21-35`, wired at `lifecycle.py:773`).

The recorder records once per workspace and reason
(`retained_workspace_record.py:48-75`), and the reason does not change. So a
count that changes from pass to pass appends no event, which is the outcome we
want.

A directory reclaimed **by content** must be logged distinctly from one the
SHA proof reclaims: `WorkspaceReclaimed ... proven_by=content, envelopes_dropped=N`.
It deleted commit objects the remote never held.

**Later, if the owner wants it typed:** a `PhaseWorkspaceRetained` v2 with
`content_unproven: int | None`, plus an upcaster. Until a consumer reads the
number, the free-text `detail` is enough (open question 5).

## 6. Slices

Each slice is ≤ 300 LOC including tests. Each lands behind the previous one.
Mutations are committed under `.mutations/` as patches, per
[agent_mutation_evidence.md](../../.claude/skills/devops/agent_mutation_evidence.md).

| # | Slice | Contents | Tests (unit unless noted) | Mutations the tests must kill |
|---|---|---|---|---|
| 1 | **Port + domain judgment** | `WorkspaceContent` and `ServedContent` Protocols, `ContentInventory` (frozen dataclass: `objects: frozenset[str]`, `files: tuple[ContentFile, ...]`, `unprovable: tuple[str, ...]`), and `prove_content_on_remote`, in the `execute_workflow` slice beside the guard. Not wired. | Test doubles drive every row of the Q1 table. A `STASH` keep with a fully served inventory stays kept. Doubles that raise keep the directory. | Allow `STASH` to be overturned; treat an empty `remote_urls` as proven; return reclaimable when the inventory raises; skip the re-check of the never-overturn clauses |
| 2 | **Host inventory adapter** | `SubprocessHostWorkspaceGit.content_inventory`: unproven-commit trees, fsck-unreachable objects, raw `hash-object --no-filters` of changed, untracked and unversioned regular files, symlinks marked unprovable | real `git` in tmp repos (the existing adapter-test pattern): a reset-away commit equal to a served tree; a symlink; a CRLF file; an unreachable blob | drop `--no-filters`; follow symlinks; omit untracked files; ignore a non-zero `fsck` exit |
| 3 | **Remote served-content adapter** | scratch-store fetch (`blob:none`, heads and tags), `rev-list --missing=print`, `github_app_credential`, env as in `remote_refs.py`, `GIT_ALLOW_PROTOCOL`, timeout and byte budget. Measures the costs in Q2. | a local bare remote over `file://`, allowed in tests only. Asserts no token reaches argv or the scratch config. | read objects with `cat-file` (lazy fetch); write the header into config; count `refs/pull/*` |
| 4 | **Wiring** | composed in `_guarded`, gated on `disk_pressure`, S cached per pass, the final judgment's tip re-check, the `proven_by=content` log line | reclaimer tests: deleted only when all three judgments agree; a tip that vanishes between the first and the final judgment keeps the directory | compose only on the first look; skip the tip re-check; run without disk pressure |
| 5 | *(optional)* typed reporting | `PhaseWorkspaceRetained` v2 and an upcaster | consumer-side test on `GET /executions/{id}` | the field written but dropped at the projection |

## 7. Open questions for the owner

1. **Commit envelopes.** A content proof deletes commit messages, authorship
   and parentage that the remote never held. Is "the trees are served" enough,
   or must an unproven commit also be shown by a merged PR (for example, a
   squash-merge whose result tree equals the commit's tree)?
2. **`refs/pull/*`.** The SHA proof counts it, and this design does not. Should
   the two match? Counting it would prove more directories. But on a public
   repository it lets an outsider's PR create the proof.
3. **Stash.** Is a stash's explicit "keep this" binding, or is its content just
   content? This design never overturns it.
4. **Deletions and modes in a dirty tree.** A deletion holds no content, and a
   chmod holds no blob. Today both keep the directory. Should a deletion count
   as proven, or a lost executable bit be accepted?
5. **Typed reporting.** Is free-text `detail` enough, or does an operator need
   `content_unproven` as a typed field (slice 5)?
6. **When it runs.** On disk pressure only (proposed), on every pass, or as an
   operator command beside `just vps-reclaim` (`vps_reclaim.py:1-12`)?
7. **Closing fact.** The vocabulary's open **Unclear** asks whether a Retained
   Workspace that a later pass reclaims should be closed by a second fact. A
   content reclaim makes that question more pressing.
8. **Scratch stores.** Where they live (a settings path under ADR-004), and
   when one is garbage-collected after its repository stops being used.

## Corrections found while checking the premise

- `docs/architecture/orchestration-ubiquitous-language.md` (Retained Workspace)
  said the stale-directory reclaimer does NOT record a Retained Workspace. It
  does: an observer outside the janitor records it (`reclaim_keeps.py`,
  `lifecycle.py:773`). Corrected in the same change as this note.
- The same stale claim is in the `PhaseWorkspaceRetainedEvent` docstring ("The
  stale-directory reclaimer does not write it"). That file is code, and this
  change is docs only, so the docstring is **not** edited here. It is flagged
  for the first implementation slice.
