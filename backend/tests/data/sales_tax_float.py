"""Plausible but WRONG translation of sales_tax.cob: binary floating point and Python's round()."""
import sys

amount = int(sys.stdin.readline().strip())
band = "HIGH" if amount >= 10001 else "STANDARD"
tax = round(amount * 0.075, 2)
tax_trunc = int(amount * 0.075 * 100) / 100
print(band.ljust(8))
print(f"{tax:07.2f}")          # same display format as COBOL: only the arithmetic differs
print(f"{tax_trunc:07.2f}")
