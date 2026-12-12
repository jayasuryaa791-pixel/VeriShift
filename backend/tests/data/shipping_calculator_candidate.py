"""Hand-written Python translation of samples/shipping_calculator.cob (test fixture, not Gemini output).

Runner contract: a standalone script; each ACCEPT reads one stdin line; each DISPLAY writes one stdout line.
WS-STATUS is PIC X(16), so the status is space-padded to 16 characters; WS-TOTAL is PIC 9(4), so it is printed
with 4 digits and leading zeros.
"""
import sys

amount = int(sys.stdin.readline().strip())       # ACCEPT WS-ORDER-AMOUNT (PIC 9(4))
if amount >= 1000:
    fee, status = 0, "FREE SHIPPING"
else:
    fee, status = 50, "SHIPPING CHARGED"
total = amount + fee                               # at most 999 + 50 = 1049: fits PIC 9(4)
print(status.ljust(16))                            # DISPLAY WS-STATUS
print(f"{total:04d}")                              # DISPLAY WS-TOTAL
