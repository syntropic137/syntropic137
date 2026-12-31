/**
 * Workflow CRUD commands — create, list, show, validate, delete.
 * Port of apps/syn-cli/src/syn_cli/commands/workflow/_crud.py
 */

import type { CommandDef, ParsedArgs } from "../../framework/command.js";
import { CLIError } from "../../framework/errors.js";
import { api, unwrap } from "../../client/typed.js";
import type { components } from "../../generated/api-types.js";
import { postYaml } from "../../client/yaml-upload.js";
import { printError, printSuccess, print, printDim, printWarning } from "../../output/console.js";
import { style, stripAnsi, BOLD, CYAN, DIM, GREEN, YELLOW } from "../../output/ansi.js";
import { Table } from "../../output/table.js";
import { listAllWorkflows, PAGE_SIZE, resolveWorkflow } from "./resolver.js";
import { detectFormat, resolvePackage } from "../../packages/resolver.js";
import { printSkippedFiles } from "./install.js";
import fs from "node:fs";
import path from "node:path";

type WorkflowResponse = components["schemas"]["WorkflowResponse"];
type PhaseDefinitionResponse = components["schemas"]["PhaseDefinitionResponse"];

// ---------------------------------------------------------------------------
// create
// ---------------------------------------------------------------------------

export const createCommand: CommandDef = {
  name: "create",
  description: "Create a new workflow",
  args: [{ name: "name", description: "Name of the workflow", required: true }],
  options: {
    type: { type: "string", short: "t", description: "Workflow type (research, planning, implementation, review, deployment, custom)", default: "custom" },
    repo: { type: "string", short: "r", description: "Repository URL" },
    ref: { type: "string", description: "Repository ref/branch", default: "main" },
    description: { type: "string", short: "d", description: "Workflow description" },
    repos: { type: "string", short: "R", description: "Default GitHub URLs for workspace hydration (repeatable). ADR-058.", multiple: true },
    "no-repos": { type: "boolean", description: "Mark workflow as not requiring repository access (ADR-058 #666)", default: false },
    from: { type: "string", short: "f", description: "Upload a YAML workflow definition. Every semantic field comes from the file - do not combine with --repo/--ref/--type/--description/--repos/--no-repos." },
  },
  handler: async (parsed: ParsedArgs) => {
    const name = parsed.positionals[0];
    if (!name) {
      printError("Missing required argument: name");
      throw new CLIError("Missing argument", 1);
    }

    const fromPath = parsed.values["from"] as string | undefined;

    if (fromPath) {
      await createFromYaml(name, fromPath, process.argv.slice(2));
      return;
    }

    const workflowType = (parsed.values["type"] as string | undefined) ?? "custom";
    const repoUrl = parsed.values["repo"] as string | undefined;
    const repoRef = (parsed.values["ref"] as string | undefined) ?? "main";
    const description = parsed.values["description"] as string | undefined;
    const reposValues = parsed.values["repos"];
    const templateRepos: string[] = Array.isArray(reposValues) ? reposValues as string[] : reposValues ? [reposValues as string] : [];
    const noRepos = parsed.values["no-repos"] === true;

    if (noRepos && repoUrl !== undefined) {
      print(style("Warning:", YELLOW) + " --repo is ignored when --no-repos is set");
    }

    const resolvedRepoUrl = noRepos ? "" : (repoUrl ?? "");

    const data = unwrap(
      await api.POST("/workflows", {
        body: {
          name,
          workflow_type: workflowType,
          classification: "standard",
          repository_url: resolvedRepoUrl,
          repository_ref: repoRef,
          description: description ?? null,
          ...(templateRepos.length > 0 ? { repos: templateRepos } : {}),
          requires_repos: !noRepos,
          // `syn workflow create` mints a workflow by name rather than
          // installing a versioned package, so it declares no provenance and
          // never needs the overwrite escape hatch (issue #822).
          force: false,
        },
      }),
      "Failed to create workflow",
    );

    printSuccess(`Created workflow: ${style(data.name, CYAN)}`);
    print(`  ID: ${style(data.id, DIM)}`);
    print(`  Type: ${style(data.workflow_type, DIM)}`);
    print(`  Classification: ${style(data.classification, DIM)}`);
    print(`  Repos required: ${style(data.requires_repos ? "yes" : "no", DIM)}`);
    printDim(`  Tip: Use --from ./workflow.yaml to upload a fully-defined workflow`);
  },
};

