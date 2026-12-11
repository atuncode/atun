import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from inventory import total_value
from pricing import apply_discount


def test_discount():
    assert apply_discount(200.0, 10) == 180.0


def test_total_no_discount():
    assert total_value([(10.0, 2), (5.0, 4)]) == 40.0


def test_total_with_discount():
    assert total_value([(10.0, 2), (5.0, 4)], discount_pct=25) == 30.0
