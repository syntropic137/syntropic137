/** How a shortened id ends, so a reader can tell it is not the whole id. */
export const ID_ELLIPSIS = "...";

/**
 * An id as a command should print it: shortened to `short` characters for a
 * person at a terminal, whole when stdout is not a TTY, so a script or agent
 * piping the output gets ids it can pass back to another command (#1871).
 */
export function displayId(id: string, short = 12): string {
  if (process.stdout.isTTY !== true || id.length <= short) return id;
  return id.slice(0, short) + ID_ELLIPSIS;
}
