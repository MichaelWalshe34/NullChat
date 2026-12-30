import html
import re
import unicodedata


def clean_raw(value):
    return ''.join(' ' if c in '\r\n\t' else c for c in str(value or '') if c in '\r\n\t' or unicodedata.category(c) not in ('Cc', 'Cf'))


def clean_preserve_spaces(value):
    return html.escape(clean_raw(value), quote=True)


def clean(value):
    return html.escape(' '.join(clean_raw(value).split()), quote=True)


def color(value):
    return value if isinstance(value, str) and re.fullmatch(r'#[0-9a-fA-F]{6}', value) else ''
