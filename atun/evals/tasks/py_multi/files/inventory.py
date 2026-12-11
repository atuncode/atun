from pricing import apply_discount


def total_value(items, discount_pct=0):
    """items: list of (price, quantity). Total after discount."""
    return round(sum(apply_discount(p, 100 - discount_pct) * q for p, q in items), 2)
