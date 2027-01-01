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
| One contract under two names in a recipe, requested or not | The phase is refused at dispatch. What counts for a tool is by its name |

`required_capabilities` keeps its meaning from ADR-081: what the *harness* must be able to enforce.
A tool is a separate grant from the *platform*, so it gets its own list and its own error.

### D3. The runner supplies what the agent must not choose

A registration can bind inputs. For a build tool the repository and commit are bound: the broker
commits the workspace on the job's own base, so an agent can neither build another repository nor
claim a verdict for files it did not write. The client shows only the unbound inputs.

A tool that does not work on the job's files is registered with no binding. Its `pass` is no proof
about the files. If it is a program, its contract may not use the names that a binding fills in. For a
request over HTTP they are ordinary names (D7).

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

**Nothing that a tool says can keep a line from being written, or make one that is not read.** One
function writes every line of `calls.jsonl`, and it and the proof of the builds share one limit
(`jobs/record_line.py`). What a build tool says about its result (its job, its cost, the place) may
have 2 KiB together, and no lists or objects. If it does not fit, the line has none of it, and
`left_out` names the fields. A `pass` or `fail` is then `unknown`, for the agent too, because nobody
could check it. Any other outcome stays. A `detail` of more than 2000 characters is cut in the
middle, and says so: the reason for a failure is at its end. A refused call has no `detail` on record,
because the agent could choose its text. A contract whose id and version have
more than 200 characters together is refused before the job starts, by the same rule that the proof
has for a record. So no other field can make a line too long. If one ever does, the writer leaves it
out and names it in `left_out`, and the call keeps its outcome, for the agent and on record: a change
that is known to be done stays known. A line with `left_out` is never evidence for a build. The proof
calls it `UNPROVEN`, unless it is clearly about another tool than the one that `--tool` names.

### D6. The core names no tool

Tools arrive as recipe data and operator registration. A fitness test fails if platform code names
one. The first real registration is AweHelm's build service, in AweHelm's deployment.
One module knows a particular service: `jobs/build_history.py` reads the history of the service
behind the first tool, to check a job's record afterwards, and neither the broker nor a job uses it.

### D7. A REST API is a tool without a program

Added on 2026-12-31. A contract with `protocol: http` says which request each operation is. The
broker sends it itself, so there is no wrapper program to write, install or trust:

```yaml
name: issues
protocol: http
contract:
  id: example.issues
  version: 1.0.0
  implementation: { version: 2.3.0 }
  credential: { ref: issues, delivery: proxy-injected }
  timeout_s: 30
  operations:
    - name: comment
      effects: mutating
      http:
        method: POST
        path: /v1/issues/{id}/comments
        json: { body: "{text}" }
      input:
        type: object
        additionalProperties: false
        required: [id, text]
        properties:
          id: { type: string, pattern: "[0-9]{1,9}" }
          text: { type: string, max_length: 2000 }
  statuses:
    - { status: 201, class: pass, retry: never, meaning: Commented }
    - { status: 404, class: fail, retry: after-change, meaning: No such issue }
```

`http` takes the place of `argv`, and `statuses` that of `exit_codes`. `query` is the third place
for an input, next to `path` and `json`.

- **The contract names no host.** `credential.ref` is the name of the connector in `tools.json`.
  The operator decides there which service it is, and that it has `"access": "broker"` (ADR-080
  D9). A contract cannot set a header either. A connector has a host and a port and no path of its
  own, so a contract writes the whole path.
