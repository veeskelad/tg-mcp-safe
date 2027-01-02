"""Медиа: отправка файлов из серверных папок, скачивание в папку загрузок, стикеры, GIF."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import logging
import mimetypes
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

from mcp.types import ImageContent, TextContent
from telethon import errors as tg_errors, events, functions, types, utils

from .. import app, uploads, video
from ..app import Rich, client, tool
from ..guard import redact
from ..guard.files import SIGNATURE_LEN, _TEXT_EXT, check_name, clean_name, sniff_signature
from ..guard.errors import GuardError
from ..guard.messages import check_outgoing, deny_if_sensitive, is_service_sender
from ..serialize import media as media_info, resolve

log = logging.getLogger(__name__)


# Документы GIF из последнего поиска: send_gif берёт отсюда access_hash.
_gif_cache: dict[int, Any] = {}
_GIF_CACHE_MAX = 500


def _ids(sent: Any) -> dict:
    if isinstance(sent, (list, tuple)):
        return {"message_ids": [getattr(m, "id", None) for m in sent]}
    return {"message_id": getattr(sent, "id", None)}


def _media_ext(msg: Any) -> str:
    m = getattr(msg, "media", None)
    if isinstance(m, types.MessageMediaPhoto):
        return ".jpg"
    doc = getattr(m, "document", None)
    for a in getattr(doc, "attributes", []) or []:
        fn = getattr(a, "file_name", None)
        if fn and Path(fn).suffix:
            return Path(fn).suffix.lower()
    mime = getattr(doc, "mime_type", None)
    if mime:
        ext = mimetypes.guess_extension(mime) or ""
        if mime == "audio/ogg":
            ext = ".ogg"
        return ext
    return ""


def _media_name(msg: Any) -> str | None:
    doc = getattr(getattr(msg, "media", None), "document", None)
    for a in getattr(doc, "attributes", []) or []:
        fn = getattr(a, "file_name", None)
        if fn:
            return fn
    return None


async def _get_message(cl: Any, chat_id: int | str, message_id: int) -> tuple[Any, Any]:
    ent = await resolve(cl, chat_id)
    msg = await cl.get_messages(ent, ids=message_id)
    if msg is None:
        raise GuardError("not_found", "сообщение не найдено")
    return ent, msg



_VIDEO_EXT = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi"}


def _is_video_path(path: Path) -> bool:
    mime = mimetypes.guess_type(path.name)[0] or ""
    return mime.startswith("video/") or path.suffix.lower() in _VIDEO_EXT


def check_reply_to(reply_to: Any) -> int | None:
    """id сообщения или темы форума: файл уходит ответом на него, в форуме — в эту тему."""
    if reply_to is None:
        return None
    if isinstance(reply_to, bool) or not isinstance(reply_to, int) or reply_to <= 0:
        raise GuardError("bad_request", "reply_to: положительный id сообщения или темы")
    return reply_to


MAX_BASE64_UPLOAD = 1024 * 1024


def _sniff(data: bytes) -> str | None:
    ext = sniff_signature(data)
    if ext:
        return ext
    if b"\x00" not in data:
        try:
            data.decode("utf-8")
            return ".txt"
        except UnicodeDecodeError:
            return None
    return None


def stage_base64(b64: str, filename: str, tmp: str) -> Path:
    """Проверить присланный base64 и положить во временную папку под чистым именем.

    Лимит 1 МБ после декодирования, тип по содержимому (картинка, PDF, mp4, текст UTF-8),
    имя без путей и с расширением по типу, текст и PDF проверяются на креды.
    """
    if not isinstance(b64, str) or not b64.strip():
        raise GuardError("bad_request", "пустой base64")
    if len(b64) > (MAX_BASE64_UPLOAD * 4) // 3 + 1024:
        raise GuardError("too_large", "base64 больше 1 МБ после декодирования")
    try:
        data = base64.b64decode("".join(b64.split()), validate=True)
    except (ValueError, TypeError):
        raise GuardError("bad_request", "base64 не декодируется") from None
    if not data:
        raise GuardError("bad_request", "пустой файл")
    if len(data) > MAX_BASE64_UPLOAD:
        raise GuardError("too_large", "файл больше 1 МБ: для base64 предел 1 МБ")
    return stage_bytes(data, filename, tmp)


def _safe_name(filename: str | None, ext: str) -> str:
    """Чистое имя с расширением по содержимому; имя, похожее на файл с секретами, — отказ."""
    check_name(Path(str(filename or "file").replace("\\", "/")).name)  # до очистки: «.env» не должно стать «env.txt»
    name = clean_name(filename or "file")
    stem, given = Path(name).stem or "file", Path(name).suffix.lower()
    if ext == ".txt" and given in _TEXT_EXT and given:
        ext = given
    if ext == ".jpg" and given == ".jpeg":
        ext = ".jpeg"
    name = stem + ext
    check_name(name)
    return name


def stage_upload(src: Path, filename: str | None, tmp: str) -> Path:
    """Файл create_upload под чистым именем. MP4 уходит с диска по ссылке, без чтения в память;
    остальные типы (до 20 МБ) читаются и проходят stage_bytes с проверкой на креды."""
    with open(src, "rb") as f:
        ext = sniff_signature(f.read(SIGNATURE_LEN))
    if ext != ".mp4":
        if src.stat().st_size > uploads.MAX_UPLOAD:
            raise GuardError("too_large", "больше 20 МБ принимаются только MP4")
        return stage_bytes(src.read_bytes(), filename, tmp)
    path = Path(tmp) / _safe_name(filename, ext)
    path.symlink_to(src.resolve())
    return path


def stage_bytes(data: bytes, filename: str | None, tmp: str) -> Path:
    """Общая проверка присланного файла (base64 или create_upload): тип по содержимому, чистое имя, креды."""
    ext = _sniff(data)
    if ext is None:
        raise GuardError("unsupported_type", "принимаются только JPEG, PNG, GIF, WebP, PDF, MP4 и текст UTF-8")
    if ext in _TEXT_EXT and len(data) > MAX_BASE64_UPLOAD:
        raise GuardError("too_large", "текстовый файл больше 1 МБ не проверить на креды")
    name = _safe_name(filename, ext)
    ext = Path(name).suffix
    text = None
    if ext == ".pdf":
        text, _, err = _pdf_text(data)
        if text is None:
            raise GuardError("unscannable", "PDF не проверить на креды (зашифрован или битый)")
    elif ext in _TEXT_EXT:
        text = data.decode("utf-8")
    if text:
        findings = redact.detect(text)
        if findings:
            raise GuardError("file_contains_secret", "в файле найдены креды: " + ", ".join(findings))
    path = Path(tmp) / name
    path.write_bytes(data)
    return path


async def _send_one(cl: Any, ent: Any, path: Path, caption: str | None, reply_to: int | None = None,
                    as_document: bool = False) -> Any:
    """Видео уходит с размерами, длительностью и превью; as_document — любой файл документом, без них.

    Без hachoir Telethon ставит видео DocumentAttributeVideo(0, 1, 1), и Telegram на телефоне
    растягивает кадр. Если ffprobe не разобрал файл, отправляем как раньше.
    """
    rt = {"reply_to": reply_to} if reply_to else {}
    if as_document:
        return await cl.send_file(ent, str(path), caption=caption, force_document=True, **rt)
    if not _is_video_path(path):
        return await cl.send_file(ent, str(path), caption=caption, **rt)
    meta = await asyncio.to_thread(video.probe, path)
    if meta is None:
        return await cl.send_file(ent, str(path), caption=caption, **rt)
    w, h, duration = meta
    attr = types.DocumentAttributeVideo(duration=duration, w=w, h=h, supports_streaming=True)
    tmp = tempfile.mkdtemp(prefix="tgmcp-thumb-")
    try:
        thumb = Path(tmp) / "thumb.jpg"
        has_thumb = await asyncio.to_thread(video.thumbnail, path, thumb)
        extra = {"thumb": str(thumb)} if has_thumb else {}
        return await cl.send_file(ent, str(path), caption=caption, attributes=[attr],
                                  supports_streaming=True, **extra, **rt)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def _send_paths(chat_id: int | str, paths: list[str], caption: str | None, account: str | None,
                      reply_to: int | None = None) -> dict:
    if not 2 <= len(paths) <= 10:
        raise GuardError("bad_request", "в альбоме должно быть от 2 до 10 файлов")
    check_outgoing(caption, field="подпись")
    reply_to = check_reply_to(reply_to)
    resolved = [str(app.files.resolve_upload(p)) for p in paths]
    cl = client(account)
    ent = await resolve(cl, chat_id)
    sent = await cl.send_file(ent, resolved, caption=caption, **({"reply_to": reply_to} if reply_to else {}))
    return {"ok": True, "chat_id": chat_id, "files": len(resolved), **_ids(sent)}


@tool(destructive=True)
async def send_file(chat_id: int | str, file_path: str | list[str] = None, caption: str = None, account: str = None,
                    reply_to: int = None, base64: str = None, filename: str = None, upload_id: str = None,
                    as_document: bool = False) -> str:
    """Send a file to a chat. Source is exactly one of: file_path (server's allowed folders; a list of 2-10 paths
    is sent as an album), base64 + filename (up to 1 MB decoded) or upload_id from create_upload (MP4 up to 500 MB
    by default, other types up to 20 MB). Accepted: JPEG/PNG/GIF/WebP/PDF/MP4/UTF-8 text, type is checked by content.
    as_document: send as a file without compression, video player attributes or preview (not for albums).
    Sending a large upload takes minutes and goes on if the call times out: retry says upload_busy while it runs,
    not_found after it is sent, so check the chat before uploading again.
    reply_to: message id to reply to, or a forum topic id to post into that topic.
    Returns JSON: ok, message_id(s)."""
    if sum(x is not None for x in (file_path, base64, upload_id)) != 1:
        raise GuardError("bad_request", "нужен ровно один источник: file_path, base64 или upload_id")
    if isinstance(file_path, list):
        if as_document:
            raise GuardError("bad_request", "as_document не работает для альбома: отправьте файлы по одному")
        return await _send_paths(chat_id, file_path, caption, account, reply_to)
    check_outgoing(caption, field="подпись")
    reply_to = check_reply_to(reply_to)
    if base64 is not None:
        tmp = tempfile.mkdtemp(prefix="tgmcp-b64-")
        try:
            path = stage_base64(base64, filename, tmp)
            cl = client(account)
            ent = await resolve(cl, chat_id)
            sent = await _send_one(cl, ent, path, caption, reply_to, as_document)
            return {"ok": True, "chat_id": chat_id, "file": path.name, **_ids(sent)}
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    if upload_id is not None:
        return await _send_uploads(chat_id, [upload_id], caption, account, reply_to, as_document)
    path = app.files.resolve_upload(file_path)
    cl = client(account)
    ent = await resolve(cl, chat_id)
    sent = await _send_one(cl, ent, Path(path), caption, reply_to, as_document)
    return {"ok": True, "chat_id": chat_id, "file": path.name, **_ids(sent)}


async def _send_uploads(chat_id: int | str, ids: list[str], caption: str | None, account: str | None,
                        reply_to: int | None, as_document: bool = False) -> dict:
    """Отправить файлы загрузок create_upload; загрузки удаляются только после успешной отправки."""
    if not ids or len(ids) > 10 or len(set(ids)) != len(ids):
        raise GuardError("bad_request", "upload_ids: от 1 до 10 разных id")
    check_outgoing(caption, field="подпись")
    reply_to = check_reply_to(reply_to)
    with uploads.hold(ids) as slots, tempfile.TemporaryDirectory(prefix="tgmcp-up-") as tmp:
        paths = []
        for i, slot in enumerate(slots):
            sub = Path(tmp) / str(i); sub.mkdir()
            paths.append(stage_upload(slot.path, slot.filename, str(sub)))
        cl = client(account)
        ent = await resolve(cl, chat_id)
        if len(paths) == 1:
            sent = await _send_one(cl, ent, paths[0], caption, reply_to, as_document)
        else:
            sent = await cl.send_file(ent, [str(p) for p in paths], caption=caption,
                                      **({"reply_to": reply_to} if reply_to else {}))
        for uid in ids:
            uploads.release(uid)
        out = {"ok": True, "chat_id": chat_id, **_ids(sent)}
        out["files" if len(paths) > 1 else "file"] = len(paths) if len(paths) > 1 else paths[0].name
        return out


@tool(destructive=True)
async def send_album(chat_id: int | str, file_paths: list[str] = None, caption: str = None, account: str = None,
                     reply_to: int = None, upload_ids: list[str] = None) -> str:
    """Send 2-10 photos/videos as one album: file_paths from the server's allowed folders or upload_ids from
    create_upload (exactly one of them). Caption shows on the first item.
    reply_to: message id to reply to, or a forum topic id to post into that topic. Returns JSON: ok, message_ids."""
    if (file_paths is None) == (upload_ids is None):
        raise GuardError("bad_request", "нужен ровно один источник: file_paths или upload_ids")
    if upload_ids is not None:
        if not isinstance(upload_ids, list) or not 2 <= len(upload_ids) <= 10:
            raise GuardError("bad_request", "в альбоме должно быть от 2 до 10 файлов")
        return await _send_uploads(chat_id, upload_ids, caption, account, reply_to)
    if not isinstance(file_paths, list):
        raise GuardError("bad_request", "file_paths должен быть списком")
    return await _send_paths(chat_id, file_paths, caption, account, reply_to)


@tool(idempotent=False, open_world=False)
async def create_upload(filename: str = None) -> str:
    """Get a one-time URL to upload one file (MP4 up to max_bytes_mp4, 500 MB by default; other types up to 20 MB)
    with HTTP PUT (raw bytes as the request body), e.g. curl -T file.mp4 "<url>". The URL works once; the PUT must
    start within 10 minutes, a large file may then take over an hour. Then pass upload_id to send_file (upload_id,
    as_document=true to send a video uncompressed) or send_album (upload_ids). The file is deleted after sending or
    1 hour after the upload. Returns JSON: upload_id, url, method, max_bytes, max_bytes_mp4, expires_in_sec."""
    return uploads.create(filename)


uploads.register(app.mcp)


@tool(destructive=True)
async def download_media(chat_id: int | str, message_id: int, file_path: str | None = None, account: str = None) -> str:
    """Download media of a message into the server's download folder (file_path is only a file name hint).
    Returns JSON: path, size, mime."""
    cl = client(account)
    _, msg = await _get_message(cl, chat_id, message_id)
    deny_if_sensitive(msg, "download_media")
    if not getattr(msg, "media", None):
        raise GuardError("no_media", "в сообщении нет медиа")
    if isinstance(msg.media, types.MessageMediaStory):
        from . import stories
        peer_id, st = await _message_story(cl, msg.media)
        return await stories.save_story(cl, peer_id, st, file_path)
    ext = _media_ext(msg)
    default = _media_name(msg) or f"msg_{message_id}{ext}"
    if not Path(default).suffix and ext:
        default += ext
    requested = file_path
    if requested and ext and not Path(requested).suffix:
        requested = requested + ext
    target = app.files.download_target(requested, default)
    dl_dir = app.files.download_dir
    downloaded = await cl.download_media(msg, file=str(target))
    if not downloaded:
        raise GuardError("download_failed", "Telegram не отдал файл")
    final = Path(os.path.realpath(downloaded))
    if dl_dir is None or not (final.parent == dl_dir or dl_dir in final.parents):
        try:
            final.unlink()
        except OSError:
            pass
        raise GuardError("outside_download_dir", "файл оказался вне папки загрузок и удалён")
    mime = getattr(getattr(msg.media, "document", None), "mime_type", None) or mimetypes.guess_type(final.name)[0]
    return {"ok": True, "path": str(final), "size": final.stat().st_size, "mime": mime}


# get_media_content: файл читается в память, на диск сервера не пишется.
MAX_CONTENT_BYTES = 5 * 1024 * 1024
MAX_BASE64_BYTES = 48 * 1024  # base64 модель переписывает в другой вызов: больше — дорого и ненадёжно
MAX_TEXT_CHARS = 20000
MAX_PDF_PAGES = 50
_INLINE_IMAGES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
_TEXT_MIMES = {"application/json", "application/xml", "application/x-yaml", "application/yaml"}

logging.getLogger("pypdf").setLevel(logging.ERROR)


# ponytail: только текст из XML внутри zip; таблицы плоско, формулы и картинки не читаем
_OFFICE = {".docx": ("word/document.xml",), ".pptx": ("ppt/slides/slide",), ".xlsx": ("xl/sharedStrings.xml",)}


def _office_text(data: bytes, name: str) -> tuple[str | None, str | None]:
    import re
    import zipfile
    prefixes = _OFFICE[Path(name).suffix.lower()]
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            parts = sorted((n for n in z.namelist() if n.startswith(prefixes) and n.endswith(".xml")),
                           key=lambda n: [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", n)])
            out = []
            for n in parts:
                xml = z.read(n).decode("utf-8", errors="replace")
                xml = re.sub(r"</(w:p|a:p|si)>", "\n", xml)
                out.append(re.sub(r"<[^>]+>", "", xml))
        import html as _html
        return _html.unescape("\n".join(out)).strip(), None
    except Exception as exc:  # noqa: BLE001 — битый файл не должен ронять ответ
        return None, f"текст документа не извлечь: {type(exc).__name__}"


async def _message_story(cl: Any, m: Any) -> tuple[int, Any]:
    """Сторис из сообщения (пересланная или упоминание): из самого медиа или запросом по id."""
    from . import stories
    peer_id = utils.get_peer_id(m.peer)
    if isinstance(m.story, types.StoryItem):
        return peer_id, m.story
    try:
        peer = await cl.get_input_entity(m.peer)
    except (ValueError, TypeError):
        raise GuardError("not_found", "автор сторис неизвестен аккаунту: найдите его через resolve_username "
                                      "или get_chat, затем get_story_content") from None
    return peer_id, await stories.fetch_story(cl, peer, m.id)


def _is_video(doc: Any) -> bool:
    """Видео, кружок или GIF-анимация Telegram (это mp4). Настоящий image/gif остаётся картинкой."""
    return (getattr(doc, "mime_type", None) or "").startswith("video/")


def _video_duration(doc: Any) -> float | None:
    for a in getattr(doc, "attributes", []) or []:
        if isinstance(a, types.DocumentAttributeVideo):
            return a.duration
    return None


def _content_kind(mime: str, name: str) -> str:
    if mime == "application/pdf" or name.lower().endswith(".pdf"):
        return "pdf"
    if Path(name).suffix.lower() in _OFFICE:
        return "office"
    if mime.startswith("image/"):
        return "image"
    if mime.startswith("text/") or mime in _TEXT_MIMES or (Path(name).suffix.lower() in _TEXT_EXT and Path(name).suffix):
        return "text"
    return "other"


def _pdf_text(data: bytes) -> tuple[str | None, int | None, str | None]:
    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            return None, None, "PDF зашифрован, текст не извлечь"
        pages = reader.pages
        parts = [(pg.extract_text() or "") for pg in list(pages)[:MAX_PDF_PAGES]]
        return "\n".join(parts).strip(), len(pages), None
    except Exception as exc:  # noqa: BLE001 — битый PDF не должен ронять ответ
        return None, None, f"текст PDF не извлечь: {type(exc).__name__}"


@tool(readonly=True, rich=True, fan_out=False)
async def get_media_content(chat_id: int | str, message_id: int, mode: str = "auto", account: str = None) -> str:
    """Read a message's file without saving it: images return as an image, videos as up to 4 still frames (no sound;
    for speech in voice messages and video notes use transcribe_voice),
    a shared story as its photo or frames, PDF/text files as extracted text.
    mode="base64" also returns the raw file (up to 48 KB) as base64 in the next block, e.g. for a Gmail attachment's content.
    Returns JSON: file_name, mime, size, sha256, text, pages, frames, base64."""
    if mode not in ("auto", "base64"):
        raise GuardError("bad_request", "mode: auto или base64")
    cl = client(account)
    _, msg = await _get_message(cl, chat_id, message_id)
    deny_if_sensitive(msg, "get_media_content")
    m = getattr(msg, "media", None)
    if not m:
        raise GuardError("no_media", "в сообщении нет медиа")
    if isinstance(m, types.MessageMediaStory):
        if mode != "auto":
            raise GuardError("unsupported_type", "сторис отдаётся только в режиме auto")
        from . import stories
        peer_id, st = await _message_story(cl, m)
        return await stories.story_content(cl, peer_id, st)
    if not isinstance(m, (types.MessageMediaPhoto, types.MessageMediaDocument)):
        raise GuardError("no_file", "в сообщении нет файла (ссылка, опрос, контакт или геоточка)")
    doc = getattr(m, "document", None)
    if doc is not None and _is_video(doc):
        if mode != "auto":
            raise GuardError("unsupported_type", "base64 для видео не отдаётся: используйте download_media")
        return await _video_content(cl, msg, chat_id, message_id, doc)
    if getattr(doc, "size", 0) and doc.size > MAX_CONTENT_BYTES:
        raise GuardError("too_large", "файл больше 5 МБ: используйте download_media")
    data = await cl.download_media(msg, file=bytes)
    if not data:
        raise GuardError("download_failed", "Telegram не отдал файл")
    if len(data) > MAX_CONTENT_BYTES:
        raise GuardError("too_large", "файл больше 5 МБ: используйте download_media")

    name = _media_name(msg) or f"msg_{message_id}{_media_ext(msg)}"
    mime = getattr(doc, "mime_type", None) if doc is not None else "image/jpeg"
    if not mime or mime == "application/octet-stream":
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    kind = _content_kind(mime, name)
    meta: dict[str, Any] = {
        "chat_id": chat_id, "message_id": message_id, "file_name": name, "mime": mime,
        "size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
    }
    if mode == "base64":
        if kind == "other":
            raise GuardError("unsupported_type", "base64 отдаётся только для картинок, PDF и текстовых файлов")
        if len(data) > MAX_BASE64_BYTES:
            raise GuardError("too_large_for_base64", "base64 отдаётся для файлов до 48 КБ")
    blocks: list = []
    text: str | None = None
    if kind == "pdf":
        text, pages, note = _pdf_text(data)
        meta["pages"] = pages
        if note:
            meta["note"] = note
    elif kind == "office":
        text, note = _office_text(data, name)
        if note:
            meta["note"] = note
    elif kind == "text" and b"\x00" not in data[:8192]:
        text = data.decode("utf-8", errors="replace")
    if text is not None:
        truncated = len(text) > MAX_TEXT_CHARS
        if mode == "auto":
            text = text[:MAX_TEXT_CHARS]  # маскировка квадратична на длинных словах: проверяем только то, что отдаём
        meta["text"] = text[:MAX_TEXT_CHARS]  # finalize замаскирует креды
        meta["text_truncated"] = truncated
    findings = redact.detect(text) if text else []
    if findings:
        meta["secrets_masked"] = findings
    if kind == "image" and mode == "auto" and mime in _INLINE_IMAGES:
        blocks.append(ImageContent(type="image", data=base64.b64encode(data).decode(), mimeType=mime))

    if mode == "base64":
        if kind == "pdf" and text is None:
            raise GuardError("unscannable", "PDF не проверить на креды (зашифрован или битый): base64 не отдаётся")
        if findings:
            raise GuardError("file_contains_secret", "в файле найдены креды: " + ", ".join(findings))
        meta["base64"] = "следующий блок: содержимое файла в base64 целиком, без пробелов и переносов"
        blocks.append(TextContent(type="text", text=base64.b64encode(data).decode()))
    return Rich(meta, blocks, raw=data)


async def _video_content(cl: Any, msg: Any, chat_id: Any, message_id: int, doc: Any) -> Rich:
    """Видео, кружок или GIF: до 4 кадров; большое или нераспознанное — миниатюра Telegram."""
    from . import stories
    meta: dict[str, Any] = {"chat_id": chat_id, "message_id": message_id, **(media_info(msg) or {})}
    shots: list[bytes] = []
    note = None
    if doc.size and doc.size <= stories.MAX_VIDEO_BYTES:
        data = await cl.download_media(msg, file=bytes) or b""
        meta["sha256"] = hashlib.sha256(data).hexdigest()
        shots, note = await asyncio.to_thread(video.frames, data, _video_duration(doc))
    else:
        note = "видео больше 20 МБ: кадры не извлекаются"
    if not shots:
        thumb = await cl.download_media(msg, file=bytes, thumb=-1)
        if thumb:
            shots = [thumb]
            meta["thumbnail_only"] = True
    if note:
        meta["note"] = note
    meta["frames"] = len(shots)
    blocks = [ImageContent(type="image", data=base64.b64encode(x).decode(), mimeType="image/jpeg") for x in shots]
    return Rich(meta, blocks, raw=b"".join(shots))


# Telegram отдаёт длинную расшифровку частями: первый ответ с pending, дальше UpdateTranscribedAudio.
TRANSCRIBE_WAIT_S = 45.0


@tool(readonly=True, fan_out=False)
async def transcribe_voice(chat_id: int | str, message_id: int, account: str = None) -> str:
    """Get the text of a voice message or round video note (speech to text by Telegram).
    Returns JSON: type, duration, text, pending. pending=true means the text is still partial: call again later."""
    cl = client(account)
    ent, msg = await _get_message(cl, chat_id, message_id)
    deny_if_sensitive(msg, "transcribe_voice")
    info = media_info(msg)
    if not info:
        raise GuardError("no_media", "в сообщении нет медиа")
    if info["type"] not in ("voice", "video_note"):
        raise GuardError("unsupported_type", "расшифровываются только голосовые и кружки")

    updates: asyncio.Queue = asyncio.Queue()

    async def on_update(upd: Any) -> None:
        updates.put_nowait(upd)

    # Обработчик ставится до запроса: обновление может прийти раньше ответа.
    cl.add_event_handler(on_update, events.Raw(types.UpdateTranscribedAudio))
    try:
        try:
            res = await cl(functions.messages.TranscribeAudioRequest(peer=ent, msg_id=message_id))
        except tg_errors.RPCError as exc:
            if "MSG_VOICE_TOO_LONG" not in str(exc.message):
                raise
            raise GuardError("too_long", "Telegram не расшифровывает такие длинные голосовые: "
                                         "используйте download_media") from None
        tid, text, pending = res.transcription_id, res.text, bool(res.pending)
        try:
            async with asyncio.timeout(TRANSCRIBE_WAIT_S):
                while pending:
                    upd = await updates.get()
                    if upd.transcription_id == tid:
                        text, pending = upd.text, bool(upd.pending)
        except TimeoutError:
            pass  # отдаём накопленную часть с pending=true
    finally:
        cl.remove_event_handler(on_update)
    return {"chat_id": chat_id, "message_id": message_id, "type": info["type"],
            "duration": info.get("duration"), "text": text, "pending": pending}


@tool(destructive=True)
async def send_voice(chat_id: int | str, file_path: str, account: str = None) -> str:
    """Send an OGG/OPUS file from the server's allowed folders as a voice message. Returns JSON: ok, message_id."""
    path = app.files.resolve_upload(file_path)
    if path.suffix.lower() not in (".ogg", ".opus", ".oga"):
        raise GuardError("bad_request", "голосовое должно быть .ogg или .opus")
    cl = client(account)
    ent = await resolve(cl, chat_id)
    sent = await cl.send_file(ent, str(path), voice_note=True)
    return {"ok": True, "chat_id": chat_id, **_ids(sent)}


