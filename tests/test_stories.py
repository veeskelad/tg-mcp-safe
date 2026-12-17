"""Сторис без сети: формат, дозапрос сокращённых, стражи, ничего не отмечается просмотренным."""
import base64
import datetime as dt
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.types import ImageContent, TextContent
from telethon import functions
from telethon.tl import types

from tg_mcp_safe import app, serialize, video
from tg_mcp_safe.guard.files import FileGuard
import tg_mcp_safe.tools  # noqa: F401
from tg_mcp_safe.tools import media, stories

JPEG = b"\xff\xd8\xff\xe0" + b"jpeg" * 20
D = dt.datetime(2026, 12, 17, 10, 0, tzinfo=dt.timezone.utc)
USER = types.User(id=555, first_name="Аня", username="anya", access_hash=1)
TOKEN = "glpat-" + "Ab3dEf6hIj9kLm2nOp5q"


def _photo():
    return types.MessageMediaPhoto(photo=types.Photo(id=1, access_hash=1, file_reference=b"", date=D, sizes=[], dc_id=1))


def _video(size=1000, duration=6.0):
    return types.MessageMediaDocument(document=types.Document(
        id=2, access_hash=1, file_reference=b"", date=D, mime_type="video/mp4", size=size, dc_id=1,
        attributes=[types.DocumentAttributeVideo(duration=duration, w=720, h=1280)]))


def _story(sid, media, caption="", **kw):
    return types.StoryItem(id=sid, date=D, expire_date=D, media=media, caption=caption, public=True, **kw)


STORIES = {
    1: _story(1, _photo(), "идея для ролика", entities=[types.MessageEntityTextUrl(0, 4, "https://example.com/a")],
              media_areas=[types.MediaAreaUrl(coordinates=None, url="https://shop.example/x"),
                           types.MediaAreaVenue(coordinates=None, geo=None, title="Кафе", address="Бангкок",
                                                provider="", venue_id="", venue_type="")],
              views=types.StoryViews(views_count=12, reactions_count=3)),
    2: _story(2, _video()),
    3: _story(3, _photo(), "deploy " + TOKEN),
    4: _story(4, _video(size=50 * 1024 * 1024)),
}


class FakeClient:
    def __init__(self):
        self.requests, self.downloads = [], []
        self.payload = {1: JPEG, 2: b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64}

    async def get_entity(self, x):
        return USER

    async def get_messages(self, ent, ids=None, **kw):
        return MSGS.get(ids)

    async def get_input_entity(self, peer):
        if getattr(peer, "channel_id", None) == 404:
            raise ValueError("Could not find the input entity")
        return types.InputPeerUser(555, 1)

    async def __call__(self, req):
        self.requests.append(req)
        if isinstance(req, functions.stories.GetStoriesByIDRequest):
            return SimpleNamespace(stories=[STORIES[i] for i in req.id if i in STORIES])
        if isinstance(req, functions.stories.GetPeerStoriesRequest):
            items = [types.StoryItemSkipped(id=1, date=D, expire_date=D), STORIES[2]]
            return SimpleNamespace(stories=SimpleNamespace(stories=items, max_read_id=1))
        if isinstance(req, functions.stories.GetPinnedStoriesRequest):
            return SimpleNamespace(stories=[STORIES[2], STORIES[1]], pinned_to_top=[2], count=5)
        if isinstance(req, functions.stories.GetAllStoriesRequest):
            ps = types.PeerStories(peer=types.PeerUser(555), max_read_id=1,
                                   stories=[types.StoryItemSkipped(id=1, date=D, expire_date=D),
                                            types.StoryItemSkipped(id=2, date=D, expire_date=D)])
            return types.stories.AllStories(count=1, state="st1", peer_stories=[ps], chats=[], users=[USER],
                                            stealth_mode=types.StoriesStealthMode(), has_more=True)
        raise AssertionError(f"неожиданный запрос {type(req).__name__}")

    async def download_media(self, m, file=None, thumb=None):
        self.downloads.append((m, file, thumb))
        if getattr(m, "id", None) == 14:
            return JPEG
        sid = next((k for k, s in STORIES.items() if s.media is m), None)
        if thumb is not None:
            return JPEG
        data = self.payload.get(sid)
        if file is bytes:
            return data
        Path(file).write_bytes(data)
        return file


