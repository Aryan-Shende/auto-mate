from pkg.clamp import clamp


def test_inside_the_range():
    assert clamp(5, 0, 10) == 5


def test_below_the_range():
    assert clamp(-1, 0, 10) == 0
