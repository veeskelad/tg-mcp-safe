"""Кадры видео: ffmpeg запускается только на распознанном контейнере."""
import shutil
import subprocess

import pytest

from tg_mcp_safe import video

FFMPEG = shutil.which("ffmpeg")


def test_playlists_refused_before_ffmpeg(monkeypatch):
    def boom(*a, **kw):
        raise AssertionError("ffmpeg не должен запускаться")
    monkeypatch.setattr(subprocess, "run", boom)
    for data in (b"#EXTM3U\n#EXTINF:1,\nfile:///etc/passwd\n",
                 b"ffconcat version 1.0\nfile '/etc/passwd'\n",
                 b"[playlist]\nFile1=/etc/passwd\n",
                 b"<?xml version='1.0'?><MPD></MPD>",
                 b""):
        shots, note = video.frames(data, 2)
        assert shots == [] and "не распознан" in note


def test_container_signatures():
    assert video.container(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 8).startswith("mov")
    assert video.container(b"\x1a\x45\xdf\xa3" + b"\x00" * 8) == "matroska,webm"
    assert video.container(b"GIF89a....") == "gif"
    assert video.container(b"#EXTM3U") is None


def test_no_ffmpeg_gives_note(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _: None)
    shots, note = video.frames(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 8, 2)
    assert shots == [] and "ffmpeg" in note


@pytest.fixture(scope="module")
def mp4(tmp_path_factory):
    if FFMPEG is None:
        pytest.skip("нет ffmpeg")
    out = tmp_path_factory.mktemp("v") / "t.mp4"
    subprocess.run([FFMPEG, "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=duration=3:size=720x1280:rate=10",
                    "-pix_fmt", "yuv420p", str(out)], check=True)
    return out.read_bytes()


def test_real_mp4_gives_frames(mp4):
    shots, note = video.frames(mp4, 3)
    assert note is None and len(shots) == 4
    assert all(s[:2] == b"\xff\xd8" for s in shots)


def test_mp4_with_moov_at_end_and_no_duration(mp4):
    shots, note = video.frames(mp4, None, n=2)
    assert note is None and len(shots) == 2


def test_garbage_after_signature_gives_note(mp4):
    shots, note = video.frames(mp4[:40] + b"\x00" * 200, 3)
    assert shots == [] and note