def _msg(mid, media):
    return SimpleNamespace(id=mid, sender_id=555, chat_id=555, peer_id=None, message="", media=media,
                           reply_markup=None)


MSGS = {
    10: _msg(10, types.MessageMediaStory(peer=types.PeerUser(555), id=1, story=None)),
    11: _msg(11, types.MessageMediaStory(peer=types.PeerUser(555), id=3, story=STORIES[3])),
    12: _msg(12, _video()),
    13: _msg(13, types.MessageMediaStory(peer=types.PeerChannel(404), id=1, story=None)),
    14: _msg(14, types.MessageMediaDocument(document=types.Document(
        id=3, access_hash=1, file_reference=b"", date=D, mime_type="image/gif", size=len(JPEG), dc_id=1,
        attributes=[types.DocumentAttributeAnimated(), types.DocumentAttributeFilename("a.gif")]))),
}


@pytest.fixture
def env(tmp_path, monkeypatch):
    fake = FakeClient()
    monkeypatch.setattr(app, "clients", {"main": fake})
    monkeypatch.setattr(app, "files", FileGuard([], str(tmp_path / "dl")))
    monkeypatch.setattr(video, "frames", lambda data, duration=None, n=4: ([JPEG, JPEG], None))
    return fake


def _meta(blocks):
    assert isinstance(blocks[0], TextContent)
    return json.loads(blocks[0].text)


def _json(text):
    return json.loads(text)


def test_module_never_marks_seen():
    src = Path(stories.__file__).read_text()
    code = re.sub(r'""".*?"""', "", src, flags=re.S)
    assert "ReadStories" not in code and "IncrementStoryViews" not in code


async def test_feed_lists_peers_with_unseen(env):
    out = _json(await stories.get_stories_feed())
    item = out["items"][0]
    assert item["id"] == 555 and item["username"] == "anya"
    assert item["story_ids"] == [1, 2] and item["unseen_ids"] == [2]
    assert out["next"] == "st1"
    assert not any(isinstance(r, functions.stories.GetStoriesByIDRequest) for r in env.requests)


async def test_list_active_fills_skipped(env):
    out = _json(await stories.list_stories(chat_id="anya"))
    s1, s2 = out["items"]
    assert s1["caption"] == "идея для ролика" and s1["seen"] is True and s2["seen"] is False
    assert s1["links"] == ["https://example.com/a"]
    assert {"type": "link", "url": "https://shop.example/x"} in s1["areas"]
    assert {"type": "venue", "title": "Кафе", "address": "Бангкок"} in s1["areas"]
    assert s1["views"] == {"views": 12, "reactions": 3}
    assert s2["media_type"] == "video" and s2["duration"] == 6.0
    by_id = [r for r in env.requests if isinstance(r, functions.stories.GetStoriesByIDRequest)]
    assert by_id and by_id[0].id == [1]


async def test_list_pinned_marks_top_and_pages(env):
    out = _json(await stories.list_stories(chat_id="anya", source="pinned", limit=2))
    assert out["items"][0]["pinned_to_top"] is True
    assert out["next"] == 1


async def test_list_bad_source(env):
    assert _json(await stories.list_stories(chat_id="anya", source="all"))["error"]["code"] == "bad_request"


async def test_caption_secret_masked_in_list(env):
    out = await stories.list_stories(chat_id="anya", source="pinned")
    assert TOKEN not in out