// ---------------------------------------------------------------------------
// create --from: dumb YAML upload (server owns all parsing)
// ---------------------------------------------------------------------------

// Flags that must not be combined with --from. When --from is used, every
// semantic field lives in the YAML; duplicate flag sources are ambiguous.
// Short forms (-r, -d, -R, -t) are included so both styles are caught.
const FROM_CONFLICTING_FLAGS: readonly { long: string; short?: string }[] = [
  { long: "repo", short: "r" },
  { long: "ref" },
  { long: "description", short: "d" },
  { long: "type", short: "t" },
  { long: "repos", short: "R" },
  { long: "no-repos" },
];

function userSuppliedFlag(argv: readonly string[], long: string, short?: string): boolean {
  const longFlag = `--${long}`;
  const shortFlag = short ? `-${short}` : null;
  return argv.some((a) =>
    a === longFlag ||
    a.startsWith(`${longFlag}=`) ||
    (shortFlag !== null && (a === shortFlag || a.startsWith(`${shortFlag}=`))),
  );
}

function collectConflictingFlags(argv: readonly string[]): string[] {
  const endOfFlags = argv.indexOf("--");
  const scan = endOfFlags === -1 ? argv : argv.slice(0, endOfFlags);
  const conflicts: string[] = [];
  for (const { long, short } of FROM_CONFLICTING_FLAGS) {
    if (userSuppliedFlag(scan, long, short)) {
      conflicts.push(`--${long}`);
    }
  }
  return conflicts;
}

async function createFromYaml(
  name: string,
  fromPath: string,
  argv: readonly string[],
): Promise<void> {
  const conflicts = collectConflictingFlags(argv);
  if (conflicts.length > 0) {
    printError(
      `--from cannot be combined with ${conflicts.join(", ")} - those values live in the YAML. Edit the file instead.`,
    );
    throw new CLIError("Conflicting flags", 1);
  }

  const resolved = path.resolve(fromPath);
  if (!fs.existsSync(resolved)) {
    printError(`Path not found: ${fromPath}`);
    throw new CLIError("Path not found", 1);
  }
  const stat = fs.statSync(resolved);
  if (!stat.isFile()) {
    printError(
      `--from expects a .yaml file, not a directory. ` +
        `For marketplace packages, use 'syn workflow install' instead.`,
    );
    throw new CLIError("Invalid --from path", 1);
  }

  const ext = path.extname(resolved).toLowerCase();
  if (ext !== ".yaml" && ext !== ".yml") {
    printError(`Workflow file must be .yaml or .yml: ${fromPath}`);
    throw new CLIError("Invalid file extension", 1);
  }

  const fileBytes = fs.readFileSync(resolved);
  const response = await postYaml(fileBytes, { name });

  printSuccess(`Created workflow: ${style(response.name, CYAN)}`);
  print(`  ID: ${style(response.id, DIM)}`);
  print(`  Type: ${style(response.workflow_type, DIM)}`);
  print(`  Classification: ${style(response.classification, DIM)}`);
  print(`  Repos required: ${style(response.requires_repos ? "yes" : "no", DIM)}`);
  printWarnings(response.warnings);
}

// ---------------------------------------------------------------------------
// list
// ---------------------------------------------------------------------------

type WorkflowSummaryResponse = components["schemas"]["WorkflowSummaryResponse"];

/** Parses a paging option, refusing anything outside 1..max (issue #1871). */
function pagingOption(parsed: ParsedArgs, name: string, fallback: string, max: number): number {
  const raw = (parsed.values[name] as string | undefined) ?? fallback;
  const value = Number(raw);
  if (!Number.isInteger(value) || value < 1 || value > max) {
    const range = max === Number.MAX_SAFE_INTEGER ? "a positive integer" : `an integer from 1 to ${max}`;
    throw new CLIError(`--${name} must be ${range}, got "${raw}"`, 1);
  }
  return value;
}

function renderWorkflowTable(workflows: WorkflowSummaryResponse[], shortIds: boolean): string {
  const table = new Table({ title: "Workflows" });
  table.addColumn("ID", { style: DIM });
  table.addColumn("Name", { style: CYAN });
  table.addColumn("Type", { style: GREEN });
  table.addColumn("Phases", { align: "right" });
  for (const w of workflows) {
    table.addRow(shortIds ? w.id.slice(0, 12) + "..." : w.id, w.name, w.workflow_type, String(w.phase_count));
  }
  return table.render();
}

