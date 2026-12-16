import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { RichText } from "./richText";

const html = (t: string) => renderToStaticMarkup(<RichText text={t} />);

describe("RichText", () => {
  it("formats paragraphs, lists, bold, code and links", () => {
    expect(html("Hello **you**\nsee `S00001`\n\n- one\n- two\n\n1. a\n2. b")).toBe(
      "<p>Hello <strong>you</strong><br/>see <code>S00001</code></p><ul><li>one</li><li>two</li></ul><ol><li>a</li><li>b</li></ol>");
    expect(html("Go to https://example.com/x. Or [docs](https://d.io).")).toBe(
      '<p>Go to <a href="https://example.com/x" target="_blank" rel="noopener noreferrer">https://example.com/x</a>. ' +
      'Or <a href="https://d.io" target="_blank" rel="noopener noreferrer">docs</a>.</p>');
  });
  it("never injects HTML", () => {
    expect(html("<img src=x onerror=alert(1)> [x](javascript:alert(1))")).toBe(
      "<p>&lt;img src=x onerror=alert(1)&gt; [x](javascript:alert(1))</p>");
  });
});
