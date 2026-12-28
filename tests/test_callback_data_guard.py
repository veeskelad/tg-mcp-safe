"""Скрытые данные inline-кнопок: «префикс:значение» не пароль, токен — по-прежнему кред."""
import types as pytypes

from telethon.tl import types

from tg_mcp_safe.guard.messages import is_sensitive

TOKEN = "glpat-" + "Ab3dEf6hIj9kLm2nOp5q"


def _msg(text, data):
    markup = types.ReplyInlineMarkup(rows=[types.KeyboardButtonRow(buttons=[
        types.KeyboardButtonCallback(text="📢 Рассылка", data=data)])])
    return pytypes.SimpleNamespace(id=1, sender_id=1234567, chat_id=1234567, message=text,
                                   media=None, reply_markup=markup)


def test_aiogram_callback_data_is_not_a_password():
    assert not is_sensitive(_msg("Админ-панель", b"adm_root:service"))


def test_token_in_callback_data_is_still_sensitive():
    assert is_sensitive(_msg("Админ-панель", TOKEN.encode()))


def test_password_in_visible_text_is_still_sensitive():
    assert is_sensitive(_msg("password: Hunter2xyz!", b"adm_root:service"))
