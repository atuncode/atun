import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from textutil import slugify, word_count


def test_slugify():
    assert slugify("Hello, World!") == "hello-world"
    assert slugify("  --Already--Slugged--  ") == "already-slugged"
    assert slugify("A  B\tC") == "a-b-c"
    assert slugify("") == ""


def test_word_count():
    assert word_count("The cat and the hat.") == {"the": 2, "cat": 1, "and": 1, "hat": 1}
    assert word_count("") == {}
