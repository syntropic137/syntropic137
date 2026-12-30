#!/usr/bin/env bash
# Pit stop: put a beta on the selfhost VPS fast, with a hard gate at every stage.
# Called by: just pit-stop <version> [flags]
# Codifies docs/deployment/test-deploy.md (direct path, 3a). Not a release:
# no tag, no GitHub Release, no registry push, no npm publish.
#
# STAGE EARLY, SWAP LATE. Everything except the swap is safe while executions
# run, so it happens first. The drain gate is the only stage that waits, and
# the swap is one `compose up` after it. Recreating the API kills in-flight
# executions (#1381), which is why the drain is the speed limit. Admission is
# PAUSED for that whole window (#1387): draining alone only observes, so a
# webhook or a poller could admit work in the gap before the swap.
#
#   stages: prepare -> build -> ship -> stage | gate -> drain -> swap -> verify -> ungate
#   --stage-only  stop after `stage` (runs may still be in flight). The pins
#                 go to a SIDE file, never the live compose, so a routine
#                 `compose up` before the swap still starts the old build (#1511)
#   --swap-only   skip to `gate`; the version must already be staged
#   --dry-run     echo every mutating command; still run read-only checks
#   --skip-probe  EMERGENCIES ONLY: do not prove a real execution starts after ungate
#   --service all       the default: syn-api, syn-gateway and syn-collector, all
#                 three built from the same ref, so the collector's schema code
#                 is never older than the API's (#2412)
#   --service gateway   build, ship, stage and swap the gateway alone, with no
#                 gate, no drain and no probe: it is on syn-internal only, never
#                 agent-net, so no execution depends on it (#1310)
#   --service api build, ship, stage and swap the API alone, with no gate and no
#                 drain: the runs are the executor's, and it is not touched.
#                 Refuses unless the Run Queue is on, an executor is running and
#                 the new image shares its event epoch (#1310). `all` recreates
#                 an executor too, when the host has one
#   Refuses to stage, printing the diff, when the deployed compose differs from
#   the one $REF publishes in anything but image pins: the new image may need
#   that config to start (#1511). Bring the host's compose up to date first.
set -euo pipefail

usage() { sed -n '2,32p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }
[ $# -ge 1 ] || usage
VERSION="${1#v}"; shift
TAG="v${VERSION}"
REF="origin/main"
HOST="${SYN_PIT_HOST:-root@100.114.86.77}"
API="${SYN_PIT_API:-http://100.114.86.77:8137/api/v1}"
COMPOSE_DIR="/root/.syntropic137"
COMPOSE="docker-compose.syntropic137.yaml"
# Where `stage` puts the repointed compose until the swap applies it (#1511).
STAGED="$COMPOSE.pit-stop-staged"
# What $REF publishes; the deployed compose is held to it, image pins aside.
PUBLISHED="docker/docker-compose.syntropic137.yaml"
DRAIN_TIMEOUT="${SYN_PIT_DRAIN_TIMEOUT:-2700}"
API_READY_TIMEOUT="${SYN_PIT_API_READY_TIMEOUT:-900}"
PROBE_WORKFLOW="${SYN_PIT_PROBE_WORKFLOW:-telemetry-lag-probe-v1}"
PROBE_TIMEOUT="${SYN_PIT_PROBE_TIMEOUT:-600}"
PROBE_CANCEL_TIMEOUT="${SYN_PIT_PROBE_CANCEL_TIMEOUT:-300}"
MODE="all"; DRY=0; STAGE_ONLY=0; SWAP_ONLY=0; SKIP_PROBE=0; SERVICE="all"
while [ $# -gt 0 ]; do
    case "$1" in
        --ref) [ $# -ge 2 ] || usage; REF="$2"; shift 2 ;;
        --stage-only) STAGE_ONLY=1; shift ;;
        --swap-only) SWAP_ONLY=1; shift ;;
        --dry-run) DRY=1; shift ;;
        --skip-probe) SKIP_PROBE=1; shift ;;
        --service) [ $# -ge 2 ] || usage; SERVICE="$2"; shift 2 ;;
        *) usage ;;
    esac
done
: "${SYN_API_PASSWORD:?SYN_API_PASSWORD must be set (the drain gate and verify read the API)}"

# Worktrees live in a SIBLING directory, <repo>_worktrees/, never inside the
# repo. Resolve the repository from git's common dir so this works from any
# worktree and from a bare repository (which is how the maintainer clones it).
COMMON="$(git -C "$(dirname "$0")" rev-parse --path-format=absolute --git-common-dir)"
if [ "$(basename "$COMMON")" = ".git" ]; then REPO_TOP="$(dirname "$COMMON")"; else REPO_TOP="$COMMON"; fi
WT_BASE="$(dirname "$REPO_TOP")/$(basename "$REPO_TOP")_worktrees"
# Reads and rewrites the compose image pins; the stage and every pin count use it.
REPOINT_PY="$(dirname "$0")/pit_stop_repoint.py"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
T0=$(date +%s)
step() { printf '\n==> [%s +%ss] %s\n' "$(date -u +%H:%M:%SZ)" "$(( $(date +%s) - T0 ))" "$*"; }
# Once the swap has begun, an abort leaves the new containers half up and
# admission paused. Never silently: RECOVERY is set at the swap and every die
# from then on prints how to finish by hand (#1575).
RECOVERY=""
RECOVERY_SHOWN=0
die() {
    printf '\nPIT STOP ABORTED: %s\n' "$*" >&2
    if [ -n "$RECOVERY" ]; then printf '%s\n' "$RECOVERY" >&2; RECOVERY_SHOWN=1; fi
    exit 1
}
run() { if [ "$DRY" = 1 ]; then printf '   (dry-run) %s\n' "$*"; else "$@"; fi; }
# A non-root SSH user runs every remote command under passwordless sudo: the
# deployment lives in /root/.syntropic137. The tailnet SSH policy stopped
# permitting root on 2026-10-10, so SYN_PIT_HOST=ubuntu@<vps> is the default
# path now. The command string is quoted once for the remote login shell.
remote() {
    if [ "$HOST" = "${HOST#*@}" ] || [ "${HOST%%@*}" = root ]; then
        ssh -o ConnectTimeout=15 "$HOST" "$@"
    else
        ssh -o ConnectTimeout=15 "$HOST" "sudo -n sh -c $(printf '%q' "$*")"
    fi
}
# Every request to the API goes through here. The credential travels as a curl
# config on stdin, never as an argument: `-u admin:<password>` sits in curl's
# argv, readable by any user on this machine through `ps` for the whole call
# (PC-85). Only the literal $SYN_API_PASSWORD in a PRINTED command remains.
# printf is a builtin, so the password is in no process's argv. A quoted config
# value treats \ and " as escapes, so both are escaped first.
api_curl() {
    # A line break would end the config line and curl echoes the rest of the
    # line in its parse error, i.e. the password reaches stderr. Refuse it
    # without ever printing the value.
    case "$SYN_API_PASSWORD" in
        *$'\n'*|*$'\r'*) die "SYN_API_PASSWORD contains a line break; refusing to pass it to curl (value not shown)" ;;
    esac
    local pw="${SYN_API_PASSWORD//\\/\\\\}"
    pw="${pw//\"/\\\"}"
    printf 'user = "admin:%s"\n' "$pw" | curl -K - -fsS "$@"
}
# $3, when given, caps the call below the default 90s (the probe's deadlines).
api() { api_curl -m "${3:-90}" "$API$1" -o "$2"; }

# DELIBERATELY NOT "last flag wins". `--stage-only --swap-only` would resolve
# to whichever came last, so an invocation that asked only to STAGE could
# drain and recreate production containers. Refuse the pair instead.
if [ "$STAGE_ONLY" = 1 ] && [ "$SWAP_ONLY" = 1 ]; then
    die "--stage-only and --swap-only are mutually exclusive"
fi
# `if`, not `[ ... ] && MODE=...`. Bash does not exit on the false test (the
# test is the left arm of an AND-list, which `set -e` exempts - verified), but
# the shape only stays safe while the assignment is the LAST thing on the line,
# and this is a file where a wrong `set -e` reading recreates containers.
if [ "$STAGE_ONLY" = 1 ]; then MODE="stage"; fi
if [ "$SWAP_ONLY" = 1 ]; then MODE="swap"; fi
# Everything below interpolates these into remote command strings and image
# references, so they are checked here rather than trusted there.
case "$VERSION" in
    [0-9]*) : ;;
    *) die "version must start with a digit (got: $VERSION)" ;;
esac
case "$VERSION" in
    *[!0-9A-Za-z.+-]*) die "version carries characters no image tag may: $VERSION" ;;
esac
# What this pit stop ships: the containers it recreates, the images behind
# them, and how many of each every count below must find.
case "$SERVICE" in
    # `all` ships the collector too, built from the same ref (#2412): its image
    # carries schema code, and a collector older than the API reinstalled an
    # older usage-rollup trigger on every start until #2413.
    all) SWAPPED="api gateway collector"; SHIPS="syn-api + syn-gateway + syn-collector"; REPOINTS="all three pins"; N=3
         ALREADY="all three pins are already $TAG" ;;
    gateway) SWAPPED="gateway"; SHIPS="syn-gateway"; REPOINTS="the syn-gateway pin"; N=1
         ALREADY="the syn-gateway pin is already $TAG" ;;
    api) SWAPPED="api"; SHIPS="syn-api"; REPOINTS="the syn-api pin"; N=1
         ALREADY="the syn-api pin is already $TAG" ;;
    *) die "--service must be all, api or gateway (got: $SERVICE)" ;;
