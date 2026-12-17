import { describe, expect, it } from "vitest";
import { fileTypeOk } from "./ChatView";

describe("fileTypeOk", () => {
  const allowed = ["image/*", "application/pdf", ".docx"];
  it("accepts by family, type or extension", () => {
    expect(fileTypeOk({ name: "dent.JPG", type: "image/jpeg" }, allowed)).toBe(true);
    expect(fileTypeOk({ name: "receipt.pdf", type: "application/pdf" }, allowed)).toBe(true);
    expect(fileTypeOk({ name: "Policy.DOCX", type: "" }, allowed)).toBe(true);
  });
  it("refuses the rest", () => {
    expect(fileTypeOk({ name: "setup.exe", type: "application/x-msdownload" }, allowed)).toBe(false);
    expect(fileTypeOk({ name: "page.html", type: "text/html" }, allowed)).toBe(false);
  });
});
