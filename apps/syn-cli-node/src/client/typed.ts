/**
 * Type-safe API client powered by openapi-fetch.
 *
 * Usage:
 *   import { api } from "../client/typed.js";
 *   const { data, error } = await api.GET("/triggers", { params: { query: { status: "active" } } });
 *   // data is fully typed from the OpenAPI spec — no Record<string, unknown>
 *
 * Migrate commands incrementally: replace apiGet/apiGetPaginated calls with api.GET/api.POST.
 */

import createClient, { type Client } from "openapi-fetch";
import type { paths } from "../generated/api-types.js";
import { CLIError } from "../framework/errors.js";
import { getApiUrl, getAuthHeaders, getCredentials } from "../config.js";
import { API_PREFIX } from "./constants.js";
import { explainUnauthorized } from "./unauthorized.js";

/**
 * A typed API client that knows, and can be asked, which deployment it sends to.
 */
export interface TypedClient extends Client<paths> {
  /**
   * The deployment this client talks to: its resolved base URL, without the
   * `/api/v1` prefix.
   *
   * WHY it hangs off the client rather than being resolved again at the point
   * of use: a command that reports where it started work has to report where
   * the request actually went. The requests below are built from this exact
   * string, so the two cannot disagree — whereas re-reading the environment
   * later can, and a report that can disagree with the request is the bug
   * (issue #1264).
   */
  readonly deployment: string;
}

export function createTypedClient(): TypedClient {
  const deployment = getApiUrl().replace(/\/+$/, "");
  const credentials = getCredentials();
  const client = createClient<paths>({
    baseUrl: `${deployment}${API_PREFIX}`,
    headers: getAuthHeaders(credentials),
    // Resolve fetch at call time, not at client creation time.
    // This allows tests to stub globalThis.fetch after module import.
    fetch: (...args) => globalThis.fetch(...args),
  });
  // Installed here, not by the CLI entry point, so no client can answer a 401
  // with the server's raw page: every command's error goes through it.
  client.use(explainUnauthorized(deployment, credentials));
  return Object.assign(client, { deployment });
}

/** Singleton typed client — use this in command handlers. */
export const api: TypedClient = createTypedClient();

/** Extract data from a typed API response, throwing CLIError on failure.
 *
 *  Handles 204 No Content (data=undefined, error=undefined) gracefully.
 *
 *  WHY `response.ok` is checked and not just `error`: openapi-fetch represents
 *  an EMPTY error body as `{error: undefined}`, so a 500 with no body used to
 *  slip through here and be returned as data. Callers then printed success and
 *  crashed later reading a field off undefined, reporting an unrelated
 *  TypeError instead of the actual server failure.
 */
export function unwrap<T>(
  result: { data?: T; error?: unknown; response?: Response },
  context: string,
): T {
  if (result.response && !result.response.ok && !result.error) {
    throw new CLIError(
      `${context}: request failed with ${result.response.status} ${result.response.statusText}`.trim(),
    );
  }
  if (result.error) {
    throw new CLIError(`${context}: ${errorDetail(result.error)}`);
  }
  return result.data as T;
}

/** The server's own words for an error body: FastAPI's `detail` when there is
 * one, else the body as a string. A request-model 422 carries `detail` as a
 * list of validation errors; each one's `msg` is the server's sentence, where
 * `String()` of the list printed `[object Object]` (#2290). */
export function errorDetail(error: unknown): string {
  if (typeof error !== "object" || error === null || !("detail" in error)) {
    return String(error);
  }
  const detail = (error as { detail: unknown }).detail;
  if (!Array.isArray(detail)) {
    return String(detail);
  }
  return detail.map(validationMessage).join("; ");
}

function validationMessage(item: unknown): string {
  return typeof item === "object" && item !== null && "msg" in item
    ? String((item as { msg: unknown }).msg)
    : String(item);
}
