import pytest

from pkg.text import slugify


@pytest.mark.parametrize("text, expected", [
    ("Hello, World!", "hello-world"),
    ("  many   spaces  ", "many-spaces"),
    ("snake_case-and--dashes", "snake-case-and-dashes"),
    ("Café au lait", "caf-au-lait"),
    ("2024 Roadmap #1", "2024-roadmap-1"),
    ("", ""),
    ("!!!", ""),
])
def test_slugify(text, expected):
    assert slugify(text) == expected


@pytest.mark.parametrize("text, limit, expected", [
    ("hello world", 5, "hello"),
    ("hello world", 6, "hello"),
    ("hello world", 7, "hello-w"),
    ("hello world", 100, "hello-world"),
])
def test_max_length(text, limit, expected):
    assert slugify(text, max_length=limit) == expected