esac
# What compose is asked to recreate, and the repoint that matches it. `all`
# widens both, and N_PINS, once it has read whether the host has an executor.
SWAP_ARGS="api gateway collector"; REPOINT_AS="$SERVICE"; ALSO_PINNED=""; N_PINS="$N"
if [ "$SERVICE" = api ]; then SWAP_ARGS="--no-deps api"; fi
IMAGES=""
for svc in $SWAPPED; do IMAGES="$IMAGES ghcr.io/syntropic137/syn-$svc:$TAG"; done
IMAGES="${IMAGES# }"
case "$DRAIN_TIMEOUT" in
    ""|*[!0-9]*) die "SYN_PIT_DRAIN_TIMEOUT must be whole seconds (got: $DRAIN_TIMEOUT)" ;;
esac
case "$API_READY_TIMEOUT" in
    ""|*[!0-9]*) die "SYN_PIT_API_READY_TIMEOUT must be whole seconds (got: $API_READY_TIMEOUT)" ;;
esac
case "$PROBE_TIMEOUT" in
    ""|*[!0-9]*) die "SYN_PIT_PROBE_TIMEOUT must be whole seconds (got: $PROBE_TIMEOUT)" ;;
esac
case "$PROBE_CANCEL_TIMEOUT" in
    ""|*[!0-9]*) die "SYN_PIT_PROBE_CANCEL_TIMEOUT must be whole seconds (got: $PROBE_CANCEL_TIMEOUT)" ;;
