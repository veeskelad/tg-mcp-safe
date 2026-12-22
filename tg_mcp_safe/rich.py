"""Текст rich-сообщений Telegram.

У них поле message пустое, а содержимое лежит деревом блоков в rich_message.
Маскировка текста — на вызывающем; здесь скрываются только секреты в таблицах, пока видна их структура.
"""

from __future__ import annotations

import re
from typing import Any

from telethon.tl import types

from .guard.redact import is_secret_label


# Такие номера redact узнаёт как маркер списка; остальные пункты выводятся с «-».
_NUM = re.compile(r"\d{1,2}|[A-Za-z]")
_MAX_COLS = 100
_PASSED = re.compile(r"(?i)pass(?:ed|es)?")
_REPORT = re.compile(r"(?i)fail(?:ed|ures?|s)?|skip(?:ped|s)?")
TABLE_MASK = "‹скрыто: секрет в таблице›"
UNSUPPORTED = "‹блок не поддерживается›"


def _inline(node: Any) -> str:
    """RichText → строка. Адрес ссылки дописывается, если его нет в самом тексте."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, types.TextConcat):
        return "".join(_inline(x) for x in node.texts)
    if isinstance(node, types.TextCustomEmoji):
        return node.alt or ""
    if isinstance(node, types.TextMath):
        return node.source or ""
    text = _inline(getattr(node, "text", None))
    if isinstance(node, types.TextWithEntities):
        targets = [getattr(e, "url", None) for e in node.entities or []]
    else:
        targets = [getattr(node, a, None) for a in ("url", "email", "phone")]
    for target in targets:
        if target and target not in text:
            text = f"{text} ({target})" if text else target
    return text


def _caption(cap: Any) -> list[str]:
    if isinstance(cap, types.PageCaption):
        return [_inline(cap.text), _inline(cap.credit)]
    return [_inline(cap)]


def _items(block: Any) -> list[str]:
    out: list[str] = []
    ordered = isinstance(block, types.PageBlockOrderedList)
    step = -1 if ordered and block.reversed else 1
    start = getattr(block, "start", None)
    if start is None:
        start = len(block.items) if step < 0 else 1
    for i, it in enumerate(block.items):
        num = getattr(it, "num", None)
        if not (num and _NUM.fullmatch(num)):
            num = str(start + i * step)
        mark = f"{num}." if ordered and _NUM.fullmatch(num) else "-"
        if getattr(it, "checkbox", None):
            mark += " [x]" if it.checked else " [ ]"
        body = "\n".join(_blocks(it.blocks)) if hasattr(it, "blocks") else _inline(it.text)
        out.append(f"{mark} {body}")
    return out


def _table(b: Any) -> list[str]:
    out = [_inline(b.title)]
    spans: dict[int, list] = {}  # колонка → [сколько ещё строк занято, ячейка]
    labels: set[int] = set()  # колонки, где выше встретилась подпись секрета
    for row in b.rows:
        grid: dict[int, tuple[str, bool, bool]] = {}  # колонка → (текст, шапка, продолжение объединения)
        for col, sp in list(spans.items()):
            grid[col] = (sp[1][0], sp[1][1], True)
            sp[0] -= 1
            if sp[0] <= 0:
                del spans[col]
        col = 0
        for c in row.cells:
            while col in grid:
                col += 1
            cell = (" ".join(_inline(c.text).split()), bool(c.header))
            for k in range(max(1, min(c.colspan or 1, _MAX_COLS))):
                if col + k in grid:
                    break
                grid[col + k] = (*cell, k > 0)
                if (c.rowspan or 1) > 1:
                    spans[col + k] = [c.rowspan - 1, cell]
        shown, after_label = [], False
        # «Pass | Fail»: отчёт о тестах, а не пароль.
        report = any(_REPORT.fullmatch(x[0]) for x in grid.values())
        for col in sorted(grid):
            text, header, cont = grid[col]
            is_label = is_secret_label(text) and not (report and _PASSED.fullmatch(text))
            if not cont:
                # Значение секрета — справа от подписи или под ней. Где именно, по таблице не понять, поэтому
                # скрываются обе ячейки целиком, даже если под подписью окажется имя другого поля. Соседи в шапке из трёх и более колонок — названия, не значения.
                span = [col]
                while grid.get(span[-1] + 1, ("", False, False))[2]:
                    span.append(span[-1] + 1)
                secret = not labels.isdisjoint(span) or (after_label and not (header and len(grid) > 2))
                shown.append(TABLE_MASK if secret and text else text)
            if is_label:
                labels.add(col)
            after_label = after_label or is_label
        if any(shown):
            out.append(" | ".join(shown))
    return out


def _block(b: Any) -> list[str]:
    if isinstance(b, (types.PageBlockList, types.PageBlockOrderedList)):
        return _items(b)
    if isinstance(b, types.PageBlockTable):
        return _table(b)
    if isinstance(b, types.PageBlockCover):
        return _block(b.cover)
    if isinstance(b, types.PageBlockRelatedArticles):
        out = [_inline(b.title)]
        for a in b.articles:
            out += [a.title or "", a.description or "", a.url or ""]
        return out
    if isinstance(b, types.PageBlockAuthorDate):
        return [_inline(b.author)]
    if isinstance(b, types.PageBlockMath):
        return [b.source or ""]
    if isinstance(b, types.PageBlockUnsupported):
        return [UNSUPPORTED]
    # Остальные блоки: заголовок или автор, текст, вложенные блоки, подпись, ссылка.
    out = [_inline(getattr(b, a, None)) for a in ("title", "author", "text")]
    out += _blocks(getattr(b, "blocks", None))
    if isinstance(b, (types.PageBlockCollage, types.PageBlockSlideshow)):
        out += _blocks(b.items)
    out += _caption(getattr(b, "caption", None))
    out += [getattr(b, "url", None) or "", getattr(b, "html", None) or ""]
    return out


def _blocks(blocks: Any) -> list[str]:
    return [line for b in blocks or [] for line in _block(b) if line]


def rich_text(msg: Any) -> str:
    """Весь текст rich_message сообщения или черновика; «» — если его нет."""
    rm = getattr(msg, "rich_message", None)
    return "\n".join(_blocks(getattr(rm, "blocks", None)))


def has_table_secret(msg: Any) -> bool:
    return TABLE_MASK in rich_text(msg)


def is_incomplete(msg: Any) -> bool:
    """Часть содержимого не видна: Telegram прислал не всё или блок неизвестен."""
    rm = getattr(msg, "rich_message", None)
    return bool(getattr(rm, "part", None)) or UNSUPPORTED in rich_text(msg)


def rich_flags(msg: Any) -> dict[str, Any]:
    """Пометки для ответа агенту: сообщение rich, текст не весь, сколько вложений."""
    rm = getattr(msg, "rich_message", None)
    if rm is None:
        return {}
    d: dict[str, Any] = {"rich": True}
    if rm.part:
        d["text_truncated"] = True
    if rm.photos:
        d["rich_photos"] = len(rm.photos)
    if rm.documents:
        d["rich_documents"] = len(rm.documents)
    return d


def full_text(msg: Any) -> str:
    """Обычный текст, а если он пуст — текст rich-сообщения."""
    return getattr(msg, "message", None) or rich_text(msg)
