"""Almost-right translation of shipping_calculator.cob: forgets that WS-STATUS is PIC X(16), so "FREE SHIPPING"
loses its 3 trailing spaces. Expected verdict: MATCH_WHITESPACE_ONLY (not MATCH) on the free-shipping cases."""
import sys

amount = int(sys.stdin.readline().strip())
if amount >= 1000:
    fee, status = 0, "FREE SHIPPING"
else:
    fee, status = 50, "SHIPPING CHARGED"
print(status)
print(f"{amount + fee:04d}")
