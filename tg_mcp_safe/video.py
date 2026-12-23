"""Кадры видео через ffmpeg, чтобы модель увидела ролик, кружок или видео-сторис.

ffmpeg получает чужие байты в процессе, где живёт сессия, а кадры уходят блоками image
без маскировки. Поэтому формат проверяется по сигнатуре до запуска (плейлист m3u8 или
список concat под видом видео заставил бы ffmpeg прочитать локальный файл и отрисовать
его), демуксер задан явно, из протоколов разрешён только file, внешние ссылки MOV
выключены, вход лежит во временной папке процесса и удаляется сразу после.
"""

from __future__ import annotations

import json
import logging
import math
import shutil
import subprocess
import tempfile
from pathlib import Path

log = logging.getLogger(__name__)

MAX_FRAMES = 4
MAX_SIDE = 768
TIMEOUT_S = 20
THUMB_SIDE = 320
THUMB_MAX_BYTES = 20_000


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


def file_container(path: str | Path) -> str | None:
    """Демуксер по сигнатуре начала файла на диске (плюс AVI), без запуска ffprobe."""
    try:
        with open(path, "rb") as f:
            head = f.read(16)
    except OSError:
        return None
    fmt = container(head)
    if fmt is None and head[:4] == b"RIFF" and head[8:12] == b"AVI ":
        return "avi"
    return fmt


def _input_args(fmt: str, path: str | Path) -> list[str]:
    args = ["-protocol_whitelist", "file", "-f", _demuxer(fmt)]
    if fmt.startswith("mov"):
        args += ["-enable_drefs", "0"]
    return args + ["-i", f"file:{Path(path).resolve()}"]


def _ratio(value: object) -> float | None:
    try:
        a, b = str(value).replace("/", ":").split(":")
        a, b = float(a), float(b)
    except ValueError:
        return None
    return a / b if a > 0 and b > 0 else None


def _rotation(stream: dict) -> int:
    raw = None
    for sd in stream.get("side_data_list") or []:
        if "rotation" in sd:
            raw = sd["rotation"]
    if raw is None:
        raw = (stream.get("tags") or {}).get("rotate")
    try:
        return int(round(float(raw))) % 360 if raw is not None else 0
    except (TypeError, ValueError):
        return 0


def probe(path: str | Path) -> tuple[int, int, float] | None:
    """Размеры кадра для показа (w, h) и длительность в секундах, или None.

    Ширина учитывает sample_aspect_ratio, при повороте на 90/270 стороны меняются местами.
    """
    fmt = file_container(path)
    ffprobe = shutil.which("ffprobe")
    if fmt is None or ffprobe is None:
        return None
    cmd = [ffprobe, "-v", "error"] + _input_args(fmt, path) + [
        "-select_streams", "v:0", "-show_streams", "-show_format", "-of", "json"]
    try:
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=TIMEOUT_S, check=False)
        info = json.loads(proc.stdout or b"{}")
    except (subprocess.TimeoutExpired, OSError, ValueError) as exc:
        log.warning("ffprobe не разобрал видео: %s", type(exc).__name__)
        return None
    streams = [s for s in info.get("streams") or [] if not (s.get("disposition") or {}).get("attached_pic")]
    if proc.returncode != 0 or not streams:
        return None
    st = streams[0]
    try:
        w, h = int(st.get("width") or 0), int(st.get("height") or 0)
    except (TypeError, ValueError):
        return None
    if w <= 0 or h <= 0:
        return None
    sar = _ratio(st.get("sample_aspect_ratio"))
    if sar and abs(sar - 1) > 1e-3:
        w = max(1, int(round(w * sar)))
    if _rotation(st) % 180 == 90:
        w, h = h, w
    duration = 0.0
    for raw in (st.get("duration"), (info.get("format") or {}).get("duration")):
        try:
            duration = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(duration) and duration > 0:
            break
        duration = 0.0
    return w, h, round(duration, 3)


def thumbnail(path: str | Path, dest: str | Path) -> bool:
    """Первый кадр в JPEG не больше THUMB_SIDE по стороне, до THUMB_MAX_BYTES. True при успехе."""
    fmt = file_container(path)
    ffmpeg = shutil.which("ffmpeg")
    if fmt is None or ffmpeg is None:
        return False
    scale = (f"scale=w='if(gt(iw,ih),min({THUMB_SIDE},iw),-2)'"
             f":h='if(gt(iw,ih),-2,min({THUMB_SIDE},ih))'")
    for q in ("5", "12", "20"):
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y"] + _input_args(fmt, path) + [
            "-an", "-sn", "-dn", "-threads", "2", "-vf", scale, "-frames:v", "1", "-q:v", q, f"file:{dest}"]
        try:
            proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, timeout=TIMEOUT_S, check=False)
        except (subprocess.TimeoutExpired, OSError) as exc:
            log.warning("ffmpeg не сделал превью: %s", type(exc).__name__)
            return False
        try:
            size = Path(dest).stat().st_size
        except OSError:
            size = 0
        if proc.returncode == 0 and size > 0 and size <= THUMB_MAX_BYTES:
            return True
        if size == 0:
            return False
    return False
