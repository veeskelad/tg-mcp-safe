"""Большие загрузки: предел по типу, поток на диск, сумма и место, сроки, as_document."""
import asyncio
import base64 as b64
import json
import tracemalloc
from pathlib import Path
from types import SimpleNamespace

import pytest
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl import functions, types

from tg_mcp_safe import app, uploads, video
from tg_mcp_safe.guard.errors import GuardError
from tests.test_media_guard import media
from tests.test_send_reply_to import PNG
from tests.test_uploads import _chunks, _code, _token, env  # noqa: F401

MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 100
MB = 1024 * 1024


def _sends(fake):
    return [c for c in fake.calls if c[0] == "send_file"]


async def _upload(data, name="clip.mp4"):
    r = uploads.create(name)
    assert await uploads.receive(_token(r), str(len(data)), _chunks(data)) == (200, "ok")
    return r["upload_id"]


async def _big(total, head=MP4, step=MB):
    yield head
    left = total - len(head)
    while left > 0:
        yield b"\x00" * min(step, left)
        left -= step


@pytest.fixture
def small(monkeypatch):
    """Пределы в байтах, чтобы не гонять сотни мегабайт: MP4 1000, остальное 100."""
    monkeypatch.setattr(uploads, "MAX_MP4", 1000)
    monkeypatch.setattr(uploads, "MAX_UPLOAD", 100)


# ------------------------------------------------------------ as_document

@pytest.fixture
def probed(monkeypatch):
    """ffprobe и превью «работают»: без as_document видео получило бы атрибуты и превью."""
    seen = []
    monkeypatch.setattr(video, "probe", lambda p: seen.append("probe") or (640, 360, 3.0))
    monkeypatch.setattr(video, "thumbnail", lambda p, d: seen.append("thumb") or bool(Path(d).write_bytes(b"\xff\xd8")))
    return seen


async def _source(kind):
    if kind == "file_path":
        (app.files.roots[0] / "clip.mp4").write_bytes(MP4)
        return {"file_path": "clip.mp4"}
    if kind == "base64":
        return {"base64": b64.b64encode(MP4).decode(), "filename": "clip.mp4"}
    return {"upload_id": await _upload(MP4)}


@pytest.mark.parametrize("kind", ["file_path", "base64", "upload_id"])
async def test_as_document_every_source(env, probed, kind):
    res = json.loads(await media.send_file(chat_id=5, caption="c", reply_to=7, as_document=True, **await _source(kind)))
    assert res["ok"] and res["file"] == "clip.mp4"
    (_, file, kw), = _sends(env)
    assert Path(file).name == "clip.mp4"
    assert kw == {"caption": "c", "force_document": True, "reply_to": 7}
    assert probed == []


@pytest.mark.parametrize("kind", ["file_path", "base64", "upload_id"])
async def test_default_still_sends_video(env, probed, kind):
    assert json.loads(await media.send_file(chat_id=5, **await _source(kind)))["ok"]
    kw = _sends(env)[0][2]
    assert "force_document" not in kw and kw["supports_streaming"] is True
    assert kw["attributes"][0].w == 640 and kw["thumb"]


async def test_as_document_album_refused(env):
    assert _code(await media.send_file(chat_id=5, file_path=["a.mp4", "b.mp4"], as_document=True)) == "bad_request"
    assert _sends(env) == []


# ------------------------------------------------------------ предел по типу

def test_default_limits():
    assert (uploads.MAX_MP4, uploads.MAX_UPLOAD, uploads.MAX_TOTAL) == (500 * MB, 20 * MB, 1024 * MB)


@pytest.mark.parametrize("raw,want", [("", 500), ("700", 700), ("0", 500), ("-5", 500), ("1.5", 500), ("x", 500)])
def test_env_limit(monkeypatch, raw, want):
    monkeypatch.setenv("TG_MCP_UPLOAD_MAX_MB", raw)
    assert uploads._env_mb("TG_MCP_UPLOAD_MAX_MB", 500) == want * MB


def test_env_limit_never_above_telegram():
    import os
    import subprocess
    import sys
    code = "from tg_mcp_safe import uploads as u; print(u.MAX_MP4 // u.MB, u.MAX_TOTAL // u.MB)"
    out = subprocess.run([sys.executable, "-c", code], env={**os.environ, "TG_MCP_UPLOAD_MAX_MB": "9000"},
                         capture_output=True, text=True, check=True).stdout
    assert out.split() == ["2000", "2000"]


async def test_create_reports_both_limits(env):
    r = uploads.create("a.mp4")
    assert r["max_bytes"] == 20 * MB and r["max_bytes_mp4"] == 500 * MB


