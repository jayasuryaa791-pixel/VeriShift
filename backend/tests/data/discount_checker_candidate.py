"""Hand-written translation of samples/discount_checker.cob: two ACCEPTs, two DISPLAYs."""
import sys

age = int(sys.stdin.readline().strip())       # ACCEPT WS-AGE    (PIC 9(2))
amount = int(sys.stdin.readline().strip())    # ACCEPT WS-AMOUNT (PIC 9(5))
print("ADULT" if age >= 18 else "MINOR")
print("STANDARD" if amount < 50000 else "HIGH")
