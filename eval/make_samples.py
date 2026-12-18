"""Synthetic test documents in layouts that differ from the demo fixtures.

Every call produces new bytes (a random invoice number), so an upload is
never treated as a duplicate of an earlier run. Fictional data only.

    python eval/make_samples.py out_dir/
"""
from __future__ import annotations

import random
import sys
from pathlib import Path

import pymupdf


def unfamiliar_invoice(seed: int | None = None, first_item: str = "Printer toner cartridge") -> tuple[bytes, dict]:
    """USD invoice, 'From:' / 'Bill to:' labels, columns Item | Qty | Rate |
    Line Total, one row with an empty quantity, VAT line, no SKU/HSN."""
    rnd = random.Random(seed)
    number = f"HB-{rnd.randint(10000, 99999)}"
    rows = [(first_item, 4, 62.50), ("A4 paper, 5-ream box", None, 31.00), ("Desk organiser", 3, 18.25)]
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    y = 60

    def text(x, yy, s, size=10, bold=False):
        page.insert_text((x, yy), s, fontsize=size, fontname="helv" if not bold else "hebo")

    text(50, y, "Harbour Office Supplies Ltd", 16, True)
    text(420, y, "INVOICE", 16, True)
    y += 40
    for k, v in (("From", "Harbour Office Supplies Ltd"), ("Bill to", "Kestrel Foods"), ("Invoice No", number),
                 ("Invoice Date", "14/11/2026"), ("Currency", "USD")):
        text(50, y, f"{k}: {v}")
        y += 16
    y += 20
    cols = [50, 330, 400, 480]
    for x, h in zip(cols, ("Item", "Qty", "Rate", "Line Total")):
        text(x, y, h, 10, True)
    y += 18
    total = 0.0
    expected_rows = []
    for item, qty, rate in rows:
        amount = (qty or 2) * rate  # printed amount exists even where qty is blank
        total += amount
        text(cols[0], y, item)
        if qty is not None:
            text(cols[1], y, str(qty))
        text(cols[2], y, f"{rate:,.2f}")
        text(cols[3], y, f"{amount:,.2f}")
        expected_rows.append({"description": item, "quantity": qty, "unit_price": rate, "amount": amount})
        y += 16
    y += 20
    vat = round(total * 0.05, 2)
    for label, v in (("Sub-total", total), ("VAT 5%", vat), ("Total due", total + vat)):
        text(330, y, label)
        text(480, y, f"{v:,.2f}")
        y += 16
    return doc.tobytes(), {"number": number, "currency": "USD", "rows": expected_rows,
                           "subtotal": total, "vat": vat, "total": round(total + vat, 2)}


if __name__ == "__main__":
    out = Path(sys.argv[1] if len(sys.argv) > 1 else ".")
    out.mkdir(parents=True, exist_ok=True)
    data, meta = unfamiliar_invoice()
    (out / f"{meta['number']}.pdf").write_bytes(data)
    print(out / f"{meta['number']}.pdf", meta)
