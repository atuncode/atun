import re


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def word_count(text: str) -> dict:
    counts: dict = {}
    for w in re.findall(r"[a-z0-9]+", text.lower()):
        counts[w] = counts.get(w, 0) + 1
    return counts
