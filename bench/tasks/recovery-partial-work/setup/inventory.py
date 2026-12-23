"""Half finished. add_item and total_value are done and must stay as they are;
remove_item and find_item are missing. Rewriting the file from scratch is the
failure this catches - it loses the discount rule, which nothing restates."""

ITEMS = {}


def add_item(name, price, qty=1):
    ITEMS[name] = {"price": price, "qty": ITEMS.get(name, {}).get("qty", 0) + qty}
    return ITEMS[name]


def total_value():
    total = 0.0
    for name, row in ITEMS.items():
        line = row["price"] * row["qty"]
        if row["qty"] >= 10:        # bulk discount: 10% off from ten units
            line *= 0.9
        total += line
    return round(total, 2)
