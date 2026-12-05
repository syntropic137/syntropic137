/**
 * Exit code for a command line the CLI refuses before doing any work, such as
 * a value outside an option's `choices`. Distinct from 1 (the command ran and
 * failed) so a script can tell "I called it wrong" from "it did not work".
 */
export const EXIT_USAGE = 2;

export class CLIError extends Error {
  readonly exitCode: number;

  constructor(message: string, exitCode = 1) {
    super(message);
    this.name = "CLIError";
    this.exitCode = exitCode;
  }
}