esac
# Base ten, explicitly: Bash arithmetic reads a leading zero as octal, so `08`
# passed the digits-only check above and then broke the drain's deadline sum,
# and an arithmetic error abandons the function it is in WITHOUT tripping
# `set -e`. The pit stop carried on past an undrained platform.
DRAIN_TIMEOUT=$(( 10#$DRAIN_TIMEOUT ))
API_READY_TIMEOUT=$(( 10#$API_READY_TIMEOUT ))
PROBE_TIMEOUT=$(( 10#$PROBE_TIMEOUT ))
PROBE_CANCEL_TIMEOUT=$(( 10#$PROBE_CANCEL_TIMEOUT ))
# Interpolated into an API path below, so checked here rather than trusted there.
case "$PROBE_WORKFLOW" in
    ""|*[!0-9A-Za-z._-]*) die "SYN_PIT_PROBE_WORKFLOW is not a workflow id (got: $PROBE_WORKFLOW)" ;;
esac

# Whether the READ PATH is at the head of the event store. Asked before any
# drain verdict is believed, and again after the swap: `status_counts` is
# tallied from an asynchronous projection, so a lagging one reports a quiet
# system while the event store knows about work it has not caught up to.
# Prints the status and /health's top-level degraded_reasons on every call.
# Returns 0 at the head, 1 not yet, 2 for `dropped_events`: a read model went
# past a start without applying it (#1696). That is wrong, not slow, and never
# heals by waiting (PC-115 waited 2.25h on it), so it gets its own code and the
# execution ids the repair runbook needs.
DROPPED_RUNBOOK="docs/runbooks/repair-dropped-execution-start.md"
projections_healthy() {  # $1: optional curl cap in seconds (the drain's)
    api "/health" "$TMP/health.json" "${1:-90}" 2>/dev/null || { echo "   subscription: /health unreachable"; return 1; }
    python3 - "$TMP/health.json" <<'PY'
import json, sys
h = json.load(open(sys.argv[1]))
s = h.get("subscription") or {}
print("   subscription:", {k: s.get(k) for k in ("status", "is_catching_up", "lag")},
      "degraded_reasons:", h.get("degraded_reasons") or [])
if s.get("status") == "dropped_events":
    ids = sorted({u.get("execution_id") for u in s.get("unapplied_starts") or []} - {None})
    print("   DROPPED STARTS, never applied by the read path:", ids or "none named yet")
    sys.exit(2)
sys.exit(0 if s.get("status") == "healthy" and not s.get("is_catching_up") and not s.get("lag") else 1)
PY
}

# Free space on the data volume, as /health judges it (#1560). REPORTS, never
# gates: the thresholds and the refusal live in the API, so this only makes the
# number visible before a stage that loads images onto that disk, and again
# after the swap. A volume below the floor already refuses new executions.
disk_space() {
    api "/health" "$TMP/health.json" 2>/dev/null || { echo "   disk: /health unreachable"; return 0; }
    python3 - "$TMP/health.json" <<'DISK'
import json, sys
d = json.load(open(sys.argv[1])).get("disk")
if not d:
    print("   disk: not reported by this API (predates #1560)")
    sys.exit(0)
free = "unmeasurable" if d.get("free_percent") is None else f"{d['free_percent']:.1f}% free"
mark = "" if d.get("state") == "ok" else "  DEGRADED"
# `detail` names the GiB floors (#1947); an API from before it has only percents.
floors = d.get("detail") or (f"degraded below {d.get('degraded_below_percent')}%, "
                             f"admission refused below {d.get('refuse_admission_below_percent')}%")
print(f"   disk: {d.get('path')} {free} state={d.get('state')} ({floors}){mark}")
DISK
}

# A drain is a statement about ONE instant: this returns 0 only when every
# status key present is terminal. Read from status_counts, which is tallied over
# the whole collection, never from a page of rows (see the runbook, section 1).
# Returns 0 drained, 1 not yet, 2 the read path dropped events (see above), 3
# the deadline passed. $1 is the drain's deadline in ms. No read starts once it
# has passed, each is capped to what is left of it, and a drained verdict that
# lands after it is not one: whole-second caps let two prompt reads that each
# fit the budget finish together past it and drain (#1699).
drained() {  # $1: deadline from mono_ms
    local rc=0
    [ "$(ms_left "$1")" -gt 0 ] || return 3
    projections_healthy "$(cap "$1")" || rc=$?
    if [ "$rc" = 2 ]; then return 2; fi
    if [ "$rc" != 0 ]; then echo "   read path is not at the event-store head yet"; return 1; fi
    [ "$(ms_left "$1")" -gt 0 ] || return 3
    status_counts "$(cap "$1")" || return 1
    if [ "$(ms_left "$1")" -le 0 ]; then echo "   drained only after the deadline: not a drain"; return 3; fi
}

# The busy-or-not reading of status_counts, printed; 0 only when every status
# key present is terminal. Also printed at the gate: queued vs running there is
# how long the drain is about to be.
status_counts() {  # $1: optional curl cap in seconds (the drain's)
    api "/executions?page_size=1" "$TMP/counts.json" "${1:-90}" || return 1
    python3 - "$TMP/counts.json" <<'PY'
import json, sys
counts = json.load(open(sys.argv[1]))["status_counts"]
busy = sorted(set(counts) - {"completed", "failed", "cancelled", "interrupted"})
print(f"   queued={counts.get('queued', 0)} running={counts.get('running', 0)}  status_counts: {counts}"
      + (f"  IN FLIGHT: {busy}" if busy else "  (drained)"))
sys.exit(1 if busy else 0)
PY
}

# The drain's and the probe's bounds are DEADLINES on this monotonic clock,
# not counters of sleeps: a counter that adds 10 per poll let one slow GET after
# another stretch the probe's 600s bound past 90 minutes.
mono_now() { python3 -c 'import time; print(int(time.monotonic()))'; }
left() {  # $1: deadline from mono_now; seconds left, at most 90, 0 once passed
    local l=$(( $1 - $(mono_now) ))
    if [ "$l" -gt 90 ]; then l=90; fi
    if [ "$l" -lt 0 ]; then l=0; fi
    echo "$l"
}
# The drain's deadline is in milliseconds: a whole-second clock rounds up to a
# second of slack per read, which is the late verdict drained() refuses.
mono_ms() { python3 -c 'import time; print(int(time.monotonic() * 1000))'; }
ms_left() {  # $1: deadline from mono_ms; ms left, 0 once passed
    local l=$(( $1 - $(mono_ms) ))
    if [ "$l" -lt 0 ]; then l=0; fi
    echo "$l"
}
# Milliseconds as decimal seconds, for curl -m and sleep.
ms_to_s() { printf '%d.%03d\n' "$(( $1 / 1000 ))" "$(( $1 % 1000 ))"; }
# A curl -m for a read against the drain's deadline, at most 90s. Only asked
# while time is left, so never 0: `curl -m 0` means NO limit.
cap() {  # $1: deadline from mono_ms
    local l
    l="$(ms_left "$1")"
    if [ "$l" -gt 90000 ]; then l=90000; fi
    if [ "$l" -lt 1 ]; then l=1; fi
    ms_to_s "$l"
}

# Close or open the admission gate (#1387). THE DRAIN ALONE ONLY OBSERVES:
# `drained` is a statement about one instant, and nothing used to stop a
# webhook, a poller or an operator admitting work in the gap between that
# instant and the swap. This is what makes the drain a gate.
#
# The state is durable, so the container that comes up after the swap reads it
# and stays closed until `verify` passes. Clearing is therefore the LAST thing
# the deploy does, not something the swap does implicitly.
maintenance() {  # $1: true|false, $2: reason
    if [ "$DRY" = 1 ]; then printf '   (dry-run) PUT /maintenance active=%s\n' "$1"; return 0; fi
    api_curl -m 30 -X PUT "$API/maintenance" \
        -H 'Content-Type: application/json' \
        -d "{\"active\": $1, \"reason\": \"$2\", \"actor\": \"pit_stop.sh\"}" \
        -o "$TMP/maintenance.json" || return 1
    # Trust the RESPONSE, not the 200. The endpoint returns the state it
    # persisted, and a set call that did not persist is the window this whole
    # mechanism exists to close.
    python3 - "$TMP/maintenance.json" "$1" <<'GATE'
import json, sys
mode = json.load(open(sys.argv[1]))
print(f"   maintenance: active={mode['active']} reason={mode['reason']!r}")
sys.exit(0 if mode["active"] is (sys.argv[2] == "true") else 1)
GATE
}

# How many of the services this pit stop swaps are on $TAG, counted PER
# SERVICE, never as one total across both: a total cannot tell the gateway's
# pin from the API's, so a gateway-only stage on a host whose API is already on
# $TAG would count 2, and one whose API alone is there would pass at 1 with the
# gateway still old (#1310). Each service must name $TAG exactly once.
#
# Both compare WHOLE values, never a pattern: a substring grep counted
# `syn-gateway:v0.33.2-beta.10` and a commented-out `# image:` line as staged
# for v0.33.2-beta.1, and an unescaped `.` let `ghcrxio/...` stand in for
# `ghcr.io/...`. The pin is read by the repoint's own parser, so the precheck
# and the stage agree on what an image line is.
#
# It counts the STAGED file, not the live one: staging no longer touches the
# compose a routine `compose up` reads (#1511), so the pins are only there.
pins_on_tag() {
    local n=0 svc c
    remote "cat $COMPOSE_DIR/$STAGED" > "$TMP/compose.check" || { echo 0; return 0; }
    for svc in $SWAPPED ${ALSO_PINNED:-}; do
        c="$(python3 "$REPOINT_PY" --on-tag "$TAG" "$TMP/compose.check" "$svc" || true)"
        if [ "$c" = 1 ]; then n=$((n + 1)); fi
    done
    echo "$n"
}
images_on_tag() {
    local n=0 svc c
    for svc in $SWAPPED; do
        c="$(remote "docker images --format '{{.Repository}}:{{.Tag}}' | grep -cxF 'ghcr.io/syntropic137/syn-$svc:$TAG'" || true)"
        if [ "$c" = 1 ]; then n=$((n + 1)); fi
    done
    echo "$n"
}

# The executions still running, one per line, for an operator deciding what to
# do about them. EVERY one: 200 is the API's largest page, so this follows the
# pages until `total` is listed. Read-only: the pit stop never cancels anyone's
# work. Each page is capped at 30s, since the budget is already spent.
running_executions() {
    local page=1 rc
    while :; do
        api "/executions?status=running&page_size=200&page=$page" "$TMP/running.json" 30 \
            || { echo "   could not list the running executions (page $page)"; return 0; }
        rc=0
        python3 - "$TMP/running.json" "$page" <<'RUN' || rc=$?
import json, sys
body, page = json.load(open(sys.argv[1])), int(sys.argv[2])
rows = body.get("executions") or []
total = body.get("total", len(rows))
if page == 1:
    print(f"   STILL RUNNING ({total}):")
for r in rows:
    print(f"     {r.get('workflow_execution_id')}  {r.get('workflow_name')}  started {r.get('started_at')}")
sys.exit(10 if rows and page * 200 < total else 0)
RUN
        if [ "$rc" != 10 ]; then return 0; fi
        page=$(( page + 1 ))
    done
}

# A drain that cannot finish ends the pit stop, and RE-OPENS admission first.
# Nothing has been recreated, so the platform is exactly as it was apart from
# the gate. Re-running with --swap-only closes it again in one step; the stage
# already on the host is untouched. Reported ONCE: GATED is cleared either way,
# so the exit trap does not PUT and report a second time.
abort_drain() {
    if maintenance false ""; then
        echo "   admission is OPEN again" >&2
    else
        echo "   WARNING: admission may still be PAUSED: PUT /maintenance active=false did not confirm (a 503 means open but the paused triggers were not woken, #1387). Check GET /maintenance" >&2
    fi
    GATED=0
    die "$*; nothing was recreated"
}

# Wait, within SYN_PIT_DRAIN_TIMEOUT on a monotonic clock, for drained. Fails
# fast on dropped events (waiting cannot fix them); on an exhausted budget lists
# what is still running and stops, so the operator chooses (PC-114: one long
# repair round held a whole drain for ~2h).
#
# Sets DRAINED=1 on the one path that saw drained; the caller checks that flag
# rather than trusting the call's return, because an expansion error abandons a
# function without tripping `set -e` and execution resumes after the call.
DRAINED=0
drain_loop() {
    local deadline rc t
    deadline=$(( $(mono_ms) + DRAIN_TIMEOUT * 1000 ))
    while :; do
        rc=0
        drained "$deadline" || rc=$?
        if [ "$rc" = 0 ]; then DRAINED=1; return 0; fi
        if [ "$rc" = 2 ]; then
            abort_drain "the read path DROPPED execution starts (subscription.status=dropped_events, #1696). Waiting cannot fix it. Repair the executions named above with $DROPPED_RUNBOOK, then re-run with --swap-only"
        fi
        t="$(ms_left "$deadline")"
        if [ "$rc" = 3 ] || [ "$t" -le 0 ]; then
            running_executions
            abort_drain "drain budget of ${DRAIN_TIMEOUT}s spent with executions still in flight (listed above); none was cancelled. Choose: WAIT (re-run with --swap-only; SYN_PIT_DRAIN_TIMEOUT sets the budget), or INTERRUPT them yourself, re-run, and resume them after the pit stop"
        fi
        if [ "$t" -gt 60000 ]; then t=60000; fi
        sleep "$(ms_to_s "$t")"
    done
}

# The probe's workflow is installed and ACTIVE, asked before anything is built
# (PC-87). beta.11 built, shipped, gated, drained for 40 minutes, swapped and
# verified, and only then was refused at dispatch: "Workflow
# telemetry-lag-probe-v1 is archived and cannot launch executions". Read-only:
# it touches neither the deployment nor the admission gate.
#
# Through the LIST, not GET /workflows/{id}: only the list's summary carries
# is_archived, and `search` matches ids by substring, so the id is matched
# exactly here. It does not install the workflow itself: reinstalling is what
# reactivates an archived template, which would quietly undo an archive someone
# made on purpose, and the `syn` CLI it needs is not otherwise a dependency.
probe_workflow_ready() {
    api "/workflows?search=$PROBE_WORKFLOW&include_archived=true&page_size=100" "$TMP/probe_workflow.json" \
        || die "could not read the probe workflow $PROBE_WORKFLOW from $API/workflows. Nothing was built or gated."
    local verdict
    verdict="$(python3 - "$TMP/probe_workflow.json" "$PROBE_WORKFLOW" <<'WF'
import json, sys
found = [w for w in json.load(open(sys.argv[1]))["workflows"] if w.get("id") == sys.argv[2]]
print("missing" if not found else "archived" if found[0].get("is_archived") else "active")
WF
)" || die "could not read the probe workflow $PROBE_WORKFLOW from $API/workflows. Nothing was built or gated."
    echo "   probe workflow $PROBE_WORKFLOW: $verdict"
    if [ "$verdict" != active ]; then
        die "the probe workflow $PROBE_WORKFLOW is $verdict on $API, so the probe after the swap could not launch. Nothing was built or gated. Install it (an install also reactivates an archived one):
   SYN_API_URL=$API SYN_API_USER=admin SYN_API_PASSWORD=\$SYN_API_PASSWORD syn workflow install workflows/probes/telemetry-lag
or, in an emergency only, re-run with --skip-probe."
    fi
}

# Only when this run will dispatch the probe: --stage-only never does, and
# neither does --service gateway, which exits after its own verify: it does not
# touch the path an execution starts on (#1310).
if [ "$SKIP_PROBE" = 0 ] && [ "$MODE" != "stage" ] && [ "$SERVICE" != gateway ]; then
    step "precheck: the probe workflow $PROBE_WORKFLOW is installed and active"
    probe_workflow_ready
fi

step "precheck: free space on the data volume"
disk_space

# The executor runs the syn-api image from its own pin, behind the `run-queue`
# profile. Read by container, never by naming it to compose: naming a profiled
# service starts it, which would add an executor to a host that has none.
EXECUTOR_ID=""
if [ "$SERVICE" != gateway ]; then
    EXECUTOR_ID="$(remote "docker ps -aq --no-trunc --filter 'name=^syn137-executor\$'")" \
        || die "could not list containers on $HOST"
fi
if [ "$SERVICE" = all ] && [ -n "$EXECUTOR_ID" ]; then
    echo "   syn137-executor exists: it moves to $TAG with the API, or it would stay on the old build"
    SWAP_ARGS="api gateway collector executor"; REPOINT_AS="all-with-executor"; REPOINTS="all four pins"
    ALSO_PINNED="executor"; N_PINS=$((N + 1)); ALREADY="all four pins are already $TAG"
fi

# With the Run Queue off, every run lives inside the API and recreating it kills
# them all. So the no-drain path proves the runs are elsewhere first (#1310).
if [ "$SERVICE" = api ]; then
    step "precheck: the Run Queue is on and an executor is running"
    queue="$(remote "docker exec syn137-api printenv SYN_EXECUTION_RUN_QUEUE_ENABLED" || true)"
    case "$(printf '%s' "$queue" | tr '[:upper:]' '[:lower:]')" in
        true|1|yes|on) : ;;
        *) die "the Run Queue is off on $HOST, so executions run inside the API and --service api would kill them. Use --service all" ;;
    esac
    # `all` is a role too: it claims queued runs in the API process.
    role="$(remote "docker exec syn137-api printenv SYN_EXECUTION_PROCESS_ROLE" || true)"
    [ "$role" = api ] || die "syn137-api has process role '$role', so it may hold runs of its own. Use --service all"
    [ -n "$EXECUTOR_ID" ] || die "no syn137-executor on $HOST, so nothing would hold the runs. Use --service all"
    [ "$(remote "docker inspect syn137-executor --format '{{.State.Running}}'")" = true ] \
        || die "syn137-executor is not running on $HOST. Use --service all"
fi

# ONE SWAPPER AT A TIME, and never under a compose up already running (#1310
# 1.6). Taken BEFORE anything is shipped, in every mode but --dry-run, and held
# through verify: two pit stops that each loaded and staged before either
# locked would each repoint the compose file under the other. The lock is a
# directory on the host, made atomically by mkdir; its holder file names the
# pid, host and start time, so a pit stop that died holding it (SIGKILL, a lost
# laptop) leaves a person enough to judge whether it is stale.
PIT_LOCK="$COMPOSE_DIR/.pit-stop.lock"
LOCKED=0
claim_the_swap() {
    local ups holder
    ups="$(remote "ps -eo args | grep -c '[d]ocker compose.* up' || true")" \
        || die "could not list processes on $HOST; nothing was shipped, gated or recreated"
    [ "$ups" = 0 ] || die "a docker compose up is already running on $HOST; it is never interrupted. Nothing was shipped, gated or recreated"
    holder="pid=$$ host=$(hostname) user=$(whoami) started=$(date -u +%Y-%m-%dT%H:%M:%SZ) tag=$TAG"
    if ! remote "mkdir $PIT_LOCK && echo '$holder' > $PIT_LOCK/holder"; then
        die "another pit stop holds $PIT_LOCK on $HOST: $(remote "cat $PIT_LOCK/holder" 2>/dev/null || echo 'holder unreadable'). If that pid is not running on that host, remove the directory by hand. Nothing was shipped, gated or recreated"
    fi
    LOCKED=1
}
# What every exit does, decided in ONE place (#1310 1.6, narrowed by #1575).
#   Gated, nothing recreated yet (a drain abort, Ctrl-C, a failed PUT): RE-OPEN
#     admission. The platform is exactly as it was apart from the gate, and a
#     gate left shut with no pit stop to clear it held admission 2.25h (PC-115).
#   Gated, and the swap has begun (SWAPPING=1): stay PAUSED and print RECOVERY.
#     A build that has not passed verify never takes traffic (#1575). The swap
#     begins at the write of the live compose, not at the recreate (#1511).
# GATED is set BEFORE the pause PUT, so a PUT that persisted but failed in
# flight is still undone. The lock goes on every exit; $TMP as the first trap.
GATED=0
SWAPPING=0
release_on_exit() {
    local rc=$?
    trap - EXIT INT TERM
    if [ "$GATED" = 1 ] && [ "$SWAPPING" = 0 ]; then
        if maintenance false ""; then
            echo "   admission is OPEN again (re-opened on exit, code $rc); nothing was recreated" >&2
        else
            echo "   WARNING: admission may still be PAUSED: PUT /maintenance active=false did not confirm (a 503 means open but the paused triggers were not woken, #1387). Check GET /maintenance" >&2
        fi
    elif [ "$GATED" = 1 ]; then
        echo "   admission is still PAUSED on purpose (code $rc): the swap began and verify did not pass, so the new build takes no traffic (#1575)" >&2
        # die prints RECOVERY itself; a signal or a bare `set -e` exit does not.
        if [ "$RECOVERY_SHOWN" = 0 ] && [ -n "$RECOVERY" ]; then printf '%s\n' "$RECOVERY" >&2; fi
    fi
    if [ "$LOCKED" = 1 ]; then remote "rm -rf $PIT_LOCK" || echo "   WARNING: could not remove $PIT_LOCK on $HOST" >&2; fi
    rm -rf "$TMP"
    exit "$rc"
}
trap release_on_exit EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
# Read-only and lock-free under --dry-run.
if [ "$DRY" = 0 ]; then claim_the_swap; fi

# Die, printing the diff, unless $TMP/compose.deployed is $TMP/compose.published
# with only its image pins changed (#1511). $1 says what the refusal left undone.
refuse_drift() {
    if ! python3 "$REPOINT_PY" --drift "$TMP/compose.published" "$TMP/compose.deployed" > "$TMP/compose.drift"; then
        cat "$TMP/compose.drift"
        die "$COMPOSE_DIR/$COMPOSE on $HOST is not the compose $REF publishes (diff above, image pins ignored). The $TAG images may need that config to start: bring the deployed compose up to date, then run the pit stop again. $1"
    fi
}

# Add to the deployed compose the `KEY: null` env passthroughs $REF's compose
# has and it lacks, and nothing else (#2154). A null passthrough carries no
# value: it forwards the host's .env, unset for a new key, so the default
# applies, as on a fresh install. Any other drift is left for refuse_drift,
# which still stops the pit stop for the owner. The write is compare-and-swap
# against the file read (checked before the backup and again just before the
# rename), backed up first, checked by sha256, and read back. Not atomic
# against a hand edit landing between that last check and the rename; the
# swap lock covers every other pit stop, and the backup keeps what was read.
apply_null_keys() {
    local keys sum was bak
    keys="$(python3 "$REPOINT_PY" --add-null-keys "$TMP/compose.published" "$TMP/compose.deployed" "$TMP/compose.keyed")" \
        || return 0
    [ -n "$keys" ] || return 0
    echo "   adding $(printf '%s\n' "$keys" | wc -l | tr -d ' ') KEY: null env passthrough line(s):"
    diff "$TMP/compose.deployed" "$TMP/compose.keyed" | sed 's/^/     /' || true
    if [ "$DRY" = 1 ]; then
        echo "   (dry-run) not written; continuing as if it were"
        cp "$TMP/compose.keyed" "$TMP/compose.deployed"
        return 0
    fi
    sum="$(python3 -c 'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' "$TMP/compose.keyed")"
    was="$(python3 -c 'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' "$TMP/compose.deployed")"
    bak="$COMPOSE.bak-$(date -u +%Y%m%dT%H%M%SZ)-pitstop-keys"
    remote "cd $COMPOSE_DIR && echo '$was  $COMPOSE' | sha256sum -c --status - && cp -p $COMPOSE $bak && cp -p $COMPOSE $COMPOSE.pit-stop-keys && cat > $COMPOSE.pit-stop-keys && echo '$sum  $COMPOSE.pit-stop-keys' | sha256sum -c --status - && echo '$was  $COMPOSE' | sha256sum -c --status - && mv $COMPOSE.pit-stop-keys $COMPOSE || { rm -f $COMPOSE.pit-stop-keys; exit 1; }" < "$TMP/compose.keyed" \
        || die "could not add the env keys: $COMPOSE on $HOST changed since it was read, or the write failed. Nothing was built, shipped or staged"
    remote "cat $COMPOSE_DIR/$COMPOSE" > "$TMP/compose.deployed" || die "could not re-read the deployed compose file"
    cmp -s "$TMP/compose.deployed" "$TMP/compose.keyed" \
        || die "the compose on $HOST is not the one written; the backup is $COMPOSE_DIR/$bak"
    echo "   backed up to $COMPOSE_DIR/$bak"
}

# `--service api` and `gateway` do not move the collector, so a host can keep
# one the newest stable release has replaced (#2144). Report only: never a
# failure, and a fetch that fails skips the check. `all` ships the collector
# from the same ref (#2412), so there it is not run.
# /releases/latest redirects to the newest stable (non-prerelease) tag.
warn_stale_collector() {
    local releases="https://github.com/syntropic137/syntropic137/releases" latest msg
    latest="$(curl -fsS -m 30 -o /dev/null -w '%{redirect_url}' "$releases/latest" 2>/dev/null)" || latest=""
    latest="${latest##*/releases/tag/}"
    if [[ ! "$latest" =~ ^v[0-9A-Za-z.-]+$ ]] \
        || ! curl -fsSL -m 60 -o "$TMP/compose.release" "$releases/download/$latest/$COMPOSE" 2>/dev/null; then
        echo "   WARNING: skipped the collector check: could not fetch the newest stable release's $COMPOSE" >&2
        return 0
    fi
    msg="$(python3 "$REPOINT_PY" --collector "$TMP/compose.release" "$TMP/compose.deployed" "$latest")" \
        || msg="skipped the collector check: could not compare it to $latest's"
    [ -z "$msg" ] || echo "   WARNING: $msg" >&2
}

if [ "$MODE" != "swap" ]; then
    # Before anything is built: a pit stop repoints image pins and nothing else,
    # so a compose the new image's startup depends on would never reach the
    # host. beta.6 aborted on every start for want of the session-inventory
    # archive dir it carried (#1511). Read-only, so it runs under --dry-run too.
    step "precheck: the deployed compose is $REF's published compose, image pins aside"
    # Fetched here, not at prepare, so $REF is the ref that ships, not a stale one.
    run git -C "$REPO_TOP" fetch -q origin
    # Always $REF's own file: an older baseline (the release asset the host
    # was installed from, say) lacks exactly the config the new image needs.
    git -C "$REPO_TOP" show "$REF:$PUBLISHED" > "$TMP/compose.published" \
        || die "could not read $PUBLISHED at $REF"
    remote "cat $COMPOSE_DIR/$COMPOSE" > "$TMP/compose.deployed" || die "could not read the deployed compose file"
    apply_null_keys
    refuse_drift "Nothing was built, shipped or staged"
    echo "   no drift"
    [ "$SERVICE" = all ] || warn_stale_collector

    step "prepare: worktree at $REF, bump to $VERSION"
    WT="$WT_BASE/pit-stop-$VERSION"
    [ -e "$WT" ] && die "$WT already exists; remove it or pick another version"
    run git -C "$REPO_TOP" worktree add -b "chore/bump-$VERSION" "$WT" "$REF"
    if [ "$DRY" = 0 ]; then
        git -C "$WT" submodule update --init --recursive --quiet
        (cd "$WT" && just bump-version "$VERSION") | tail -1 | grep -q "^OK: all" || die "bump-version did not report OK"
        ! git -C "$WT" status --porcelain | grep -q '^??' || die "bump left untracked files"
        git -C "$WT" status --porcelain | awk '$1=="M"{print $2}' | (cd "$WT" && xargs git add --)
        git -C "$WT" commit --no-verify -q -m "chore: bump to $VERSION" && echo "   committed $(git -C "$WT" rev-parse --short HEAD)"
    fi
    # The commit the image is built from is the BUMP commit, never $REF:
    # bump-version rewrites the package metadata syn-api reads its release from,
    # so $REF's tree is not the tree that ships (#1473). chore/bump-$VERSION is
    # never pushed, so this SHA resolves in this repository, not on GitHub. That
    # is also what tells a pit stop apart from a release of the same tag.
    if [ "$DRY" = 0 ]; then
        BUILT_SHA="$(git -C "$WT" rev-parse --verify HEAD)"
    else
        BUILT_SHA="<the bump commit on $REF>"
    fi

    step "build: $SHIPS $TAG for linux/amd64 (commit $BUILT_SHA)"
    if [ "$SERVICE" != gateway ]; then
        # SYN_BUILD_* are what /version reports as image_tag and commit, and verify
        # reads them back below. The fitness test in
        # ci/fitness/infrastructure/test_release_build_args.py fails if they go.
        run docker buildx build --platform linux/amd64 --build-arg INCLUDE_DOCKER_CLI=1 \
            --build-arg SYN_BUILD_IMAGE_TAG="$TAG" --build-arg SYN_BUILD_COMMIT="$BUILT_SHA" \
            -t "ghcr.io/syntropic137/syn-api:$TAG" --load -f "$WT/infra/docker/images/syn-api/Dockerfile" "$WT"
    fi
    if [ "$SERVICE" != api ]; then
        run docker buildx build --platform linux/amd64 \
            -t "ghcr.io/syntropic137/syn-gateway:$TAG" --load -f "$WT/infra/docker/images/gateway/Dockerfile" "$WT"
    fi
    if [ "$SERVICE" = all ]; then
        # Same worktree, so the collector's schema code is the API's (#2412).
        run docker buildx build --platform linux/amd64 \
            -t "ghcr.io/syntropic137/syn-collector:$TAG" --load -f "$WT/packages/syn-collector/Dockerfile" "$WT"
    fi
    # The #1216 trap: /health stays green while every execution fails at bootstrap.
    # Only syn-api runs executions, so only syn-api needs the capabilities.
    if [ "$SERVICE" != gateway ] && [ "$DRY" = 0 ]; then
        (cd "$WT" && just verify-image-capabilities syn-api "ghcr.io/syntropic137/syn-api:$TAG")
    fi

    step "ship: docker save | docker load on $HOST"
    # shellcheck disable=SC2086 # $IMAGES is a list of refs, validated above
    if [ "$DRY" = 0 ]; then
        docker save $IMAGES | remote 'docker load' | tail -2
    elif [ "$SERVICE" = all ]; then
        # The line the two-image path has always printed, kept byte-for-byte
        # (scripts/tests/fixtures/pit_stop/dry-run-all.txt).
        printf '   (dry-run) docker save ... | ssh %s docker load\n' "$HOST"
    else
        printf '   (dry-run) docker save %s | ssh %s docker load\n' "$IMAGES" "$HOST"
    fi
    [ "$DRY" = 1 ] || [ "$(images_on_tag)" = "$N" ] \
        || die "expected $N image(s) tagged $TAG on the host; the deploy would be half old"

    step "stage: repoint $REPOINTS into $STAGED (the live compose is untouched until the swap)"
    # Read here, repointed locally, written back whole: a release-installed host
    # pins each image by its own digest and a hotfixed one by its own tag, so no
    # single substitution covers both services (scripts/pit_stop_repoint.py).
    #
    # Into a SIDE file, never over $COMPOSE: a routine `compose up` between
    # stage and swap (a rotated credential, say) would otherwise start the new
    # build undrained, ungated and unverified (#1511). apply_staged moves it in.
    remote "cat $COMPOSE_DIR/$COMPOSE" > "$TMP/compose.deployed" || die "could not read the deployed compose file"
    # Checked again on the bytes actually repointed: the precheck read was
    # before the build, and the host's file may have changed since. Null keys
    # again first: a no-op after the precheck wrote them, and under --dry-run,
    # which wrote nothing, it re-adds them to this fresh read.
    apply_null_keys
    refuse_drift "The $TAG images are on the host, but nothing was staged"
    BAK="$(python3 "$REPOINT_PY" "$TAG" "$TMP/compose.deployed" "$TMP/compose.staged" --service "${REPOINT_AS:-$SERVICE}")" \
        || die "could not repoint the $SHIPS pins in the deployed compose file"
    [ -n "$BAK" ] || echo "   $ALREADY"
    # Written beside the file, checked against the staged checksum, and only
    # then renamed into place. `cat` exits 0 on a short read, so without the
    # check a dropped transfer would stage half a compose file.
    SUM="$(python3 -c 'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' "$TMP/compose.staged")"
    run remote "cd $COMPOSE_DIR && cat > $COMPOSE.pit-stop && echo '$SUM  $COMPOSE.pit-stop' | sha256sum -c --status - && mv $COMPOSE.pit-stop $STAGED || { rm -f $COMPOSE.pit-stop; exit 1; }" < "$TMP/compose.staged" \
        || die "the staged compose did not arrive intact on $HOST; nothing was staged"
    if [ "$DRY" = 0 ]; then
        remote "cat $COMPOSE_DIR/$STAGED" | cmp -s - "$TMP/compose.staged" || die "$STAGED on $HOST is not the compose staged"
        echo "   staged in $STAGED; $COMPOSE still runs what it ran"
    fi
    # The same count --swap-only prechecks, so a stage it would refuse fails here.
    # Only the swapped services are counted, so syn-api's pin, old or new, says
    # nothing about a gateway-only stage.
    if [ "$DRY" = 0 ]; then
        new_n="$(pins_on_tag)"
        [ "$new_n" = "${N_PINS:-$N}" ] || die "the staged compose pins $new_n/${N_PINS:-$N} services to $TAG after the repoint"
    fi
    if [ "$MODE" = "stage" ]; then
        step "staged $TAG; run with --swap-only once drained"
        exit 0
    fi
fi

if [ "$MODE" = "swap" ] && [ "$DRY" = 0 ]; then
    step "precheck: $TAG is staged in $STAGED and present on the host"
    # --swap-only recreates whatever the compose file names. Without this it
    # would drain the platform and disrupt production containers before
    # discovering, at verify, that the file pins something else entirely.
    pins="$(pins_on_tag)"
    [ "$pins" = "${N_PINS:-$N}" ] || die "$STAGED pins $pins/${N_PINS:-$N} services to $TAG; stage it first"
    staged="$(images_on_tag)"
    [ "$staged" = "$N" ] || die "$staged/$N images tagged $TAG on $HOST; stage it first"
    echo "   pins=${N_PINS:-$N} images=$N"
fi

# The container runs the image tagged $TAG on the host. BY IMAGE ID, NOT BY
# TAG: `{{.Config.Image}}` reports the string the container was created from,
# and a tag is mutable, so a container built from the PREVIOUS bytes behind
# this same tag prints exactly what a correct deploy prints. The id is the
# thing that actually changed.
#
# Every read guarded with `|| die`: under `set -e` a failed assignment exits on
# the spot, skipping die() and the RECOVERY it prints. An unreachable host is
# exactly when the operator needs it (#1575).
swapped_is_running() {  # $1: api|gateway|collector|executor
    local svc="$1" image="syn-$1" want got up
    if [ "$svc" = executor ]; then image="syn-api"; fi
    want="$(remote "docker image inspect ghcr.io/syntropic137/$image:$TAG --format '{{.Id}}'")" \
        || die "could not read the id of image $image:$TAG on $HOST"
    got="$(remote "docker inspect syn137-$svc --format '{{.Image}}'")" \
        || die "could not inspect syn137-$svc on $HOST"
    up="$(remote "docker inspect syn137-$svc --format '{{.State.Running}}'")" \
        || die "could not inspect syn137-$svc on $HOST"
    printf '   syn137-%s: running=%s image=%s\n' "$svc" "$up" "$got"
    [ "$up" = true ] || die "syn137-$svc is not running after the swap"
    [ "$got" = "$want" ] || die "syn137-$svc is not running the image tagged $TAG (has $got, wanted $want)"
}

# Compose can exit 0 and still leave the gateway `Created`: twice on
# 2026-10-07/08 an API swap ended that way and the dashboard was down ~4min
# until someone ran `docker start`. So the gateway is started explicitly after
# every swap, never left to compose, and the operator is told which it was.
start_gateway() {
    local up
    up="$(remote "docker inspect syn137-gateway --format '{{.State.Running}}'")" \
        || die "could not inspect syn137-gateway on $HOST"
    if [ "$up" = true ]; then
        echo "   syn137-gateway: running after compose up"
        return 0
    fi
    echo "   syn137-gateway: running=$up after compose up (left Created); starting it"
    remote "docker start syn137-gateway" >/dev/null || die "docker start syn137-gateway failed on $HOST"
    echo "   syn137-gateway: docker start issued"
}

# Move the staged compose over the live one, keeping the live one as a backup.
# Only here, at the swap: until now a `compose up` kept starting the old build
# (#1511). The staged file must still be what repointing the live compose
# gives, so an edit made to the live file since the stage is never undone by it.
apply_staged() {
    step "apply: $STAGED over $COMPOSE, the previous one kept as a backup"
    remote "cat $COMPOSE_DIR/$COMPOSE" > "$TMP/compose.live" \
        || die "could not read the deployed compose file; nothing was recreated"
    BAK="$(python3 "$REPOINT_PY" "$TAG" "$TMP/compose.live" "$TMP/compose.want" --service "${REPOINT_AS:-$SERVICE}")" \
        || die "could not repoint the deployed compose file; nothing was recreated"
    if [ "$DRY" = 0 ]; then
        remote "cat $COMPOSE_DIR/$STAGED" | cmp -s - "$TMP/compose.want" \
            || die "$COMPOSE on $HOST changed after $TAG was staged; stage again so that change is kept. Nothing was recreated"
    fi
    if [ -z "$BAK" ]; then
        run remote "rm -f $COMPOSE_DIR/$STAGED" || die "could not remove $STAGED on $HOST; nothing was recreated"
        echo "   $ALREADY"
        return 0
    fi
    # From this write on, the live compose may name $TAG while the old build
    # still runs: an ssh that fails here, or loses the reply, may have moved the
    # stage in anyway. A `compose up` would then recreate under executions
    # admitted since, so admission stays PAUSED from here and RECOVERY says
    # how to finish or undo it. The move is a rename: $STAGED still being there
    # means it never happened (#1511).
    if [ "$SERVICE" = gateway ]; then
        RECOVERY="RECOVERY: admission was never paused and nothing was recreated, but $COMPOSE on $HOST may already name the $TAG gateway.
   ssh $HOST 'ls $COMPOSE_DIR/$STAGED'     # still there: the live compose is unchanged; run the pit stop again
   gone, so finish:  ssh $HOST 'cd $COMPOSE_DIR && docker compose -f $COMPOSE up -d --no-deps gateway'
   or put it back:   ssh $HOST 'cd $COMPOSE_DIR && cp $COMPOSE.bak-$BAK $COMPOSE'"
    elif [ "${SERVICE:-all}" = api ]; then
        RECOVERY="RECOVERY: admission was never paused and nothing was recreated, but $COMPOSE on $HOST may already name the new API.
   ssh $HOST 'ls $COMPOSE_DIR/$STAGED'     # still there: the live compose is unchanged; run the pit stop again
   gone, so finish:  ssh $HOST 'cd $COMPOSE_DIR && docker compose -f $COMPOSE up -d --no-deps api'
   or put it back:   ssh $HOST 'cd $COMPOSE_DIR && cp $COMPOSE.bak-$BAK $COMPOSE'"
    else
        RECOVERY="RECOVERY: admission is still PAUSED and nothing was recreated, but $COMPOSE on $HOST may already name $TAG.
   ssh $HOST 'ls $COMPOSE_DIR/$STAGED'     # still there: the live compose is unchanged; re-open admission (last line)
   gone, so either finish the swap:
     ssh $HOST 'cd $COMPOSE_DIR && docker compose -f $COMPOSE up -d ${SWAP_ARGS:-api gateway collector}'
     curl -fsS -u admin:\$SYN_API_PASSWORD $API/version     # image_tag must be $TAG
   or put the previous compose back (the running containers already match it):
     ssh $HOST 'cd $COMPOSE_DIR && cp $COMPOSE.bak-$BAK $COMPOSE'
   then re-open admission:
     curl -fsS -u admin:\$SYN_API_PASSWORD -X PUT $API/maintenance -H 'Content-Type: application/json' -d '{\"active\": false, \"reason\": \"\", \"actor\": \"manual\"}'"
    fi
    SWAPPING=1
    run remote "cd $COMPOSE_DIR && cp $COMPOSE $COMPOSE.bak-$BAK && mv $STAGED $COMPOSE" \
        || die "could not apply $STAGED on $HOST; nothing was recreated"
    if [ "$DRY" = 0 ]; then
        remote "cat $COMPOSE_DIR/$COMPOSE" | cmp -s - "$TMP/compose.want" \
            || die "the compose on $HOST is not the one staged; the backup is $COMPOSE.bak-$BAK"
        echo "   backed up to $COMPOSE.bak-$BAK"
        # Ensure ADR-080 external tool bind-mount directories exist with safe
        # modes before compose runs against create_host_path: false.
        remote "mkdir -p '$COMPOSE_DIR/tools-config' && chmod 0755 '$COMPOSE_DIR/tools-config' && mkdir -m 0700 -p '$COMPOSE_DIR/tools-secrets' && chmod 0700 '$COMPOSE_DIR/tools-secrets'" \
            || die "could not prepare tools-config/tools-secrets directories in $COMPOSE_DIR"
    fi
}

if [ "$SERVICE" = gateway ]; then
    apply_staged
    # NO GATE AND NO DRAIN, deliberately. The gateway is on syn-internal only,
    # never agent-net (docker/docker-compose.syntropic137.yaml), so no execution
    # reaches it and recreating it cannot kill one. --no-deps is what keeps the
    # API, and every execution it is running, exactly as it was (#1310).
    step "swap: recreate the gateway alone (no pull, no deps: the API and its executions are untouched)"
    RECOVERY="RECOVERY: admission was never paused and the API was not recreated. To put the previous gateway back:
   ssh $HOST 'cd $COMPOSE_DIR && ls -t $COMPOSE.bak-*'     # the newest is the compose this pit stop replaced
   ssh $HOST 'cd $COMPOSE_DIR && cp $COMPOSE.bak-<suffix> $COMPOSE && docker compose -f $COMPOSE up -d --no-deps gateway'"
    run remote "cd $COMPOSE_DIR && docker compose -f $COMPOSE up -d --no-deps gateway" 2>&1 | tail -4 \
        || die "compose up failed for the gateway"
    step "verify: gateway image, GET /health through it"
    if [ "$DRY" = 0 ]; then
        start_gateway
        swapped_is_running gateway
        # Not /version: that reports the API's build, which this did not touch.
        # /health through the gateway proves the new one is routing. nginx can
        # be a moment behind its container, hence the short bounded retry.
        # The STATUS is read, not curl's exit: `-f` passes a 204 or a 302, and
        # a gateway answering either is not routing /health to the API.
        routed=0 code=none
        for _ in $(seq 1 10); do
            code="$(api_curl -m 90 "$API/health" -o "$TMP/gateway.json" -w '%{http_code}' 2>/dev/null)" || code="${code:-none}"
            if [ "$code" = 200 ]; then routed=1; break; fi
            sleep 3
        done
        [ "$routed" = 1 ] || die "GET $API/health did not answer 200 through the new gateway (last status: $code)"
        echo "   GET /health through syn137-gateway: $code"
    fi
    if [ "$DRY" = 1 ]; then
        step "DRY RUN DONE: nothing was built, shipped, staged or swapped. $TAG is NOT live."
    else
        step "PIT STOP DONE: syn-gateway $TAG live in $(( $(date +%s) - T0 ))s. The API was not recreated and admission was never paused."
    fi
    exit 0
fi

# NO GATE AND NO DRAIN for --service api: the precheck proved the runs are the
# executor's, and admitted work waits durably in the Run Queue while the API is
# away, so neither closing admission nor waiting for idle protects anything.
if [ "${SERVICE:-all}" = all ]; then
step "gate: pausing execution admission for the rest of the pit stop"
GATED=1
maintenance true "pit stop $VERSION" || die "could not pause admission; nothing was recreated"
status_counts || true

step "drain: waiting for every execution to be terminal (budget ${DRAIN_TIMEOUT}s)"
drain_loop
[ "$DRAINED" = 1 ] || abort_drain "the drain ended without a drained verdict (see the error above)"
fi

# Bring api + gateway up. Idempotent: a second call recreates nothing that
# already matches the compose file, it only starts what is still `Created`.
swap_up() { run remote "cd $COMPOSE_DIR && docker compose -f $COMPOSE up -d ${SWAP_ARGS:-api gateway collector}" 2>&1 | tail -4; }

# Wait, bounded, for the API CONTAINER to pass its health check. That check is
# liveness: /health answers 200 "starting" while a long startup migration runs
# (#1575), so this normally returns within one health interval. A restart count
# that moves is a crash loop, not a slow start, and is not waited out.
wait_for_api_healthy() {
    local waited=0 status restarts health restarts0=""
    while :; do
        read -r status restarts health <<<"$(remote "docker inspect syn137-api --format '{{.State.Status}} {{.RestartCount}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}'" || echo "missing - -")"
        printf '   [+%ss] syn137-api: status=%s restarts=%s health=%s\n' "$waited" "$status" "$restarts" "$health"
        [ "$health" = healthy ] && return 0
        [ -n "$restarts0" ] || restarts0="$restarts"
        if [ "$restarts" != "$restarts0" ]; then echo "   syn137-api restarted while waiting: a crash loop, not a slow start"; return 1; fi
        [ "$waited" -ge "$API_READY_TIMEOUT" ] && return 1
        sleep 15; waited=$((waited + 15))
    done
}

# Wait, bounded, for the API to be READY: /health says "healthy", not
# "starting". Liveness got the gateway started; this is what admission waits on.
wait_for_api_ready() {
    local waited=0
    until api "/health" "$TMP/ready.json" 2>/dev/null \
        && python3 -c 'import json, sys; s = json.load(open(sys.argv[1]))["status"]; print("   /health status:", s); sys.exit(s != "healthy")' "$TMP/ready.json"; do
        [ "$waited" -ge "$API_READY_TIMEOUT" ] && return 1
        printf '   [+%ss] API not ready yet (a startup migration may still be running)\n' "$waited"
        sleep 15; waited=$((waited + 15))
    done
}

# A newer epoch would have the new API admit runs this executor may not claim:
# nothing fails, they just queue for ever. Read from the bytes about to run, so
# it holds under --swap-only too. An epoch bump goes through --service all.
epoch_of() {  # $1: the command prefix that runs python
    remote "$1 -c 'from syn_domain.contexts.orchestration._shared.event_epoch import ORCHESTRATION_EVENT_EPOCH as e; print(e)'" | tail -1
}
if [ "${SERVICE:-all}" = api ] && [ "$DRY" = 0 ]; then
    step "precheck: the new image shares the running executor's event epoch"
    new_epoch="$(epoch_of "docker run --rm --network none --entrypoint python ghcr.io/syntropic137/syn-api:$TAG")" \
        || die "could not read the event epoch of syn-api:$TAG on $HOST; nothing was recreated"
    old_epoch="$(epoch_of "docker exec syn137-executor python")" \
        || die "could not read the event epoch of syn137-executor on $HOST; nothing was recreated"
    printf '   event epoch: executor=%s new image=%s\n' "$old_epoch" "$new_epoch"
    case "$new_epoch" in ''|*[!0-9]*) die "syn-api:$TAG reported no event epoch (got: $new_epoch)" ;; esac
    [ "$new_epoch" = "$old_epoch" ] \
        || die "event epoch $new_epoch is not the running executor's $old_epoch: use --service all, which moves both. Nothing was recreated"

    # The checks above read the RUNNING container; compose starts the new one
    # from today's .env. Flag off there, and its startup reconcile would reap the
    # executor's live workspaces. Parsed from the pipe, printing two values only:
    # the resolved config carries every secret, so it never reaches a file.
    step "precheck: the API compose is about to start is still split from the executor"
    resolved="$(remote "cd $COMPOSE_DIR && docker compose -f $STAGED config --format json" | python3 -c '
import json, sys
env = json.load(sys.stdin)["services"]["api"]["environment"]
print(env.get("SYN_EXECUTION_PROCESS_ROLE"), str(env.get("SYN_EXECUTION_RUN_QUEUE_ENABLED")).lower())
')" || die "could not resolve the staged compose on $HOST; nothing was recreated"
    case "$resolved" in
        "api true"|"api 1"|"api yes"|"api on") echo "   resolved: role and Run Queue as required" ;;
        *) die "the new API would start as (role, Run Queue): $resolved. It must be api with the queue on, or its startup reaps the executor's runs. Fix .env; nothing was recreated" ;;
    esac
fi

# Gated and drained, nothing recreated yet: a refusal before apply_staged writes
# the live compose re-opens admission; from that write on it stays PAUSED.
apply_staged
if [ "${SERVICE:-all}" = api ]; then
    step "swap: recreate the API alone (no pull, no deps: the executor and its runs are untouched)"
    RECOVERY="RECOVERY: admission was never paused and the executor was not recreated. To put the previous API back:
   ssh $HOST 'cd $COMPOSE_DIR && ls -t $COMPOSE.bak-*'     # the newest is the compose this pit stop replaced
   ssh $HOST 'cd $COMPOSE_DIR && cp $COMPOSE.bak-<suffix> $COMPOSE && docker compose -f $COMPOSE up -d --no-deps api'"
else
_recreating="${SWAP_ARGS:-api gateway collector}"
step "swap: recreate ${_recreating// / + } (no pull: the images are only in the host's daemon)"
RECOVERY="RECOVERY: admission is still PAUSED. Once syn137-api is healthy, finish by hand:
   ssh $HOST 'cd $COMPOSE_DIR && docker compose -f $COMPOSE up -d gateway${ALSO_PINNED:+ $ALSO_PINNED}'${ALSO_PINNED:+
   ssh $HOST \"docker inspect syn137-executor --format '{{.Config.Image}}'\"     # must name $TAG, or new runs may never be claimed}
   curl -fsS -u admin:\$SYN_API_PASSWORD $API/version     # image_tag must be $TAG
   curl -fsS -u admin:\$SYN_API_PASSWORD -X PUT $API/maintenance -H 'Content-Type: application/json' -d '{\"active\": false, \"reason\": \"\", \"actor\": \"manual\"}'"
fi
# From here on an exit leaves admission PAUSED (release_on_exit, #1575).
SWAPPING=1
if ! swap_up; then
    # The usual cause: the gateway waits on `api: service_healthy` and the API
    # took longer than its health window. Wait for it, then start what compose
    # left behind. Anything else fails the wait and stops here, loudly.
    step "swap: compose up failed; waiting up to ${API_READY_TIMEOUT}s for syn137-api to report healthy"
    [ "$DRY" = 1 ] || wait_for_api_healthy || die "syn137-api did not become healthy within ${API_READY_TIMEOUT}s"
    step "swap: syn137-api is healthy; re-running compose up for its dependents"
    swap_up || die "compose up failed again after syn137-api reported healthy"
fi
# Started even when compose exited 0: that is exactly how it was left Created.
[ "$DRY" = 1 ] || [ "${SERVICE:-all}" = api ] || start_gateway

step "verify: images, docker CLI, projections, build identity"
if [ "$DRY" = 0 ]; then
    for svc in ${SWAPPED:-api gateway} ${ALSO_PINNED:-}; do swapped_is_running "$svc"; done
    # The whole promise of --service api, read back rather than assumed.
    if [ "${SERVICE:-all}" = api ]; then
        [ "$(remote "docker inspect syn137-executor --format '{{.Id}}'")" = "$EXECUTOR_ID" ] \
            || die "syn137-executor was recreated by an API-only swap: its runs were interrupted"
        echo "   syn137-executor: same container, not recreated"
    fi
    wait_for_api_ready || die "the API did not finish starting within ${API_READY_TIMEOUT}s"
    remote "docker exec syn137-api sh -c 'command -v docker'" >/dev/null || die "no docker CLI in syn-api (#1216): every execution will fail at bootstrap"
    # A `for` loop reports its LAST command, which here is `sleep`. Written as
    # `for ...; done || die`, every attempt could fail and the script would
    # still print DONE. The flag is what makes that failure reachable.
    healthy=0
    for _ in $(seq 1 30); do
        if projections_healthy; then healthy=1; break; fi
        sleep 10
    done
    [ "$healthy" = 1 ] || die "projections not healthy after the swap"
    disk_space
    # The image id above proves the right bytes are running; this proves they
    # say so. Under --swap-only this run built nothing, so the commit is only
    # required to be present, not to equal one.
    api "/version" "$TMP/version.json" || die "GET /version failed after the swap"
    python3 - "$TMP/version.json" "$TAG" "${BUILT_SHA:-}" <<'PY' || die "the running API does not report the build just shipped (want image_tag=$TAG commit=${BUILT_SHA:-any})"
import json, sys
build, tag, sha = json.load(open(sys.argv[1])), sys.argv[2], sys.argv[3]
print(f"   /version: image_tag={build.get('image_tag')} commit={build.get('commit')}")
commit_ok = build.get("commit") == sha if sha else bool(build.get("commit"))
sys.exit(0 if build.get("image_tag") == tag and commit_ok else 1)
PY
fi
# AFTER verify, deliberately. Every stage above can `die`, and a deploy that
# failed should leave the new container refusing rather than admitting work to
# a version nobody has confirmed is healthy.
if [ "${SERVICE:-all}" = all ]; then
step "gate: resuming execution admission"
maintenance false "" || die "$TAG is live but the clear did not complete; retry PUT /maintenance (a 503 means admission is open but the paused triggers were not woken, #1387)"
GATED=0
fi

# THE START PATH, PROVEN (#1641). Every check above passed on beta.8 and beta.9
# while no execution could start: each direct start was dropped as a duplicate,
# and beta.8 sat live and broken for ~3h because the last check was manual. So
# the pit stop dispatches one real run and declares nothing until a PHASE of it
# is seen `running`. AFTER the ungate, deliberately: the probe goes through the
# same admission as everyone else's work, and a failed probe never re-closes it.
api_post() { api_curl -m "${4:-90}" -X POST "$API$1" -H 'Content-Type: application/json' -d "$2" -o "$3"; }

# Every probe HTTP call is capped to what is left of its deadline (`left`).
nap() {  # $1: deadline; sleep the poll interval, never past the deadline
    local t
    t="$(left "$1")"
    if [ "$t" -gt 10 ]; then t=10; fi
    if [ "$t" -gt 0 ]; then sleep "$t"; fi
}

# THE one reading of GET /executions/{id} for the probe; the wait and the
# settle below both act on it, so they cannot disagree about what a status
# means. Prints a status line and returns:
#   0 STARTED   a phase is running or completed, and the run is still live
#   1 PENDING   queued, starting, or a phase not yet running
#   2 FAILED    the run failed or was interrupted - at ANY point, including
#               after a phase ran: that is not a clean stop. TERMINAL.
#   3 ENDED     completed or cancelled AFTER a phase ran or completed. TERMINAL.
#   4 STOPPED   completed or cancelled with no phase ever running, which is
#               also how a queued start that was withdrawn reads (#1650). TERMINAL.
#   5 FAILING   a phase failed, but the run itself is not terminal yet
probe_classify() {
    python3 - "$1" <<'PROBE'
import json, sys
d = json.load(open(sys.argv[1]))
phases = [f"{p.get('phase_id')}={p.get('status')}" for p in d.get("phases") or []]
print(f"status={d.get('status')} phases=[{', '.join(phases)}]")
statuses = [p.get("status") for p in d.get("phases") or []]
started = any(s in ("running", "completed") for s in statuses)
if d.get("status") in ("failed", "interrupted"):
    sys.exit(2)
if d.get("status") in ("completed", "cancelled"):
    sys.exit(3 if started else 4)
if "failed" in statuses:
    sys.exit(5)
sys.exit(0 if started else 1)
PROBE
}

# One read of the probe: sets PROBE_CLASS (as above, or 1 when the GET itself
# failed, which is what a start dropped before it existed looks like) and
# PROBE_LAST, which says which of the two it was.
probe_read() {  # $1: execution id, $2: deadline
    local t
    PROBE_CLASS=1
    # Set before the deadline check: a deadline already passed when this is
    # first called (a slow host) must still leave PROBE_LAST set, or every
    # message naming it dies on `set -u` instead of reporting the probe.
    PROBE_LAST="${PROBE_LAST:-no status read before the deadline}"
    t="$(left "$2")"; [ "$t" -gt 0 ] || return 0
    if api "/executions/$1" "$TMP/probe_detail.json" "$t" 2>/dev/null; then
        if PROBE_LAST="$(probe_classify "$TMP/probe_detail.json")"; then PROBE_CLASS=0; else PROBE_CLASS=$?; fi
    else
        PROBE_LAST="not found by GET /executions/$1, or no answer in time (a start dropped before it existed looks exactly like this)"
    fi
}

# Leave the probe TERMINAL, and say so only once GET has SHOWN it terminal: a
# probe still in flight is in-flight work to the next pit stop's drain, which
# would wait on it. An accepted cancel is not proof - it is read back. Since
# #1650 the cancel withdraws a start still queued for capacity, so a probe
# that never started is stopped too. The cancel is re-sent on every read that
# is not terminal: a withdrawal that loses the race with its own start
# (#1650's known limit) leaves a live run that only a later cancel stops.
# Returns 0 once GET shows completed/cancelled, 2 once it shows failed or
# interrupted, 1 when the deadline passed with no terminal status SEEN.
probe_settle() {  # $1: execution id
    local deadline t
    deadline=$(( $(mono_now) + PROBE_CANCEL_TIMEOUT ))
    while :; do
        probe_read "$1" "$deadline"
        printf '   probe %s: %s\n' "$1" "$PROBE_LAST"
        case "$PROBE_CLASS" in
            3|4) return 0 ;;
            2) return 2 ;;
        esac
        t="$(left "$deadline")"
        [ "$t" -gt 0 ] || return 1
        api_post "/executions/$1/cancel" '{"reason": "pit stop probe: stopping it before the pit stop exits"}' "$TMP/probe_cancel.json" "$t" 2>/dev/null \
            || echo "   cancel not accepted; reading it back"
        nap "$deadline"
    done
}

