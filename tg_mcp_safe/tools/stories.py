"""Сторис: лента, сторис человека или канала, картинка и кадры видео, сохранение файла.

Ни один инструмент не отмечает сторис просмотренной: Telegram учитывает просмотр
только через stories.readStories и stories.incrementStoryViews, здесь их нет
(тест проверяет это по тексту модуля).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
from pathlib import Path
from typing import Any

from mcp.types import ImageContent
from telethon import functions, types, utils

from .. import app, video
from ..app import Rich, client, tool
from ..guard import redact
from ..guard.errors import GuardError
from ..guard.messages import deny_story_if_sensitive
from ..serialize import entity, resolve

SOURCES = ("active", "pinned", "archive")
MAX_PAGE = 100
MAX_STORY_ID = 2**31 - 1
MAX_PHOTO_BYTES = 5 * 1024 * 1024
MAX_VIDEO_BYTES = 20 * 1024 * 1024  # видео читается в память только ради кадров и сразу отпускается
_INLINE_IMAGES = {"image/jpeg", "image/png", "image/gif", "image/webp"}


# ---------------------------------------------------------------- формат

def _doc(media: Any) -> Any:
    d = getattr(media, "document", None)
    return d if isinstance(d, types.Document) else None


def media_fields(media: Any) -> dict:
    if isinstance(media, types.MessageMediaPhoto):
        return {"media_type": "photo"}
    d = _doc(media)
    if d is None:
        return {"media_type": type(media).__name__.replace("MessageMedia", "").lower()} if media is not None else {}
    for a in d.attributes:
        if isinstance(a, types.DocumentAttributeVideo):
            return {"media_type": "video", "duration": a.duration, "size": d.size}
    return {"media_type": "document", "mime": d.mime_type, "size": d.size}


def _audience(s: Any) -> str:
    if s.public:
        return "public"
    if s.close_friends:
        return "close_friends"
    if s.selected_contacts:
        return "selected_contacts"
    if s.contacts:
        return "contacts"
    return "private"


def _areas(s: Any) -> list[dict]:
    out = []
    for a in getattr(s, "media_areas", None) or []:
        if isinstance(a, types.MediaAreaUrl):
            out.append({"type": "link", "url": a.url})
        elif isinstance(a, types.MediaAreaVenue):
            out.append({"type": "venue", "title": a.title, "address": a.address})
        elif isinstance(a, types.MediaAreaGeoPoint):
            addr = a.address
            out.append({"type": "geo", "lat": getattr(a.geo, "lat", None), "long": getattr(a.geo, "long", None),
                        "address": ", ".join(x for x in (getattr(addr, "street", None), getattr(addr, "city", None),
                                                         getattr(addr, "country_iso2", None)) if x) or None})
        elif isinstance(a, types.MediaAreaChannelPost):
            out.append({"type": "channel_post", "channel_id": utils.get_peer_id(types.PeerChannel(a.channel_id)),
                        "message_id": a.msg_id})
        elif isinstance(a, types.MediaAreaSuggestedReaction):
            out.append({"type": "reaction", "emoji": getattr(a.reaction, "emoticon", None)})
        elif isinstance(a, types.MediaAreaWeather):
            out.append({"type": "weather", "emoji": a.emoji, "temperature_c": a.temperature_c})
        elif isinstance(a, types.MediaAreaStarGift):
            out.append({"type": "gift", "slug": a.slug})
    return out


def story(s: Any, max_read_id: int | None = None) -> dict:
    """Одна сторис для агента. Подпись — пользовательский текст, маскируется на выходе."""
    if isinstance(s, types.StoryItemDeleted):
        return {"id": s.id, "deleted": True}
    d: dict[str, Any] = {"id": s.id, "date": getattr(s, "date", None), "expire_date": getattr(s, "expire_date", None)}
    if max_read_id is not None:
        d["seen"] = s.id <= max_read_id
    if isinstance(s, types.StoryItemSkipped):
        d["details_unavailable"] = True
        return d
    d.update(media_fields(s.media))
    if s.caption:
        d["caption"] = redact.redact(s.caption)
    links = sorted({e.url for e in (s.entities or []) if isinstance(e, types.MessageEntityTextUrl)})
    if links:
        d["links"] = links[:20]
    areas = _areas(s)
    if areas:
        d["areas"] = areas
    d["audience"] = _audience(s)
    for flag in ("pinned", "edited", "noforwards", "out"):
        if getattr(s, flag, False):
            d[flag] = True
    f = s.fwd_from
    if f is not None:
        d["forwarded_from"] = {"chat_id": utils.get_peer_id(f.from_) if f.from_ else None,
                               "name": f.from_name, "story_id": f.story_id}
    v = s.views
    if v is not None:
        d["views"] = {k: x for k, x in (("views", v.views_count), ("forwards", v.forwards_count),
                                        ("reactions", v.reactions_count)) if x is not None}
    return d


# ---------------------------------------------------------------- получение

async def _fill_skipped(cl: Any, peer: Any, items: list) -> list:
    """Лента и списки отдают сторис сокращённо (StoryItemSkipped): дозапрашиваем по id."""
    ids = [s.id for s in items if isinstance(s, types.StoryItemSkipped)]
    if not ids:
        return items
    got = await cl(functions.stories.GetStoriesByIDRequest(peer=peer, id=ids))
    full = {s.id: s for s in got.stories}
    return [full.get(s.id, s) if isinstance(s, types.StoryItemSkipped) else s for s in items]


async def fetch_story(cl: Any, peer: Any, story_id: int) -> Any:
    if not isinstance(story_id, int) or isinstance(story_id, bool) or story_id <= 0:
        raise GuardError("bad_request", "story_id — положительное число")
    got = await cl(functions.stories.GetStoriesByIDRequest(peer=peer, id=[story_id]))
    for s in got.stories:
        if s.id == story_id and isinstance(s, types.StoryItem):
            return s
    raise GuardError("not_found", "сторис не найдена: истекла, удалена или скрыта от этого аккаунта")


def _peer_id(ent: Any) -> int:
    return ent.id if isinstance(ent, types.User) else utils.get_peer_id(ent)


async def story_content(cl: Any, peer_id: Any, s: Any) -> Rich:
    """Фото сторис — блоком image, видео — кадрами; подпись и метаданные — JSON."""
    deny_story_if_sensitive(s, "get_story_content")
    meta: dict[str, Any] = {"chat_id": peer_id, "story_id": s.id, **story(s)}
    m = s.media
    blocks: list = []
    raw = b""
    if isinstance(m, types.MessageMediaPhoto):
        raw = await cl.download_media(m, file=bytes) or b""
        if not raw:
            raise GuardError("download_failed", "Telegram не отдал файл")
        if len(raw) > MAX_PHOTO_BYTES:
            raise GuardError("too_large", "картинка больше 5 МБ: используйте download_story")
        blocks.append(ImageContent(type="image", data=base64.b64encode(raw).decode(), mimeType="image/jpeg"))
    elif meta.get("media_type") == "video":
        shots, note = [], None
        doc = _doc(m)
        if doc.size and doc.size <= MAX_VIDEO_BYTES:
            data = await cl.download_media(m, file=bytes) or b""
            meta["sha256"] = hashlib.sha256(data).hexdigest()
            shots, note = await asyncio.to_thread(video.frames, data, meta.get("duration"))
        else:
            note = "видео больше 20 МБ: кадры не извлекаются"
        if not shots:
            thumb = await cl.download_media(m, file=bytes, thumb=-1)
            if thumb:
                shots = [thumb]
                meta["thumbnail_only"] = True
        if note:
            meta["note"] = note
        meta["frames"] = len(shots)
        blocks += [ImageContent(type="image", data=base64.b64encode(x).decode(), mimeType="image/jpeg") for x in shots]
        raw = b"".join(shots)
    else:
        meta["note"] = "в сторис нет фото или видео"
    return Rich(meta, blocks, raw=raw)


async def save_story(cl: Any, peer_id: Any, s: Any, file_path: str | None) -> dict:
    deny_story_if_sensitive(s, "download_story")
    m = s.media
    if isinstance(m, types.MessageMediaPhoto):
        ext = ".jpg"
    elif _doc(m) is not None:
        ext = ".mp4" if (_doc(m).mime_type or "").startswith("video/") else ""
    else:
        raise GuardError("no_media", "в сторис нет фото или видео")
    default = f"story_{abs(int(peer_id))}_{s.id}{ext}"
    requested = file_path
    if requested and ext and not Path(requested).suffix:
        requested += ext
    target = app.files.download_target(requested, default)
    dl_dir = app.files.download_dir
    downloaded = await cl.download_media(m, file=str(target))
    if not downloaded:
        raise GuardError("download_failed", "Telegram не отдал файл")
    final = Path(os.path.realpath(downloaded))
    if dl_dir is None or not (final.parent == dl_dir or dl_dir in final.parents):
        try:
            final.unlink()
        except OSError:
            pass
        raise GuardError("outside_download_dir", "файл оказался вне папки загрузок и удалён")
    return {"ok": True, "chat_id": peer_id, "story_id": s.id, "path": str(final), "size": final.stat().st_size}


# ---------------------------------------------------------------- инструменты

@tool(readonly=True)
async def get_stories_feed(hidden: bool = False, cursor: str = None, account: str = None) -> str:
    """List contacts and channels with active stories, like the story bar in the app. Nothing is marked as seen.
    hidden=true lists the ones you hid. Returns JSON: items (chat, story_ids, unseen_ids, latest_date), next cursor.
    Pass a chat id to list_stories or get_story_content."""
    cl = client(account)
    res = await cl(functions.stories.GetAllStoriesRequest(next=bool(cursor) or None, hidden=bool(hidden) or None,
                                                          state=cursor or None))
    if isinstance(res, types.stories.AllStoriesNotModified):
        return {"items": [], "next": None}
    ents = {}
    for e in list(res.users) + list(res.chats):
        ents[utils.get_peer_id(e)] = e
    items = []
    for ps in res.peer_stories:
        pid = utils.get_peer_id(ps.peer)
        read = ps.max_read_id or 0
        ids = [s.id for s in ps.stories]
        rec = entity(ents.get(pid)) or {"id": pid}
        rec.update({"story_ids": ids, "unseen_ids": [i for i in ids if i > read],
                    "latest_date": max((s.date for s in ps.stories if getattr(s, "date", None)), default=None)})
        items.append(rec)
    return {"items": items, "next": res.state if res.has_more else None}


@tool(readonly=True)
async def list_stories(chat_id: int | str, source: str = "active", limit: int = 20, offset_id: int = 0,
                       account: str = None) -> str:
    """List stories of a user or channel ("me" for your own) without marking them as seen.
    source: active (not expired), pinned (kept on the profile) or archive (yours or a channel you manage).
    Returns JSON: items (id, date, media_type, caption, links, areas, audience, views, seen), next offset_id."""
    src = (source or "active").strip().lower()
    if src not in SOURCES:
        raise GuardError("bad_request", "source: active, pinned или archive")
    if not 1 <= limit <= MAX_PAGE:
        raise GuardError("bad_request", f"limit от 1 до {MAX_PAGE}")
    if offset_id < 0:
        raise GuardError("bad_request", "offset_id не может быть отрицательным")
    cl = client(account)
    ent = await resolve(cl, chat_id)
    nxt = None
    read = None
    top: set[int] = set()
    if src == "active":
        res = await cl(functions.stories.GetPeerStoriesRequest(peer=ent))
        items = list(res.stories.stories)
        read = res.stories.max_read_id or 0
    else:
        req = functions.stories.GetPinnedStoriesRequest if src == "pinned" else functions.stories.GetStoriesArchiveRequest
        res = await cl(req(peer=ent, offset_id=offset_id, limit=limit))
        items = list(res.stories)
        top = set(getattr(res, "pinned_to_top", None) or [])
        rest = [s.id for s in items if not (offset_id == 0 and s.id in top)]
        if items and len(items) >= limit:
            # Первая страница начинается с закреплённых наверху, их id не по порядку.
            # Если на ней только они, следующая страница — с самой новой из остальных.
            nxt = min(rest) if rest else MAX_STORY_ID
    items = await _fill_skipped(cl, ent, items)
    out = []
    for s in items:
        rec = story(s, read)
        if s.id in top:
            rec["pinned_to_top"] = True
        out.append(rec)
    return {"chat_id": _peer_id(ent), "source": src, "items": out, "next": nxt}


@tool(readonly=True, rich=True, fan_out=False)
async def get_story_content(chat_id: int | str, story_id: int, account: str = None) -> str:
    """Look at one story without marking it as seen: a photo returns as an image, a video as up to 4 still frames
    (no sound). Returns JSON: caption, links, areas, media_type, frames, then the image blocks."""
    cl = client(account)
    ent = await resolve(cl, chat_id)
    s = await fetch_story(cl, ent, story_id)
    return await story_content(cl, _peer_id(ent), s)


@tool(destructive=True)
async def download_story(chat_id: int | str, story_id: int, file_path: str | None = None, account: str = None) -> str:
    """Save a story's photo or video into the server's download folder without marking it as seen
    (file_path is only a file name hint). Returns JSON: path, size."""
    cl = client(account)
    ent = await resolve(cl, chat_id)
    s = await fetch_story(cl, ent, story_id)
    return await save_story(cl, _peer_id(ent), s, file_path)