@tool(destructive=True)
async def upload_file(file_path: str, account: str = None) -> str:
    """Upload a file from the server's allowed folders to Telegram without sending. Returns JSON: name, size, md5."""
    path = app.files.resolve_upload(file_path)
    cl = client(account)
    up = await cl.upload_file(str(path))
    return {
        "ok": True,
        "path": str(path),
        "name": getattr(up, "name", path.name),
        "size": path.stat().st_size,
        "md5_checksum": getattr(up, "md5_checksum", None) or None,
    }


@tool(readonly=True)
async def get_media_info(chat_id: int | str, message_id: int, account: str = None) -> str:
    """Describe media of a message: type, mime, size, file name, duration, caption. Returns JSON."""
    cl = client(account)
    _, msg = await _get_message(cl, chat_id, message_id)
    if is_service_sender(msg):
        raise GuardError("sensitive_message", "get_media_info: служебное сообщение Telegram (коды входа) — запрещено")
    info = media_info(msg)
    if not info:
        raise GuardError("no_media", "в сообщении нет медиа")
    out: dict[str, Any] = {"chat_id": chat_id, "message_id": message_id, "media": info}
    if msg.message:
        out["caption"] = redact.redact(msg.message)
    return out


@tool(readonly=True)
async def get_sticker_sets(account: str = None) -> str:
    """List installed sticker sets. Returns JSON items: id, title, short_name, count."""
    cl = client(account)
    res = await cl(functions.messages.GetAllStickersRequest(hash=0))
    items = [
        {"id": s.id, "title": s.title, "short_name": s.short_name, "count": s.count}
        for s in getattr(res, "sets", []) or []
    ]
    return {"items": items, "next": None}