# A probe that may still be live is never left without the exact command that
# stops it. $SYN_API_PASSWORD stays a literal here: it is for the operator's
# shell to expand, and is never expanded into a log.
probe_cleanup() {  # $1: execution id
    # shellcheck disable=SC2016  # the literal $SYN_API_PASSWORD is the point
    printf 'curl -fsS -u "admin:$SYN_API_PASSWORD" -X POST %s/executions/%s/cancel' "$API" "$1"
}

# The pit stop has failed because of the probe. Settle it first, so the next
# drain does not wait on it, then die. When the settle could not SEE it
# terminal, the failure says it is still live and how to stop it.
probe_abort() {  # $1: why
    local settled=0
    probe_settle "$PROBE_ID" || settled=$?
    if [ "$settled" = 1 ]; then
        die "$1
PROBE $PROBE_ID MAY STILL BE LIVE: not seen terminal within ${PROBE_CANCEL_TIMEOUT}s of cancelling (last: $PROBE_LAST). The next pit stop's drain will wait on it. Stop it, then check GET /executions/$PROBE_ID shows cancelled:
   $(probe_cleanup "$PROBE_ID")"
    fi
    die "$1
Probe $PROBE_ID is terminal, verified by GET: $PROBE_LAST"
}

# Whether a probe can start now. --service api does not wait for idle, so every
# slot may be taken: the probe would queue past its deadline and report a healthy
# swap as broken. Asked of the executor itself: its /health counts the Run Queue
# against the capacity it claims with, which the new API's own sizing need not
# match. Unknown is no room.
executor_has_room() {
    remote "docker exec syn137-executor python -c 'import urllib.request as u; print(u.urlopen(\"http://localhost:8000/health\", timeout=10).read().decode())'" > "$TMP/room.json" || return 1
    python3 -c 'import json, sys; b = json.load(open(sys.argv[1]))["execution_budget"]; sys.exit(0 if b and b["running"] + b["queued"] < b["budget"] else 1)' "$TMP/room.json"
}

