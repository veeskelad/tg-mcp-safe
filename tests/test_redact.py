import pytest
from tg_mcp_safe.guard import redact

# фейковые значения, собраны из частей, чтобы не светиться в git-сканерах
GL = "glpat-" + "Ab3dEf6hIj9kLm2nOp5q"
BOT = "1234567890:" + "AAH" + "x9Kq2LmN8pQr4StUv6WxYz0AbCdEfGhIjK"
JWT = "eyJhbGciOiJIUzI1NiJ9." + "eyJzdWIiOiIxMjM0NTY3ODkwIn0." + "dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"

@pytest.mark.parametrize("text", [
    f"мой токен {GL} держи",
    f"бот: {BOT}",
    f"Authorization: Bearer {JWT}",
    "Код для входа в Telegram: 52814. Не давайте его никому",
    "Login code: 12345. Do not give this code to anyone",
    "48213 — ваш код подтверждения",
    "пароль: Qwerty!2024",
    "password = hunter22",
    "postgres://app:S3cr3tPass@db:5432/x",
    "https://example.com/cb?access_token=abcd1234efgh",
    "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXk\n-----END OPENSSH PRIVATE KEY-----",
    "AKIA" + "ABCDEFGHIJKLMNOP",
    "sk-ant-" + "api03-abcdefghijklmnopqrstuvwxyz",
    "карта 4111 1111 1111 1111",
    "1BVtsOK8Bu" + "zWm9fQ3pL7xR2nT5vY8cA1dE4gH6jK9mN0qS3uW5zB7",
])
def test_masked(text):
    out = redact.redact(text)
    assert "‹скрыто" in out
    assert redact.detect(text)

@pytest.mark.parametrize("text", [
    "Привет! Встречаемся в 19:30 у метро",
    "В 2024 году выручка 15000 рублей",
    "Смотри https://github.com/chigwell/telegram-mcp/pull/157",
    "commit 48a6237 Merge pull request",
    "номер заказа 5521, позвони +7 999 123-45-67",
    "это не пароль, а пасспорт",
    "sha256 e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
])
def test_not_masked(text):
    assert redact.redact(text) == text, redact.redact(text)

def test_split_secret():
    spaced = " ".join(GL)
    assert redact.detect(spaced)
    assert "‹скрыто" in redact.redact(spaced)

def test_homoglyph():
    # кириллические р и а внутри glpat-
    t = "glраt-" + "Ab3dEf6hIj9kLm2nOp5q"
    assert redact.detect(t)

def test_invisible_chars():
    t = GL[:5] + "​" + GL[5:]
    assert redact.detect(t)


def test_file_name_slug_is_not_token():
    # имя файла из слов через дефис (14.12.2026: get_media_content отказал на .md с индексами)
    assert redact.detect("DEV-7421-indeksy-na-prod.md") == []
    assert redact.detect("Report-2026-12-14-Final_Version.pdf") == []


def test_mixed_tokens_with_separators_still_caught():
    assert "random_token" in redact.detect("ключ 4f8a9c2E-1b7d-4e3F-9a0b-7c6d5e4f3a2B для api")
    assert "random_token" in redact.detect("токен aB3dE5fG7hJ9-kL2mN4pQ6rS8tV0wX вот")


def test_sql_keyword_after_label_is_not_secret():
    # 15.12.2026: «token IS NOT NULL» в условии индекса маскировался как labeled_secret
    assert redact.detect("WHERE delete_date IS NULL AND token IS NOT NULL AND user_name IS NOT NULL") == []
    assert redact.detect("password: null") == []
    assert "labeled_secret" in redact.detect("token is Xk9pQ2mZ")
    assert "labeled_secret" in redact.detect("пароль: hunter2nott")
