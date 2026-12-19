import asyncio
import os
import time
from types import SimpleNamespace
import pyvips
import pytest
from services import image_compress as ic
from services.tasks import temp_compressed_sweep as sweep
from services.tasks import base
from services.tasks.base import GenerationTask


@pytest.fixture
def temp_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(ic, "TEMP_COMPRESSED_DIR", str(tmp_path))
    monkeypatch.setattr(sweep, "TEMP_COMPRESSED_DIR", str(tmp_path))
    return tmp_path


def noisy(path, width=600, height=400):
    image = pyvips.Image.gaussnoise(width, height, sigma=60, mean=128).cast("uchar")
    image.bandjoin([image, image]).copy(interpretation="srgb").write_to_file(str(path))


@pytest.mark.parametrize("name", ["a.png", "a.jpg"])
def test_compress_keeps_width_height_and_extension(tmp_path, name):
    source, target = tmp_path / name, tmp_path / ("out-" + name)
    noisy(source)
    ic.compress(str(source), str(target))
    a, b = pyvips.Image.new_from_file(str(source)), pyvips.Image.new_from_file(str(target))
    assert (b.width, b.height) == (a.width, a.height)
    assert target.stat().st_size < source.stat().st_size


def test_media_url_small_or_unsupported_keeps_the_udin_url(temp_dir):
    kept: list[str] = []
    small = {"uid": "u1", "path": "x/a.png", "size": 1000}
    video = {"uid": "u2", "path": "x/a.mp4", "size": 50_000_000}
    gif = {"uid": "u3", "path": "x/a.gif", "size": 50_000_000}
    for file in (small, video, gif):
        assert asyncio.run(ic.media_url(file, kept)) == ic.format_udin_url(file["path"])
    assert kept == []


def test_media_url_makes_a_copy_once_and_reuses_it(temp_dir, monkeypatch):
    source = temp_dir / "source.png"
    noisy(source)
    calls = []
    monkeypatch.setattr(ic, "_download", lambda url, target: (calls.append(url), os.replace(source, target)))
    file = {"uid": "big1", "path": "x/big.png", "size": ic.MAX_SEND_BYTES + 1}
    kept: list[str] = []
    url = asyncio.run(ic.media_url(file, kept))
    assert url == ic.public_url("big1.png") and kept == ["big1.png"]
    assert (temp_dir / "big1.png").exists() and len(calls) == 1
    again: list[str] = []
    assert asyncio.run(ic.media_url(file, again)) == url and again == ["big1.png"] and len(calls) == 1


def test_media_url_falls_back_to_the_original_on_failure(temp_dir, monkeypatch):
    def boom(url, target):
        raise OSError("udin down")

    monkeypatch.setattr(ic, "_download", boom)
    file = {"uid": "big2", "path": "x/big.png", "size": ic.MAX_SEND_BYTES + 1}
    kept: list[str] = []
    assert asyncio.run(ic.media_url(file, kept)) == ic.format_udin_url("x/big.png") and kept == []


def test_remove_temp_files_ignores_missing_and_path_tricks(temp_dir, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside") / "keep.png"
    outside.write_bytes(b"x")
    (temp_dir / "a.png").write_bytes(b"x")
    ic.remove_temp_files(["a.png", "missing.png", f"../{outside.parent.name}/keep.png"])
    assert not (temp_dir / "a.png").exists() and outside.exists()
    ic.remove_temp_files(None)


def test_generation_task_deletes_when_finished_but_not_while_polling(temp_dir, monkeypatch):
    monkeypatch.setattr(base, "log_queue", lambda **kw: None)
    monkeypatch.setattr(base, "_release_reupload_lock", lambda generation_id: None)
    task = type("Task", (GenerationTask,), {"request": SimpleNamespace(retries=0), "name": "t"})()
    task._attempt_duration_ms = lambda: 0  # type: ignore
    for status, deleted in (("openrouter_success", True), ("in_progress", False), ("pending", False)):
        (temp_dir / "v.png").write_bytes(b"x")
        task.on_success({"generation_id": 1, "status": status}, "t", (1, 2), {"temp_files": ["v.png"]})
        assert (not (temp_dir / "v.png").exists()) is deleted


def test_sweep_works_in_batches_and_keeps_fresh_files(temp_dir, monkeypatch):
    old = time.time() - sweep.SWEEP_MIN_AGE_SECONDS - 60
    for name in ("1.png", "2.png", "3.png"):
        (temp_dir / name).write_bytes(b"x")
        os.utime(temp_dir / name, (old, old))
    (temp_dir / "fresh.png").write_bytes(b"x")
    monkeypatch.setattr(sweep, "SWEEP_BATCH_SIZE", 2)
    queued = []
    monkeypatch.setattr(sweep.temp_compressed_sweep, "apply_async", lambda **kw: queued.append(kw))
    first = sweep.temp_compressed_sweep.run()
    assert first == {"deleted": 2, "more": True} and queued == [{"countdown": sweep.SWEEP_NEXT_BATCH_DELAY}]
    assert sweep.temp_compressed_sweep.run() == {"deleted": 1, "more": False} and len(queued) == 1
    assert [p.name for p in temp_dir.iterdir()] == ["fresh.png"]
