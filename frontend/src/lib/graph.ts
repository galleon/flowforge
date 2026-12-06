// Small DAG helpers on workflow edges.
type Edge = { source: string; target: string };

function walk(edges: Edge[], start: string, forward: boolean): Set<string> {
  const next = new Map<string, string[]>();
  for (const e of edges) {
    const [a, b] = forward ? [e.source, e.target] : [e.target, e.source];
    next.set(a, [...(next.get(a) ?? []), b]);
  }
  const seen = new Set<string>();
  const stack = [...(next.get(start) ?? [])];
  while (stack.length) {
    const n = stack.pop()!;
    if (seen.has(n)) continue;
    seen.add(n);
    stack.push(...(next.get(n) ?? []));
  }
  return seen;
}

export const descendants = (edges: Edge[], id: string) => walk(edges, id, true);
export const ancestors = (edges: Edge[], id: string) => walk(edges, id, false);

/** Would adding source → target create a cycle (or a self-loop)? */
export function wouldCycle(edges: Edge[], source: string, target: string): boolean {
  return source === target || descendants(edges, target).has(source);
}
