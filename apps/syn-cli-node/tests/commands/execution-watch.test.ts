/**
 * `syn execution watch <id>` is the noun-verb form of `syn watch execution <id>`
 * (#1633). Both must run the one implementation: same stream, same output.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../src/client/sse.js", () => ({ streamSSE: vi.fn() }));

import { streamSSE, type SSEEvent } from "../../src/client/sse.js";
import { executionGroup } from "../../src/commands/execution.js";
import { watchGroup } from "../../src/commands/watch.js";
import { CLI } from "../../src/framework/cli.js";
import { CLIError } from "../../src/framework/errors.js";

const EXECUTION_ID = "exec-1633-noun-verb";

async function* oneEvent(): AsyncGenerator<SSEEvent> {
  yield {
    event_type: "PhaseStarted",
    timestamp: "2026-11-08T12:00:00Z",
    data: { execution_id: EXECUTION_ID, phase_name: "implement" },
  } as SSEEvent;
}

function createCli(): CLI {
  return new CLI({ name: "syn", description: "Test CLI", version: "1.0.0" })
    .addGroup(executionGroup)
    .addGroup(watchGroup);
}

describe("syn execution watch", () => {
  let stdout: ReturnType<typeof vi.spyOn>;

  beforeEach(() => {
    vi.spyOn(process, "exit").mockImplementation((() => {}) as unknown as (code?: number) => never);
    stdout = vi.spyOn(process.stdout, "write").mockReturnValue(true);
    vi.spyOn(process.stderr, "write").mockReturnValue(true);
    vi.mocked(streamSSE).mockImplementation(() => oneEvent());
    vi.stubGlobal("fetch", vi.fn(async () => detail("running")));
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    vi.mocked(streamSSE).mockReset();
  });

  async function run(argv: string[]): Promise<{ streamed: unknown[][]; output: string }> {
    vi.mocked(streamSSE).mockClear();
    stdout.mockClear();
    await createCli().run(argv);
    return {
      streamed: vi.mocked(streamSSE).mock.calls,
      output: stdout.mock.calls.map((c) => String(c[0])).join(""),
    };
  }

  it("streams the same execution and prints the same output as `syn watch execution`", async () => {
    const legacy = await run(["watch", "execution", EXECUTION_ID]);
    const nounVerb = await run(["execution", "watch", EXECUTION_ID]);

    expect(legacy.streamed).toEqual([[`/sse/executions/${EXECUTION_ID}`]]);
    expect(nounVerb.streamed).toEqual(legacy.streamed);
    expect(nounVerb.output).toContain(`Watching execution ${EXECUTION_ID}`);
    expect(nounVerb.output).toBe(legacy.output);
  });

  it("is the watch-execution handler, not a copy of it", () => {
    const nounVerb = executionGroup.getCommand("watch");
    const legacy = watchGroup.getCommand("execution");
    expect(nounVerb?.handler).toBe(legacy?.handler);
    expect(nounVerb?.args).toBe(legacy?.args);
    expect(nounVerb?.options).toBe(legacy?.options);
  });

  it("is listed by `syn execution --help`", async () => {
    const { output } = await run(["execution", "--help"]);
    expect(output).toMatch(/^\s+watch\b.*Stream live events for a specific execution/m);
  });
});

function detail(status: string, error_message: string | null = null, code = 200): Response {
  const body = code === 200
    ? { workflow_execution_id: EXECUTION_ID, workflow_name: "wf", status, error_message }
    : { detail: `Execution ${EXECUTION_ID} not found` };
  return new Response(JSON.stringify(body), { status: code, headers: { "Content-Type": "application/json" } });
}

/** A connected frame, then `frames`; then, unless `end`, a stream that never ends. */
function stream(frames: SSEEvent[], end = false): () => AsyncGenerator<SSEEvent> {
  return async function* () {
    yield { type: "connected", event_type: "connected", execution_id: EXECUTION_ID };
    for (const f of frames) yield f;
    if (!end) await new Promise<never>(() => {});
  };
}

