from pkg import settings
from pkg.settings import make_settings


def test_overrides_do_not_leak_into_later_calls():
    make_settings({"retries": 9})
    assert make_settings()["retries"] == 3


def test_changing_a_result_does_not_leak_into_later_calls():
    first = make_settings()
    first["tags"].append("x")
    assert make_settings()["tags"] == []


def test_the_defaults_themselves_never_change():
    make_settings({"retries": 7})
    assert settings.DEFAULTS == {"retries": 3, "tags": []}
