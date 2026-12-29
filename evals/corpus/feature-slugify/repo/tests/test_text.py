from pkg.text import title_case


def test_title_case():
    assert title_case("hello big world") == "Hello Big World"


def test_title_case_keeps_the_rest_of_each_word():
    assert title_case("iPhone case") == "IPhone Case"
