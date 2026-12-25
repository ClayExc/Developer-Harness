"""Minimal pricing helper for demonstrating requirement acceptance matrices."""


def apply_discount(total: float, discount: float) -> float:
    """Subtract a non-negative discount from total, clamped at zero."""
    if total < 0:
        raise ValueError("total must be non-negative")
    if discount < 0:
        raise ValueError("discount must be non-negative")
    return max(0.0, round(total - discount, 2))
