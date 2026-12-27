"""create_upload: одноразовый PUT, лимиты, сроки, отправка по upload_id и удаление."""
import json

import pytest

from tg_mcp_safe import app, uploads
from tg_mcp_safe.guard.files import FileGuard
from tests.test_media_guard import media
from tests.test_send_reply_to import FC, PNG

JPG = b"\xff\xd8\xff" + b"\x00" * 64


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(uploads, "DIR", tmp_path / "up")
    monkeypatch.setattr(uploads, "_slots", {})
    root = tmp_path / "media"; root.mkdir()
    fake = FC()
    monkeypatch.setattr(app, "clients", {"main": fake})
    monkeypatch.setattr(app, "files", FileGuard([str(root)], str(tmp_path / "dl")))
    return fake


async def _chunks(*parts):
    for p in parts:
        yield p


def _token(r):
    return r["url"].rsplit("/", 1)[1]


def _code(res):
    return json.loads(res).get("error", {}).get("code")


async def test_put_once_then_send_and_delete(env):
    fake = env
    r = uploads.create("menu.jpg")
    assert r["url"].startswith("https://tgmcp.ninjiu.net/upload/") and r["max_bytes"] == 20 * 1024 * 1024
    assert await uploads.receive(_token(r), str(len(PNG)), _chunks(PNG)) == (200, "ok")
    assert (await uploads.receive(_token(r), None, _chunks(PNG)))[0] == 409  # одноразовый
    slot_dir = uploads._slots[r["upload_id"]].dir
    res = json.loads(await media.send_file(chat_id="me", upload_id=r["upload_id"], reply_to=783))
    assert res["ok"] and res["file"] == "menu.png"
    call = [c for c in fake.calls if c[0] == "send_file"][0]
    assert call[2]["reply_to"] == 783
    assert r["upload_id"] not in uploads._slots and not slot_dir.exists()


async def test_unknown_token_and_not_uploaded(env):
    assert (await uploads.receive("nope", None, _chunks(PNG)))[0] == 404
    r = uploads.create("a.png")
    assert _code(await media.send_file(chat_id="me", upload_id=r["upload_id"])) == "not_uploaded"
    assert _code(await media.send_file(chat_id="me", upload_id="up_missing")) == "not_found"


async def test_size_limit_header_and_stream(env, monkeypatch):
    monkeypatch.setattr(uploads, "MAX_UPLOAD", 100)
    r = uploads.create("a.png")
    assert (await uploads.receive(_token(r), "101", _chunks(PNG)))[0] == 413
    r = uploads.create("a.png")
    assert (await uploads.receive(_token(r), None, _chunks(PNG, PNG)))[0] == 413
    assert r["upload_id"] not in uploads._slots


async def test_put_url_expires(env, monkeypatch):
    r = uploads.create("a.png")
    uploads._slots[r["upload_id"]].created -= uploads.PUT_TTL + 1
    assert (await uploads.receive(_token(r), None, _chunks(PNG)))[0] in (404, 410)


async def test_file_deleted_after_hour(env):
    r = uploads.create("a.png")
    await uploads.receive(_token(r), None, _chunks(PNG))
    d = uploads._slots[r["upload_id"]].dir
    uploads._slots[r["upload_id"]].created -= uploads.FILE_TTL + 1
    assert uploads.sweep() == 1 and not d.exists()


async def test_active_limit(env):
    for _ in range(uploads.MAX_ACTIVE):
        uploads.create("a.png")
    with pytest.raises(Exception):
        uploads.create("a.png")


async def test_secret_and_type_checked_on_send(env):
    r = uploads.create("notes.md")
    await uploads.receive(_token(r), None, _chunks(("x " + "glpat-" + "Ab3dEf6hIj9kLm2nOp5q").encode()))
    assert _code(await media.send_file(chat_id="me", upload_id=r["upload_id"])) == "file_contains_secret"
    r = uploads.create("a.png")
    await uploads.receive(_token(r), None, _chunks(b"\x7fELF\x02\x01" + b"\x00" * 30))
    assert _code(await media.send_file(chat_id="me", upload_id=r["upload_id"])) == "unsupported_type"


async def test_album_by_upload_ids(env):
    fake = env
    ids = []
    for data in (PNG, JPG):
        r = uploads.create("x")
        await uploads.receive(_token(r), None, _chunks(data))
        ids.append(r["upload_id"])
    res = json.loads(await media.send_album(chat_id=-100, upload_ids=ids, reply_to=7))
    assert res["ok"] and res["files"] == 2
    call = [c for c in fake.calls if c[0] == "send_file"][0]
    assert len(call[1]) == 2 and call[2]["reply_to"] == 7
    assert not uploads._slots


async def test_sources_exclusive(env):
    r = uploads.create("a.png")
    assert _code(await media.send_file(chat_id=1, file_path="x.png", upload_id=r["upload_id"])) == "bad_request"
    assert _code(await media.send_album(chat_id=1)) == "bad_request"
    assert _code(await media.send_album(chat_id=1, file_paths=["a"], upload_ids=["b", "c"])) == "bad_request"
