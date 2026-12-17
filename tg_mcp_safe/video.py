"""Кадры видео через ffmpeg, чтобы модель увидела ролик, кружок или видео-сторис.

ffmpeg получает чужие байты в процессе, где живёт сессия, а кадры уходят блоками image
без маскировки. Поэтому формат проверяется по сигнатуре до запуска (плейлист m3u8 или
список concat под видом видео заставил бы ffmpeg прочитать локальный файл и отрисовать
его), демуксер задан явно, из протоколов разрешён только file, внешние ссылки MOV
выключены, вход лежит во временной папке процесса и удаляется сразу после.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import tempfile
from pathlib import Path

log = logging.getLogger(__name__)

MAX_FRAMES = 4
MAX_SIDE = 768
TIMEOUT_S = 20


def container(data: bytes) -> str | None:
    """Демуксер ffmpeg по сигнатуре файла или None, если это не видео, которое мы разбираем."""
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return "mov,mp4,m4a,3gp,3g2,mj2"
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return "matroska,webm"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    return None


def _demuxer(fmt: str) -> str:
    return {"mov,mp4,m4a,3gp,3g2,mj2": "mov", "matroska,webm": "matroska"}.get(fmt, fmt)


def frames(data: bytes, duration: float | None = None, n: int = MAX_FRAMES) -> tuple[list[bytes], str | None]:
    """До n JPEG-кадров, равномерно по ролику. Возвращает (кадры, примечание при неудаче)."""
    fmt = container(data)
    if fmt is None:
        return [], "формат видео не распознан: кадры не извлекаются"
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        return [], "на сервере нет ffmpeg: кадры не извлекаются"
    n = max(1, min(n, MAX_FRAMES))
    if duration and duration > 0:
        vf = f"fps={n}/{float(duration):.3f}"
    else:
        vf = "fps=1"
    scale = (f"scale=w='if(gt(iw,ih),min({MAX_SIDE},iw),-2)'"
             f":h='if(gt(iw,ih),-2,min({MAX_SIDE},ih))'")
    with tempfile.TemporaryDirectory(prefix="tgmcp-video-") as tmp:
        src = Path(tmp) / "in.bin"
        src.write_bytes(data)
        out = Path(tmp) / "f_%02d.jpg"
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
               "-protocol_whitelist", "file", "-f", _demuxer(fmt)]
        if fmt.startswith("mov"):
            cmd += ["-enable_drefs", "0"]
        cmd += ["-i", f"file:{src}", "-an", "-sn", "-dn", "-threads", "2",
                "-vf", f"{vf},{scale}", "-frames:v", str(n), "-q:v", "5", f"file:{out}"]
        try:
            proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.PIPE, timeout=TIMEOUT_S, check=False)
        except subprocess.TimeoutExpired:
            return [], "ffmpeg не уложился во время: кадры не извлечены"
        except OSError as exc:
            log.warning("ffmpeg не запустился: %s", type(exc).__name__)
            return [], "ffmpeg не запустился на сервере"
        shots = [p.read_bytes() for p in sorted(Path(tmp).glob("f_*.jpg"))]
        if not shots:
            log.warning("ffmpeg без кадров, код %s", proc.returncode)
            return [], "ffmpeg не извлёк кадры"
        return shots[:n], None