export const listCommand: CommandDef = {
  name: "list",
  description: "List workflows, one page at a time",
  options: {
    "include-archived": { type: "boolean", description: "Include archived workflows", default: false },
    page: { type: "string", description: "Page number", default: "1" },
    "page-size": { type: "string", description: `Workflows per page (max ${PAGE_SIZE})`, default: "20" },
    all: { type: "boolean", description: "List every workflow (ignores --page and --page-size)", default: false },
    json: { type: "boolean", description: "Print the API response as JSON", default: false },
  },
  handler: async (parsed: ParsedArgs) => {
    const includeArchived = parsed.values["include-archived"] === true;
    const page = pagingOption(parsed, "page", "1", Number.MAX_SAFE_INTEGER);
    const pageSize = pagingOption(parsed, "page-size", "20", PAGE_SIZE);
    const all = parsed.values["all"] === true;

    const data = all
      ? await listAllWorkflows(includeArchived)
      : unwrap(
          await api.GET("/workflows", {
            params: { query: { include_archived: includeArchived, page, page_size: pageSize } },
          }),
          "Failed to list workflows",
        );
    if (parsed.values["json"] === true) {
      print(JSON.stringify(data, null, 2));
      return;
    }
    const { workflows, total } = data;

    if (workflows.length === 0 && page > 1 && !all) {
      printDim(`No workflows on page ${page}; there are ${total} in all.`);
      return;
    }
    if (workflows.length === 0) {
      printDim("No workflows found. Create one with:");
      print(`  ${style('syn workflow create "My Workflow"', CYAN)}`);
      return;
    }

    // Full ids are what scripts and `syn workflow show` need; shorten them
    // only for a terminal the full table would overflow.
    const full = renderWorkflowTable(workflows, false);
    const width = Math.max(...full.split("\n").map((line) => stripAnsi(line).length));
    const fits = !process.stdout.isTTY || width <= (process.stdout.columns ?? Infinity);
    print(fits ? full : renderWorkflowTable(workflows, true));

    const first = all ? 1 : (page - 1) * pageSize + 1;
    const last = first + workflows.length - 1;
    printDim(`Showing ${first}-${last} of ${total}`);
    if (last < total) {
      const archived = includeArchived ? " --include-archived" : "";
      printDim(`Next page: syn workflow list --page ${page + 1} --page-size ${pageSize}${archived}`);
    }
  },
};

// ---------------------------------------------------------------------------
// show
// ---------------------------------------------------------------------------

function renderInputDeclarations(declarations: WorkflowResponse["input_declarations"]): void {
  const items = declarations ?? [];
  if (items.length === 0) return;
  print(`\n  ${style("Inputs:", BOLD)}`);
  for (const d of items) {
    const req = d.required ? style("required", YELLOW) : style("optional", DIM);
    const desc = d.description ? ` — ${d.description}` : "";
    const def = d.default != null ? ` (default: ${d.default})` : "";
    print(`    ${style(d.name, GREEN)} [${req}]${desc}${def}`);
  }
}

/** The phase's non-default capabilities, as short display notes.
 *
 * `can_open_pr` is retired (#1477) and no longer returned; see
 * retired_phase_fields. Every phase may open a PR.
 *
 * Only non-defaults are returned. Printing every default would bury the one
 * line that matters, and `sandbox` at the default says nothing a reader needs.
 *
 * Extracted from renderWorkflowDetail rather than inlined: four conditionals
 * took that function to cognitive 23 and cyclomatic 11, over both thresholds.
 */
function phaseCapabilityNotes(phase: {
  clone_repos?: boolean;
  delivers_repo_changes?: boolean;
  platform_access?: string;
  recipe?: string | null;
  sandbox?: string;
}): string[] {
  const notes: string[] = [];
  if (phase.clone_repos === false) notes.push(style("no repo checkout", DIM));
  if (phase.delivers_repo_changes === false) notes.push(style("no repo deliverable", DIM));
  // Can start executions (ADR-072, #1744), so never buried with the defaults.
  if (phase.platform_access === "eval") notes.push(style("platform access: eval", YELLOW));
  // Gives the agent tools that run outside its workspace (ADR-082).
  if (phase.recipe) notes.push(style(`recipe: ${phase.recipe}`, YELLOW));
  if (phase.sandbox && phase.sandbox !== "full-access") {
    notes.push(style(`sandbox: ${phase.sandbox}`, YELLOW));
  }
  return notes;
}