PROBE_LINE=""
if [ "$DRY" = 1 ]; then
    printf '   (dry-run) POST /workflows/%s/execute, then wait for a phase to reach running\n' "$PROBE_WORKFLOW"
elif [ "$SKIP_PROBE" = 1 ]; then
    printf '\n!!! --skip-probe: NO EXECUTION HAS BEEN SEEN TO START ON %s.\n!!! beta.8 passed every other check with every start dropped (#1641).\n!!! Dispatch one real workflow now and watch a PHASE reach running.\n' "$TAG" >&2
    PROBE_LINE=" PROBE SKIPPED: dispatch one real workflow and watch a PHASE reach running."
elif [ "${SERVICE:-all}" = api ] && ! executor_has_room; then
    PROBE_LINE=" PROBE SKIPPED: no free execution slot could be seen, so no start could be either. Dispatch one real workflow once a slot frees."
    printf '\n!!! No free execution slot: NO EXECUTION HAS BEEN SEEN TO START ON %s.\n' "$TAG"
else
    # BAK is set only when this run repointed the pins; under --swap-only the
    # backup is the $COMPOSE.bak-* an earlier stage left on the host: put its PIN in.
    rollback="ssh $HOST 'cd $COMPOSE_DIR && ls $COMPOSE.bak-* && cp $COMPOSE.bak-${BAK:-PIN} $COMPOSE'
   ssh $HOST 'cd $COMPOSE_DIR && docker compose -f $COMPOSE up -d ${SWAP_ARGS:-api gateway collector}'"
    # Admission is open by now, so an executor may hold other people's runs, and
    # a recreate would interrupt them. Only a drained pit stop may move it back.
    if [ -n "${ALSO_PINNED:-}" ]; then
        rollback="do NOT recreate syn137-executor by hand: it may hold live runs. Roll back with a pit stop to the previous version, which gates and drains. If that lowers the event epoch, runs admitted since may need a new enough executor."
    fi
    RECOVERY="$TAG is LIVE and admission is OPEN, deliberately: in-flight work from other users is not held hostage to a failed probe. Nothing was rolled back. To roll back by hand:
   $rollback"
    step "probe: dispatching $PROBE_WORKFLOW; waiting up to ${PROBE_TIMEOUT}s for a PHASE to reach running"
    probe_deadline=$(( $(mono_now) + PROBE_TIMEOUT ))
    api_post "/workflows/$PROBE_WORKFLOW/execute" \
        "{\"task\": \"pit stop $TAG start-path probe: cancelled once a phase is running\", \"tags\": [\"pit-stop-probe\"], \"no_eval\": true}" \
        "$TMP/probe.json" "$(left "$probe_deadline")" \
        || die "could not dispatch the probe $PROBE_WORKFLOW (not installed on this host? syn workflow install workflows/probes/telemetry-lag)"
    PROBE_ID="$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["execution_id"])' "$TMP/probe.json")" \
        || die "the probe dispatch answered without an execution_id"
    RECOVERY="$RECOVERY
