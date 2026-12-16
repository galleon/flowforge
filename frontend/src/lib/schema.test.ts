import { describe, expect, it } from "vitest";
import { parseBlock } from "../api";
import { findArtifacts, findValues, isValueRef, compatible, nodeOutputSchema, defaultValue, exampleValue, referencedNodes, renameRefs, schemaPaths, typeLabel, uniqueId } from "./schema";

const out = {
  type: "object",
  properties: {
    words: { type: "integer" },
    "odd-key": { type: "string" },
    top_words: { type: "array", items: { type: "object", properties: { word: { type: "string" }, count: { type: "integer" } } } },
  },
};

describe("schema helpers", () => {
  it("lists JMESPath paths, quoting odd keys and projecting arrays", () => {
    const paths = schemaPaths(out, "nodes.stats.outputs").map((p) => `${p.path}:${typeLabel(p.schema)}`);
    expect(paths).toEqual([
      "nodes.stats.outputs.words:integer",
      'nodes.stats.outputs."odd-key":string',
      "nodes.stats.outputs.top_words:object[]",
      "nodes.stats.outputs.top_words[*].word:string[]",
      "nodes.stats.outputs.top_words[*].count:integer[]",
    ]);
  });

  it("checks compatibility like the backend", () => {
    expect(compatible({ type: "integer" }, { type: "number" })).toBe(true);
    expect(compatible({ type: "number" }, { type: "integer" })).toBe(false);
    expect(compatible({ type: "array", items: { type: "string" } }, { type: "array", items: { type: "integer" } })).toBe(false);
    expect(compatible({}, { type: "string" })).toBe(true);
  });

  it("treats files as their own type", () => {
    const file = { type: "object", format: "artifact", properties: { $artifact: { type: "string" } } };
    const img = { ...file, "x-content-type": "image/*" };
    expect(typeLabel(file)).toBe("file");
    expect(typeLabel({ anyOf: [img, { type: "null" }] })).toBe("file<image/*>");
    expect(typeLabel({ anyOf: [{ type: "integer" }, { type: "null" }] })).toBe("integer | null");
    expect(compatible({ anyOf: [{ type: "integer" }, { type: "null" }] }, { type: "string" })).toBe(false);
    expect(compatible(file, { type: "string" })).toBe(false);
    expect(compatible({ ...file, "x-content-type": "image/png" }, img)).toBe(true);
    expect(compatible({ ...file, "x-content-type": "application/pdf" }, img)).toBe(false);
    expect(findArtifacts({ a: [{ $artifact: "s3://b/1" }], b: { $artifact: "s3://b/2" } }).map((x) => x.path)).toEqual(["a[0]", "b"]);
  });

  it("builds defaults and examples", () => {
    expect(defaultValue({ type: "object", properties: { n: { type: "integer", default: 3 }, s: { type: "string" } } })).toEqual({ n: 3 });
    expect(exampleValue(out)).toEqual({
      words: 1,
      "odd-key": "text",
      top_words: [{ word: "text", count: 1 }, { word: "text", count: 1 }],
    });
  });

  it("renames node references and makes unique ids", () => {
    expect(renameRefs("join(',', nodes.a.outputs.x, nodes.ab.outputs.y)", "a", "b")).toBe("join(',', nodes.b.outputs.x, nodes.ab.outputs.y)");
    expect(referencedNodes("nodes.a.outputs.x || nodes.b_2.outputs")).toEqual(["a", "b_2"]);
    expect(uniqueId("Text-Stats", ["text_stats"])).toBe("text_stats_2");
    expect(uniqueId("3d", [])).toBe("n_3d");
  });

  it("parses SSE blocks", () => {
    expect(parseBlock('id: 4\nevent: data\ndata: {"data":{"value":4}}')).toEqual({ id: 4, event: "data", data: { data: { value: 4 } } });
    expect(parseBlock(": keep-alive")).toBeNull();
  });

  it("types an output from the node's config (x-schema-from-config)", () => {
    const out = { type: "object", properties: { text: { type: "string" }, data: { "x-schema-from-config": "output_schema" } } };
    const typed = nodeOutputSchema(out, { output_schema: { type: "object", properties: { answer: { type: "string" } } } });
    expect(schemaPaths(typed, "o").map((p) => `${p.path}:${typeLabel(p.schema)}`)).toContain("o.data.answer:string");
    expect(nodeOutputSchema(out, {})).toBe(out);
  });
});

describe("findValues", () => {
  it("finds the large value references, not the files", () => {
    const ref = { $value: "s3://b/runs/r/values/d.json", size: 3_000_002, type: "string", preview: "xxx" };
    const found = findValues({ doc: { markdown: ref, file: { $artifact: "s3://b/x.pdf" } }, rows: [1, ref] });
    expect(found.map((f) => f.path)).toEqual(["doc.markdown", "rows[1]"]);
    expect(isValueRef(found[0].ref) && found[0].ref.size).toBe(3_000_002);
  });
});