@tool(destructive=True)
async def send_sticker(chat_id: int | str, file_path: str, account: str = None) -> str:
    """Send a .webp/.tgs/.webm sticker file from the server's allowed folders. Returns JSON: ok, message_id."""
    path = app.files.resolve_upload(file_path)
    cl = client(account)
    ent = await resolve(cl, chat_id)
    sent = await cl.send_file(ent, str(path), force_document=False)
    return {"ok": True, "chat_id": chat_id, **_ids(sent)}


@tool(readonly=True)
async def get_gif_search(query: str, limit: int = 10, account: str = None) -> str:
    """Search GIFs via the @gif inline bot. Returns JSON items: id (use with send_gif), title."""
    cl = client(account)
    limit = max(1, min(int(limit), 50))
    results = await cl.inline_query("gif", query)
    items = []
    for r in results:
        doc = getattr(r.result, "document", None)
        if doc is None:
            continue
        if len(_gif_cache) >= _GIF_CACHE_MAX:
            _gif_cache.pop(next(iter(_gif_cache)))
        _gif_cache[doc.id] = doc
        items.append({"id": doc.id, "title": getattr(r.result, "title", None)})
        if len(items) >= limit:
            break
    return {"items": items, "next": None}


@tool(destructive=True)
async def send_gif(chat_id: int | str, gif_id: int, account: str = None) -> str:
    """Send a GIF by document id from get_gif_search or your saved GIFs. Returns JSON: ok, message_id."""
    if not isinstance(gif_id, int):
        raise GuardError("bad_request", "gif_id — id документа из get_gif_search, не путь к файлу")
    cl = client(account)
    doc = _gif_cache.get(gif_id)
    if doc is None:
        saved = await cl(functions.messages.GetSavedGifsRequest(hash=0))
        doc = next((d for d in getattr(saved, "gifs", []) or [] if d.id == gif_id), None)
    if doc is None:
        raise GuardError("not_found", "GIF не найден: сначала get_gif_search")
    ent = await resolve(cl, chat_id)
    sent = await cl.send_file(ent, doc)
    return {"ok": True, "chat_id": chat_id, **_ids(sent)}
