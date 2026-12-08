import { describe, expect, it } from "vitest";
import { modelKind } from "./models";

describe("modelKind", () => {
  it("finds x-model on a field or one of its alternatives", () => {
    expect(modelKind({ type: "string", "x-model": "chat" })).toBe("chat");
    expect(modelKind({ anyOf: [{ type: "string", "x-model": "embedding" }, { type: "null" }] })).toBe("embedding");
    expect(modelKind({ type: "string" })).toBeNull();
  });
});
