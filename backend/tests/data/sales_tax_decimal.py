"""Translation of sales_tax.cob with exact decimal arithmetic.

COMPUTE ... ROUNDED rounds half away from zero (ROUND_HALF_UP for these unsigned values); COMPUTE without ROUNDED
truncates. DISPLAY of an unsigned PIC 9(4)V99 item prints 4 integer digits, a decimal point and 2 decimals
("0750.08"): established by the real Docker run with GnuCOBOL 3.1.2 (an earlier no-point assumption was wrong).
"""
import sys
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal

amount = int(sys.stdin.readline().strip())     # ACCEPT WS-AMOUNT (PIC 9(5))
band = "HIGH" if amount >= 10001 else "STANDARD"
exact = Decimal(amount) * Decimal("0.075")       # WS-RATE PIC V999 VALUE .075
tax = exact.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
tax_trunc = exact.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
print(band.ljust(8))                              # PIC X(8)
print(f"{tax:07.2f}")                             # PIC 9(4)V99 -> "0750.08"
print(f"{tax_trunc:07.2f}")
