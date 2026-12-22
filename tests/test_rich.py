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


def _row(*cells):
    return t.PageTableRow([t.PageTableCell(text=P(c)) for c in cells])


@pytest.mark.parametrize("blocks", [
    [t.PageBlockParagraph(P("Пароль:")), t.PageBlockList([t.PageListItemText(P("Qwerty123!"))])],
    [t.PageBlockList([t.PageListItemText(P("Qwerty123!"))])],
    [t.PageBlockList([t.PageListItemText(P("Qwerty123!"), checkbox=True)])],
    [t.PageBlockOrderedList([t.PageListOrderedItemText(P("Пароль")), t.PageListOrderedItemText(P("Qwerty123!"))])],
    [t.PageBlockTable(title=t.TextEmpty(), rows=[_row("Пароль", "Qwerty123!")])],
    [t.PageBlockTable(title=t.TextEmpty(), rows=[_row("Логин", "Пароль"), _row("bob", "Qwerty123!")])],
    [t.PageBlockTable(title=P("Доступы сервиса"), rows=[_row("Логин", "Пароль", "Роль"), _row("al", "x", "a"), _row("bob", "Qwerty123!", "b")])],
    [t.PageBlockTable(title=t.TextEmpty(), rows=[_row("Вода", "50")]),
     t.PageBlockTable(title=t.TextEmpty(), rows=[_row("Логин", "Пароль"), _row("bob", "Qwerty123!")])],
    [t.PageBlockTable(title=t.TextEmpty(), rows=[
        _row("Сервер", "Логин", "Пароль"),
        t.PageTableRow([t.PageTableCell(text=P("db"), rowspan=2), t.PageTableCell(text=P("a")), t.PageTableCell(text=P("-"))]),
        _row("bob", "Qwerty123!")])],
    [t.PageBlockTable(title=t.TextEmpty(), rows=[
        _row("Сервер", "Логин", "Пароль"),
        t.PageTableRow([t.PageTableCell(text=P("db"), colspan=2), t.PageTableCell(text=P("Qwerty123!"))])])],
    [t.PageBlockList([t.PageListItemBlocks([t.PageBlockList([t.PageListItemText(P("Qwerty123!"))])])])],
    [t.PageBlockOrderedList([t.PageListOrderedItemBlocks([t.PageBlockList([t.PageListItemText(P("Пароль"))])])]),
     t.PageBlockParagraph(P("Qwerty123!"))],
])
def test_password_in_list_or_table_is_masked(blocks):
    m = _msg(*blocks)
    d = serialize.message(m)
    assert "Qwerty123!" not in d["text"] and d["sensitive"] is True
    assert mguard.is_sensitive(m)


def test_weak_password_under_column_is_masked():
    d = serialize.message(_msg(t.PageBlockTable(title=t.TextEmpty(), rows=[_row("Логин", "Пароль"), _row("bob", "qwerty")])))
    assert "qwerty" not in d["text"] and "bob" in d["text"] and d["sensitive"] is True


@pytest.mark.parametrize("label", ["Новый пароль", "Временный пароль", "пасс", "креды", "логин/пароль", "New password"])
def test_all_password_labels_work_in_columns(label):
    d = serialize.message(_msg(t.PageBlockTable(title=t.TextEmpty(), rows=[_row("Логин", label), _row("bob", "qwerty")])))
    assert "qwerty" not in d["text"] and d["sensitive"] is True


def test_key_value_table():
    head = t.PageTableRow([t.PageTableCell(text=P(c), header=True) for c in ("Пароль", "qwerty")])
    assert "qwerty" not in serialize.message(_msg(t.PageBlockTable(title=t.TextEmpty(), rows=[head])))["text"]
    rows = [_row("Логин", "bob"), _row("Пароль", "qwerty"), _row("Сервер", "db1")]
    lines = serialize.message(_msg(t.PageBlockTable(title=t.TextEmpty(), rows=rows)))["text"].split("\n")
    assert lines[0] == "Логин | bob" and "qwerty" not in lines[1] and lines[2].endswith("| db1")


@pytest.mark.parametrize("rows", [
    [("Доступы сервиса",), ("Логин", "Пароль", "Роль"), ("bob", "qwerty", "adm")],
    [("Логин", "Пароль"), ("bob", "secret"), ("al", "qwerty")],
    [("Логин", "Пароль"), ("bob", "my qwerty phrase")],
    [("Имя", "PIN"), ("bob", "qwerty")],
    [("Логин", "bob", "Пароль", "qwerty")],
    [("Сервис",), ("Пароль", "Логин"), ("qwerty", "bob")],
    [("Логин", "bob"), ("Пароль", "", "qwerty")],
    [("Login", "Pass", "Failover host"), ("bob", "qwerty", "db2")],
    [("Сервис", "db"), ("Пароль", "Логин"), ("qwerty", "bob")],
    [("Ключ доступа", "qwerty")],
    [("", "Stage", "Prod"), ("Пароль", "hunter22", "qwerty")],
    [("Сервис", "db"), ("Пароль", "Токен"), ("qwerty", "x")],
    [("Login", "Password", "Failed"), ("bob", "qwerty", "2")],
    [("Логин", "Пар\u00adоль"), ("bob", "qwerty")],
    [("Логин", "Пapoль"), ("bob", "qwerty")],
])
def test_table_secret_is_hidden_whole(rows):
    m = _msg(t.PageBlockTable(title=t.TextEmpty(), rows=[_row(*r) for r in rows]))
    d = serialize.message(m)
    assert not {"qwerty", "secret", "phrase"} & set(d["text"].replace("\n", " ").split()) and d["sensitive"] is True
    with pytest.raises(GuardError):
        mguard.deny_if_sensitive(m, "пересылка")


