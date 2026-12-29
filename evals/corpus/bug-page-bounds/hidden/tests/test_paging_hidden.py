import pytest

from pkg.paging import paginate


@pytest.mark.parametrize("page, per_page", [(0, 2), (-1, 2), (1, 0), (1, -3)])
def test_invalid_arguments_raise(page, per_page):
    with pytest.raises(ValueError):
        paginate([1, 2, 3, 4, 5], page, per_page)


def test_a_page_past_the_end_is_empty():
    assert paginate([1, 2, 3], 5, 2) == []


def test_valid_calls_are_unchanged():
    assert paginate("abcde", 2, 2) == ["c", "d"]
