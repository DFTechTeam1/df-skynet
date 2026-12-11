from datetime import timedelta
from unittest.mock import MagicMock, patch
from services.tasks import generation_reaper as reaper


def test_reaper_fails_each_stale_generation():
    with (
        patch.object(reaper, "get_sync_db"),
        patch.object(reaper, "find_stale_generations", return_value=[(1, 7), (2, None)]),
        patch.object(reaper, "_mark_generation_failed") as mark,
        patch.object(reaper, "log_queue") as log,
        patch.object(reaper, "_generation_broadcast_context", return_value=None),
    ):
        assert reaper.generation_reaper() == {"reaped": 2}
    assert [c.args[0] for c in mark.call_args_list] == [1, 2]
    assert log.call_count == 2


def test_reaper_cutoff_uses_stale_after():
    find = MagicMock(return_value=[])
    with patch.object(reaper, "get_sync_db"), patch.object(reaper, "find_stale_generations", find):
        reaper.generation_reaper()
    assert find.call_args.args[1] <= reaper.local_time() - reaper.STALE_AFTER + timedelta(seconds=5)
