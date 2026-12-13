"""Make 1,000 invoices for the bonus from the dev invoices, each with its own invoice number.

    python data/bulk/generate.py            # writes data/bulk/invoices/INV-B0001.txt ... INV-B1000.txt

Decisions on these aren't scored; the bonus checks throughput, rate limits, restarts and duplicates.
"""
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEV = HERE.parent / "invoices" / "dev"
OUT = HERE / "invoices"
NUMBER = re.compile(r"(Tax Invoice No: |Invoice No: |Bill No\.: |Subject: Invoice |No\.(?=[^:\s]))(\S+)")


def main():
    OUT.mkdir(exist_ok=True)
    src = sorted(DEV.glob("INV-*.txt"))
    for k in range(1, 1001):
        text = src[(k - 1) % len(src)].read_text()
        text = NUMBER.sub(lambda m: f"{m.group(1)}{m.group(2)}-B{k:04d}", text)
        (OUT / f"INV-B{k:04d}.txt").write_text(text)
    print(f"wrote 1000 invoices to {OUT}")


if __name__ == "__main__":
    main()