def test_merged_cell_over_password_column_is_hidden():
    wide = t.PageTableRow([t.PageTableCell(text=P("bob qwerty"), colspan=2)])
    d = serialize.message(_msg(t.PageBlockTable(title=t.TextEmpty(), rows=[_row("Логин", "Пароль"), wide])))
    assert "qwerty" not in d["text"] and d["sensitive"] is True


def test_test_report_is_not_secret():
    m = _msg(t.PageBlockTable(title=t.TextEmpty(), rows=[_row("Suite", "Pass", "Fail"), _row("api", "10", "2")]))
    assert serialize.message(m)["text"] == "Suite | Pass | Fail\napi | 10 | 2" and not mguard.is_sensitive(m)


def test_plain_key_column_is_not_secret():
    m = _msg(t.PageBlockTable(title=t.TextEmpty(), rows=[_row("Ключ", "Описание"), _row("timeout", "Время ожидания")]))
    assert serialize.message(m)["text"] == "Ключ | Описание\ntimeout | Время ожидания" and not mguard.is_sensitive(m)


def test_unsupported_block_cannot_be_forwarded():
    m = _msg(t.PageBlockDetails([t.PageBlockUnsupported()], title=P("Ещё")))
    with pytest.raises(GuardError):
        mguard.deny_if_sensitive(m, "пересылка")


@pytest.mark.parametrize("blocks", [
    [t.PageBlockParagraph(P("Креды")), t.PageBlockList([t.PageListItemText(P("hunter22"))])],
    [t.PageBlockParagraph(P("Pass:")), t.PageBlockOrderedList([t.PageListOrderedItemText(P("hunter22"))])],
    [t.PageBlockList([t.PageListItemText(P("pass:")), t.PageListItemText(P("hunter22"))])],
])
def test_label_and_list_item(blocks):
    d = serialize.message(_msg(*blocks))
    assert "hunter22" not in d["text"] and d["sensitive"] is True


def test_numeric_password_is_not_a_list_marker():
    d = serialize.message(_msg(message="Пароль\n48213795. Никому не сообщай"))
    assert "48213795" not in d["text"] and "Никому" in d["text"]


def test_long_list_keeps_masking():
    d = serialize.message(_msg(t.PageBlockOrderedList([t.PageListOrderedItemText(P("Qwerty123!"))], start=1000)))
    assert "Qwerty123!" not in d["text"]


def test_embed_html_is_checked():
    cap = t.PageCaption(text=t.TextEmpty(), credit=t.TextEmpty())
    with pytest.raises(GuardError):
        mguard.deny_if_sensitive(_msg(t.PageBlockEmbed(caption=cap, html="token=abcdef12")), "пересылка")


def test_plain_checklists_are_not_secrets():
    mguard.check_outgoing("- Доступы\n- Документы", "1. Pass\n2. Fail", "1. Пароль\n2. Телефон")


def test_empty_corner_cell_keeps_columns():
    rows = [_row("", "План А", "План Б"), _row("Цена", "100", "200")]
    assert rich_text(_msg(t.PageBlockTable(title=t.TextEmpty(), rows=rows))) == " | План А | План Б\nЦена | 100 | 200"


def test_partial_message_cannot_be_forwarded():
    with pytest.raises(GuardError):
        mguard.deny_if_sensitive(_msg(t.PageBlockParagraph(P("а")), part=True), "пересылка")


def test_table_headings_are_not_secrets():
    head = t.PageTableRow([t.PageTableCell(text=P(c), header=True) for c in ("Token", "Описание", "Срок")])
    assert serialize.message(_msg(t.PageBlockTable(title=t.TextEmpty(), rows=[head])))["text"] == "Token | Описание | Срок"
    mguard.check_outgoing("Pass | Fail | Skip", "| Token | Описание |")


def test_price_table_is_not_masked():
    d = serialize.message(_msg(t.PageBlockTable(title=P("Цены"), rows=[_row("Вода", "50 бат/м3"), _row("Депозит", "5000")])))
    assert d["text"] == "Цены\nВода | 50 бат/м3\nДепозит | 5000" and "sensitive" not in d
