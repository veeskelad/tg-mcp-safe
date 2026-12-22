"""Rich-сообщения: текст лежит в rich_message, поле message пустое."""

from datetime import datetime, timezone

import pytest
from telethon.tl import types as t

from tg_mcp_safe import serialize
from tg_mcp_safe.guard import messages as mguard
from tg_mcp_safe.guard.errors import GuardError
from tg_mcp_safe.rich import rich_text

P = t.TextPlain


def _msg(*blocks, message="", part=None):
    return t.Message(
        id=1, peer_id=t.PeerUser(5), date=datetime(2026, 12, 22, tzinfo=timezone.utc), message=message,
        rich_message=t.RichMessage(blocks=list(blocks), photos=[], documents=[], part=part))


def test_paragraph_text_is_visible():
    text = "30.000 бат/мес, депозит 5000 бат возвратный"
    d = serialize.message(_msg(t.PageBlockParagraph(t.TextConcat([P(text[:10]), t.TextBold(P(text[10:]))]))))
    assert d["text"] == text
    assert d["rich"] is True and "sensitive" not in d and "text_truncated" not in d


def test_blocks_keep_all_text():
    cap = t.PageCaption(text=P("подпись"), credit=t.TextEmpty())
    m = _msg(
        t.PageBlockHeading1(P("Заголовок")),
        t.PageBlockList([t.PageListItemText(P("раз")), t.PageListItemText(P("два"), checkbox=True, checked=True)]),
        t.PageBlockOrderedList([t.PageListOrderedItemBlocks([t.PageBlockParagraph(P("шаг"))])], start=3),
        t.PageBlockTable(title=P("Цены"), rows=[t.PageTableRow([t.PageTableCell(text=P("вода")), t.PageTableCell(text=P("50"))])]),
        t.PageBlockDetails([t.PageBlockParagraph(P("внутри"))], title=P("Ещё")),
        t.PageBlockPhoto(photo_id=1, caption=cap),
        t.PageBlockDivider(),
        t.PageBlockUnsupported(),
        t.PageBlockParagraph(t.TextUrl(P("карта"), url="https://maps.example/x", webpage_id=0)),
    )
    assert rich_text(m).split("\n") == [
        "Заголовок", "- раз", "- [x] два", "3. шаг", "Цены", "вода | 50", "Ещё", "внутри", "подпись",
        "‹блок не поддерживается›", "карта (https://maps.example/x)"]


def test_reversed_list_counts_down():
    items = [t.PageListOrderedItemText(P("а")), t.PageListOrderedItemText(P("б"))]
    assert rich_text(_msg(t.PageBlockOrderedList(items, reversed=True))) == "2. а\n1. б"


def test_secret_is_masked_and_blocks_actions():
    secret = "glpat-" + "Ab1" * 8
    m = _msg(t.PageBlockParagraph(t.TextConcat([P(secret[:9]), t.TextBold(P(secret[9:]))])))
    d = serialize.message(m)
    assert secret not in d["text"] and "скрыто" in d["text"] and d["sensitive"] is True
    with pytest.raises(GuardError):
        mguard.deny_if_sensitive(m, "пересылка")


def test_service_sender_stays_hidden():
    m = _msg(t.PageBlockParagraph(P("код 12345")))
    m.peer_id = t.PeerUser(777000)
    d = serialize.message(m)
    assert "12345" not in str(d)


def test_truncated_and_plain():
    assert serialize.message(_msg(t.PageBlockParagraph(P("а")), part=True))["text_truncated"] is True
    assert serialize.message(_msg(message="обычный"))["text"] == "обычный"
