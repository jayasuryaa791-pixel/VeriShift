"""Deliberately WRONG translation of shipping_calculator.cob: `>` instead of `>=` (differs only at 1000)."""
import sys

amount = int(sys.stdin.readline().strip())
if amount > 1000:
    fee, status = 0, "FREE SHIPPING"
else:
    fee, status = 50, "SHIPPING CHARGED"
print(status.ljust(16))
print(f"{amount + fee:04d}")
