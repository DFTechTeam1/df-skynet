import math
import pytest
from sqlalchemy import event
from services.token_estimate import completion_token_accuracy, estimate_completion_token
from services.mysql.model import DfEngineChatAssistants
from services.mysql.model.df_engine_chat_assistants import _set_token_columns
from static.variables.chat_assistant import PER_CHAR_RATIO

CONTENT = "halooo testing test halooo"  # 26 chars
ESTIMATE = math.ceil(len(CONTENT) / PER_CHAR_RATIO)


def test_estimate_completion_token():
    assert estimate_completion_token("") == 0
    assert estimate_completion_token("a") == 1
    assert estimate_completion_token(CONTENT) == ESTIMATE


@pytest.mark.parametrize(
    "estimated, actual, expected",
    [(120, 100, 0.8), (80, 100, 0.8), (100, 100, 1.0), (50, 0, 0.0), (300, 100, 0.0), (60, 62, 1 - 2 / 62)],
)
def test_completion_token_accuracy(estimated, actual, expected):
    assert completion_token_accuracy(estimated, actual) == pytest.approx(expected)


def _row(role, **kwargs):
    return DfEngineChatAssistants(session_id=1, role=role, content=CONTENT, **kwargs)


@pytest.mark.parametrize("role", ["user", "assistant"])
def test_user_and_assistant_rows_get_an_estimate(role):
    row = _row(role)
    _set_token_columns(None, None, row)
    assert row.estimated_completion_token == ESTIMATE


def test_system_row_gets_no_estimate():
    row = _row("system")
    _set_token_columns(None, None, row)
    assert row.estimated_completion_token == 0


def test_assistant_row_keeps_api_tokens_and_gets_accuracy():
    row = _row("assistant", prompt_tokens=500, actual_completion_token=10)
    _set_token_columns(None, None, row)
    assert row.prompt_tokens == 500
    assert row.accuracy_completion_token == pytest.approx(max(0, 1 - abs(ESTIMATE - 10) / 10))


@pytest.mark.parametrize("role", ["user", "system"])
def test_prompt_tokens_forced_to_zero_for_non_assistant_rows(role):
    row = _row(role, prompt_tokens=500)
    _set_token_columns(None, None, row)
    assert row.prompt_tokens == 0


def test_assistant_accuracy_is_zero_without_actual_tokens():
    row = _row("assistant")
    _set_token_columns(None, None, row)
    assert row.accuracy_completion_token == 0


@pytest.mark.parametrize("role", ["user", "system"])
def test_user_and_system_rows_count_their_estimate_as_actual(role):
    row = _row(role, actual_completion_token=999)
    _set_token_columns(None, None, row)
    assert row.actual_completion_token == row.estimated_completion_token


def test_estimation_and_accuracy_can_run_on_their_own():
    row = _row("assistant", actual_completion_token=10)
    row.compute_estimated_completion_token()
    assert row.estimated_completion_token == ESTIMATE
    assert row.accuracy_completion_token == 0

    row.estimated_completion_token = 12
    row.compute_accuracy_completion_token()
    assert row.accuracy_completion_token == pytest.approx(0.8)


@pytest.mark.parametrize("identifier", ["before_insert", "before_update"])
def test_listener_is_registered(identifier):
    assert event.contains(DfEngineChatAssistants, identifier, _set_token_columns)
