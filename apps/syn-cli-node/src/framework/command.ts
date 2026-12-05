export interface ArgDef {
  name: string;
  description: string;
  required?: boolean;
}

export interface OptionDef {
  type: "string" | "boolean";
  short?: string;
  description: string;
  multiple?: boolean;
  default?: string | boolean;
  /**
   * The only values a string option accepts. Any other value is refused with
   * exit code `EXIT_USAGE` before the handler runs, and `--help` and the
   * generated docs list them, so the description should not repeat them.
   */
  choices?: readonly string[];
}

export interface ParsedArgs {
  positionals: readonly string[];
  values: Record<string, string | boolean | readonly string[] | undefined>;
}

export interface CommandDef {
  name: string;
  description: string;
  args?: readonly ArgDef[];
  options?: Record<string, OptionDef>;
  /** Example invocations shown under `--help` and in the generated CLI docs. */
  examples?: readonly string[];
  /**
   * What the option tables cannot say: how the command behaves. Shown after
   * the options under `--help` and in the generated CLI docs, which are
   * overwritten from this metadata, so prose for a command goes here. Markdown.
   */
  notes?: string;
  /**
   * Skip the CLI's preflight (the server-version check, #1473). Set it only on
   * commands that never contact the API. Leaving it unset is the safe mistake:
   * a local command pays one silent request, whereas an API command wrongly
   * marked loses the warning that explains its errors.
   */
  skipPreflight?: boolean;
  handler: (parsed: ParsedArgs) => void | Promise<void>;
}

export class CommandGroup {
  readonly name: string;
  readonly description: string;
  private readonly _commands = new Map<string, CommandDef>();

  constructor(name: string, description: string) {
    this.name = name;
    this.description = description;
  }

  get commands(): ReadonlyMap<string, CommandDef> {
    return this._commands;
  }

  command(def: CommandDef): this {
    this._commands.set(def.name, def);
    return this;
  }

  getCommand(name: string): CommandDef | undefined {
    return this._commands.get(name);
  }
}
