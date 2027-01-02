"""reply_to у send_file/send_album/send_post и base64-источник send_file."""
import base64 as b64
import json
from types import SimpleNamespace

import pytest

from tg_mcp_safe import app
from tg_mcp_safe.guard.files import FileGuard
from tests.test_media_guard import FakeClient, media
from tg_mcp_safe.tools import channels

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


class FC(FakeClient):
    async def send_message(self, ent, text, **kw):
        self.calls.append(("send_message", text, kw))
        return SimpleNamespace(id=55)


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "media"; root.mkdir()
    (root / "a.jpg").write_bytes(b"\xff\xd8\xffjpeg")
    (root / "b.jpg").write_bytes(b"\xff\xd8\xffjpeg")
    fake = FC()
    monkeypatch.setattr(app, "clients", {"main": fake})
    monkeypatch.setattr(app, "files", FileGuard([str(root)], str(tmp_path / "dl")))
    return fake, root


def _j(res):
    return json.loads(res)


def _code(res):
    return _j(res).get("error", {}).get("code")


def _sent(fake):
    return [c for c in fake.calls if c[0] in ("send_file", "send_message")]


async def test_old_call_unchanged_no_reply_kw(env):
    fake, root = env
    r = _j(await media.send_file(chat_id="me", file_path=str(root / "a.jpg")))
    assert r["ok"] and r["message_id"] == 101
    assert "reply_to" not in _sent(fake)[0][2]


async def test_send_file_reply_to(env):
    fake, root = env
    await media.send_file(chat_id=-100, file_path=str(root / "a.jpg"), reply_to=783)
    assert _sent(fake)[0][2]["reply_to"] == 783


async def test_send_album_reply_to(env):
    fake, root = env
    await media.send_album(chat_id=-100, file_paths=[str(root / "a.jpg"), str(root / "b.jpg")], reply_to=7)
    assert _sent(fake)[0][2]["reply_to"] == 7


async def test_send_post_reply_to_text_and_file(env):
    fake, root = env
    await channels.send_post(chat_id=-100, html="hi", reply_to=9)
    await channels.send_post(chat_id=-100, file_path=str(root / "a.jpg"), reply_to=9)
    assert [c[2].get("reply_to") for c in _sent(fake)] == [9, 9]


@pytest.mark.parametrize("bad", [0, -3, "783", True, 1.5])
async def test_reply_to_rejects_bad(env, bad):
    fake, root = env
    assert _code(await media.send_file(chat_id=1, file_path=str(root / "a.jpg"), reply_to=bad)) == "bad_request"
    assert _sent(fake) == []


async def test_base64_png_sent_and_cleaned(env, monkeypatch):
    fake, _ = env
    seen = {}
    real = media._send_one

    async def spy(cl, ent, path, caption, reply_to=None, as_document=False):
        seen["path"] = path
        assert path.read_bytes() == PNG
        return await real(cl, ent, path, caption, reply_to, as_document)

    monkeypatch.setattr(media, "_send_one", spy)
    r = _j(await media.send_file(chat_id="me", base64=b64.b64encode(PNG).decode(), filename="../../menu.jpg",
                                 reply_to=5))
    assert r["ok"] and r["file"] == "menu.png"  # тип по содержимому, путь отброшен
    assert _sent(fake)[0][2]["reply_to"] == 5
    assert not seen["path"].exists() and not seen["path"].parent.exists()


async def test_exactly_one_source(env):
    fake, root = env
    data = b64.b64encode(PNG).decode()
    assert _code(await media.send_file(chat_id=1)) == "bad_request"
    assert _code(await media.send_file(chat_id=1, file_path=str(root / "a.jpg"), base64=data, filename="x.png")) == "bad_request"


async def test_base64_too_large(env):
    data = b64.b64encode(PNG + b"\x00" * (1024 * 1024)).decode()
    assert _code(await media.send_file(chat_id=1, base64=data, filename="x.png")) == "too_large"


async def test_base64_bad_and_unknown_type(env):
    assert _code(await media.send_file(chat_id=1, base64="!!notb64!!", filename="x.png")) == "bad_request"
    elf = b64.b64encode(b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 32).decode()
    assert _code(await media.send_file(chat_id=1, base64=elf, filename="x.png")) == "unsupported_type"


async def test_base64_text_with_secret_denied(env):
    fake, _ = env
    leak = b64.b64encode(("deploy " + "glpat-" + "Ab3dEf6hIj9kLm2nOp5q").encode()).decode()
    assert _code(await media.send_file(chat_id=1, base64=leak, filename="notes.md")) == "file_contains_secret"
    assert _sent(fake) == []


async def test_base64_secret_like_name_denied(env):
    data = b64.b64encode(b"hello").decode()
    assert _code(await media.send_file(chat_id=1, base64=data, filename="my_token.txt")) == "file_denied"
    assert _code(await media.send_file(chat_id=1, base64=data, filename=".env")) == "file_denied"


async def test_old_guards_intact(env):
    assert _code(await media.send_file(chat_id=1, file_path="/etc/passwd")) == "outside_roots"
