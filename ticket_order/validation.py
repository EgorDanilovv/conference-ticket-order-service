"""Проверка входных данных. Все значения проходят через эти функции до попадания в бизнес-логику.
SQL везде параметризованный, поэтому «исполняемые команды» в полях остаются обычным текстом;
валидация дополнительно отсекает управляющие символы, слишком длинные строки и неверные форматы."""
import re
import unicodedata

from .errors import Unprocessable

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]{1,190}\.[A-Za-z]{2,24}$")
SLUG_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
EVENT_ID_RE = re.compile(r"^[A-Za-z0-9_.:\-]{1,128}$")
CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


def _bad(field, why):
    raise Unprocessable(f"{field}: {why}", field=field)


def text(value, field, max_len=200, required=True, multiline=False):
    if value is None or value == "":
        if required:
            _bad(field, "is required")
        return None
    if not isinstance(value, str):
        _bad(field, "must be a string")
    value = value.strip()
    if required and not value:
        _bad(field, "is required")
    if len(value) > max_len:
        _bad(field, f"must be at most {max_len} characters")
    for ch in value:
        cat = unicodedata.category(ch)
        if cat == "Cs" or (cat == "Cc" and not (multiline and ch in "\n\t")):
            _bad(field, "contains control characters")
    return value or None


def email(value, field):
    value = text(value, field, 254, required=True)
    if not EMAIL_RE.match(value):
        _bad(field, "must be a valid email address")
    return value.lower()


def slug(value, field):
    if not isinstance(value, str) or not SLUG_RE.match(value):
        _bad(field, "must be 1-64 characters: letters, digits, '.', '_' or '-'")
    return value


def event_id(value, field):
    if not isinstance(value, str) or not EVENT_ID_RE.match(value):
        _bad(field, "must be 1-128 characters: letters, digits, '.', '_', ':' or '-'")
    return value


def integer(value, field, minimum=0, maximum=10**12, required=True):
    if value is None and not required:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or not minimum <= value <= maximum:
        _bad(field, f"must be an integer from {minimum} to {maximum}")
    return value


def currency(value, field):
    if not isinstance(value, str) or not CURRENCY_RE.match(value):
        _bad(field, "must be a 3-letter ISO currency code")
    return value
