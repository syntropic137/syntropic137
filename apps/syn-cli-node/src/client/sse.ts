import { SSE_CONNECT_TIMEOUT_MS, getApiUrl, getAuthHeaders, getCredentials } from "../config.js";
import { CLIError } from "../framework/errors.js";
import { API_PREFIX } from "./constants.js";
import { describeUnauthorized } from "./unauthorized.js";
/**
 * Valid SSE endpoint paths must start with /sse/.
 * This catches wrong prefixes (e.g. /watch/activity) at compile time
 * while still allowing parameterised paths like /sse/executions/${id}.
 */
export type SSEPath = `/sse/${string}`;

export interface SSEEvent {
  type: string;
  data?: Record<string, unknown>;
  timestamp?: string;
  event_type?: string;
  /** The channel the frame was broadcast on; null on the activity feed. */
  execution_id?: string | null;
}

export function parseSseLine(line: string): SSEEvent | null {
  if (!line.startsWith("data: ")) return null;
  const raw = line.slice(6).trim();
  if (!raw) return null;
  try {
    return JSON.parse(raw) as SSEEvent;
  } catch {
    return null;
  }
}

async function fetchStream(path: string): Promise<ReadableStream<Uint8Array>> {
  const base = new URL(getApiUrl());
  const basePath = base.pathname.replace(/\/+$/, "");
  const prefix = basePath.endsWith(API_PREFIX) ? "" : API_PREFIX;
  const reqPath = path.startsWith("/") ? path : `/${path}`;
  const url = new URL(`${basePath}${prefix}${reqPath}`, base);

  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), SSE_CONNECT_TIMEOUT_MS);

  const credentials = getCredentials();
  const response = await fetch(url.toString(), {
    method: "GET",
    headers: getAuthHeaders(credentials),
    signal: controller.signal,
  });

  clearTimeout(timer);

  if (response.status === 401) {
    throw new CLIError(describeUnauthorized(base.origin + basePath, credentials));
  }

  if (!response.body) {
    throw new Error("Response body is null");
  }

  return response.body;
}

export async function* streamSSE(path: SSEPath): AsyncGenerator<SSEEvent, void, void> {
  const body = await fetchStream(path);
  const reader = body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";

  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;

      buffer += value;
      const lines = buffer.split("\n");
      buffer = lines.pop() ?? "";

      for (const line of lines) {
        const trimmed = line.trim();
        if (!trimmed) continue;
        const event = parseSseLine(trimmed);
        if (event) yield event;
      }
    }

    if (buffer.trim()) {
      const event = parseSseLine(buffer.trim());
      if (event) yield event;
    }
  } finally {
    // A consumer that stops early must close the connection, or the open
    // socket keeps the process alive. A stream that already errored rejects
    // here; that error is the one already propagating, so it is not rethrown.
    await reader.cancel().catch(() => undefined);
    reader.releaseLock();
  }
}
