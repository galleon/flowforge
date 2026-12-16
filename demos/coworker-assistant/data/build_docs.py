#!/usr/bin/env python3
"""Builds the handbook files (data/docs/) from the HTML sources (data/source/).

    python3 data/build_docs.py

Needs Google Chrome (or Chromium), LibreOffice and Pillow. The built files are in the repository, so this is
only needed after changing a source. Each source becomes:
  - a PDF (printed by Chrome: real text, Arabic shaped), or
  - a Word file (LibreOffice), for the DOCX ones, or
  - a *scanned* PDF (pages printed, rasterised, slightly tilted and noisy, no text layer: only OCR
    reads it), for the SCANNED ones.
"""
import pathlib
import random
import shutil
import subprocess
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
SRC, OUT = HERE / "source", HERE / "docs"
DOCX = {"remote-work-policy", "riyadh-office-guide-ar"}
SCANNED = {"travel-booking-sop"}
CHROME = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")
SOFFICE = shutil.which("soffice") or shutil.which("libreoffice")


def pdf(src: pathlib.Path, dest: pathlib.Path) -> None:
    subprocess.run([CHROME, "--headless", "--no-sandbox", "--disable-gpu", "--no-pdf-header-footer",
                    f"--print-to-pdf={dest}", src.as_uri()], check=True, capture_output=True)


def docx(src: pathlib.Path, dest: pathlib.Path) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run([SOFFICE, "--headless", "--convert-to", "docx:MS Word 2007 XML", "--outdir", tmp, str(src)],
                       check=True, capture_output=True)
        shutil.move(next(pathlib.Path(tmp).glob("*.docx")), dest)


def scanned(src: pathlib.Path, dest: pathlib.Path) -> None:
    from PIL import Image, ImageFilter
    rnd = random.Random(7)
    with tempfile.TemporaryDirectory() as tmp:
        png = pathlib.Path(tmp) / "page.png"
        subprocess.run([CHROME, "--headless", "--no-sandbox", "--disable-gpu", "--hide-scrollbars",
                        "--window-size=794,1123", "--force-device-scale-factor=1.5625", f"--screenshot={png}",
                        src.as_uri()], check=True, capture_output=True)  # an A4 page at 150 dpi
        im = Image.open(png).convert("L")
        im = im.rotate(0.8, resample=Image.BICUBIC, expand=False, fillcolor=245)
        px = im.load()
        for _ in range(im.width * im.height // 60):  # specks
            x, y = rnd.randrange(im.width), rnd.randrange(im.height)
            px[x, y] = max(0, px[x, y] - rnd.randrange(60, 160))
        im = im.filter(ImageFilter.GaussianBlur(0.6)).point(lambda v: min(255, int(v * 0.96 + 6)))
        im.save(dest, "PDF", resolution=150)


def main() -> None:
    if not CHROME or not SOFFICE:
        sys.exit("needs Google Chrome (or Chromium) and LibreOffice")
    OUT.mkdir(exist_ok=True)
    for src in sorted(SRC.glob("*.html")):
        if src.stem.startswith("_"):
            continue
        if src.stem in DOCX:
            dest = OUT / f"{src.stem}.docx"
            docx(src, dest)
        elif src.stem in SCANNED:
            dest = OUT / f"{src.stem}.pdf"
            scanned(src, dest)
        else:
            dest = OUT / f"{src.stem}.pdf"
            pdf(src, dest)
        print(f"{dest.relative_to(HERE.parent)}  ({dest.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
