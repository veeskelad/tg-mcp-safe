"""Одноразовые загрузки файлов методом PUT для send_file/send_album (create_upload).

Клиент получает адрес с секретным токеном и id загрузки. Адрес принимает один PUT, начатый
в течение 10 минут: MP4 до TG_MCP_UPLOAD_MAX_MB (по умолчанию 500 МБ), остальное до 20 МБ.
Тело пишется на диск по частям в отдельную папку (PrivateTmp сервиса), файл удаляется после
отправки или через час после приёма. Скачивания с произвольных URL нет: файл присылает только
клиент. Тип и креды проверяются при отправке, так же как у base64.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import hmac
import logging
import os
import secrets
import shutil
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from .guard.errors import GuardError
from .guard.files import MAX_UPLOAD_BYTES, SIGNATURE_LEN, sniff_signature

log = logging.getLogger(__name__)

MB = 1024 * 1024


def _env_mb(name: str, default: int) -> int:
    """Размер из окружения в МБ -> байты; не целое положительное число — значение по умолчанию."""
    raw = os.environ.get(name, "").strip()
    if raw.isdecimal() and int(raw) > 0:
        return int(raw) * MB
    if raw:
        log.warning("%s: нужно целое число МБ больше нуля, взято %d", name, default)
    return default * MB


MAX_UPLOAD = 20 * MB  # всё, кроме MP4
MAX_MP4 = min(_env_mb("TG_MCP_UPLOAD_MAX_MB", 500), MAX_UPLOAD_BYTES)
MAX_TOTAL = max(_env_mb("TG_MCP_UPLOAD_TOTAL_MB", 1024), MAX_MP4)  # сумма активных загрузок
MIN_FREE = 500 * MB  # столько места остаётся на диске после приёма файла больше MAX_UPLOAD
PUT_TTL = 10 * 60  # за это время PUT должен начаться
FILE_TTL = 60 * 60
RETRY_TTL = 10 * 60  # после неудачной отправки файл живёт ещё хотя бы столько
MIN_RATE = 128 * 1024  # байт/с: по этой скорости считается срок приёма большого файла
IDLE_TTL = 2 * 60  # приём без единого байта дольше этого обрывается
MAX_ACTIVE = 10
CHECK_STEP = 16 * MB  # без Content-Length место проверяется каждые столько байт
BASE_URL = os.environ.get("TG_MCP_UPLOAD_BASE", "https://tgmcp.ninjiu.net").rstrip("/")
DIR = Path(os.environ.get("TG_MCP_UPLOAD_DIR", "/tmp/tgmcp-uploads"))


@dataclass
class Slot:
    id: str
    token_hash: bytes
    filename: str
    created: float = field(default_factory=time.monotonic)  # начало срока; после приёма отсчёт заново
    path: Path | None = None
    size: int = 0
    reserved: int = 0  # заявленный Content-Length, пока тело не принято
    put_started: bool = False
    sending: bool = False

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
        if s.sending or (s.put_started and s.path is None):
            continue  # файл уходит в Telegram или ещё принимается: у приёма свой срок в receive
        if now - s.created > FILE_TTL or (s.path is None and now - s.created > PUT_TTL):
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
            "max_bytes": MAX_UPLOAD, "max_bytes_mp4": MAX_MP4, "expires_in_sec": PUT_TTL}


def _by_token(token: str) -> Slot | None:
    h = _hash(token)
    for s in _slots.values():
        if hmac.compare_digest(s.token_hash, h):
            return s
    return None


def _ready(upload_id: str) -> Slot:
    if not isinstance(upload_id, str):
        raise GuardError("bad_request", "upload_id: строка из create_upload")
    s = _slots.get(upload_id)
    if s is None:
        raise GuardError("not_found", "загрузка не найдена или истекла")
    if s.path is None:
        raise GuardError("not_uploaded", "файл по этой загрузке ещё не прислан (PUT)")
    if s.sending:
        raise GuardError("upload_busy", "файл по этой загрузке уже отправляется")
    return s


@contextmanager
def hold(upload_ids: list[str]):
    """Загруженные файлы на время отправки: срок их не удалит, второй раз параллельно они не уйдут.

    Слот остаётся до release (после успешной отправки) или до конца срока.
    """
    sweep()
    slots = [_ready(uid) for uid in upload_ids]
    for s in slots:
        s.sending = True
    try:
        yield slots
    finally:
        for s in slots:
            s.sending = False
            s.created = max(s.created, time.monotonic() - FILE_TTL + RETRY_TTL)


def release(upload_id: str) -> None:
    s = _slots.get(upload_id)
    if s is not None:
        _drop(s)


def _limit(head: bytes) -> int:
    return MAX_MP4 if sniff_signature(head) == ".mp4" else MAX_UPLOAD


def _too_large(limit: int) -> tuple[int, str]:
    return 413, f"file larger than {limit // MB} MB"


def _no_room(slot: Slot) -> tuple[int, str] | None:
    """Отказ, если активные загрузки вместе с обещанными байтами не помещаются в предел или на диск."""
    if sum(max(s.size, s.reserved) for s in _slots.values()) > MAX_TOTAL:
        return 507, "too many active uploads in total, send or wait"
    pending = sum(max(0, s.reserved - s.size) for s in _slots.values())
    spare = MIN_FREE if max(slot.size, slot.reserved) > MAX_UPLOAD else 0
    if shutil.disk_usage(DIR).free - pending < spare:
        return 507, "not enough disk space"
    return None


async def receive(token: str, content_length: str | None, chunks) -> tuple[int, str]:
    """Принять тело PUT на диск по частям. Возвращает (HTTP-код, текст)."""
    sweep()
    s = _by_token(token or "")
    if s is None:
        return 404, "upload not found or expired"
    if s.put_started or s.path is not None:
        return 409, "upload already used"
    if time.monotonic() - s.created > PUT_TTL:
        _drop(s)
        return 410, "upload url expired"
    ceiling = max(MAX_UPLOAD, MAX_MP4)
    expected = 0
    if content_length is not None:
        try:
            expected = int(content_length)
        except ValueError:
            expected = -1
        if expected < 0:
            return 400, "bad content-length"
        if expected > ceiling:
            _drop(s)
            return _too_large(ceiling)
    DIR.mkdir(parents=True, exist_ok=True)
    s.reserved = expected
    refusal = _no_room(s)
    if refusal:  # тело ещё не читали: адрес остаётся рабочим до конца срока
        s.reserved = 0
        return refusal
    s.put_started = True
    try:
        code, text = await _write_body(s, expected, ceiling, chunks)
    except TimeoutError:
        code, text = 408, "upload too slow"
    except Exception as exc:  # noqa: BLE001 — оборванная загрузка: слот сгорает
        full = isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT)
        code, text = (507, "not enough disk space") if full else (400, "upload interrupted")
    finally:
        if s.path is None:  # отказ, обрыв или отмена запроса
            _drop(s)
    return code, text


async def _write_body(s: Slot, expected: int, ceiling: int, chunks) -> tuple[int, str]:
    s.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = s.dir / "body"
    clock = asyncio.get_running_loop().time
    deadline = clock() + max(FILE_TTL, (expected or ceiling) / MIN_RATE)
    head, limit = b"", ceiling
    next_check = CHECK_STEP
    with open(tmp, "wb") as f:
        async with asyncio.timeout_at(min(deadline, clock() + IDLE_TTL)) as timer:
            async for chunk in chunks:
                timer.reschedule(min(deadline, clock() + IDLE_TTL))
                s.size += len(chunk)
                if len(head) < SIGNATURE_LEN:  # тип по первым байтам, даже если они пришли кусочками
                    head += chunk[:SIGNATURE_LEN - len(head)]
                    limit = _limit(head) if len(head) == SIGNATURE_LEN else ceiling
                if max(s.size, expected) > limit:
                    return _too_large(limit)
                if s.size > max(s.reserved, next_check):
                    next_check = s.size + CHECK_STEP
                    refusal = _no_room(s)
                    if refusal:
                        return refusal
                f.write(chunk)
    if s.size == 0:
        return 400, "empty body"
    s.reserved, s.created, s.path = 0, time.monotonic(), tmp
    return 200, "ok"


def register(mcp) -> None:
    from starlette.requests import Request
    from starlette.responses import PlainTextResponse

    @mcp.custom_route("/upload/{token}", methods=["PUT"])
    async def _put(request: Request):
        code, text = await receive(request.path_params.get("token", ""), request.headers.get("content-length"),
                                   request.stream())
        return PlainTextResponse(text, status_code=code)