@pytest.mark.parametrize("head,size,code", [
    (MP4, 1000, 200), (MP4, 1001, 413), (PNG, 100, 200), (PNG, 101, 413), (b"text " * 4, 101, 413),
    (b"\xff\xd8\xff\x00ftypmp42", 101, 413),  # JPEG по первым байтам, хотя дальше ftyp
])
@pytest.mark.parametrize("declared", [True, False])
@pytest.mark.parametrize("step", [1, 64])
async def test_limit_by_content(env, small, head, size, code, declared, step):
    r = uploads.create("clip.mp4")  # имя не влияет на предел
    body = head + b"\x00" * (size - len(head))
    parts = [body[i:i + step] for i in range(0, size, step)]
    got = await uploads.receive(_token(r), str(size) if declared else None, _chunks(*parts))
    assert got[0] == code
    assert (r["upload_id"] in uploads._slots) is (code == 200)
    assert (uploads.DIR / r["upload_id"]).exists() is (code == 200)


async def test_cut_off_stops_reading(env, small):
    read = []

    async def body():
        for i in range(100):
            read.append(i)
            yield MP4 if i == 0 else b"\x00" * 100
    r = uploads.create("clip.mp4")
    assert (await uploads.receive(_token(r), None, body()))[0] == 413
    assert len(read) == 10 and not (uploads.DIR / r["upload_id"]).exists()


async def test_declared_big_png_cut_on_first_chunk(env, small):
    read = []

    async def body():
        for i in range(9):
            read.append(i)
            yield PNG
    r = uploads.create("a.png")
    assert (await uploads.receive(_token(r), "900", body()))[0] == 413
    assert read == [0]


@pytest.mark.parametrize("bad", ["-1", "abc"])
async def test_bad_content_length(env, bad):
    r = uploads.create("a.png")
    assert (await uploads.receive(_token(r), bad, _chunks(PNG)))[0] == 400


# ------------------------------------------------------------ сумма и место

async def test_total_limit_counts_running_uploads(env, small, monkeypatch):
    monkeypatch.setattr(uploads, "MAX_TOTAL", 1500)
    go = asyncio.Event()

    async def slow():
        yield MP4
        await go.wait()
        yield b"\x00" * (1000 - len(MP4))
    first, second = uploads.create("a.mp4"), uploads.create("b.mp4")
    task = asyncio.create_task(uploads.receive(_token(first), "1000", slow()))
    await asyncio.sleep(0)
    body = MP4 + b"\x00" * (600 - len(MP4))
    assert (await uploads.receive(_token(second), "600", _chunks(body)))[0] == 507
    go.set()
    assert (await task)[0] == 200
    uploads.release(first["upload_id"])
    assert (await uploads.receive(_token(second), "600", _chunks(body)))[0] == 200  # адрес не сгорел


async def test_total_limit_without_length(env, small, monkeypatch):
    monkeypatch.setattr(uploads, "MAX_TOTAL", 300)
    monkeypatch.setattr(uploads, "CHECK_STEP", 50)
    r = uploads.create("a.mp4")
    assert (await uploads.receive(_token(r), None, _chunks(MP4, b"\x00" * 300)))[0] == 507
    assert not (uploads.DIR / r["upload_id"]).exists()


async def test_small_file_needs_no_spare_space(env, monkeypatch):
    monkeypatch.setattr(uploads.shutil, "disk_usage", lambda p: SimpleNamespace(free=1000))
    await _upload(PNG, "a.png")


async def test_free_space_checked_before_body(env, small, monkeypatch):
    monkeypatch.setattr(uploads.shutil, "disk_usage", lambda p: SimpleNamespace(free=uploads.MIN_FREE + 50))
    r = uploads.create("a.mp4")
    assert (await uploads.receive(_token(r), str(len(MP4)), _chunks(MP4)))[0] == 507
    assert r["upload_id"] in uploads._slots
    assert not (uploads.DIR / r["upload_id"]).exists()


async def test_disk_full_while_writing(env, monkeypatch):
    import errno

    async def body():
        yield MP4
        raise OSError(errno.ENOSPC, "full")
    r = uploads.create("a.mp4")
    assert (await uploads.receive(_token(r), None, body()))[0] == 507
    assert r["upload_id"] not in uploads._slots


# ------------------------------------------------------------ сроки

async def test_sweep_keeps_running_upload_and_restarts_hour(env):
    r = uploads.create("a.mp4")
    slot = uploads._slots[r["upload_id"]]

    async def body():
        yield MP4
        slot.created -= uploads.FILE_TTL + 1  # приём идёт дольше часа
        assert uploads.sweep() == 0
        yield MP4
    assert (await uploads.receive(_token(r), None, body()))[0] == 200
    assert uploads.sweep() == 0 and slot.path.stat().st_size == 2 * len(MP4)


async def test_deadline_grows_with_size(env, monkeypatch):
    seen = []
    real = asyncio.timeout_at
    monkeypatch.setattr(uploads, "IDLE_TTL", 10 ** 9)
    monkeypatch.setattr(uploads.asyncio, "timeout_at", lambda when: seen.append(when) or real(when))
    now = asyncio.get_running_loop().time()
    for size in (len(MP4), 500 * MB):
        r = uploads.create("a.mp4")
        await uploads.receive(_token(r), str(size), _chunks(MP4))
    assert seen[0] - now == pytest.approx(uploads.FILE_TTL, abs=5)
    assert seen[1] - now == pytest.approx(500 * MB / uploads.MIN_RATE, abs=5)


