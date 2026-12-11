def apply_discount(price, pct):
    """Price after a percentage discount, rounded to cents."""
    return round(price * pct / 100, 2)
