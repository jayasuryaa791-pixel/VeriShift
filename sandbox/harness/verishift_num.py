from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
def quantize_value(value: Decimal, scale: int, rounded: bool = False) -> Decimal:
    quantum = Decimal(1).scaleb(-scale)
    return value.quantize(quantum, rounding=ROUND_HALF_UP if rounded else ROUND_DOWN)
# TODO: validate semantics against actual pinned GnuCOBOL probes.
