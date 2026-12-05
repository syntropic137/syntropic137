import { afterEach, describe, expect, it } from "vitest";
import { displayId, ID_ELLIPSIS } from "../../src/output/ids.js";

const originalTTY = process.stdout.isTTY;

function setTTY(value: boolean | undefined): void {
  Object.defineProperty(process.stdout, "isTTY", { value, configurable: true });
}

const ID = "0a129131-8d27-4b6e-9f3c-5d1e2a7b8c90";

describe("displayId", () => {
  afterEach(() => setTTY(originalTTY));

  it("shortens an id for a terminal, marking the cut", () => {
    setTTY(true);
    expect(displayId(ID)).toBe("0a129131-8d2" + ID_ELLIPSIS);
    expect(displayId(ID, 8)).toBe("0a129131" + ID_ELLIPSIS);
  });

  it("prints the whole id when stdout is not a TTY", () => {
    setTTY(false);
    expect(displayId(ID)).toBe(ID);
    setTTY(undefined);
    expect(displayId(ID, 8)).toBe(ID);
  });

  it("never marks an id that is already short enough as cut", () => {
    setTTY(true);
    expect(displayId("trig-1")).toBe("trig-1");
    expect(displayId("")).toBe("");
  });
});
