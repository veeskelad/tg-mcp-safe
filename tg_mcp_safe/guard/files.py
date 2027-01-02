"""Файловый страж: какие файлы можно отправить в Telegram и куда скачивать.

Разрешённые папки задаёт только сервер (аргументы запуска). Папки клиента MCP
(roots) не используются никогда.

Содержимое отправляемых файлов не проверяется: страж смотрит только папки, имена и размер.
"""

from __future__ import annotations

import fnmatch
import os
import re
from pathlib import Path

from .errors import GuardError

MAX_UPLOAD_BYTES = 2000 * 1024 * 1024

_DENY_NAMES = [
    ".env", ".env.*", "*.env", "env", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore",
    "id_rsa*", "id_ed25519*", "id_ecdsa*", "id_dsa*", "*.session", "*.session-journal",
    "*kubeconfig*", "*.kubeconfig", "config.json", "*secret*", "*credential*", "*.tfvars",
    "*.tfstate*", "*.ovpn", "*.wg", "wg*.conf", "*.gpg", "*.asc", "*.kdbx", ".netrc", ".pgpass",
    "*.htpasswd", "*token*", "*password*", "*passwd*", "shadow", "*.sqlite", "*.db",
    "authorized_keys", "known_hosts", "*vault*",
]
_TEXT_EXT = {
    ".txt", ".md", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".csv", ".tsv",
    ".log", ".xml", ".html", ".htm", ".js", ".ts", ".py", ".sh", ".sql", ".srt", ".vtt", "",
}


def check_name(name: str) -> None:
    """Имя похоже на файл с секретами — отказ (общая проверка для путей и присланных файлов)."""
    low = name.lower()
    for pat in _DENY_NAMES:
        if fnmatch.fnmatch(low, pat):
            raise GuardError("file_denied", "имя файла похоже на файл с секретами")


def clean_name(name: str) -> str:
    """Только базовое имя, без путей, скрытых точек и странных символов; не длиннее 100 знаков."""
    base = Path(str(name).replace("\\", "/")).name
    base = re.sub(r"[^\w.\- ]", "_", base).strip().lstrip(".")
    return base[:100] or "file"


# Сигнатуры содержимого: расширение берётся отсюда, а не из присланного имени.
_MAGIC = [
    (b"\xff\xd8\xff", ".jpg"),
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"GIF87a", ".gif"),
    (b"GIF89a", ".gif"),
    (b"%PDF-", ".pdf"),
]
SIGNATURE_LEN = 12  # столько первых байт хватает sniff_signature


def sniff_signature(head: bytes) -> str | None:
    """Расширение по первым байтам файла или None (текст или неизвестный тип)."""
    for sig, ext in _MAGIC:
        if head.startswith(sig):
            return ext
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    # Первые байты — размер блока ftyp (десятки байт). Текст вида «xxxxftyp…» сюда не попадает и проверяется на креды.
    if head[:2] == b"\x00\x00" and head[4:8] == b"ftyp":
        return ".mp4"
    return None


class FileGuard:
    def __init__(self, roots: list[str], download_dir: str | None):
        self.roots = [Path(r).expanduser().resolve(strict=True) for r in roots if r]
        self.download_dir = Path(download_dir).expanduser().resolve() if download_dir else None

    def _within(self, p: Path, root: Path) -> bool:
        return p == root or root in p.parents

    def _check_name_chain(self, p: Path, root: Path) -> None:
        rel = p.relative_to(root)
        for part in rel.parts:
            if part.startswith("."):
                raise GuardError("file_denied", "скрытые файлы и папки отправлять нельзя")
        check_name(p.name)

    def resolve_upload(self, file_path: str) -> Path:
        if not self.roots:
            raise GuardError("file_tools_disabled", "отправка файлов выключена: нет разрешённых папок")
        if not isinstance(file_path, str) or not file_path.strip():
            raise GuardError("bad_path", "пустой путь")
        if "\x00" in file_path:
            raise GuardError("bad_path", "недопустимый путь")
        raw = Path(file_path).expanduser()
        candidates = [raw] if raw.is_absolute() else [r / raw for r in self.roots]
        for cand in candidates:
            try:
                real = Path(os.path.realpath(cand))
            except OSError:
                continue
            root = next((r for r in self.roots if self._within(real, r)), None)
            if root is None:
                continue
            if not real.is_file():
                raise GuardError("not_found", "файл не найден")
            self._check_name_chain(real, root)
            size = real.stat().st_size
            if size > MAX_UPLOAD_BYTES:
                raise GuardError("too_large", "файл больше 2 ГБ")
            return real
        raise GuardError("outside_roots", "файл вне разрешённых папок: " + ", ".join(str(r) for r in self.roots))

    def download_target(self, requested: str | None, default_name: str) -> Path:
        if self.download_dir is None:
            raise GuardError("download_disabled", "скачивание выключено: нет папки загрузок")
        self.download_dir.mkdir(parents=True, exist_ok=True)
        name = Path(requested).name if requested else default_name
        name = re.sub(r"[^\w.\- ]", "_", name).lstrip(".") or "file"
        if requested and Path(requested).is_absolute():
            real = Path(os.path.realpath(Path(requested).parent))
            if not self._within(real, self.download_dir):
                raise GuardError("outside_download_dir", f"скачивать можно только в {self.download_dir}")
        target = self.download_dir / name
        stem, suffix, i = target.stem, target.suffix, 1
        while target.exists():
            target = self.download_dir / f"{stem}-{i}{suffix}"
            i += 1
        return target
