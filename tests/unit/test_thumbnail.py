import shutil

import cv2
import numpy as np
import pytest

from parser.openrouter import parse_openrouter_payload
from services import thumbnail


@pytest.fixture
def thumbnail_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(thumbnail, "THUMBNAIL_DIR", str(tmp_path / "thumbnail"))
    return tmp_path / "thumbnail"


def test_create_writes_a_downscaled_webp(tmp_path, thumbnail_dir, monkeypatch):
    source = str(tmp_path / "source.mp4")
    writer = cv2.VideoWriter(source, cv2.VideoWriter_fourcc(*"mp4v"), 5, (1280, 720))
    writer.write(np.full((720, 1280, 3), 128, dtype=np.uint8))
    writer.release()
    monkeypatch.setattr(thumbnail, "_download", lambda url, target: shutil.copy(source, target))

    assert thumbnail.create("storage/p/upload/videos/a.mp4", "abc") == "abc.webp"
    assert cv2.imread(str(thumbnail_dir / "abc.webp")).shape[:2] == (270, 480)

    thumbnail.remove("abc.webp")
    thumbnail.remove("abc.webp")  # already gone: still no error
    assert not (thumbnail_dir / "abc.webp").exists()


@pytest.mark.parametrize(
    "seconds, expected_second",
    [(8, 5), (5, 1), (3, 1), (0.6, 0)],  # longer than 5s, exactly 5s, short, too short even for second 1
)
def test_frame_is_taken_at_second_5_then_1_then_0(tmp_path, seconds, expected_second):
    source = str(tmp_path / "source.mp4")
    fps = 10
    writer = cv2.VideoWriter(source, cv2.VideoWriter_fourcc(*"mp4v"), fps, (320, 240))
    for index in range(int(fps * seconds)):  # each second has its own brightness
        writer.write(np.full((240, 320, 3), index // fps * 30 + 10, dtype=np.uint8))
    writer.release()

    frame = thumbnail._read_frame(source)

    assert round((frame.mean() - 10) / 30) == expected_second


def test_create_returns_none_for_an_unreadable_video(thumbnail_dir, monkeypatch):
    monkeypatch.setattr(thumbnail, "_download", lambda url, target: open(target, "wb").write(b"not a video"))

    assert thumbnail.create("storage/p/upload/videos/a.mp4", "abc") is None
    assert not (thumbnail_dir / "abc.webp").exists()


def test_payload_sends_video_references_as_video_url():
    payload = parse_openrouter_payload("m", "p", {}, ["i.png", "v.mp4"], "video", video_urls={"v.mp4"})

    assert payload["input_references"] == [
        {"type": "image_url", "image_url": {"url": "i.png"}},
        {"type": "video_url", "video_url": {"url": "v.mp4"}},
    ]


@pytest.mark.parametrize("mode, size", [("RGB", (1200, 600)), ("RGBA", (300, 900))])
def test_image_thumbnail_is_webp_with_long_side_480(thumbnail_dir, monkeypatch, tmp_path, mode, size):
    from PIL import Image

    source = tmp_path / "a.png"
    Image.new(mode, size).save(source)
    monkeypatch.setattr(thumbnail, "_download", lambda url, target: shutil.copy(source, target))

    assert thumbnail.create("storage/p/upload/images/a.png", "img") == "img.webp"
    with Image.open(thumbnail_dir / "img.webp") as out:
        assert out.format == "WEBP" and max(out.size) == 480


def test_corrupt_image_returns_none_and_leaves_no_file(thumbnail_dir, monkeypatch):
    monkeypatch.setattr(thumbnail, "_download", lambda url, target: open(target, "wb").write(b"junk"))

    assert thumbnail.create("storage/p/upload/images/a.png", "bad") is None
    assert list(thumbnail_dir.iterdir()) == []


def test_payload_sends_audio_references_as_audio_url():
    payload = parse_openrouter_payload("m", "p", {}, ["i.png", "a.mp3"], "video", audio_urls={"a.mp3"})

    assert payload["input_references"] == [
        {"type": "image_url", "image_url": {"url": "i.png"}},
        {"type": "audio_url", "audio_url": {"url": "a.mp3"}},
    ]
