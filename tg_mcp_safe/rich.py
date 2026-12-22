"""Текст rich-сообщений Telegram.

У них поле message пустое, а содержимое лежит деревом блоков в rich_message.
Возвращается сырой текст: маскировка — на вызывающем.
"""

from __future__ import annotations

from typing import Any

from telethon.tl import types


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
        mark = f"{getattr(it, 'num', None) or start + i * step}." if ordered else "-"
        if getattr(it, "checkbox", None):
            mark += " [x]" if it.checked else " [ ]"
        body = "\n".join(_blocks(it.blocks)) if hasattr(it, "blocks") else _inline(it.text)
        out.append(f"{mark} {body}")
    return out


def _block(b: Any) -> list[str]:
    if isinstance(b, (types.PageBlockList, types.PageBlockOrderedList)):
        return _items(b)
    if isinstance(b, types.PageBlockTable):
        return [_inline(b.title)] + [" | ".join(_inline(c.text) for c in r.cells) for r in b.rows]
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
        return ["‹блок не поддерживается›"]
    # Остальные блоки: заголовок или автор, текст, вложенные блоки, подпись, ссылка.
    out = [_inline(getattr(b, a, None)) for a in ("title", "author", "text")]
    out += _blocks(getattr(b, "blocks", None))
    if isinstance(b, (types.PageBlockCollage, types.PageBlockSlideshow)):
        out += _blocks(b.items)
    out += _caption(getattr(b, "caption", None))
    out.append(getattr(b, "url", None) or "")
    return out


def _blocks(blocks: Any) -> list[str]:
    return [line for b in blocks or [] for line in _block(b) if line]


def rich_text(msg: Any) -> str:
    """Весь текст rich_message сообщения или черновика; «» — если его нет."""
    rm = getattr(msg, "rich_message", None)
    return "\n".join(_blocks(getattr(rm, "blocks", None)))


def full_text(msg: Any) -> str:
    """Обычный текст, а если он пуст — текст rich-сообщения."""
    return getattr(msg, "message", None) or rich_text(msg)
