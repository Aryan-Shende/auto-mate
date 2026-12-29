import pytest

from pkg.clamp import clamp


@pytest.mark.parametrize("value, expected", [(11, 10), (10.5, 10), (0, 0), (10, 10), (-5, 0), (5, 5)])
def test_clamp(value, expected):
    assert clamp(value, 0, 10) == expected


def test_an_empty_range_is_an_error():
    with pytest.raises(ValueError):
        clamp(1, 5, 0)
