import type { BuildInfo } from "../client/server-build.js";
import { api, unwrap } from "../client/typed.js";
import type { CommandDef } from "../framework/command.js";
import { CLIError } from "../framework/errors.js";
import { BOLD, DIM, GREEN, RED, YELLOW, style } from "../output/ansi.js";
import { describeBuild } from "../output/build.js";
import { print } from "../output/console.js";

/** `degraded_reasons` is a JSON array of strings. It was previously read as a
 * comma-joined string, so every reason the API sent was silently dropped and
 * `syn health` said "Degraded" without ever saying why. */
function reasonsOf(value: unknown): string[] {
  if (Array.isArray(value)) return value.map(String);
  if (typeof value === "string") return value.split(",").map((r) => r.trim());
  return [];
}

function projectionName(entry: Record<string, unknown> | undefined): string {
  return String(entry?.["projection"] ?? "unknown");
}

/** What the read-model block means for whoever is staring at a 404: which
 * projection is behind, how far, and — the part that decides what they do next —
 * whether it is a rebuild that will finish by itself or a projection that has
 * stopped moving and needs them. The API reports those as two independent flags
 * and a wedged rebuild sets both, so this returns a line per condition rather
 * than picking one. */
function readModelLines(subscription: Record<string, unknown>): string[] {
  const lagging = subscription["lagging_projections"];
  const entries = Array.isArray(lagging) ? (lagging as Record<string, unknown>[]) : [];
  const lines: string[] = [];

  if (subscription["is_catching_up"] === true) {
    const lag = subscription["lag"];
    const unit = subscription["lag_unit"] ?? "events";
    const behind = typeof lag === "number" ? `${lag} ${unit} behind` : "lag unknown";
    lines.push(
      `  Rebuilding read models: ${projectionName(entries[0])} is ${behind}. Recently dispatched executions may 404 until this finishes.`,
    );
  }

  if (subscription["is_stalled"] === true) {
    const stuck = entries.filter((entry) => entry["stalled"] === true);
    const names = stuck.length > 0 ? stuck.map(projectionName).join(", ") : "unknown";
    const age = stuck[0]?.["checkpoint_age_seconds"];
    const since = typeof age === "number" ? `, no progress for ${age}s` : "";
    lines.push(
      `  Stalled read models: ${names}${since}. This will NOT clear on its own — check that projection's logs.`,
    );
  }

  // #1545: a read model at the head that skipped a start. Lag cannot show it,
  // and unlike a stall it is not stuck, it is wrong, so name the executions.
  const unapplied = subscription["unapplied_starts"];
  const dropped = Array.isArray(unapplied) ? (unapplied as Record<string, unknown>[]) : [];
  if (dropped.length > 0) {
    const named = dropped
      .map((entry) => `${String(entry["execution_id"])} in ${projectionName(entry)}`)
      .join(", ");
    lines.push(
      `  Read models skipped execution starts: ${named}. This will NOT clear on its own — see docs/runbooks/repair-dropped-execution-start.md.`,
    );
  }

  return lines;
}

/** Exit non-zero unless the API is serving. Shared by both output modes so
 * `syn health --json` is the same gate as `syn health` for a script. */
function failUnlessServing(status: string): void {
  if (status === "starting") throw new CLIError("API is still starting");
  if (status !== "healthy") throw new CLIError("API is unhealthy");
}

export const healthCommand: CommandDef = {
  name: "health",
  description: "Check API server health status",
  options: {
    json: { type: "boolean", description: "Print the API's /health response body as JSON", default: false },
  },
  examples: [
    "syn health          # verdict, then every degraded reason and warning",
    "syn health --json   # the /health response, for scripts and agents",
  ],
  handler: async ({ values }) => {
    const data = unwrap(await api.GET("/health"), "Health check");

    const status = data.status ?? "";
    const mode = data.mode ?? "";

    if (values["json"] === true) {
      print(JSON.stringify(data));
      failUnlessServing(status);
      return;
    }

    // FIRST, above the verdict. `syn health` is how an agent or an operator
    // answers "is the new build live yet?", and until #1380 the API could not
    // tell them: openapi.json claimed 0.5.1 against a 0.29.1b3 deployment and
    // /health said nothing, leaving `docker inspect` over SSH as the only
    // read. Printing it below a "Degraded" line would bury the answer in the
    // case it is most needed.
    // `data.build` is typed as always present and is not, against an older
    // server; see describeBuild. The cast is where that gap is acknowledged
    // rather than somewhere it can be forgotten.
    print(style(describeBuild(data.build as BuildInfo | undefined), DIM));

    // #1871: an expired Codex credential arrives as a warning with mode
    // "full", so "Healthy" must wait on the warnings as well as the mode.
    const notes = [...reasonsOf(data["degraded_reasons"]), ...(data.warnings ?? [])];

    if (status === "healthy" && mode === "full" && notes.length === 0) {
      print(style("Healthy", BOLD, GREEN) + " — all systems operational");
    } else if (status === "healthy" && mode === "full") {
      print(style("Needs attention", BOLD, YELLOW) + ` — status: ${status}, mode: ${mode}`);
    } else if (status === "healthy") {
      print(style("Degraded", BOLD, YELLOW) + ` — status: ${status}, mode: ${mode}`);
    } else if (status === "starting") {
      // Alive but not ready (#1575): a long startup migration is running and
      // every route but /health and /version answers 503 until it finishes.
      print(style("Starting", BOLD, YELLOW) + " — startup still running; retry shortly");
    } else {
      print(style("Unhealthy", BOLD, RED) + ` — status: ${status}`);
    }
    for (const note of notes) print(style(`  • ${note}`, YELLOW));
    failUnlessServing(status);

    const subscription = data["subscription"];
    if (subscription) {
      print(style("  Event store: connected", DIM));
      const isObject = typeof subscription === "object" && subscription !== null;
      const record = isObject ? (subscription as Record<string, unknown>) : {};
      const subStatus = isObject ? (record["status"] ?? "unknown") : subscription;
      print(style(`  Subscription: ${subStatus}`, DIM));

      for (const line of readModelLines(record)) print(style(line, YELLOW));
    }
  },
};