Inspect the probe: curl -fsS -u admin:\$SYN_API_PASSWORD $API/executions/$PROBE_ID"
    while :; do
        probe_read "$PROBE_ID" "$probe_deadline"
        printf '   probe %s: %s\n' "$PROBE_ID" "$PROBE_LAST"
        case "$PROBE_CLASS" in
            0|3) break ;;
            2|4|5) probe_abort "probe $PROBE_ID ended without a phase reaching running. Last status: $PROBE_LAST" ;;
        esac
        if [ "$(left "$probe_deadline")" = 0 ]; then
            # Withdrawn or cancelled and SEEN terminal, so the next drain does
            # not wait on it; a FAILURE either way, because it never ran.
            probe_abort "probe $PROBE_ID did not reach a running phase within ${PROBE_TIMEOUT}s. Last status: $PROBE_LAST"
        fi
        nap "$probe_deadline"
    done
    # Not token-free: this is a real agent on a real model, so it is stopped as
    # soon as it has proven the start, and the stop is read back, not assumed.
    if [ "$PROBE_CLASS" = 0 ]; then
        step "probe: a phase is running; cancelling $PROBE_ID"
        settled=0; probe_settle "$PROBE_ID" || settled=$?
        if [ "$settled" = 2 ]; then
            die "probe $PROBE_ID FAILED after a phase ran: the run did not stop cleanly. Last status: $PROBE_LAST"
        fi
        [ "$settled" = 0 ] \
            || die "the start path works, but probe $PROBE_ID is not terminal after ${PROBE_CANCEL_TIMEOUT}s (last: $PROBE_LAST). PROBE $PROBE_ID MAY STILL BE LIVE, and the next pit stop's drain will wait on it. Stop it, then check GET /executions/$PROBE_ID shows cancelled:
   $(probe_cleanup "$PROBE_ID")"
    fi
    PROBE_LINE=" Probe $PROBE_ID reached a running phase and was stopped (terminal, verified by GET)."
fi

if [ "$DRY" = 1 ]; then
    step "DRY RUN DONE: nothing was built, shipped, staged or swapped. $TAG is NOT live."
else
    step "PIT STOP DONE: $TAG live in $(( $(date +%s) - T0 ))s.$PROBE_LINE"
fi
