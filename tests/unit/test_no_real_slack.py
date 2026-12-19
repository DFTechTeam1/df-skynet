from unittest.mock import MagicMock
from services import slack_message, slack_notifier


def test_the_suite_never_reaches_the_real_slack(monkeypatch):
    caller = MagicMock()
    monkeypatch.setattr(slack_message, "APICaller", caller)
    monkeypatch.setattr(slack_notifier, "APICaller", caller)
    slack_message.send_slack_message("t", ["s"])
    slack_notifier.notify_udin_upload_failed("uid", "project", "detail")
    caller.assert_not_called()  # the ERP backend was never contacted
