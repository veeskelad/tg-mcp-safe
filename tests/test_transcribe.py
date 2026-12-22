"""transcribe_voice без сети: частичный ответ, обновления, стражи."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from telethon import errors as tg_errors
from telethon.tl import functions, types

from tg_mcp_safe import app
import tg_mcp_safe.tools  # noqa: F401
from tg_mcp_safe.tools import media

VOICE = types.DocumentAttributeAudio(duration=7, voice=True)
MUSIC = types.DocumentAttributeAudio(duration=200)
ROUND = types.DocumentAttributeVideo(duration=9, w=384, h=384, round_message=True)


def _msg(mid, sender, attr):
    m = None if attr is None else types.MessageMediaDocument(document=types.Document(
        id=1, access_hash=1, file_reference=b"", date=None, mime_type="audio/ogg", size=10, dc_id=1,
        attributes=[attr, types.DocumentAttributeFilename("video.mp4")] if attr is ROUND else [attr]))
    return SimpleNamespace(id=mid, sender_id=sender, chat_id=sender, peer_id=None, message="", media=m, reply_markup=None)


def _upd(tid, text, pending=False):
    return types.UpdateTranscribedAudio(peer=types.PeerUser(555), msg_id=2, transcription_id=tid, text=text, pending=pending)


class FakeClient:
    def __init__(self):
        self.messages = {1: _msg(1, 777000, VOICE), 2: _msg(2, 555, VOICE), 3: _msg(3, 555, ROUND),
                         4: _msg(4, 555, MUSIC), 5: _msg(5, 555, None)}
        self.reply = types.messages.TranscribedAudio(transcription_id=10, text="привет")
        self.updates, self.handlers, self.requests = [], [], []
        self.exc = None

    async def get_entity(self, x):
        return SimpleNamespace(id=x)

    async def get_messages(self, ent, ids=None, **kw):
        return self.messages.get(ids)

    def add_event_handler(self, cb, event=None):
        self.handlers.append(cb)

    def remove_event_handler(self, cb, event=None):
        self.handlers.remove(cb)

    async def __call__(self, req):
        assert isinstance(req, functions.messages.TranscribeAudioRequest)
        self.requests.append(req.msg_id)
        if self.exc:
            raise self.exc
        for u in self.updates:  # приходят раньше ответа на запрос
            for h in self.handlers:
                await h(u)
        return self.reply


@pytest.fixture
def fake(monkeypatch):
    f = FakeClient()
    monkeypatch.setattr(app, "clients", {"main": f})
    monkeypatch.setattr(media, "TRANSCRIBE_WAIT_S", 0.05)
    return f


async def _run(mid, **kw):
    return json.loads(await media.transcribe_voice(chat_id=555, message_id=mid, **kw))


@pytest.mark.parametrize("mid,kind,duration", [(2, "voice", 7), (3, "video_note", 9)])
async def test_text(fake, mid, kind, duration):
    r = await _run(mid)
    assert (r["type"], r["duration"], r["text"], r["pending"]) == (kind, duration, "привет", False)
    assert fake.handlers == []


async def test_pending_waits_for_own_final_update(fake):
    fake.reply = types.messages.TranscribedAudio(transcription_id=10, text="при", pending=True)
    fake.updates = [_upd(99, "чужое"), _upd(10, "привет, ка", True), _upd(10, "привет, как дела")]
    r = await _run(2)
    assert (r["text"], r["pending"]) == ("привет, как дела", False)


async def test_pending_timeout_returns_partial(fake):
    fake.reply = types.messages.TranscribedAudio(transcription_id=10, text="", pending=True)
    fake.updates = [_upd(10, "начало", True)]
    r = await _run(2)
    assert (r["text"], r["pending"]) == ("начало", True)
    assert fake.handlers == []


async def test_secret_masked(fake):
    fake.reply = types.messages.TranscribedAudio(transcription_id=10, text="glpat-" + "Ab3dEf6hIj9kLm2nOp5q")
    assert "Ab3dEf6h" not in (await _run(2))["text"]


@pytest.mark.parametrize("mid,code", [(1, "sensitive_message"), (4, "unsupported_type"), (5, "no_media"), (9, "not_found")])
async def test_refused_before_request(fake, mid, code):
    assert (await _run(mid))["error"]["code"] == code
    assert fake.requests == []


async def test_handler_removed_on_error(fake):
    fake.exc = RuntimeError("x")
    assert "error" in await _run(2)
    assert fake.handlers == []


async def test_account_required(fake, monkeypatch):
    monkeypatch.setattr(app, "clients", {"a": fake, "b": fake})
    assert (await _run(2))["error"]["code"] == "account_required"


def test_registered_readonly():
    t = next(x for x in asyncio.run(app.mcp.list_tools()) if x.name == "transcribe_voice")
    assert t.annotations.readOnlyHint is True


async def test_too_long(fake):
    fake.exc = tg_errors.BadRequestError(None, "MSG_VOICE_TOO_LONG")
    assert (await _run(2))["error"]["code"] == "too_long"
    fake.exc = tg_errors.BadRequestError(None, "TRANSCRIPTION_FAILED")
    assert (await _run(2))["error"]["code"] == "telegram"
