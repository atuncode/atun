import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from stats import average, median


def test_average():
    assert average([2, 4, 6]) == 4
    assert average([]) == 0.0


def test_median_odd():
    assert median([3, 1, 2]) == 2


def test_median_even():
    assert median([4, 1, 3, 2]) == 2.5
