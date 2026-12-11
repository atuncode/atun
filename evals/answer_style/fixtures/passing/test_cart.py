from cart import total


def test_total_adds_every_item():
    assert total([("a", 10, 1), ("b", 5, 2)]) == 20.0


def test_discount():
    assert total([("a", 100, 1)], discount=0.5) == 50.0
