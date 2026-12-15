#!/usr/bin/env python3
"""Draws the demo invoices (PDF) from ../data/demo.json.

    pip install reportlab
    python3 make_invoices.py          # writes the PDFs next to this script

Each invoice is laid out like a real supplier invoice (letterhead, addresses, line table, VAT,
totals, payment details), so the extraction step has to read a real layout, not a form.
"""
import json
import pathlib
from decimal import ROUND_HALF_UP, Decimal

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

HERE = pathlib.Path(__file__).resolve().parent
DATA = json.loads((HERE.parent / "data" / "demo.json").read_text())

STYLES = getSampleStyleSheet()
SMALL = ParagraphStyle("small", parent=STYLES["Normal"], fontSize=8.5, leading=11)
NORMAL = ParagraphStyle("normal", parent=STYLES["Normal"], fontSize=9.5, leading=12.5)
TITLE = ParagraphStyle("title", parent=STYLES["Title"], fontSize=20, alignment=2, spaceAfter=0)
BRAND = ParagraphStyle("brand", parent=STYLES["Heading2"], fontSize=15, textColor=colors.HexColor("#1d3557"))
NOTE = ParagraphStyle("note", parent=NORMAL, textColor=colors.HexColor("#9b2226"), fontName="Helvetica-Bold")


def money(x: Decimal) -> str:
    return f"{x:,.2f} €".replace(",", " ")


def q(x) -> Decimal:
    return Decimal(str(x)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def address(p: dict) -> str:
    return f"{p['street']}<br/>{p['zip']} {p['city']}<br/>France"


def invoice_pdf(inv: dict) -> pathlib.Path:
    vendor = next(v for v in DATA["vendors"] if v["name"] == inv["vendor"])
    company = DATA["company"]
    path = HERE / inv["file"]
    doc = SimpleDocTemplate(str(path), pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm,
                            topMargin=16 * mm, bottomMargin=16 * mm, title=f"Invoice {inv['number']}",
                            author=vendor["name"])
    story = []

    head = Table([[Paragraph(vendor["name"], BRAND), Paragraph("INVOICE", TITLE)],
                  [Paragraph(f"{address(vendor)}<br/>{vendor['phone']} · {vendor['email']}<br/>"
                             f"VAT number: {vendor['vat']}", SMALL), ""]],
                 colWidths=[110 * mm, 64 * mm])
    head.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0)]))
    story += [head, Spacer(1, 8 * mm)]

    meta = [["Invoice number", inv["number"]], ["Invoice date", inv["date"]], ["Due date", inv["due"]]]
    if inv.get("po"):
        meta.append(["Your order", inv["po"]])
    bill_to = Paragraph(f"<b>Bill to</b><br/>{company['name']}<br/>{address(company)}<br/>VAT number: {company['vat']}",
                        NORMAL)
    meta_t = Table(meta, colWidths=[30 * mm, 38 * mm])
    meta_t.setStyle(TableStyle([("FONTSIZE", (0, 0), (-1, -1), 9.5), ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
                                ("BOTTOMPADDING", (0, 0), (-1, -1), 2), ("TOPPADDING", (0, 0), (-1, -1), 2)]))
    block = Table([[bill_to, meta_t]], colWidths=[106 * mm, 68 * mm])
    block.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0)]))
    story += [block, Spacer(1, 8 * mm)]

    rows = [["Ref.", "Description", "Qty", "Unit price", "Amount"]]
    subtotal = Decimal("0")
    for line in inv["lines"]:
        amount = q(Decimal(str(line["quantity"])) * Decimal(str(line["unit_price"])))
        subtotal += amount
        rows.append([line["code"], line["description"], str(line["quantity"]), money(q(line["unit_price"])), money(amount)])
    vat = q(subtotal * Decimal(str(inv["vat_rate"])))
    total = subtotal + vat
    rate = f"{Decimal(str(inv['vat_rate'])) * 100:.0f}"
    n = len(rows)
    rows += [["", "", "", "Subtotal (excl. VAT)", money(subtotal)],
             ["", "", "", f"VAT {rate} %", money(vat)],
             ["", "", "", "Total due (incl. VAT)", money(total)]]
    table = Table(rows, colWidths=[24 * mm, 74 * mm, 14 * mm, 32 * mm, 30 * mm], repeatRows=1)
    table.setStyle(TableStyle([
        ("FONTSIZE", (0, 0), (-1, -1), 9.5),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1d3557")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("ALIGN", (2, 0), (-1, -1), "RIGHT"),
        ("LINEBELOW", (0, 1), (-1, n - 1), 0.3, colors.HexColor("#c9ced6")),
        ("LINEABOVE", (3, n), (-1, n), 0.8, colors.black),
        ("FONTNAME", (3, n + 2), (-1, n + 2), "Helvetica-Bold"),
        ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    story += [table, Spacer(1, 8 * mm)]

    if inv.get("note"):
        story += [Paragraph(inv["note"], NOTE), Spacer(1, 3 * mm)]
    pay = f"<b>Payment</b>: bank transfer, {inv['currency']}, reference {inv['number']}."
    if vendor.get("iban"):
        pay += f"<br/>IBAN {vendor['iban']} · {vendor['bank']}"
    story += [Paragraph(pay, NORMAL), Spacer(1, 4 * mm),
              Paragraph("Late payment: penalties at three times the legal interest rate, plus a fixed recovery fee of "
                        "40 € (French Commercial Code, art. L441-10). No discount for early payment.", SMALL)]
    doc.build(story)
    return path


if __name__ == "__main__":
    for inv in DATA["invoices"]:
        print("wrote", invoice_pdf(inv).relative_to(HERE.parent))