- **An input fills one whole value**: a segment of the path, a value of the query or a value in
  the JSON. It is always encoded, so it adds no parameter, no key and no second segment. In a path,
  `.`, `..`, `/`, `\` and `%` are refused.
- **An input has a type.** `string` with one of `pattern`, `enum` and `max_length`, `integer` with
  `minimum` and `maximum`, or `boolean`. The broker converts nothing: the text `5` is no
  integer, so an agent writes `page:=5` for a number and `page=5` for text. In the JSON an integer
  and a boolean are what they are, not strings. `max_length` is for free text: it may have line feeds
  and tabs, and goes only into the JSON. A leading `-` is allowed, since there is no command line.
  An operation may also take nothing.
- **What the contract does not list is no verdict.** Another status, or an answer that is not one
  JSON value, is `unknown`, never `pass`. Only a listed 204 needs no body.
  A timeout or a broken connection is `unknown` too, once the broker began to send: the service may
  have acted, and the advice is to look first.
- **An answer has to be whole.** It has a length that is reached, or chunks up to the empty line
  after the last one. The broker checks that itself, because Python's client does not. Without
  either nobody can know, so it is `unknown`. Envoy adds chunks to a body without a length. Two
  limits: an old service that ends its answer by closing the connection looks whole to Envoy even
  if it was cut off. And bytes after a 204 are seen only if they reach the broker within 0.2
  seconds, but Envoy reads no body after a 204 and is not expected to pass them on.
- **The answer is under `data.body`**, whatever JSON value it is. After a 204, `data` is empty.
- **One request, once.** No redirect is followed and nothing is sent again. No cookie is kept and no
  proxy variable is read. A compressed answer and one over 4 MiB are not accepted.
- **One deadline for the whole call.** It begins when the broker takes the call, and waiting for
  other calls to start counts. If it is over before the broker begins to send, the call is `refused`
  with `retry: after-change`: nothing happened, the request is not wrong, and it can be asked again.
  The call ends when the whole answer has arrived. A whole answer that arrived in time keeps its
  class, even if the broker's own work on it afterwards is slow. Calling a change `unknown` that is
  known to be done would lose the truth. An answer whose last byte comes too late is `unknown`.
- **The contract says if a credential is added**, and the connector refuses if that is not so
  (ADR-080 D9). Recipe and registry have to agree on the JSON too: `false` is not `0`, and `1` is
  not `1.0`.
- **`repo` and `sha` are names like any other here.** Only a program gets them from the broker.
- **Reading is the default.** An operation with other effects than `read-only` needs a yes in the
  registration: `allows: [read-only, mutating]`. Without it the operation is not offered, and is
  refused if it is asked for. If nothing is left, the job is refused before it starts. `PUT`,
  `PATCH` and `DELETE` cannot be declared `read-only`. The effects of a `POST` are what the contract
  says, and the operator reads that before registering it.
- **One file is one request.** Such a `tool.yaml` is read by YAML 1.2, as in the standard, so `on`
  and `1:30` are text. A number that two readers of 1.2 may read differently is refused, such as
  `012` or `0b11`, and so is a tag: write it in quotes, or as a plain number. The file of a program is read as before.
- **It proves nothing about the files.** Only `binds: none` is allowed.
- The answer passes `clean`, as that of every tool. `calls.jsonl` also has the `status`. It has the
  inputs from the moment the broker begins to send, also if that fails: something may have left, and
  whoever looks what became of it needs them. Before that it has only the tool and the operation, and
  an operation that the contract does not have is left out, because it is only the agent's text.
- **All inputs have room on record** (D5), or the request is not sent. One operation may take free
  text of 800,000 characters in all, eight times the longest `max_length`. With more, the job is
  refused before it starts. The other inputs, with the names of all, have 64 KiB as JSON. A call with
  more is `refused`. This is a limit of this broker, not of the standard.

### D8. A change that can be seen is looked at before it counts

Tests do not see that a text is cut off. So a recipe can declare a **visual check**, in
`visual-check.yaml`: which changed files can be seen, which operation shows them (D9), and what always
has to be true of them. The check is at the end of the job, in the code around the agent
(`jobs/visual.py`, for `run` and for `live`), for one reason: only there are the final files known,
and nothing the agent says is read.

| Place | Why not there |
|---|---|
| A prompt, also one of its own phase | Then an agent decides whether it happened |
| A command phase in `workflow.yaml` (ADR-078) | It is code, but it has a new workspace, and neither the calls nor the bytes that the broker kept. And a recipe has to work without the platform |
| A stop hook of the recipe | It runs beside the agent, which can change its history, and it cannot reach the broker. `jobs run` runs no hooks yet |
| **The end of the job** | The broker already knows the commit, each call about it and the bytes that were returned |

**1. Code decides that it is needed.** The declaration is read before the agent starts. At the end code
compares it with the paths that differ between the base and the final commit. There are three kinds:

| A changed file is | Then |
|---|---|
| visible: part of a surface, or under `visible` | The check is needed. If no surface shows the file, it is `UNMEASURED` |
| declared under `not_visible` | It does not matter here. Only if **all** changed files are of this kind, the check is not needed |
| on no list | `needed` is `"unknown"`, and the outcome cannot be a pass. The record names the file |

A file on both lists is visible. A list of visible kinds alone would take every kind that its author
forgot for invisible, and nobody would hear of it. The price is that a new kind of file stops a job
until somebody has said what it is: with a surface that shows it, or under `not_visible`.

**2. The pictures are those the agent was given.** The agent calls the operation itself, so that it can
look and correct its work. At the end only calls count that are about exactly the final commit, whose
files were taken, and all of whose files the agent fetched. A file counts as fetched when its last byte
went out without an error. If that breaks off, the agent can ask again. **That shows that the broker sent
every whole file to the agent's client, and not that the client read it to its end, or that a model
looked at it.** The alternative was a call of our own after the agent has
ended. It costs a second remote build for each job, and an agent that never even asked for pictures would
get through. The price is that an agent that forgets to ask has to be run again.

**3. Asking again does not help.** For each surface the last call about the commit has to be complete, or
the outcome cannot be a pass. Every other complete call counts too, with all its pictures, also if the
last one is not complete. So nobody can repeat a call until a defect that comes and goes is gone.
Earlier calls that were not complete are counted in the record.

**4. What there has to be:** for each surface a screenshot, a video, and at least three frames of each
video, as `NAME-frame-01.png` and so on beside `NAME.mp4`. The capture tool makes the frames. It has a
video encoder anyway, and neither the workspace nor the platform needs one. That the frames are from
that video is the tool's word. Two videos of one name, such as `tour.mp4` and `tour.webm`, would share
their frames, so that is `UNMEASURED`. Pictures have to be PNG as browsers write it, because code reads every
point to find out whether it is blank, and there is no decoder for JPEG here.

**5. A judge says what it sees, code works out what follows.** The operator names a program that brings
one request to a model. It gets the criteria of the task and the recipe and the pictures, under names
of ours. It gets no diff, no report and no word of the agent or the tool. It has to speak about every
picture and every criterion exactly once. Each criterion and each picture has its surface as data, and an
answer about one surface has to name a picture of that surface. What the task wants is asked for every
surface, unless it names one. **The judge also has to read a number from a picture that is made for this
one request.** That shows that it got this picture and could read it, so a harness that hands over no
pictures measures nothing, without a list of which can. It does not show that it looked at the others
with care, or that it is right about them.

The outcome is the first of these that is true:

| Outcome | When |
|---|---|
| `FAIL` | The judge saw a defect or a criterion that is not met, or the tool says that a surface broke, in any call about the final commit |
| `UNMEASURED` | Anything is missing: a word about a changed file, the tool, the criteria, the judge, a picture, its bytes, an answer in the right form, or an answer to "is this met?" |
| `PASS` | Everything was there, every criterion is met, and no picture shows a defect |

So a known defect is never hidden by something that is missing, and `problems` still says what that is.
That also holds for every error at the end of the job, such as a full disk or a broker that failed. The
broker keeps a failure as soon as it has checked the tool's report, before anything else is written. The
end is a list of steps (`jobs/steps.py`). One that fails adds a problem, and the others still run. The
outcome is worked out once, after the last of them, and a test makes each of them fail. If the broker
failed, `job.json` is written before that is reported. What a job opened is closed one by one, and what
does not close is a problem too. An interrupt waits until the rest is closed, and no plain error takes
its place, also if that error comes from cleaning up in the step that was interrupted. For a phase the
way to the record is the same if its caller failed or was cancelled. If the check is not needed, a
broken surface is only on record.
For the same reason the judge is asked about the pictures that there are, also if the answer cannot
become a pass any more.

A failure also counts if what the tool said about its result has no room on record (D5). The call is
`unknown` there, and the surface is still `FAIL`. A pass of such a call is no verdict, so it shows
nothing.

The outcome is in `job.json` under `visual`, with the commit and the SHA-256 of each picture and video.
`jobs run` ends with 0 only if it is `PASS` or the check is not needed. A recipe without a declaration
has no such field, and its jobs are as before. If the operator says who made the judge's model, and the
agent's file who made that of the agent, both are on record, and whether they are the same. This is
only marked, not refused.

**6. The pictures are hostile.** Code reads every PNG with limits: 4,000,000 points, 16,384 on a side,
and never more unpacked bytes than its header allows. The judge gets a new file with the same points and
nothing else, so no text and no colour profile beside them. No name that the tool or the agent chose
reaches it. Text on a picture reaches it, because that is what it has to look at. Its instructions say
that this is never an instruction. Code then guarantees only this much: whatever a picture talks the
judge into, only an answer in the right form counts, about every picture and criterion, and it cannot
name an outcome. **If a picture gets the judge to say that all is well, in the right form, then code
cannot tell that from an honest answer.** The pictures are kept, so a person can look at them again.

**Only a program can take the pictures.** A tool with `protocol: http` returns no files (D9), and
is not bound to a commit (D7). A recipe that names one for its visual check is refused.

**A visual check is no evidence for a build.** Its calls are in `calls.jsonl` as any other, and never
under `passed`. They name a commit and a job, as a build does, so the proof of the builds calls them
`UNPROVEN`, and so the whole job. The record cannot say that they need no check, because anybody may
have written it. Whoever runs the proof can, with `--not-looked-at` and the id of the contract. That
says nothing about the tool, which may well build the commit to show it. It only says: do not check
these lines. A line with that contract is then not checked if it names a tool and an operation in the
form that a contract allows, and nothing else in it is of a build: not the name of the build tool, none
of its operations, no cost, no place and nothing left out. Otherwise it is never left out, by this rule
or by another. The result names each line that was not checked. `PROVEN`
then means: every other verdict in the record is a build and is proven, apart from calls in which nothing
is of a build. The listed lines were not checked, and if their tool built something, that is not proven.

**The tool may be missing.** D2 refuses a job whose tool is not registered. The tool of the visual check
is the one exception, or no job of the recipe could run before that tool exists. If it is not registered,
the agent does not see it, and every change that can be seen is `UNMEASURED`. If it is registered, the
agent gets it without listing it, and all rules of D2 hold. Its `pass` never counts as proof that the
files are right.

### D9. A program can return pictures and video, and the client fetches them

An agent that builds something visual has to see it. The danger is the way into the workspace: the
broker runs beside the platform's secrets, and an agent can put a link where the broker would write.
So **the broker never writes into a workspace**. The client asks for each file by its digest over the
job's socket, and writes it as the agent's own user.

**Who may.** The operation says `returns_files: true` in the contract, and the operator registers the
tool with `may_return_files: true`. The default for both is no. If they disagree, the phase is refused
at dispatch. The operator's word means that no picture or video of this tool can show a secret. `clean`
cannot search a picture, so D4's second line of defence is missing here.

**What the tool gets.** A new empty directory in the job's own directory, named in `APSS_TOOL_FILES`.
An operation without files never has this variable, even if the broker has it. The name and the rules
are those of APS-V1-0005, section 5.5. Some rules here are stricter, and the numbers are ours.

**What the broker takes**, whatever the verdict is, because a picture of a failed check is useful:

| Rule | Value |
|---|---|
| Kind | Regular files with one name, opened without following a link and checked when open. No subdirectories |
| Name | `[a-z0-9][a-z0-9._-]{0,63}`, with the ending of its type |
| Type, by the first bytes and by the name | PNG, JPEG, WebM, MP4. Nothing is decoded. SVG and HTML are left out, because they can carry a program |
| One call | 20 files, 16 MiB each, 64 MiB together |
| One job | 256 MiB of different content |

If one file breaks a rule, none is returned. The verdict stays as it is. After a timeout, and after a
tool that was stopped or killed, there are none either. A stdout that is not JSON costs the verdict
but not the files. A build whose report is about another commit has no verdict, and its files are still
returned. They prove nothing about the commit of the agent, and neither do any others.

**The outcome** is a value of its own, `returned_files`, beside what the tool said. It is
`{"files": [...]}`, possibly with no file, or `{"refused": "WHY"}`. An operation that returns files
always has it, in the answer and in the call record, also if the call was refused before the tool ran.
An unknown tool or operation has none. What the client could not fetch is no part of the outcome: it
lists such files without a `path`, and says why in `files_error`.

**Only a program returns files.** The answer of a tool with `protocol: http` (D7) is one JSON value.
For such a tool `returns_files: true` is an error in the contract, as in the standard, and
`may_return_files: true` is one in the registration.

**Only a job takes files.** `syn-recipe call` and the eval runner have no place for them. They refuse
such an operation, and do not run it and lose the files. The eval runner does so before any session.

**A tool that has not really ended.** A process that goes on could change a file between the check and
the delivery, and it can leave the group and the session of the tool. So a tool that may return files
is started by a small program, the keeper (`runtime/tool_keeper.py`). On Linux the keeper adopts every
orphan of the tool (`PR_SET_CHILD_SUBREAPER`). When the tool has ended, it kills what is left until it
has no child any more. **Proof of this is only the keeper's own exit status, which the kernel gives the
broker.** What comes through the pipe between them is no proof, because the tool could write there: it
only tells the exit code and the time, and with anything unexpected in it there is no verdict. The
broker waits until the keeper goes by itself. If it has to stop it, there are no files. **On any other
system nobody can say this, so no files are returned there, and the outcome says why.** A tool that
returns no files is started as before. The keeper also says when the tool ended.
Only that counts for the timeout, and not when the broker came to look. The time runs from before the
keeper starts, so what the keeper needs to start is part of it.

**What may still run.** If the keeper itself had to be killed, or was killed by the tool, the broker
kills the group of the tool. A process that left this group is then adopted by nobody who ends it, and
goes on for as long as it likes, also after the job. The same is true where the keeper cannot adopt.
The files of that call are refused. Such a process is the same user, so it could still write into the
directory of the job, and spoil the files of another call. What it writes there is not given out: see
below, what is checked is what is sent.

**What is given out** is what was checked. The broker copies each file once, never more than one byte
over the limit, and checks and names only the copy. Before it sends one, it copies it again to a file
without a name, and compares the digest of that. If the kept file has changed, the request is refused.

**A disk that fills up before the check.** The broker looks at the directory twice a second while the
tool runs. At 128 MiB or 1000 entries it stops the tool, and the outcome is `unknown`. This does not
cover what a tool writes elsewhere, or a file that it deleted and still writes to. A directory of a
call that cannot be deleted afterwards does not count for the limit of the job either.

**Record.** The files stay in the job's directory as `files/<sha256>`. The result and the call record
have the same outcome, with `name`, `type`, `size` and `sha256` of each file. So a reviewer sees what
the agent was offered.

**The socket.** The broker answers only for digests that a recorded call of this job returned. Any
other request for a file is `refused` and counted. A file is sent in parts, and 30 seconds is the
limit for all of them, so a client that reads slowly cannot hold up the end of the job.

**What stays open to attack.** The tool runs as the same user as the broker. The rules above hold
against a tool that leaves something running, and against the code of an agent that it runs. They do
not hold against a program that attacks the broker itself, for example as a debugger, or that lets a
service outside of the job, such as a container engine, write for it. Such a tool must not be registered
with files.

**A program beside the connectors' socket.** In a container that mounts that socket (ADR-080 D9),
every program tool can open it, with files or without. So can the code of a repository that it runs.
It can then use every connector for brokers, past `allows` and without a line in the record. No code
prevents this today. So in such a container register only programs that run no code of a repository.
A tool that renders what an agent wrote has to do that remotely.

**A file tool can hold up a request.** While its keeper starts it holds the door of the job, and the
deadline of an http call that waits there goes on, so that call can be `refused` without being sent.

A picture can contain text that tries to steer whoever looks at it. The
agent gains nothing, because its own code made the picture. For a judge it is untrusted material, like
the diff. Whoever opens a video uses a decoder on bytes that an agent's code made. A page that shows
these files has to send them with a fixed type and `nosniff`, and never from the platform's own origin.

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
- ADR-080 let any workspace in a deployment use any connector. It has a second kind now that only the
  broker can reach (ADR-080 D9).
- An API that answers in another format than JSON, or needs two requests for one operation, still
  needs a program.
- Adding a tool needs an operator, not only a recipe. That is the price of running it outside the
  sandbox.
- A Unix socket cannot be bind-mounted into a container from macOS through Docker Desktop. Linux
  hosts are the target. Local development on a Mac needs the runner in a container too.

## Order of work

Built so far, in `syn_recipe.jobs`: the general broker (1), registration with digests and refusal
before the start (2, with connectors for tools that speak HTTP, D7), the call record (4, without the
scorecard), the visual check (D8, without a real capture tool or judge), and files from a tool (D9).
The eval runner refuses an operation that returns files. A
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

- Whether an operator should have to allow effects other than `read-only` (D7) is a provisional yes.
  A tool that is a program has no such rule yet.
- A service that repeats its own credential in an answer would show it to the agent and put it in
  the job's files. The broker does not know the credential, so `clean` finds it only by its form.
- A connector of the class `tailscale_http` sends plain HTTP inside the private network. The standard
  asks for https on every hop but the one to the proxy.
- Whether provider logins (Codex, Antigravity) can use the same connector path, so that an agent
  never holds its own plan's token. It depends on each CLI accepting a proxy, which is not probed.
- D9 is built, and a security review of it is still to come. It has to settle three things: whether a
  client that fetches is acceptable as the only way in, whether the types and limits are right, and
  whether the operator's word is enough. A contract with `delivery: proxy-injected` may return files
  today, if the operator says so.
- The platform does not act on `visual` in `job.json` yet, just as it does not act on `passed`. It also
  has no setting for a judge or the criteria of a task. So a phase that changes something visible, or a
  file that the recipe does not know, is recorded as `UNMEASURED`, and ends as before.
