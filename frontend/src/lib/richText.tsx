import { Fragment, type ReactNode } from "react";

/**
 * Light formatting for chat replies, as models write them: paragraphs, line breaks, "- " and "1. "
 * lists, **bold**, `code` and links. Built as React elements (no HTML is ever injected).
 */
export function RichText({ text }: { text: string }) {
  const blocks = text.replace(/\r\n/g, "\n").trim().split(/\n{2,}/);
  return <>{blocks.map((b, i) => <Block key={i} text={b} />)}</>;
}

function Block({ text }: { text: string }) {
  // Runs of list lines become lists; the other lines, a paragraph (a heading line before a list...).
  const bullet = /^\s*[-*•]\s+/;
  const numbered = /^\s*\d+[.)]\s+/;
  const kind = (l: string) => (bullet.test(l) ? "ul" : numbered.test(l) ? "ol" : "p");
  const runs: { kind: string; lines: string[] }[] = [];
  for (const l of text.split("\n")) {
    const k = kind(l);
    if (runs.length && runs[runs.length - 1].kind === k) runs[runs.length - 1].lines.push(l);
    else runs.push({ kind: k, lines: [l] });
  }
  return <>{runs.map((r, j) => {
    if (r.kind === "ul") return <ul key={j} dir="auto">{r.lines.map((l, i) => <li key={i}>{inline(l.replace(bullet, ""))}</li>)}</ul>;
    if (r.kind === "ol") return <ol key={j} dir="auto">{r.lines.map((l, i) => <li key={i}>{inline(l.replace(numbered, ""))}</li>)}</ol>;
    return <p key={j} dir="auto">{r.lines.map((l, i) => <Fragment key={i}>{i > 0 && <br />}{inline(l)}</Fragment>)}</p>;
  })}</>;
}

const TOKENS = /(\*\*[^*]+\*\*|`[^`]+`|\[[^\]]+\]\(https?:\/\/[^\s)]+\)|https?:\/\/[^\s<>()]+[^\s<>().,;:!?'"])/g;

export function inline(text: string): ReactNode[] {
  const out: ReactNode[] = [];
  let last = 0;
  for (const m of text.matchAll(TOKENS)) {
    const t = m[0];
    const at = m.index ?? 0;
    if (at > last) out.push(text.slice(last, at));
    if (t.startsWith("**")) out.push(<strong key={at}>{t.slice(2, -2)}</strong>);
    else if (t.startsWith("`")) out.push(<code key={at}>{t.slice(1, -1)}</code>);
    else if (t.startsWith("[")) {
      const [, label, href] = t.match(/^\[([^\]]+)\]\((.+)\)$/)!;
      out.push(<a key={at} href={href} target="_blank" rel="noopener noreferrer">{label}</a>);
    } else out.push(<a key={at} href={t} target="_blank" rel="noopener noreferrer">{t}</a>);
    last = at + t.length;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}
