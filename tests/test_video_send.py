"""Отправка видео: размеры, длительность и превью, чтобы Telegram не растягивал кадр."""
import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from telethon.tl import types

from tg_mcp_safe import app, video
from tg_mcp_safe.guard.files import FileGuard
from tg_mcp_safe.tools import media

FFMPEG = shutil.which("ffmpeg")
needs_ffmpeg = pytest.mark.skipif(FFMPEG is None or shutil.which("ffprobe") is None, reason="нет ffmpeg")


class FakeClient:
    def __init__(self):
        self.calls = []
        self.thumbs = []

    async def get_entity(self, x):
        return SimpleNamespace(id=x)

    async def send_file(self, ent, file, **kw):
        self.calls.append((file, kw))
        if kw.get("thumb"):
            self.thumbs.append(Path(kw["thumb"]).read_bytes())
        return SimpleNamespace(id=101)


def _make(path: Path, size="640x360", rotate=None, sar=None):
    cmd = [FFMPEG, "-y", "-loglevel", "error"]
    if rotate is not None:
        src = path.with_name("src_" + path.name)
        _make(src, size)
        cmd += ["-display_rotation", str(rotate), "-i", str(src), "-c", "copy"]
    else:
        cmd += ["-f", "lavfi", "-i", f"testsrc=duration=3:size={size}:rate=10", "-pix_fmt", "yuv420p"]
        if sar:
            cmd += ["-vf", f"setsar={sar}"]
    subprocess.run(cmd + [str(path)], check=True)
    return path


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "media"; root.mkdir()
    (root / "pic.jpg").write_bytes(b"\xff\xd8jpeg")
    fake = FakeClient()
    monkeypatch.setattr(app, "clients", {"main": fake})
    monkeypatch.setattr(app, "files", FileGuard([str(root)], str(tmp_path / "dl")))
    tmps = tmp_path / "tmps"; tmps.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmps))
    return fake, root, tmps


def _video_attr(kw):
    attrs = kw.get("attributes") or []
    vids = [a for a in attrs if isinstance(a, types.DocumentAttributeVideo)]
    assert len(vids) == 1
    return vids[0]


@needs_ffmpeg
async def test_plain_video_gets_size_duration_and_thumb(env):
    fake, root, tmps = env
    _make(root / "clip.mp4")
    res = json.loads(await media.send_file(chat_id=5, file_path="clip.mp4", caption="hi"))
    assert res["ok"] and res["message_id"] == 101
    (file, kw), = fake.calls
    assert file == str((root / "clip.mp4").resolve()) and kw["caption"] == "hi"
    a = _video_attr(kw)
    assert (a.w, a.h) == (640, 360) and 2.9 <= a.duration <= 3.1
    assert a.supports_streaming is True and kw["supports_streaming"] is True
    assert fake.thumbs and fake.thumbs[0][:2] == b"\xff\xd8"
    assert list(tmps.iterdir()) == []


@needs_ffmpeg
async def test_rotated_video_swaps_sides(env):
    fake, root, _ = env
    _make(root / "rot.mp4", rotate=90)
    assert json.loads(await media.send_file(chat_id=5, file_path="rot.mp4"))["ok"]
    a = _video_attr(fake.calls[0][1])
    assert (a.w, a.h) == (360, 640)


@needs_ffmpeg
async def test_negative_rotation_and_sar(env):
    _, root, _ = env
    assert video.probe(_make(root / "m.mov", rotate=-90))[:2] == (360, 640)
    assert video.probe(_make(root / "sar.mp4", sar="2/1"))[:2] == (1280, 360)
    assert video.probe(_make(root / "a.avi"))[:2] == (640, 360)


async def test_fallback_when_ffprobe_missing(env, monkeypatch):
    fake, root, tmps = env
    (root / "clip.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 32)
    monkeypatch.setattr(shutil, "which", lambda _: None)
    res = json.loads(await media.send_file(chat_id=5, file_path="clip.mp4", caption="c"))
    assert res["ok"]
    assert fake.calls == [(str((root / "clip.mp4").resolve()), {"caption": "c"})]
    assert list(tmps.iterdir()) == []


async def test_fallback_when_video_invalid(env):
    fake, root, tmps = env
    (root / "broken.mp4").write_bytes(b"not a video at all")
    res = json.loads(await media.send_file(chat_id=5, file_path="broken.mp4"))
    assert res["ok"]
    assert fake.calls == [(str((root / "broken.mp4").resolve()), {"caption": None})]


@needs_ffmpeg
async def test_thumb_failure_still_sends_attributes(env, monkeypatch):
    fake, root, tmps = env
    _make(root / "clip.mp4")
    monkeypatch.setattr(video, "thumbnail", lambda *a, **kw: False)
    assert json.loads(await media.send_file(chat_id=5, file_path="clip.mp4"))["ok"]
    kw = fake.calls[0][1]
    assert _video_attr(kw).w == 640 and "thumb" not in kw
    assert list(tmps.iterdir()) == []


@needs_ffmpeg
async def test_thumb_dir_removed_when_send_fails(env):
    fake, root, tmps = env
    _make(root / "clip.mp4")

    async def boom(*a, **kw):
        raise RuntimeError("send failed")
    fake.send_file = boom
    res = json.loads(await media.send_file(chat_id=5, file_path="clip.mp4"))
    assert "error" in res
    assert list(tmps.iterdir()) == []


async def test_non_video_unchanged(env):
    fake, root, _ = env
    assert json.loads(await media.send_file(chat_id=5, file_path="pic.jpg", caption="hi"))["ok"]
    assert fake.calls == [(str((root / "pic.jpg").resolve()), {"caption": "hi"})]


async def test_album_unchanged(env):
    fake, root, _ = env
    (root / "clip.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 32)
    res = json.loads(await media.send_album(chat_id=5, file_paths=["pic.jpg", "clip.mp4"], caption="a"))
    assert res["ok"]
    assert fake.calls == [([str((root / "pic.jpg").resolve()), str((root / "clip.mp4").resolve())], {"caption": "a"})]
