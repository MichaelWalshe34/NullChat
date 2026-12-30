import html
import re
import unicodedata


def clean(value):
    text = str(value or '')
    text = ''.join(' ' if c in '\r\n\t' else c for c in text if c in '\r\n\t' or unicodedata.category(c) not in ('Cc', 'Cf'))
    return html.escape(' '.join(text.split()), quote=True)


def color(value):
    return value if isinstance(value, str) and re.fullmatch(r'#[0-9a-fA-F]{6}', value) else ''
