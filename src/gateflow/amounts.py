"""Stellar amount helpers. 1 XLM = 10,000,000 stroops (7 decimals)."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_DOWN

STROOPS_PER_XLM = 10_000_000


def to_stroops(amount) -> int:
    """Convert an XLM amount (str/int/float/Decimal) to integer stroops."""
    try:
        d = Decimal(str(amount).strip())
    except (InvalidOperation, AttributeError, ValueError) as exc:  # pragma: no cover - defensive
        raise ValueError(f"invalid XLM amount: {amount!r}") from exc
    if d < 0:
        raise ValueError("amount must not be negative")
    return int((d * STROOPS_PER_XLM).to_integral_value(rounding=ROUND_DOWN))


def from_stroops(stroops: int) -> str:
    """Format integer stroops as a Stellar amount string with 7 decimals."""
    if int(stroops) < 0:
        raise ValueError("stroops must not be negative")
    return f"{Decimal(int(stroops)) / Decimal(STROOPS_PER_XLM):.7f}"


def xlm(stroops: int) -> str:
    """Human friendly XLM string without trailing zeros (e.g. 0.01)."""
    s = from_stroops(stroops).rstrip("0").rstrip(".")
    return s or "0"
