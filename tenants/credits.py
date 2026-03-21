"""Credits system for HiveCore.

Provides conversion between CNY and credits, and recharge bonus table.

Exchange rate: 1 credit = 0.10 CNY (i.e. 10 credits per 1 CNY).
"""

import math
from decimal import Decimal

# Recharge tiers: paid CNY -> credited credits (includes bonuses)
RECHARGE_CREDITS_TABLE: dict[int, int] = {
    5: 50,
    10: 100,
    20: 220,
    50: 600,
    100: 1300,
}


def calculate_recharge_credits(paid_cny: int) -> int:
    """Calculate credits to grant for a recharge payment.

    Uses the bonus table for predefined amounts, otherwise 1 CNY = 10 credits.

    Args:
        paid_cny (`int`):
            Amount paid in CNY (integer).

    Returns:
        `int`:
            Total credits to add (including bonus).
    """
    if paid_cny in RECHARGE_CREDITS_TABLE:
        return RECHARGE_CREDITS_TABLE[paid_cny]
    return paid_cny * 10


def cny_to_credits(cny: Decimal) -> int:
    """Convert a CNY cost amount to credits (ceil rounding).

    Used for usage deductions where fractional CNY maps to whole credits.

    Args:
        cny (`Decimal`):
            Cost in CNY.

    Returns:
        `int`:
            Credits to deduct (minimum 1).
    """
    return max(1, math.ceil(float(cny) * 10))
