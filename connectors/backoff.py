import time
from email.utils import parsedate_to_datetime


def backoff(attempt):
    return min(30, 2 ** min(max(0, attempt), 5))


def cooldown(headers, now=None):
    now = time.time() if now is None else now
    headers = {str(k).lower(): v for k, v in (headers or {}).items()}
    value = headers.get('retry-after')
    if value is not None:
        try:
            return max(0, float(value))
        except (ValueError, TypeError):
            try:
                return max(0, parsedate_to_datetime(value).timestamp() - now)
            except (ValueError, TypeError, OverflowError):
                pass
    for key in ('ratelimit-reset', 'x-ratelimit-reset'):
        try:
            return max(0, float(headers[key]) - now)
        except (KeyError, ValueError, TypeError):
            pass
    return 0
