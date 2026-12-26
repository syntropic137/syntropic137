// Connects Pi's extension events to the hook commands in handlers.json.
// Copied into every compiled Pi bundle; it has no dependencies beyond Node.
import { spawn } from "node:child_process";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

type Handler = { event: string; command: string; timeoutMs: number; failClosed: boolean };
type Answer = { deny?: string; context?: string; continue?: string };

const here = dirname(fileURLToPath(import.meta.url));
const handlers: Handler[] = JSON.parse(readFileSync(join(here, "handlers.json"), "utf8")).handlers;

// Rejects when the command cannot answer. The caller decides what that means.
function ask(handler: Handler, payload: object): Promise<Answer> {
  return new Promise((resolve, reject) => {
    const child = spawn("/bin/sh", ["-c", handler.command], {
      stdio: ["pipe", "pipe", "inherit"],
      detached: true,
    });
    let out = "";
    const timer = setTimeout(() => {
      try {
        process.kill(-child.pid!, "SIGKILL");
      } catch {}
      reject(new Error("hook timed out"));
    }, handler.timeoutMs);
    child.on("error", (err) => {
      clearTimeout(timer);
      reject(err);
    });
    child.stdin.on("error", () => {});
    child.stdout.on("data", (chunk) => (out += chunk));
    child.on("close", (code) => {
      clearTimeout(timer);
      if (code !== 0) return reject(new Error(`hook exited ${code}`));
      try {
        resolve(out.trim() ? JSON.parse(out) : {});
      } catch (err) {
        reject(err);
      }
    });
    child.stdin.end(JSON.stringify(payload));
  });
}

async function askAll(event: string, payload: object): Promise<Answer[]> {
  const answers: Answer[] = [];
  for (const handler of handlers.filter((h) => h.event === event)) {
    try {
      answers.push(await ask(handler, payload));
    } catch (err) {
      // Pi blocks a tool call whose handler throws, which is what failClosed asks for.
      if (handler.failClosed) throw err;
      console.error(`recipe hook failed: ${err}`);
    }
  }
  return answers;
}

const texts = (answers: Answer[], key: keyof Answer) =>
  answers
    .map((a) => a[key])
    .filter(Boolean)
    .join("\n\n");

export default function (pi: any) {
  let started = false;
  let continuing = false;
  const common = (ctx: any) => ({
    session_id: String(ctx.sessionManager?.getSessionId?.() ?? process.pid),
    cwd: ctx.cwd ?? process.cwd(),
  });

  pi.on("before_agent_start", async (event: any, ctx: any) => {
    if (event.messageType !== "custom") continuing = false;
    if (started) return;
    started = true;
    const context = texts(await askAll("session-start", common(ctx)), "context");
    if (context) return { message: { customType: "recipe-hook", content: context, display: false } };
  });

  pi.on("tool_call", async (event: any, ctx: any) => {
    const reason = texts(
      await askAll("pre-tool", { ...common(ctx), tool_name: event.toolName, tool_input: event.input }),
      "deny",
    );
    if (reason) return { block: true, reason };
  });

  pi.on("tool_result", async (event: any, ctx: any) => {
    const context = texts(
      await askAll("post-tool", { ...common(ctx), tool_name: event.toolName, tool_input: event.input }),
      "context",
    );
    if (!context) return;
    // Returning content alone would drop the structured result.
    return {
      content: [...event.content, { type: "text", text: context }],
      structuredContent: event.structuredContent,
    };
  });

  pi.on("agent_before_settle", async (event: any, ctx: any) => {
    const reason = texts(
      await askAll("stop", { ...common(ctx), stop_hook_active: continuing }),
      "continue",
    );
    if (!reason) return;
    continuing = true;
    return {
      entries: [
        ...event.entries,
        { type: "custom_message", customType: "recipe-hook", content: reason, display: false },
      ],
      continue: true,
    };
  });
}
