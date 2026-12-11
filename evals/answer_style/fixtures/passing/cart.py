def total(items, discount=0.0):
    """Sum of price * quantity for (name, price, qty) items, minus a discount fraction."""
    s = 0
    for name, price, qty in items:
        s += price * qty
    return round(s * (1 - discount), 2)
