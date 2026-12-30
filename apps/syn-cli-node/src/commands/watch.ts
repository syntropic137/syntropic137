/**
 * Watch commands — live SSE streaming for executions and global activity.
 * Port of apps/syn-cli/src/syn_cli/commands/watch/_sse.py + _render.py
 */

import { CommandGroup, type CommandDef, type ParsedArgs } from "../framework/command.js";
import { CLIError } from "../framework/errors.js";
import { streamSSE, type SSEEvent } from "../client/sse.js";
import { api, unwrap } from "../client/typed.js";
import type { components } from "../generated/api-types.js";
import { print, printError, printDim } from "../output/console.js";
import { displayId } from "../output/ids.js";
import { style, BOLD, CYAN, DIM, GREEN, RED } from "../output/ansi.js";
import { formatCost, formatTimestamp, formatTokens } from "../output/format.js";

const EVENT_STYLES: Record<string, string> = {
  WorkflowExecutionStarted: GREEN,
  WorkflowCompleted: GREEN,
  WorkflowFailed: RED,
  PhaseStarted: CYAN,
  PhaseCompleted: GREEN,
  PhaseFailed: RED,
  SessionTokensRecorded: DIM,
  ExecutionResumed: GREEN,
  ExecutionCancelled: RED,
};

type ExecutionDetail = components["schemas"]["ExecutionDetailResponse"];

/** Read-model statuses after which nothing more happens to an execution. */
const TERMINAL_STATUSES = new Set(["completed", "failed", "cancelled", "interrupted"]);

/** The stream's terminal events (realtime.py, `terminal=True`), as the status
 * each one ends in. `WorkflowInterrupted` is forwarded since #2409. */
const TERMINAL_EVENTS: Record<string, string> = {
  WorkflowCompleted: "completed",
  WorkflowFailed: "failed",
  ExecutionCancelled: "cancelled",
  WorkflowInterrupted: "interrupted",
};

/** Report how the execution ended; anything but completed exits 1. */
function finish(id: string, status: string, error?: string | null): void {
  const colour = status === "completed" ? GREEN : RED;
  print(`\n${style("Status:", BOLD)} ${style(status, colour)}`);
  if (error) print(`${style("Error:", RED)}  ${error}`);
  if (status !== "completed") throw new CLIError(`Execution ${id} ${status}`, 1);
}

function extractEventId(data: Record<string, unknown>): string {
  return (data["workflow_execution_id"] ?? data["execution_id"] ?? data["session_id"] ?? "") as string;
}

function renderEventData(parts: string[], data: Record<string, unknown>): void {
  const id = extractEventId(data);
  if (id) parts.push(` ${style(displayId(id), DIM)}`);
  if (data["workflow_name"]) parts.push(` ${String(data["workflow_name"])}`);
  if (data["phase_name"]) parts.push(` phase:${String(data["phase_name"])}`);
  if (data["total_tokens"]) parts.push(` tokens:${formatTokens(Number(data["total_tokens"]))}`);
  if (data["cost_usd"]) parts.push(` cost:${formatCost(String(data["cost_usd"]))}`);
  if (data["error_message"]) parts.push(` ${style(String(data["error_message"]).slice(0, 80), RED)}`);
}

function renderEvent(event: SSEEvent): void {
  const ts = event.timestamp ? formatTimestamp(event.timestamp) : style("now", DIM);
  const eventType = event.event_type ?? event.type ?? "unknown";
  const eventStyle = EVENT_STYLES[eventType] ?? "";

  const parts = [style(ts, DIM), " ", eventStyle ? style(eventType, eventStyle) : eventType];

  if (event.data) {
    renderEventData(parts, event.data);
  }

  print(parts.join(""));
}

/** Also registered as `syn execution watch` (#1633); one definition, two paths. */
export const watchExecutionCommand: CommandDef = {
  name: "execution",
  description: "Stream live events for a specific execution",
  args: [{ name: "execution-id", description: "Execution ID to watch", required: true }],
  examples: [
    "syn watch execution <execution-id>   # exits 0 when it completes, 1 when it failed, was cancelled or interrupted",
  ],
  handler: async (parsed: ParsedArgs) => {
    const id = parsed.positionals[0];
    if (!id) { printError("Missing execution-id"); throw new CLIError("Missing argument", 1); }

    print(style(`Watching execution ${id}...`, BOLD));
    printDim("Press Ctrl+C to stop.\n");

    // Subscribe before reading the status, so an execution that ends between
    // the two is seen by one of them. The server registers the subscriber
    // before its `connected` frame, so awaiting the first frame is the subscribe.
    const stream = streamSSE(`/sse/executions/${id}`);
    try {
      const first = await stream.next();

      const ex: ExecutionDetail = unwrap(await api.GET("/executions/{execution_id}", {
        params: { path: { execution_id: id } },
      }), "Failed to get execution");
      if (TERMINAL_STATUSES.has(ex.status)) return finish(id, ex.status, ex.error_message);

      const ids = new Set([id, ex.workflow_execution_id]);
      for (let next = first; !next.done; next = await stream.next()) {
        const event = next.value;
        renderEvent(event);
        const status = TERMINAL_EVENTS[event.event_type ?? ""];
        if (status && ids.has(event.execution_id ?? "")) {
          return finish(id, status, event.data?.["error_message"] as string | undefined);
        }
      }
      print(style("\nStream ended.", DIM));
    } catch (err) {
      if (err instanceof CLIError) throw err;
      if (err instanceof Error && err.name === "AbortError") return;
      printError(`Stream error: ${err instanceof Error ? err.message : String(err)}`);
      throw new CLIError("Stream failed", 1);
    } finally {
      await stream.return();
    }
  },
};

const activityCommand: CommandDef = {
  name: "activity",
  description: "Stream live global activity across all executions",
  handler: async () => {
    print(style("Watching global activity...", BOLD));
    printDim("Press Ctrl+C to stop.\n");

    try {
      for await (const event of streamSSE("/sse/activity")) {
        renderEvent(event);
      }
      print(style("\nStream ended.", DIM));
    } catch (err) {
      if (err instanceof CLIError) throw err;
      if (err instanceof Error && err.name === "AbortError") return;
      printError(`Stream error: ${err instanceof Error ? err.message : String(err)}`);
      throw new CLIError("Stream failed", 1);
    }
  },
};

export const watchGroup = new CommandGroup("watch", "Stream live execution events via SSE");
watchGroup.command(watchExecutionCommand).command(activityCommand);