/** What the phase tells its agent and what it lets it do (#950, `--full`).
 *
 * Labels are the API field names, so a reader can map a line straight back to
 * `GET /workflows/{id}`. Empty values print an explicit marker rather than
 * nothing: "no tools declared" and "line was omitted" must not look alike.
 */
function renderPhaseFull(phase: PhaseDefinitionResponse): void {
  const tools = phase.allowed_tools ?? [];
  print(`        ${style("allowed_tools:", DIM)} ${tools.length > 0 ? tools.join(", ") : "(none declared)"}`);
  print(`        ${style("timeout_seconds:", DIM)} ${phase.timeout_seconds}`);
  if (phase.max_cost_usd != null) print(`        ${style("max_cost_usd:", DIM)} ${phase.max_cost_usd}`);
  if (phase.argument_hint) print(`        ${style("argument_hint:", DIM)} ${phase.argument_hint}`);
  if (!phase.prompt_template) {
    print(`        ${style("prompt_template:", DIM)} (no prompt)`);
    return;
  }
  print(`        ${style("prompt_template:", DIM)}`);
  for (const line of phase.prompt_template.split("\n")) print(`          ${line}`);
}

function renderWorkflowDetail(detail: WorkflowResponse, full: boolean): void {
  print("");
  print(style("Workflow Details", BOLD));
  print(`  ${style("ID:", DIM)} ${detail.id}`);
  print(`  ${style("Name:", DIM)} ${style(detail.name, CYAN)}`);
  print(`  ${style("Type:", DIM)} ${detail.workflow_type}`);
  print(`  ${style("Classification:", DIM)} ${detail.classification}`);
  const phases = detail.phases ?? [];
  if (phases.length > 0) {
    print(`\n  ${style(`Phases (${phases.length}):`, BOLD)}`);
    for (const phase of phases) {
      // model_display is the API's rendering (e.g. "gpt-sol → gpt-6.1-sol"): verbatim.
      const model = phase.model_display ? `  ${style(phase.model_display, DIM)}` : "";
      print(`    - ${phase.name ?? "unnamed"}${model}`);

      const notes = phaseCapabilityNotes(phase);
      if (notes.length > 0) print(`        ${notes.join(style(" · ", DIM))}`);
      if (full) renderPhaseFull(phase);
    }
  } else {
    printDim("  No phases defined");
  }
  renderInputDeclarations(detail.input_declarations);
}

export const showCommand: CommandDef = {
  name: "show",
  description: "Show details of a workflow",
  args: [{ name: "workflow-id", description: "Workflow ID (partial match supported)", required: true }],
  options: {
    full: { type: "boolean", description: "Also print each phase's prompt_template, allowed_tools, timeout_seconds, max_cost_usd and argument_hint", default: false },
  },
  handler: async (parsed: ParsedArgs) => {
    const partialId = parsed.positionals[0];
    if (!partialId) {
      printError("Missing required argument: workflow-id");
      throw new CLIError("Missing argument", 1);
    }

    const wf = await resolveWorkflow(partialId);
    const data = unwrap(
      await api.GET("/workflows/{workflow_id}", {
        params: { path: { workflow_id: wf.id } },
      }),
      "Failed to get workflow",
    );
    renderWorkflowDetail(data, parsed.values["full"] === true);
  },
};

// ---------------------------------------------------------------------------
// validate
// ---------------------------------------------------------------------------

export const validateCommand: CommandDef = {
  name: "validate",
  description: "Validate a workflow YAML file or package directory",
  args: [{ name: "file", description: "YAML file or package directory", required: true }],
  handler: async (parsed: ParsedArgs) => {
    const file = parsed.positionals[0];
    if (!file) {
      printError("Missing required argument: file");
      throw new CLIError("Missing argument", 1);
    }

    const fs = await import("node:fs");
    const stat = fs.statSync(file);

    if (stat.isDirectory()) {
      await validatePackageDir(file);
      return;
    }

    const content = fs.readFileSync(file, "utf-8");
    const data = unwrap(
      await api.POST("/workflows/validate", {
        body: { content, filename: path.basename(file) },
      }),
      "Failed to validate workflow",
    );

    if (data.valid) {
      printSuccess("Valid workflow definition\n");
      print(`  ${style("Name:", DIM)} ${data.name}`);
      print(`  ${style("Type:", DIM)} ${data.workflow_type}`);
      print(`  ${style("Phases:", DIM)} ${String(data.phase_count)}`);
      printWarnings(data.warnings);
    } else {
      printError("Invalid workflow definition");
      if (data.errors) {
        for (const error of data.errors) {
          print(`  ${error}`);
        }
      }
      printWarnings(data.warnings);
      throw new CLIError("Validation failed", 1);
    }
  },
};

