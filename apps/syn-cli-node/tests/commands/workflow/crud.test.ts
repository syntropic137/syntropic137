import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import {
  createCommand,
  listCommand,
  showCommand,
  deleteCommand,
  validateCommand,
} from "../../../src/commands/workflow/crud.js";
import { CLIError } from "../../../src/framework/errors.js";

describe("workflow crud commands", () => {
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

  function stdout(): string {
    return (process.stdout.write as ReturnType<typeof vi.fn>).mock.calls
      .map((c: unknown[]) => String(c[0]))
      .join("");
  }

  function stderr(): string {
    return (process.stderr.write as ReturnType<typeof vi.fn>).mock.calls
      .map((c: unknown[]) => String(c[0]))
      .join("");
  }

  describe("create", () => {
    it("creates a workflow and prints ID", async () => {
      mockFetch.mockResolvedValue(
        jsonResponse({ id: "wf-new-001", name: "My Workflow" }),
      );

      await createCommand.handler({
        positionals: ["My Workflow"],
        values: { type: "research", repo: "https://github.com/test/repo" },
      });

      const out = stdout();
      expect(out).toContain("Created workflow");
      expect(out).toContain("My Workflow");
      expect(out).toContain("wf-new-001");
    });

    it("an unknown --type prints the API's 422 message, naming the choices (#2290)", async () => {
      // The body POST /workflows returns for workflow_type "bogus", verbatim.
      mockFetch.mockResolvedValue(
        jsonResponse(
          {
            detail: [
              {
                type: "value_error",
                loc: ["body", "workflow_type"],
                msg: "Value error, workflow_type must be one of: research, planning, implementation, review, deployment, custom; got 'bogus'",
                input: "bogus",
                ctx: { error: {} },
              },
            ],
          },
          422,
        ),
      );

      const run = createCommand.handler({
        positionals: ["My Workflow"],
        values: { type: "bogus" },
      });

      await expect(run).rejects.toThrow(CLIError);
      await expect(run).rejects.toThrow(
        "Failed to create workflow: Value error, workflow_type must be one of: research, planning, implementation, review, deployment, custom; got 'bogus'",
      );
      const request = mockFetch.mock.calls[0]![0] as Request;
      expect(((await request.json()) as { workflow_type: string }).workflow_type).toBe("bogus");
    });

    it("throws CLIError when name is missing", async () => {
      await expect(
        createCommand.handler({ positionals: [], values: {} }),
      ).rejects.toThrow(CLIError);
    });
  });

  describe("create --from", () => {
    let tmpDir: string;
    let yamlPath: string;
    const originalArgv = process.argv;

    beforeEach(() => {
      tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "syn-crud-from-"));
      yamlPath = path.join(tmpDir, "workflow.yaml");
      fs.writeFileSync(
        yamlPath,
        "id: upload-test\nname: Upload Test\ntype: custom\nphases:\n  - id: p1\n    name: Phase\n    order: 1\n",
        "utf-8",
      );
    });

    afterEach(() => {
      fs.rmSync(tmpDir, { recursive: true, force: true });
      process.argv = originalArgv;
    });

    it("uploads YAML bytes via postYaml and prints created workflow", async () => {
      process.argv = ["node", "syn", "workflow", "create", "My Upload", "--from", yamlPath];
      mockFetch.mockResolvedValue(
        jsonResponse(
          { id: "upload-test", name: "Upload Test", workflow_type: "custom", status: "created" },
          201,
        ),
      );

      await createCommand.handler({
        positionals: ["My Upload"],
        values: { from: yamlPath },
      });

      expect(mockFetch).toHaveBeenCalledTimes(1);
      const call = mockFetch.mock.calls[0]!;
      const url = String(call[0]);
      const init = call[1] as RequestInit;
      expect(url).toContain("/workflows/from-yaml");
      expect(url).toContain("name=My+Upload");
      expect(init.method).toBe("POST");
      const headers = init.headers as Record<string, string>;
      expect(headers["Content-Type"]).toBe("application/yaml");
      const body = init.body;
      const bytes = body instanceof Uint8Array ? body : new Uint8Array(body as ArrayBuffer);
      expect(Buffer.from(bytes).toString("utf-8")).toContain("upload-test");

      const out = stdout();
      expect(out).toContain("Created workflow");
      expect(out).toContain("Upload Test");
    });

    it("rejects --from combined with --repo", async () => {
      process.argv = [
        "node", "syn", "workflow", "create", "X",
        "--from", yamlPath,
        "--repo", "https://github.com/foo/bar",
      ];

      await expect(
        createCommand.handler({
          positionals: ["X"],
          values: { from: yamlPath, repo: "https://github.com/foo/bar" },
        }),
      ).rejects.toThrow(CLIError);
      expect(mockFetch).not.toHaveBeenCalled();
    });

    it("rejects --from combined with --type", async () => {
      process.argv = [
        "node", "syn", "workflow", "create", "X",
        "--from", yamlPath,
        "--type", "research",
      ];

      await expect(
        createCommand.handler({
          positionals: ["X"],
          values: { from: yamlPath, type: "research" },
        }),
      ).rejects.toThrow(CLIError);
      expect(mockFetch).not.toHaveBeenCalled();
    });

    it("rejects --from combined with short flag -r", async () => {
      process.argv = [
        "node", "syn", "workflow", "create", "X",
        "--from", yamlPath,
        "-r", "https://github.com/foo/bar",
      ];

      await expect(
        createCommand.handler({
          positionals: ["X"],
          values: { from: yamlPath, repo: "https://github.com/foo/bar" },
        }),
      ).rejects.toThrow(CLIError);
      expect(mockFetch).not.toHaveBeenCalled();
    });

    it("rejects --from when file does not exist", async () => {
      const missing = path.join(tmpDir, "does-not-exist.yaml");
      process.argv = ["node", "syn", "workflow", "create", "X", "--from", missing];

      await expect(
        createCommand.handler({
          positionals: ["X"],
          values: { from: missing },
        }),
      ).rejects.toThrow(CLIError);
      expect(mockFetch).not.toHaveBeenCalled();
    });

    it("rejects --from pointing at a directory", async () => {
      process.argv = ["node", "syn", "workflow", "create", "X", "--from", tmpDir];

      await expect(
        createCommand.handler({
          positionals: ["X"],
          values: { from: tmpDir },
        }),
      ).rejects.toThrow(CLIError);
      expect(mockFetch).not.toHaveBeenCalled();
    });

    it("respects -- end-of-options: literal --repo after -- is not a conflict", async () => {
      process.argv = [
        "node", "syn", "workflow", "create", "My Upload",
        "--from", yamlPath,
        "--", "--repo=ignored-literal",
      ];
      mockFetch.mockResolvedValue(
        jsonResponse(
          {
            id: "upload-test",
            name: "Upload Test",
            workflow_type: "custom",
            classification: "standard",
            repository_url: "",
            requires_repos: false,
            status: "created",
          },
          201,
        ),
      );

      await createCommand.handler({
        positionals: ["My Upload"],
        values: { from: yamlPath },
      });
      expect(mockFetch).toHaveBeenCalledTimes(1);
    });
  });

  describe("validate", () => {
    // The server may return notices that never make the file invalid. The CLI
    // must carry the file to the server untouched and print what comes back;
    // it holds no authoring rules of its own.
    const NOTICE = "phase 'p1': an example notice from the server";
    let tmpDir: string;

    beforeEach(() => {
      tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "syn-crud-validate-"));
      fs.writeFileSync(
        path.join(tmpDir, "workflow.yaml"),
        "id: pkg-wf\nname: Pkg WF\ntype: custom\nphases:\n" +
          "  - id: p1\n    name: Phase\n    order: 1\n    prompt_template: hi\n",
        "utf-8",
      );
    });

    afterEach(() => {
      fs.rmSync(tmpDir, { recursive: true, force: true });
    });

    it("a package directory sends each resolved workflow and prints its warnings", async () => {
      mockFetch.mockResolvedValue(
        jsonResponse({ valid: true, name: "Pkg WF", phase_count: 1, errors: [], warnings: [NOTICE] }),
      );

      await validateCommand.handler({ positionals: [tmpDir], values: {} });

      expect(mockFetch).toHaveBeenCalledTimes(1);
      const request = mockFetch.mock.calls[0]![0] as Request;
      expect(request.url).toContain("/workflows/validate");
      const body = JSON.parse(await request.text()) as { content: string };
      expect(body.content).toContain("\"prompt_template\":\"hi\"");
      expect(stdout()).toContain("Valid");
      expect(stderr()).toContain(NOTICE);
    });

    it("a package directory with an invalid workflow exits 1", async () => {
      mockFetch.mockResolvedValue(
        jsonResponse({ valid: false, errors: ["phases.0.prompt: Extra inputs are not permitted"] }),
      );

      await expect(
        validateCommand.handler({ positionals: [tmpDir], values: {} }),
      ).rejects.toThrow(CLIError);
      expect(stdout()).toContain("Extra inputs are not permitted");
    });

    it("a single file prints warnings and stays exit 0", async () => {
      mockFetch.mockResolvedValue(
        jsonResponse({ valid: true, name: "Pkg WF", phase_count: 1, errors: [], warnings: [NOTICE] }),
      );

      await validateCommand.handler({
        positionals: [path.join(tmpDir, "workflow.yaml")],
        values: {},
      });

      expect(stdout()).toContain("Valid workflow definition");
      expect(stderr()).toContain(NOTICE);
    });

    describe("a retired phase key (#1502, #2100)", () => {
      // The server is the only authority on retired keys. The CLI must carry
      // `can_open_pr` to it unchanged; a client-side normalization that drops
      // the key would make the server see a clean file and say "Valid".
      const REFUSAL =
        "phase 'p1': 'can_open_pr' is retired (#1477) and no longer accepted - an example reason";

      beforeEach(() => {
        fs.writeFileSync(
          path.join(tmpDir, "workflow.yaml"),
          "id: pkg-wf\nname: Pkg WF\ntype: custom\nphases:\n" +
            "  - id: p1\n    name: Phase\n    order: 1\n    prompt_template: hi\n" +
            "    can_open_pr: true\n",
          "utf-8",
        );
        mockFetch.mockResolvedValue(jsonResponse({ valid: false, errors: [REFUSAL] }));
      });

      async function expectRefused(target: string): Promise<string> {
        const err = await validateCommand
          .handler({ positionals: [target], values: {} })
          .then(() => undefined, (e: unknown) => e);
        expect(err).toBeInstanceOf(CLIError);
        expect((err as CLIError).exitCode).not.toBe(0);
        expect(stdout()).toContain(REFUSAL);
        expect(mockFetch).toHaveBeenCalledTimes(1);
        const request = mockFetch.mock.calls[0]![0] as Request;
        expect(request.url).toContain("/workflows/validate");
        const body = JSON.parse(await request.text()) as { content: string };
        return body.content;
      }

      it("a single file reaches the server unchanged, prints the refusal and exits non-zero", async () => {
        const file = path.join(tmpDir, "workflow.yaml");
        const sent = await expectRefused(file);
        expect(sent).toBe(fs.readFileSync(file, "utf-8"));
      });

      it("a package directory keeps the key, prints the refusal and exits non-zero", async () => {
        const sent = await expectRefused(tmpDir);
        const definition = JSON.parse(sent) as { phases: Array<Record<string, unknown>> };
        expect(definition.phases[0]).toHaveProperty("can_open_pr", true);
      });
    });
  });

  describe("list", () => {
    it("renders workflows table", async () => {
      mockFetch.mockResolvedValue(
        jsonResponse({
          workflows: [
            {
              id: "wf-abc-123456789",
              name: "Deploy Pipeline",
              workflow_type: "deployment",
              phase_count: 3,
            },
          ],
        }),
      );

      await listCommand.handler({ positionals: [], values: {} });

      const out = stdout();
      expect(out).toContain("Deploy Pipeline");
      expect(out).toContain("deployment");
    });

    it("shows empty message when no workflows", async () => {
      mockFetch.mockResolvedValue(jsonResponse({ workflows: [] }));

      await listCommand.handler({ positionals: [], values: {} });

      expect(stdout()).toContain("No workflows found");
    });

    // Issue #1871: a fake API that pages the way the real one does, so a list
    // that sends no page/page_size, or stops early, shows the wrong rows.
    const originalTTY = process.stdout.isTTY;
    const originalColumns = process.stdout.columns;
    afterEach(() => {
      Object.defineProperty(process.stdout, "isTTY", { value: originalTTY, configurable: true });
      Object.defineProperty(process.stdout, "columns", { value: originalColumns, configurable: true });
    });
    function setTerminal(isTTY: boolean, columns?: number): void {
      Object.defineProperty(process.stdout, "isTTY", { value: isTTY, configurable: true });
      Object.defineProperty(process.stdout, "columns", { value: columns, configurable: true });
    }

    const workflowId = (i: number): string => `wf-${String(i).padStart(3, "0")}-0000-4000-8000-123456789abc`;
    function servePaged(count: number): void {
      const all = Array.from({ length: count }, (_, i) => ({
        id: workflowId(i + 1),
        name: `Flow ${i + 1}`,
        workflow_type: "custom",
        phase_count: 1,
      }));
      mockFetch.mockImplementation(async (input: Request | string) => {
        const url = new URL(typeof input === "string" ? input : input.url);
        const page = Number(url.searchParams.get("page") ?? "1");
        const pageSize = Number(url.searchParams.get("page_size") ?? "20");
        const start = (page - 1) * pageSize;
        return jsonResponse({ workflows: all.slice(start, start + pageSize), total: count, page, page_size: pageSize });
      });
    }
    const rows = (): string[] => stdout().split("\n").filter((line) => line.startsWith("wf-"));

    it("shows the first page of 20 and says how many there are", async () => {
      servePaged(51);
      setTerminal(false);

      await listCommand.handler({ positionals: [], values: {} });

      expect(rows()).toHaveLength(20);
      expect(stdout()).toContain("Showing 1-20 of 51");
      expect(stdout()).toContain("syn workflow list --page 2 --page-size 20");
    });

    it("sends --page and --page-size to the API", async () => {
      servePaged(51);
      setTerminal(false);

      await listCommand.handler({ positionals: [], values: { page: "3", "page-size": "25" } });

      expect(rows()).toEqual([workflowId(51)].map((id) => expect.stringContaining(id)));
      expect(stdout()).toContain("Showing 51-51 of 51");
      expect(stdout()).not.toContain("Next page");
    });

    it.each([51, 150])("--all lists all %i workflows", async (count) => {
      servePaged(count);
      setTerminal(false);

      await listCommand.handler({ positionals: [], values: { all: true } });

      expect(rows()).toHaveLength(count);
      expect(stdout()).toContain(`Showing 1-${count} of ${count}`);
    });

    it("refuses --page-size above the API's cap before calling it", async () => {
      servePaged(51);

      const run = listCommand.handler({ positionals: [], values: { "page-size": "101" } });

      await expect(run).rejects.toMatchObject({ exitCode: 1, message: '--page-size must be an integer from 1 to 100, got "101"' });
      expect(mockFetch).not.toHaveBeenCalled();
    });

    it("prints full ids when stdout is not a TTY", async () => {
      servePaged(3);
      setTerminal(false, 20);

      await listCommand.handler({ positionals: [], values: {} });

      expect(rows().map((line) => line.split(/\s+/)[0])).toEqual([workflowId(1), workflowId(2), workflowId(3)]);
    });

    it("shortens ids only for a terminal the full table would overflow", async () => {
      servePaged(1);
      setTerminal(true, 40);
      await listCommand.handler({ positionals: [], values: {} });
      expect(stdout()).toContain("wf-001-0000-...");
      expect(stdout()).not.toContain(workflowId(1));

      vi.mocked(process.stdout.write).mockClear();
      setTerminal(true, 200);
      await listCommand.handler({ positionals: [], values: {} });
      expect(stdout()).toContain(workflowId(1));
    });

    it("--json prints the API response", async () => {
      const response = {
        workflows: [{ id: workflowId(7), name: "Seven", workflow_type: "custom", phase_count: 2, runs_count: 4 }],
        total: 1,
        page: 1,
        page_size: 20,
      };
      mockFetch.mockResolvedValue(jsonResponse(response));

      await listCommand.handler({ positionals: [], values: { json: true } });

      expect(JSON.parse(stdout())).toEqual(response);
    });

    it("--all --json prints every workflow and the total", async () => {
      servePaged(150);

      await listCommand.handler({ positionals: [], values: { all: true, json: true } });

      const out = JSON.parse(stdout()) as { workflows: { id: string }[]; total: number };
      expect(out.total).toBe(150);
      expect(out.workflows.map((w) => w.id)).toEqual(Array.from({ length: 150 }, (_, i) => workflowId(i + 1)));
    });
  });

  describe("show", () => {
    it("renders workflow detail", async () => {
      // First call resolves the workflow (list endpoint)
      // Second call fetches the detail
      mockFetch
        // resolveWorkflow probes GET /workflows/{id} first (issue #880);
        // a prefix or absent id misses, then it falls back to the list.
        .mockResolvedValueOnce(jsonResponse({ detail: "Not found" }, 404))
        .mockResolvedValueOnce(
          jsonResponse({
            workflows: [
              {
                id: "wf-abc-123456789",
                name: "Test Workflow",
                workflow_type: "custom",
                phase_count: 2,
              },
            ],
          }),
        )
        .mockResolvedValueOnce(
          jsonResponse({
            id: "wf-abc-123456789",
            name: "Test Workflow",
            workflow_type: "custom",
            classification: "single-phase",
            phases: [
              { name: "build", model: "gpt-sol", model_display: "gpt-sol → gpt-6.1-sol" },
              { name: "test" },
            ],
            input_declarations: [
              { name: "pr_number", required: true, description: "Pull request number" },
              { name: "branch", required: false, description: "Target branch", default: "main" },
            ],
          }),
        );

      await showCommand.handler({
        positionals: ["wf-abc"],
        values: {},
      });

      const out = stdout();
      expect(out).toContain("Test Workflow");
      expect(out).toContain("Workflow Details");
      expect(out).toContain("build");
      expect(out).toContain("test");
      // A definition surface shows what its alias resolves to.
      expect(out).toContain("gpt-sol → gpt-6.1-sol");
      // Regression: show must display required inputs so users know what --input flags to pass
      expect(out).toContain("pr_number");
      expect(out).toContain("required");
      expect(out).toContain("branch");
    });

    // Fixtures shaped from the generated PhaseDefinitionResponse (#950).
    const promptedPhase = {
      phase_id: "implement",
      name: "implement",
      order: 1,
      agent_type: "claude",
      prompt_template: "Fix issue {{issue}}.\n\nRun the gates before pushing.",
      timeout_seconds: 1800,
      max_cost_usd: 4.25,
      allowed_tools: ["Read", "Bash(git:*)"],
      argument_hint: "<issue-number>",
      allow_delegation: false,
      require_delegation: false,
      clone_repos: true,
      delivers_repo_changes: true,
    };
    const barePhase = {
      phase_id: "notify",
      name: "notify",
      order: 2,
      agent_type: "claude",
      prompt_template: null,
      timeout_seconds: 300,
      max_cost_usd: null,
      allowed_tools: [],
      argument_hint: null,
      allow_delegation: false,
      require_delegation: false,
      clone_repos: true,
      delivers_repo_changes: true,
    };

    async function showWith(phases: unknown[], values: Record<string, unknown>): Promise<string> {
      mockFetch
        .mockResolvedValueOnce(jsonResponse({ detail: "Not found" }, 404))
        .mockResolvedValueOnce(
          jsonResponse({
            workflows: [{ id: "wf-full-123456789", name: "Full", workflow_type: "custom", phase_count: phases.length }],
          }),
        )
        .mockResolvedValueOnce(
          jsonResponse({
            id: "wf-full-123456789",
            name: "Full",
            workflow_type: "custom",
            classification: "multi-phase",
            phases,
            input_declarations: [],
          }),
        );
      await showCommand.handler({ positionals: ["wf-full"], values });
      return stdout();
    }

    it("--full prints the prompt verbatim, allowed_tools, timeout, cost and hint", async () => {
      const out = await showWith([promptedPhase], { full: true });
      expect(out).toContain("          Fix issue {{issue}}.\n          \n          Run the gates before pushing.\n");
      expect(out).toContain("Read, Bash(git:*)");
      expect(out).toContain("timeout_seconds:");
      expect(out).toContain("1800");
      expect(out).toContain("max_cost_usd:");
      expect(out).toContain("4.25");
      expect(out).toContain("<issue-number>");
    });

    it("without --full, default output carries none of the full fields", async () => {
      const out = await showWith([promptedPhase], {});
      expect(out).toContain("implement");
      for (const absent of ["Fix issue", "Run the gates", "allowed_tools", "Bash(git:*)", "timeout_seconds", "1800", "max_cost_usd", "4.25", "<issue-number>", "prompt_template"]) {
        expect(out).not.toContain(absent);
      }
    });

    it("--full marks a null prompt and empty allowed_tools explicitly", async () => {
      const out = await showWith([barePhase], { full: true });
      expect(out).toContain("(no prompt)");
      expect(out).toContain("(none declared)");
      expect(out).toContain("300");
      expect(out).not.toContain("max_cost_usd");
      expect(out).not.toContain("argument_hint");
    });

    it("throws CLIError when workflow-id is missing", async () => {
      await expect(
        showCommand.handler({ positionals: [], values: {} }),
      ).rejects.toThrow(CLIError);
    });
  });

  describe("delete", () => {
    it("archives workflow with --force", async () => {
      // First call resolves the workflow, second call deletes
      mockFetch
        // resolveWorkflow probes GET /workflows/{id} first (issue #880);
        // a prefix or absent id misses, then it falls back to the list.
        .mockResolvedValueOnce(jsonResponse({ detail: "Not found" }, 404))
        .mockResolvedValueOnce(
          jsonResponse({
            workflows: [
              {
                id: "wf-del-123456789",
                name: "Old Workflow",
                workflow_type: "custom",
                phase_count: 1,
              },
            ],
          }),
        )
        .mockResolvedValueOnce(jsonResponse({}));

      await deleteCommand.handler({
        positionals: ["wf-del"],
        values: { force: true },
      });

      const out = stdout();
      expect(out).toContain("Archived workflow");
      expect(out).toContain("Old Workflow");
    });

    it("throws CLIError without --force", async () => {
      // resolveWorkflow probes GET /workflows/{id} first (issue #880); the
      // prefix misses, then it falls back to the list.
      mockFetch.mockResolvedValueOnce(jsonResponse({ detail: "Not found" }, 404));
      mockFetch.mockResolvedValueOnce(
        jsonResponse({
          workflows: [
            {
              id: "wf-del-123456789",
              name: "Old Workflow",
              workflow_type: "custom",
              phase_count: 1,
            },
          ],
        }),
      );

      await expect(
        deleteCommand.handler({
          positionals: ["wf-del"],
          values: { force: false },
        }),
      ).rejects.toThrow(CLIError);
    });

    it("throws CLIError when workflow-id is missing", async () => {
      await expect(
        deleteCommand.handler({ positionals: [], values: {} }),
      ).rejects.toThrow(CLIError);
    });
  });
});