function terminal(event_type: string, execution_id = EXECUTION_ID, data: Record<string, unknown> = {}): SSEEvent {
  return { type: "terminal", event_type, execution_id, data: { execution_id, ...data } };
}

describe("syn watch execution ends with the execution (#1871)", () => {
  const handler = watchGroup.getCommand("execution")!.handler;
  let out: ReturnType<typeof vi.spyOn>;

  beforeEach(() => {
    out = vi.spyOn(process.stdout, "write").mockReturnValue(true);
    vi.spyOn(process.stderr, "write").mockReturnValue(true);
    vi.stubGlobal("fetch", vi.fn(async () => detail("running")));
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    vi.mocked(streamSSE).mockReset();
  });

  const output = (): string => out.mock.calls.map((c) => String(c[0])).join("");
  const watch = (): Promise<void> => handler({ positionals: [EXECUTION_ID], values: {} });
  const within = <T>(p: Promise<T>): Promise<T> =>
    Promise.race([p, new Promise<T>((_, reject) => setTimeout(() => reject(new Error("still watching")), 500))]);

  it("(a) an already-completed execution prints its state and returns without waiting", async () => {
    vi.mocked(streamSSE).mockImplementation(stream([]));
    vi.stubGlobal("fetch", vi.fn(async () => detail("completed")));
    await expect(within(watch())).resolves.toBeUndefined();
    expect(output()).toMatch(/Status:.*completed/);
  });

  it("subscribes before it reads the status", async () => {
    const order: string[] = [];
    vi.mocked(streamSSE).mockImplementation(async function* () {
      order.push("subscribed");
      yield { type: "connected" };
    });
    vi.stubGlobal("fetch", vi.fn(async () => { order.push("get"); return detail("completed"); }));
    await watch();
    expect(order).toEqual(["subscribed", "get"]);
  });

  it("(b) a running execution returns after rendering its terminal event", async () => {
    vi.mocked(streamSSE).mockImplementation(stream([terminal("WorkflowCompleted")]));
    await expect(within(watch())).resolves.toBeUndefined();
    expect(output()).toContain("WorkflowCompleted");
    expect(output()).toMatch(/Status:.*completed/);
  });

  it("(c) a terminal event for a different execution keeps it streaming", async () => {
    vi.mocked(streamSSE).mockImplementation(stream([terminal("WorkflowCompleted", "exec-someone-else")]));
    await expect(within(watch())).rejects.toThrow("still watching");
  });

  it("(d) a failed execution exits non-zero with its error", async () => {
    vi.mocked(streamSSE).mockImplementation(stream([]));
    vi.stubGlobal("fetch", vi.fn(async () => detail("failed", "phase implement crashed")));
    const err = await within(watch()).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(CLIError);
    expect((err as CLIError).exitCode).toBe(1);
    expect(output()).toContain("phase implement crashed");
  });

  it("(d) a failure seen on the stream exits non-zero", async () => {
    vi.mocked(streamSSE).mockImplementation(stream([terminal("WorkflowFailed", EXECUTION_ID, { error_message: "boom" })]));
    const err = await within(watch()).catch((e: unknown) => e);
    expect((err as CLIError).exitCode).toBe(1);
    expect(output()).toContain("boom");
  });

  it("an interrupt seen on the stream ends the watch, non-zero (#2409)", async () => {
    vi.mocked(streamSSE).mockImplementation(stream([terminal("WorkflowInterrupted", EXECUTION_ID)]));
    const err = await within(watch()).catch((e: unknown) => e);
    expect((err as CLIError).exitCode).toBe(1);
    expect(output()).toContain("interrupted");
  });

  it("(e) an unknown execution id is an error, not an endless wait", async () => {
    vi.mocked(streamSSE).mockImplementation(stream([]));
    vi.stubGlobal("fetch", vi.fn(async () => detail("", null, 404)));
    await expect(within(watch())).rejects.toThrow(/Failed to get execution: Execution .* not found/);
  });
});