/** Print the server's notices. They never change the exit code. */
function printWarnings(warnings: string[] | undefined): void {
  for (const warning of warnings ?? []) {
    printWarning(warning);
  }
}

type PackageWorkflows = ReturnType<typeof resolvePackage>["workflows"];
type WorkflowValidation = {
  name: string;
  phases: number;
  valid: boolean;
  errors: string[];
  warnings: string[];
};

function resolvePackageForValidation(pkgPath: string): { fmt: string; workflows: PackageWorkflows } {
  try {
    const fmt = detectFormat(pkgPath);
    const { workflows, skipped } = resolvePackage(pkgPath);
    printSkippedFiles(skipped);
    return { fmt, workflows };
  } catch (err) {
    printError(err instanceof Error ? err.message : String(err));
    throw new CLIError("Validation failed", 1);
  }
}

// WHY the server and not a local check: resolving a package only proves it
// is laid out correctly. The schema, and which keys are retired, live on the
// server, which is the only authority `install` answers to; a copy here
// would drift from it silently. Sent exactly as `install` uploads it.
async function validateOnServer(workflows: PackageWorkflows): Promise<WorkflowValidation[]> {
  const results: WorkflowValidation[] = [];
  for (const wf of workflows) {
    const data = unwrap(
      await api.POST("/workflows/validate", {
        body: { content: JSON.stringify(wf.definition), filename: `${wf.name}.json` },
      }),
      "Failed to validate workflow",
    );
    results.push({
      name: wf.name,
      phases: wf.phases.length,
      valid: data.valid,
      errors: data.valid ? [] : (data.errors ?? []),
      warnings: data.warnings ?? [],
    });
  }
  return results;
}

async function validatePackageDir(pkgPath: string): Promise<void> {
  const { fmt, workflows } = resolvePackageForValidation(pkgPath);
  const results = await validateOnServer(workflows);
  const invalid = results.filter((r) => !r.valid).length;

  if (invalid === 0) {
    printSuccess(`Valid ${fmt} package\n`);
  } else {
    printError(`Invalid ${fmt} package: ${invalid} of ${workflows.length} workflow(s) failed`);
  }
  print(`  ${style("Directory:", DIM)} ${pkgPath}`);
  print(`  ${style("Workflows:", DIM)} ${workflows.length}`);
  const totalPhases = workflows.reduce((sum, wf) => sum + wf.phases.length, 0);
  print(`  ${style("Total phases:", DIM)} ${totalPhases}`);
  for (const r of results) {
    printDim(`    \u2022 ${r.name} (${r.phases} phases)`);
    for (const error of r.errors) {
      print(`      ${error}`);
    }
    printWarnings(r.warnings);
  }
  if (invalid > 0) {
    throw new CLIError("Validation failed", 1);
  }
}

// ---------------------------------------------------------------------------
// delete
// ---------------------------------------------------------------------------

export const deleteCommand: CommandDef = {
  name: "delete",
  description: "Archive (soft-delete) a workflow",
  args: [{ name: "workflow-id", description: "Workflow ID (partial match supported)", required: true }],
  options: {
    force: { type: "boolean", short: "f", description: "Skip confirmation prompt", default: false },
  },
  handler: async (parsed: ParsedArgs) => {
    const partialId = parsed.positionals[0];
    if (!partialId) {
      printError("Missing required argument: workflow-id");
      throw new CLIError("Missing argument", 1);
    }

    const force = parsed.values["force"] === true;
    const wf = await resolveWorkflow(partialId, { includeArchived: true });

    if (!force) {
      // In non-interactive CLI, require --force
      printError(`Use --force to confirm archiving '${wf.name}' (${wf.id})`);
      throw new CLIError("Confirmation required", 1);
    }

    unwrap(
      await api.DELETE("/workflows/{workflow_id}", {
        params: { path: { workflow_id: wf.id } },
      }),
      "Failed to archive workflow",
    );
    printSuccess(`Archived workflow: ${style(wf.name, CYAN)}`);
    print(`  ID: ${style(wf.id, DIM)}`);
  },
};