async def test_photo_story_returns_image(env):
    blocks = await stories.get_story_content(chat_id="anya", story_id=1)
    meta = _meta(blocks)
    assert meta["story_id"] == 1 and meta["media_type"] == "photo"
    assert isinstance(blocks[1], ImageContent) and base64.b64decode(blocks[1].data) == JPEG


async def test_video_story_returns_frames(env):
    blocks = await stories.get_story_content(chat_id="anya", story_id=2)
    meta = _meta(blocks)
    assert meta["frames"] == 2 and len(blocks) == 3


async def test_big_video_story_falls_back_to_thumbnail(env):
    blocks = await stories.get_story_content(chat_id="anya", story_id=4)
    meta = _meta(blocks)
    assert meta["thumbnail_only"] is True and meta["frames"] == 1
    assert all(d[1] is bytes and d[2] == -1 for d in env.downloads)


async def test_secret_story_denied_without_download(env):
    blocks = await stories.get_story_content(chat_id="anya", story_id=3)
    assert _meta(blocks)["error"]["code"] == "sensitive_story"
    assert TOKEN not in blocks[0].text and env.downloads == []
    out = _json(await stories.download_story(chat_id="anya", story_id=3))
    assert out["error"]["code"] == "sensitive_story"


async def test_missing_story(env):
    assert _meta(await stories.get_story_content(chat_id="anya", story_id=99))["error"]["code"] == "not_found"


async def test_download_story_into_download_dir(env, tmp_path):
    out = _json(await stories.download_story(chat_id="anya", story_id=1, file_path="../../etc/x"))
    assert out["ok"] and Path(out["path"]).parent == (tmp_path / "dl").resolve()
    assert Path(out["path"]).read_bytes() == JPEG


async def test_shared_story_in_message_opens(env):
    blocks = await media.get_media_content(chat_id=555, message_id=10)
    meta = _meta(blocks)
    assert meta["story_id"] == 1 and isinstance(blocks[1], ImageContent)


async def test_shared_story_with_secret_denied(env):
    blocks = await media.get_media_content(chat_id=555, message_id=11)
    assert _meta(blocks)["error"]["code"] == "sensitive_story"


async def test_message_video_returns_frames(env):
    blocks = await media.get_media_content(chat_id=555, message_id=12)
    meta = _meta(blocks)
    assert meta["frames"] == 2 and meta["type"] == "video"
    blocks = await media.get_media_content(chat_id=555, message_id=12, mode="base64")
    assert _meta(blocks)["error"]["code"] == "unsupported_type"


def test_serialize_story_media_and_reply():
    msg = types.Message(id=5, peer_id=types.PeerUser(555), date=D, message="круто",
                        media=types.MessageMediaStory(peer=types.PeerUser(555), id=7),
                        reply_to=types.MessageReplyStoryHeader(peer=types.PeerUser(555), story_id=7))
    d = serialize.message(msg, with_sender=False)
    assert d["media"] == {"type": "story", "peer_id": 555, "story_id": 7}
    assert d["reply_to_story"] == {"peer_id": 555, "story_id": 7}


async def test_pinned_page_of_only_top_stories_still_pages(env, monkeypatch):
    async def call(req):
        return SimpleNamespace(stories=[STORIES[2]], pinned_to_top=[2], count=50)
    monkeypatch.setattr(FakeClient, "__call__", lambda self, req: call(req))
    out = _json(await stories.list_stories(chat_id="anya", source="pinned", limit=1))
    assert out["next"] == stories.MAX_STORY_ID


async def test_shared_story_unknown_owner_is_not_found(env):
    blocks = await media.get_media_content(chat_id=555, message_id=13)
    assert _meta(blocks)["error"]["code"] == "not_found"


async def test_real_gif_stays_inline_image(env):
    blocks = await media.get_media_content(chat_id=555, message_id=14)
    assert isinstance(blocks[1], ImageContent) and _meta(blocks)["mime"] == "image/gif"
