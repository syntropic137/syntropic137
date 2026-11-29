import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { healthCommand } from "../../src/commands/health.js";
import { CLIError } from "../../src/framework/errors.js";

describe("health command", () => {
  const mockFetch = vi.fn();

  beforeEach(() => {
    vi.stubGlobal("fetch", mockFetch);
    vi.spyOn(process.stdout, "write").mockReturnValue(true);
    vi.spyOn(process.stderr, "write").mockReturnValue(true);
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.resetAllMocks();
    vi.unstubAllGlobals();
  });

  function jsonResponse(data: unknown, status = 200): Response {
    return new Response(JSON.stringify(data), {
      status,
      headers: { "Content-Type": "application/json" },
    });
  }

  /** The build block /health now always carries (#1380). Spelled out in a
   * helper rather than in each fixture so no test can accidentally assert
   * against a payload the API cannot produce - the mistake the
   * `degraded_reasons` comment below records. */
  const BUILD = { version: "0.29.0", image_tag: null, commit: null };

  const emptyArgs = { positionals: [] as string[], values: {} };

  it("prints healthy status", async () => {
    mockFetch.mockResolvedValue(
      jsonResponse({ build: BUILD, status: "healthy", mode: "full" }),
    );

    await healthCommand.handler(emptyArgs);

    const output = (process.stdout.write as ReturnType<typeof vi.fn>).mock.calls
      .map((c: unknown[]) => String(c[0]))
      .join("");
    expect(output).toContain("Healthy");
    expect(output).toContain("all systems operational");
  });

  // `degraded_reasons` is a JSON ARRAY of DegradedReason values. The previous
  // version of this test sent a string, a shape the API cannot produce, and so
  // certified a branch that never ran against a real response: every reason the
  // API sent was dropped and `syn health` said "Degraded" without saying why.
  it("prints degraded status with reasons", async () => {
    mockFetch.mockResolvedValue(
      jsonResponse({
        build: BUILD,
        status: "healthy",
        mode: "degraded",
        degraded_reasons: ["subscription_coordinator", "projection_catchup"],
      }),
    );

    await healthCommand.handler(emptyArgs);

    const output = (process.stdout.write as ReturnType<typeof vi.fn>).mock.calls
      .map((c: unknown[]) => String(c[0]))
      .join("");
    expect(output).toContain("Degraded — status: healthy, mode: degraded");
    expect(output).toContain("subscription_coordinator");
    expect(output).toContain("projection_catchup");
  });

  // #1172: the operator's question during a replay is "which projection is
  // holding this up", and `syn health` is where they ask it.
  it("names the lagging projection while the read models rebuild", async () => {
    mockFetch.mockResolvedValue(
      jsonResponse({
        build: BUILD,
        status: "healthy",
        mode: "degraded",
        degraded_reasons: ["projection_catchup"],
        subscription: {
          status: "catching_up",
          running: true,
          is_catching_up: true,
          lag: 4584,
          lag_unit: "events",
          head_position: 8726,
          lagging_projections: [
            { projection: "session_summaries", position: 4142, lag: 4584 },
            { projection: "workflow_executions", position: 8722, lag: 4 },
          ],
        },
      }),
    );

    await healthCommand.handler(emptyArgs);

    const output = (process.stdout.write as ReturnType<typeof vi.fn>).mock.calls
      .map((c: unknown[]) => String(c[0]))
      .join("");
    expect(output).toContain("Subscription: catching_up");
    expect(output).toContain("session_summaries");
    expect(output).toContain("4584 events behind");
    expect(output).toContain("404");
  });

  it("says nothing about rebuilding when the read models are current", async () => {
    mockFetch.mockResolvedValue(
      jsonResponse({
        build: BUILD,
        status: "healthy",
        mode: "full",
        subscription: {
          status: "healthy",
          running: true,
          is_catching_up: false,
          lag: 0,
          lag_unit: "events",
          head_position: 8726,
          lagging_projections: [],
        },
      }),
    );

    await healthCommand.handler(emptyArgs);

    const output = (process.stdout.write as ReturnType<typeof vi.fn>).mock.calls
      .map((c: unknown[]) => String(c[0]))
      .join("");
    expect(output).toContain("Subscription: healthy");
    expect(output).not.toContain("Rebuilding read models");
  });

  // #1172: a stalled projection needs the opposite response from a rebuild —
  // intervene rather than wait — so `syn health` has to say which it is. This
  // state used to arrive as "Healthy — all systems operational".
  it("names the stalled projection and says waiting will not help", async () => {
    mockFetch.mockResolvedValue(
      jsonResponse({
        build: BUILD,
        status: "healthy",
        mode: "degraded",
        degraded_reasons: ["projection_stalled"],
        subscription: {
          status: "stalled",
          running: true,
          is_catching_up: false,
          is_stalled: true,
          lag: 4584,
          lag_unit: "events",
          head_position: 8726,
          lagging_projections: [
            {
              projection: "session_summaries",
              position: 4142,
              lag: 4584,
              checkpoint_age_seconds: 900,
              stalled: true,
            },
          ],
        },
      }),
    );

    await healthCommand.handler(emptyArgs);

    const output = (process.stdout.write as ReturnType<typeof vi.fn>).mock.calls
      .map((c: unknown[]) => String(c[0]))
      .join("");
    expect(output).toContain("Subscription: stalled");
    expect(output).toContain("Stalled read models: session_summaries");
    expect(output).toContain("900s");
    expect(output).toContain("NOT clear on its own");
    // Not a rebuild: telling the operator to wait here would be wrong.
    expect(output).not.toContain("Rebuilding read models");
  });

  // #1545: every checkpoint at the head, so the lag fields say nothing is
  // wrong, yet a read model skipped a start and the execution 404s.
  it("names the execution a read model skipped although nothing is behind", async () => {
    mockFetch.mockResolvedValue(
      jsonResponse({
        build: BUILD,
        status: "healthy",
        mode: "degraded",
        degraded_reasons: ["projection_dropped_event"],
        subscription: {
          status: "dropped_events",
          running: true,
          is_catching_up: false,
          is_stalled: false,
          lag: 0,
          lag_unit: "events",
          head_position: 41000,
          lagging_projections: [],
          unapplied_starts: [
            {
              projection: "workflow_executions",
              execution_id: "exec-db527ea0d361",
              global_nonce: 39502,
            },
          ],
        },
      }),
    );

    await healthCommand.handler(emptyArgs);

    const output = (process.stdout.write as ReturnType<typeof vi.fn>).mock.calls
      .map((c: unknown[]) => String(c[0]))
      .join("");
    expect(output).toContain("exec-db527ea0d361 in workflow_executions");
    expect(output).toContain("repair-dropped-execution-start.md");
    expect(output).not.toContain("Rebuilding read models");
  });

  // The two flags are independent, and a rebuild that wedges sets both. The
  // operator needs both facts: it is replaying AND it has stopped.
  it("reports a wedged rebuild as both rebuilding and stalled", async () => {
    mockFetch.mockResolvedValue(
      jsonResponse({
        build: BUILD,
        status: "healthy",
        mode: "degraded",
        degraded_reasons: ["projection_catchup", "projection_stalled"],
        subscription: {
          status: "stalled",
          running: true,
          is_catching_up: true,
          is_stalled: true,
          lag: 4584,
          lag_unit: "events",
          head_position: 8726,
          lagging_projections: [
            {
              projection: "session_summaries",
              position: 4142,
              lag: 4584,
              checkpoint_age_seconds: 600,
              stalled: true,
            },
            {
              projection: "workflow_executions",
              position: 8722,
              lag: 4,
              checkpoint_age_seconds: 1,
              stalled: false,
            },
          ],
        },
      }),
    );

    await healthCommand.handler(emptyArgs);

    const output = (process.stdout.write as ReturnType<typeof vi.fn>).mock.calls
      .map((c: unknown[]) => String(c[0]))
      .join("");
    expect(output).toContain("Rebuilding read models: session_summaries");
    expect(output).toContain("Stalled read models: session_summaries");
    // Only the stuck one is named as stalled; the moving peer is not.
    expect(output).not.toContain("Stalled read models: session_summaries, workflow_executions");
  });

  it("throws CLIError on unhealthy status", async () => {
    mockFetch.mockResolvedValue(
      jsonResponse({ build: BUILD, status: "unhealthy", mode: "full" }),
    );

    await expect(healthCommand.handler(emptyArgs)).rejects.toThrow(CLIError);
  });

  it("says a starting API is starting, not unhealthy (#1575)", async () => {
    mockFetch.mockResolvedValue(
      jsonResponse({ build: BUILD, status: "starting", mode: "degraded" }),
    );

    await expect(healthCommand.handler(emptyArgs)).rejects.toThrow("API is still starting");
  });

  // `syn health` is the interface an operator or an agent uses to answer "is
  // the new build live yet?". Until #1380 it could not: /health carried no
  // version and openapi.json claimed 0.5.1 against a 0.29.1b3 deployment.
  it("names the running build", async () => {
    mockFetch.mockResolvedValue(
      jsonResponse({
        build: { version: "0.29.1b3", image_tag: null, commit: null },
        status: "healthy",
        mode: "full",
      }),
    );

    await healthCommand.handler(emptyArgs);

    const output = (process.stdout.write as ReturnType<typeof vi.fn>).mock.calls
      .map((c: unknown[]) => String(c[0]))
      .join("");
    // The exact beta from the deploy in the issue: a value no default produces.
    expect(output).toContain("syn-api 0.29.1b3");
  });

  it("names the image tag and commit when the build stamped them", async () => {
    mockFetch.mockResolvedValue(
      jsonResponse({
        build: {
          version: "0.29.1b3",
          image_tag: "v0.29.1-beta.3",
          commit: "9f3c1ab",
        },
        status: "healthy",
        mode: "full",
      }),
    );

    await healthCommand.handler(emptyArgs);

    const output = (process.stdout.write as ReturnType<typeof vi.fn>).mock.calls
      .map((c: unknown[]) => String(c[0]))
      .join("");
    expect(output).toContain("syn-api 0.29.1b3 (v0.29.1-beta.3, 9f3c1ab)");
  });

  // The build is the answer a DEGRADED deployment is most often asked for -
  // "is this the bad build?" - so it must not be gated behind a healthy verdict.
  it("names the running build even when the deployment is unhealthy", async () => {
    mockFetch.mockResolvedValue(
      jsonResponse({
        build: { version: "0.29.1b3", image_tag: null, commit: null },
        status: "unhealthy",
        mode: "degraded",
      }),
    );

    await expect(healthCommand.handler(emptyArgs)).rejects.toThrow(CLIError);

    const output = (process.stdout.write as ReturnType<typeof vi.fn>).mock.calls
      .map((c: unknown[]) => String(c[0]))
      .join("");
    expect(output).toContain("syn-api 0.29.1b3");
  });

  // ROLLING UPGRADE. The CLI is published to npm and the server is deployed
  // separately, so a new CLI meets an old server as a matter of course. This is
  // the LITERAL payload a pre-#1380 server returns — no `build` key at all —
  // and reading `data.build.image_tag` on it threw a TypeError before a single
  // line was printed, so `syn health` answered "is the deploy up?" with a stack
  // trace. `openapi-fetch` does no runtime validation, so the schema making
  // `build` required buys nothing here; only this does.
  it("still reports health against a server too old to send a build block", async () => {
    mockFetch.mockResolvedValue(jsonResponse({ status: "healthy", mode: "full" }));

    await healthCommand.handler(emptyArgs);

    const output = (process.stdout.write as ReturnType<typeof vi.fn>).mock.calls
      .map((c: unknown[]) => String(c[0]))
      .join("");
    // The verdict still arrives: an unreportable build must not cost the answer
    // the command exists to give.
    expect(output).toContain("Healthy");
    expect(output).toContain("all systems operational");
    // And the gap is named, rather than silently skipped — a reader chasing a
    // rollout has to know WHY no version appeared.
    expect(output).toContain("build identity not reported");
    // Never invented, and never the "unknown" sentinel dressed as a release.
    expect(output).not.toContain("syn-api undefined");
    expect(output).not.toContain("syn-api unknown");
  });

  // The absent block and an unreadable one are different facts and must not
  // collapse into one message: this server DOES report its build identity and
  // is telling you it could not read its own metadata.
  it("distinguishes a server that cannot read its release from one that cannot report it", async () => {
    mockFetch.mockResolvedValue(
      jsonResponse({
        build: { version: null, image_tag: null, commit: null, version_status: "unavailable" },
        status: "healthy",
        mode: "full",
      }),
    );

    await healthCommand.handler(emptyArgs);

    const output = (process.stdout.write as ReturnType<typeof vi.fn>).mock.calls
      .map((c: unknown[]) => String(c[0]))
      .join("");
    expect(output).toContain("package metadata unavailable");
    expect(output).not.toContain("build identity not reported");
  });

  it("prints subscription info when present", async () => {
    mockFetch.mockResolvedValue(
      jsonResponse({
        build: BUILD,
        status: "healthy",
        mode: "full",
        subscription: { status: "healthy", running: true },
      }),
    );

    await healthCommand.handler(emptyArgs);

    const output = (process.stdout.write as ReturnType<typeof vi.fn>).mock.calls
      .map((c: unknown[]) => String(c[0]))
      .join("");
    expect(output).toContain("Event store: connected");
    expect(output).toContain("Subscription: healthy");
  });

  it("throws on connection failure", async () => {
    mockFetch.mockRejectedValue(new TypeError("fetch failed"));
    await expect(healthCommand.handler(emptyArgs)).rejects.toThrow();
  });

  // #1871: the payload an expired Codex credential produces. The API keeps
  // mode "full" and says so only in `warnings`.
  const CODEX_WARNING = "Codex credential expired 2026-11-20; run `codex login` on the host";
  const WARNED = {
    build: BUILD,
    status: "healthy",
    mode: "full",
    codex_auth: { state: "expired", expires_at: "2026-11-20T00:00:00Z", detail: CODEX_WARNING },
    warnings: [CODEX_WARNING],
  };

  function stdout(): string {
    return (process.stdout.write as ReturnType<typeof vi.fn>).mock.calls
      .map((c: unknown[]) => String(c[0]))
      .join("");
  }

  it("prints exactly the /health body with --json (#1871)", async () => {
    mockFetch.mockResolvedValue(jsonResponse(WARNED));

    await healthCommand.handler({ positionals: [], values: { json: true } });

    expect(JSON.parse(stdout())).toEqual(WARNED);
  });

  it("still exits non-zero with --json when the API is unhealthy", async () => {
    mockFetch.mockResolvedValue(jsonResponse({ build: BUILD, status: "unhealthy", mode: "full" }));

    await expect(
      healthCommand.handler({ positionals: [], values: { json: true } }),
    ).rejects.toThrow(CLIError);
    expect(JSON.parse(stdout())).toMatchObject({ status: "unhealthy" });
  });

  it("does not say Healthy over a Codex credential warning (#1871)", async () => {
    mockFetch.mockResolvedValue(jsonResponse(WARNED));

    await healthCommand.handler(emptyArgs);

    const output = stdout();
    expect(output).not.toContain("Healthy");
    expect(output).toContain("status: healthy, mode: full");
    expect(output).toContain(`  • ${CODEX_WARNING}`);
  });

  it("lists warnings beside the reasons when degraded", async () => {
    mockFetch.mockResolvedValue(
      jsonResponse({ ...WARNED, mode: "degraded", degraded_reasons: ["projection_catchup"] }),
    );

    await healthCommand.handler(emptyArgs);

    const output = stdout();
    expect(output).toContain("Degraded — status: healthy, mode: degraded");
    expect(output).toContain("  • projection_catchup");
    expect(output).toContain(`  • ${CODEX_WARNING}`);
  });

  it("prints the same two lines as before for a clean healthy payload", async () => {
    mockFetch.mockResolvedValue(
      jsonResponse({ build: BUILD, status: "healthy", mode: "full", warnings: null }),
    );

    await healthCommand.handler(emptyArgs);

    expect(stdout()).toBe("syn-api 0.29.0\nHealthy — all systems operational\n");
  });
});
