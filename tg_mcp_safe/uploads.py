"""Одноразовые загрузки файлов методом PUT для send_file/send_album (create_upload).

Клиент получает адрес с секретным токеном и id загрузки. Адрес принимает один PUT до 20 МБ
в течение 10 минут; файл лежит в отдельной папке (PrivateTmp сервиса) и удаляется после
отправки или через час. Скачивания с произвольных URL нет: файл присылает только клиент.
Тип и креды проверяются при отправке, так же как у base64.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import secrets
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path

from .guard.errors import GuardError

MAX_UPLOAD = 20 * 1024 * 1024
PUT_TTL = 10 * 60
FILE_TTL = 60 * 60
MAX_ACTIVE = 10
BASE_URL = os.environ.get("TG_MCP_UPLOAD_BASE", "https://tgmcp.ninjiu.net").rstrip("/")
DIR = Path(os.environ.get("TG_MCP_UPLOAD_DIR", "/tmp/tgmcp-uploads"))


@dataclass
class Slot:
    id: str
    token_hash: bytes
    filename: str
    created: float = field(default_factory=time.monotonic)
    path: Path | None = None
    size: int = 0
    put_started: bool = False

    @property
    def dir(self) -> Path:
        return DIR / self.id


_slots: dict[str, Slot] = {}
_sweeper: asyncio.Task | None = None


def _hash(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


def _drop(slot: Slot) -> None:
    _slots.pop(slot.id, None)
    shutil.rmtree(slot.dir, ignore_errors=True)


def sweep(now: float | None = None) -> int:
    now = time.monotonic() if now is None else now
    gone = 0
    for s in list(_slots.values()):
        if now - s.created > FILE_TTL or (s.path is None and not s.put_started and now - s.created > PUT_TTL):
            _drop(s)
            gone += 1
    return gone


async def _sweep_loop() -> None:
    while True:
        await asyncio.sleep(60)
        sweep()


def _ensure_sweeper() -> None:
    global _sweeper
    if _sweeper is None or _sweeper.done():
        try:
            _sweeper = asyncio.get_running_loop().create_task(_sweep_loop())
        except RuntimeError:
            _sweeper = None


def create(filename: str | None) -> dict:
    sweep()
    if len(_slots) >= MAX_ACTIVE:
        raise GuardError("too_many_uploads", f"активных загрузок больше {MAX_ACTIVE}: отправьте или подождите час")
    token = secrets.token_urlsafe(32)
    uid = "up_" + secrets.token_hex(8)
    _slots[uid] = Slot(uid, _hash(token), filename or "file")
    _ensure_sweeper()
    return {"upload_id": uid, "url": f"{BASE_URL}/upload/{token}", "method": "PUT",
            "max_bytes": MAX_UPLOAD, "expires_in_sec": PUT_TTL}


def _by_token(token: str) -> Slot | None:
    h = _hash(token)
    for s in _slots.values():
        if hmac.compare_digest(s.token_hash, h):
            return s
    return None


def take(upload_id: str) -> tuple[Slot, bytes]:
    """Загруженный файл для отправки. Слот остаётся до release (после отправки) или до часа."""
    sweep()
    if not isinstance(upload_id, str):
        raise GuardError("bad_request", "upload_id: строка из create_upload")
    s = _slots.get(upload_id)
    if s is None:
        raise GuardError("not_found", "загрузка не найдена или истекла")
    if s.path is None:
        raise GuardError("not_uploaded", "файл по этой загрузке ещё не прислан (PUT)")
    return s, s.path.read_bytes()


def release(upload_id: str) -> None:
    s = _slots.get(upload_id)
    if s is not None:
        _drop(s)


async def receive(token: str, content_length: str | None, chunks) -> tuple[int, str]:
    """Принять тело PUT. Возвращает (HTTP-код, текст)."""
    sweep()
    s = _by_token(token or "")
    if s is None:
        return 404, "upload not found or expired"
    if s.put_started or s.path is not None:
        return 409, "upload already used"
    if time.monotonic() - s.created > PUT_TTL:
        _drop(s)
        return 410, "upload url expired"
    if content_length is not None:
        try:
            if int(content_length) > MAX_UPLOAD:
                _drop(s)
                return 413, "file larger than 20 MB"
        except ValueError:
            return 400, "bad content-length"
    s.put_started = True
    s.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = s.dir / "body"
    size = 0
    try:
        with open(tmp, "wb") as f:
            async for chunk in chunks:
                size += len(chunk)
                if size > MAX_UPLOAD:
                    _drop(s)
                    return 413, "file larger than 20 MB"
                f.write(chunk)
    except Exception:  # noqa: BLE001 — оборванная загрузка: слот сгорает
        _drop(s)
        return 400, "upload interrupted"
    if size == 0:
        _drop(s)
        return 400, "empty body"
    s.path, s.size = tmp, size
    return 200, "ok"


def register(mcp) -> None:
    from starlette.requests import Request
    from starlette.responses import PlainTextResponse

    @mcp.custom_route("/upload/{token}", methods=["PUT"])
    async def _put(request: Request):
        code, text = await receive(request.path_params.get("token", ""), request.headers.get("content-length"),
                                   request.stream())
        return PlainTextResponse(text, status_code=code)
