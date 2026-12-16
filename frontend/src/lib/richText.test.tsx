import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { RichText } from "./richText";

const html = (t: string) => renderToStaticMarkup(<RichText text={t} />);

describe("RichText", () => {
  it("formats paragraphs, lists, bold, code and links", () => {
    expect(html("Hello **you**\nsee `S00001`\n\n- one\n- two\n\n1. a\n2. b")).toBe(
      '<p dir="auto">Hello <strong>you</strong><br/>see <code>S00001</code></p><ul dir="auto"><li>one</li><li>two</li></ul><ol dir="auto"><li>a</li><li>b</li></ol>');
    expect(html("Go to https://example.com/x. Or [docs](https://d.io).")).toBe(
      '<p dir="auto">Go to <a href="https://example.com/x" target="_blank" rel="noopener noreferrer">https://example.com/x</a>. ' +
      'Or <a href="https://d.io" target="_blank" rel="noopener noreferrer">docs</a>.</p>');
  });
  it("lists after a heading line", () => {
    expect(html("Carry-over:\n* up to **5 days**\n* by 31 March")).toBe(
      '<p dir="auto">Carry-over:</p><ul dir="auto"><li>up to <strong>5 days</strong></li><li>by 31 March</li></ul>');
  });
  it("never injects HTML", () => {
    expect(html("<img src=x onerror=alert(1)> [x](javascript:alert(1))")).toBe(
      '<p dir="auto">&lt;img src=x onerror=alert(1)&gt; [x](javascript:alert(1))</p>');
  });
});
