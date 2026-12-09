import pytest
from services import chat_assistants
from services.chat_assistants import default_max_completion_tokens, max_token_model


@pytest.fixture(autouse=True)
def margin(monkeypatch):
    monkeypatch.setattr(chat_assistants, "SAFETY_MARGIN_PRECENTAGE", 0.7)


def test_budget_is_the_input_window_times_the_margin():
    assert max_token_model(1000, 200) == 560  # (1000 - 200) * 0.7
    assert max_token_model(40960, 16384) == 17203


def test_cap_is_the_remainder_but_never_more_than_the_model_allows():
    assert default_max_completion_tokens(1000, 200) == 200  # budget 560, remainder 440, model max 200
    assert default_max_completion_tokens(1000, 600) == 600  # budget 280, remainder 720, model max 600


def test_a_model_without_a_maximum_gets_the_whole_remainder():
    assert default_max_completion_tokens(1000, 0) == 300  # budget 700, remainder 300


def test_budget_plus_cap_always_fits_the_context():
    for context, maximum in [(1000, 200), (1000, 600), (40960, 16384), (1000, 0)]:
        assert max_token_model(context, maximum) + default_max_completion_tokens(context, maximum) <= context