async def test_stalled_upload_dropped(env, monkeypatch):
    monkeypatch.setattr(uploads, "IDLE_TTL", 0.05)

    async def body():
        yield MP4
        await asyncio.sleep(30)
    r = uploads.create("a.mp4")
    assert (await uploads.receive(_token(r), None, body()))[0] == 408
    assert not uploads._slots and not (uploads.DIR / r["upload_id"]).exists()


async def test_cancelled_request_leaves_nothing(env):
    async def body():
        yield MP4
        await asyncio.sleep(30)
    r = uploads.create("a.mp4")
    task = asyncio.create_task(uploads.receive(_token(r), "1000", body()))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not uploads._slots and not (uploads.DIR / r["upload_id"]).exists()


async def test_file_survives_sweep_and_second_send_while_sending(env):
    uid = await _upload(MP4)

    async def send(ent, file, **kw):
        uploads._slots[uid].created -= uploads.FILE_TTL + 1
        assert uploads.sweep() == 0
        assert _code(await media.send_file(chat_id=5, upload_id=uid, as_document=True)) == "upload_busy"
        assert Path(file).read_bytes() == MP4
        return SimpleNamespace(id=1)
    env.send_file = send
    assert json.loads(await media.send_file(chat_id=5, upload_id=uid, as_document=True))["ok"]
    assert not uploads._slots


async def test_failed_send_keeps_upload(env):
    uid = await _upload(MP4)

    async def boom(*a, **kw):
        uploads._slots[uid].created -= uploads.FILE_TTL + 1  # час истёк во время отправки
        raise RuntimeError("x")
    good, env.send_file = env.send_file, boom
    assert "error" in json.loads(await media.send_file(chat_id=5, upload_id=uid, as_document=True))
    env.send_file = good
    assert json.loads(await media.send_file(chat_id=5, upload_id=uid, as_document=True))["ok"]


# ------------------------------------------------------------ стражи на пути с диска

@pytest.mark.parametrize("name", [".env", "my_token.mp4", "client_secret.mov"])
async def test_secret_like_name_denied_for_mp4(env, name):
    uid = await _upload(MP4, name)
    assert _code(await media.send_file(chat_id=5, upload_id=uid, as_document=True)) == "file_denied"
    assert _sends(env) == []


async def test_as_document_does_not_skip_secret_scan(env):
    leak = ("deploy " + "glpat-" + "Ab3dEf6hIj9kLm2nOp5q").encode()
    uid = await _upload(leak, "clip.mp4")
    assert _code(await media.send_file(chat_id=5, upload_id=uid, as_document=True)) == "file_contains_secret"
    b = b64.b64encode(leak).decode()
    assert _code(await media.send_file(chat_id=5, base64=b, filename="n.md", as_document=True)) == "file_contains_secret"


def test_non_mp4_over_limit_not_read(tmp_path, small):
    (tmp_path / "body").write_bytes(PNG + b"\x00" * 200)
    with pytest.raises(GuardError) as e:
        media.stage_upload(tmp_path / "body", "a.png", str(tmp_path))
    assert e.value.code == "too_large"


@pytest.mark.parametrize("prefix", [b"xxxxftyp", b"abcdftypmp42 "])
async def test_text_with_ftyp_is_still_scanned(env, prefix):
    uid = await _upload(prefix + b" glpat-" + b"Ab3dEf6hIj9kLm2nOp5q", "clip.mp4")
    assert _code(await media.send_file(chat_id=5, upload_id=uid, as_document=True)) == "file_contains_secret"


# ------------------------------------------------------------ настоящий Telethon без сети

class Offline(TelegramClient):
    """Код отправки Telethon как есть, запросы к серверу только записываются."""
    def __init__(self):
        super().__init__(StringSession(), 1, "x")
        self.sent, self.parts = [], 0

    async def __call__(self, request, *a, **kw):
        if isinstance(request, functions.upload.SaveBigFilePartRequest):
            self.parts += len(request.bytes)
            return True
        if isinstance(request, functions.upload.SaveFilePartRequest):
            return True
        self.sent.append(request)

    async def get_entity(self, x):
        return types.InputPeerSelf()

    get_input_entity = get_entity

    def _get_response_message(self, *a):
        return SimpleNamespace(id=9)


async def test_big_mp4_is_document_and_never_fully_in_memory(env, monkeypatch):
    cl = Offline()
    monkeypatch.setattr(app, "clients", {"main": cl})
    size = 60 * MB
    r = uploads.create("clip.mp4")
    tracemalloc.start()
    try:
        assert await uploads.receive(_token(r), str(size), _big(size)) == (200, "ok")
        res = json.loads(await media.send_file(chat_id="me", upload_id=r["upload_id"], as_document=True))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert res["ok"] and cl.parts == size
    assert peak < 15 * MB, peak
    m = cl.sent[0].media
    assert isinstance(m, types.InputMediaUploadedDocument) and m.force_file is True and m.thumb is None
    assert [type(a) for a in m.attributes] == [types.DocumentAttributeFilename]
    assert m.attributes[0].file_name == "clip.mp4" and m.mime_type == "video/mp4"
