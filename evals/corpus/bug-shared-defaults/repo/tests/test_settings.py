from pkg.settings import make_settings


def test_defaults():
    assert make_settings()["retries"] == 3


def test_override():
    assert make_settings({"retries": 5})["retries"] == 5
