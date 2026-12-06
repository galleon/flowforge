// JSON Schema helpers: labels, sample data, path suggestions and type compatibility.
import type { JSONSchema } from "../api";

export function types(schema: JSONSchema | undefined | null): string[] | null {
  if (!schema || typeof schema !== "object") return null;
  const t = schema.type;
  if (typeof t === "string") return [t];
  if (Array.isArray(t) && t.length) return t;
  if ("const" in schema) return [jsonType(schema.const)];
  if (Array.isArray(schema.enum) && schema.enum.length) return [...new Set(schema.enum.map(jsonType))];
  return null;
}

export function jsonType(v: unknown): string {
  if (v === null || v === undefined) return "null";
  if (Array.isArray(v)) return "array";
  if (typeof v === "number") return Number.isInteger(v) ? "integer" : "number";
  return typeof v === "object" ? "object" : typeof v;
}

export function typeLabel(schema: JSONSchema | undefined | null): string {
  const t = types(schema);
  if (!t) return "any";
  return t
    .map((x) => (x === "array" && schema?.items && types(schema.items) ? `${typeLabel(schema.items)}[]` : x))
    .join(" | ");
}

/** Mirrors the backend rule (app/workflow.py: compatible). Unknown types pass. */
export function compatible(src: JSONSchema | null | undefined, dst: JSONSchema | null | undefined): boolean {
  const s = types(src);
  const d = types(dst);
  if (!s || !d) return true;
  for (const t of s) {
    if (t === "null") continue;
    if (d.includes(t) || (t === "integer" && d.includes("number"))) continue;
    return false;
  }
  if (s.includes("array") && d.includes("array")) return compatible(src?.items, dst?.items);
  return true;
}

export function properties(schema: JSONSchema | null | undefined): [string, JSONSchema][] {
  const p = schema?.properties;
  return p && typeof p === "object" ? Object.entries(p as Record<string, JSONSchema>) : [];
}

export function isRequired(schema: JSONSchema | null | undefined, name: string): boolean {
  return Array.isArray(schema?.required) && schema!.required.includes(name);
}

export function secretFields(schema: JSONSchema | null | undefined): Set<string> {
  return new Set(properties(schema).filter(([, p]) => p?.["x-secret"] || p?.format === "password").map(([k]) => k));
}

/** Initial form value: schema defaults only. */
export function defaultValue(schema: JSONSchema | null | undefined): any {
  if (!schema) return undefined;
  if ("default" in schema) return structuredClone(schema.default);
  if (types(schema)?.[0] === "object" || schema.properties) {
    const out: Record<string, unknown> = {};
    for (const [k, p] of properties(schema)) {
      const v = defaultValue(p);
      if (v !== undefined) out[k] = v;
    }
    return out;
  }
  return undefined;
}

/** Plausible sample data for a schema (used for mapping previews). */
export function exampleValue(schema: JSONSchema | null | undefined, depth = 0): any {
  if (!schema || depth > 6) return null;
  if (Array.isArray(schema.examples) && schema.examples.length) return structuredClone(schema.examples[0]);
  if ("default" in schema) return structuredClone(schema.default);
  if ("const" in schema) return schema.const;
  if (Array.isArray(schema.enum) && schema.enum.length) return schema.enum[0];
  const sub = schema.anyOf?.[0] ?? schema.oneOf?.[0];
  if (!schema.type && sub) return exampleValue(sub, depth + 1);
  const t = types(schema)?.find((x) => x !== "null") ?? (schema.properties ? "object" : null);
  switch (t) {
    case "string":
      return schema.format === "date-time" ? "2026-01-01T00:00:00Z" : "text";
    case "integer":
      return Math.max(1, schema.minimum ?? 1);
    case "number":
      return Math.max(1.5, schema.minimum ?? 1.5);
    case "boolean":
      return true;
    case "array":
      return [exampleValue(schema.items, depth + 1), exampleValue(schema.items, depth + 1)];
    case "object": {
      const out: Record<string, unknown> = {};
      for (const [k, p] of properties(schema)) out[k] = exampleValue(p, depth + 1);
      return out;
    }
    default:
      return null;
  }
}

export interface PathOption {
  path: string;
  schema: JSONSchema;
}

/** Every addressable path in a schema, as JMESPath (`a.b`, `items[*].c`). */
export function schemaPaths(schema: JSONSchema | null | undefined, prefix: string, depth = 0): PathOption[] {
  if (!schema || depth > 5) return [];
  const out: PathOption[] = [];
  for (const [k, p] of properties(schema)) {
    const path = `${prefix}.${identifier(k)}`;
    out.push({ path, schema: p });
    if (p?.properties) out.push(...schemaPaths(p, path, depth + 1));
    if (types(p)?.includes("array") && p.items?.properties) {
      for (const sub of schemaPaths(p.items, `${path}[*]`, depth + 1)) {
        out.push({ path: sub.path, schema: { type: "array", items: sub.schema } });
      }
    }
  }
  return out;
}

/** A JMESPath identifier, quoted when needed. */
export function identifier(name: string): string {
  return /^[A-Za-z_][A-Za-z0-9_]*$/.test(name) ? name : JSON.stringify(name);
}

// ------------------------------------------------------------------------ node ids
export function slug(text: string): string {
  let s = text.toLowerCase().replace(/[^a-z0-9_]+/g, "_").replace(/^_+|_+$/g, "");
  if (!s) s = "node";
  if (/^[0-9]/.test(s)) s = `n_${s}`;
  return s.slice(0, 60);
}

export function uniqueId(base: string, taken: Iterable<string>): string {
  const used = new Set(taken);
  const root = slug(base);
  if (!used.has(root)) return root;
  for (let i = 2; ; i++) if (!used.has(`${root}_${i}`)) return `${root}_${i}`;
}

export const NODE_ID = /^[a-z_][a-z0-9_]*$/;

/** Rewrite `nodes.<old>` references after a node is renamed. */
export function renameRefs(expr: string, from: string, to: string): string {
  return expr.replace(new RegExp(`(\\bnodes\\.)${from}(?![A-Za-z0-9_])`, "g"), `$1${to}`);
}

/** Node ids an expression reads. Approximate (regex), the server check is authoritative. */
export function referencedNodes(expr: string): string[] {
  return [...new Set([...expr.matchAll(/\bnodes\.([a-z_][a-z0-9_]*)/g)].map((m) => m[1]))];
}
