import asyncio
import html
import re
import threading
import time

import httpx
from core.models import EmoteToken, MessageSegment, validate_emote_url
from connectors.sanitize import clean_preserve_spaces


def parse_twitch_emotes(text, tag):
    ranges = []
    for group in str(tag or '').split('/'):
        emote_id, sep, positions = group.partition(':')
        if not sep or not re.fullmatch(r'[A-Za-z0-9_-]+', emote_id):
            continue
        for position in positions.split(','):
            match = re.fullmatch(r'(\d+)-(\d+)', position)
            if match:
                start, end = map(int, match.groups())
                if 0 <= start <= end < len(text):
                    ranges.append((start, end, emote_id))
    result, cursor = [], 0
    for start, end, emote_id in sorted(ranges):
        if start < cursor:
            continue
        url = validate_emote_url(f'https://static-cdn.jtvnw.net/emoticons/v2/{emote_id}/default/dark/2.0')
        if not url:
            continue
        if start > cursor:
            result.append(MessageSegment('text', clean_preserve_spaces(text[cursor:start])))
        code = clean_preserve_spaces(text[start:end + 1])
        result.append(MessageSegment('emote', code, EmoteToken(emote_id, code, 'twitch', url, animated=True)))
        cursor = end + 1
    if cursor < len(text) or not result:
        result.append(MessageSegment('text', clean_preserve_spaces(text[cursor:])))
    return result


class EmoteCatalog:
    def __init__(self, http_client=None):
        self._client = http_client
        self._enabled = {'twitch': True, '7tv': False, 'bttv': False, 'ffz': False}
        self._status = {p: ('idle' if on else 'disabled') for p, on in self._enabled.items()}
        self._tokens = {p: {} for p in self._enabled}
        self._lock = threading.RLock()
        self._loading = set()
        self._loaded = {}
        self._last_channel = None
        self._generation = 0
        self._closed = False

    def set_enabled(self, providers):
        reload_channel = None
        with self._lock:
            for provider, enabled in providers.items():
                if provider in self._enabled:
                    if self._enabled[provider] != bool(enabled):
                        self._loaded.clear()
                        self._generation += 1
                        if provider != 'twitch' and enabled:
                            reload_channel = self._last_channel
                        self._enabled[provider] = bool(enabled)
                        self._status[provider] = 'idle' if enabled else 'disabled'
        if reload_channel:
            self.ensure_channel(*reload_channel)

    def provider_status(self):
        with self._lock:
            return dict(self._status)

    async def load_channel(self, room_id, channel=''):
        room_id, channel = str(room_id), str(channel)
        if not re.fullmatch(r'\d+', room_id):
            return
        client = self._client or httpx.AsyncClient(timeout=8, follow_redirects=False)
        try:
            for provider in ('7tv', 'bttv', 'ffz'):
                if not self._enabled[provider] or self._closed:
                    continue
                self._status[provider] = 'loading'
                try:
                    async def get(url):
                        response = await client.get(url, timeout=8)
                        response.raise_for_status()
                        return response.json()
                    tokens = {}
                    if provider == '7tv':
                        glob = await get('https://7tv.io/v3/emote-sets/global')
                        try:
                            chan = await get(f'https://7tv.io/v3/users/twitch/{room_id}')
                        except httpx.HTTPStatusError as exc:
                            if exc.response.status_code != 404: raise
                            chan = {}
                        entries = glob.get('emotes', []) + (chan.get('emote_set') or {}).get('emotes', [])
                        for item in entries:
                            data = item.get('data') or {}
                            eid, code = str(item.get('id', '')), str(item.get('name', ''))
                            url = validate_emote_url(f'https://cdn.7tv.app/emote/{eid}/2x.webp')
                            if url and code and re.fullmatch(r'[A-Za-z0-9_-]+', eid):
                                tokens[code] = EmoteToken(eid, clean_preserve_spaces(code), provider, url, bool(data.get('animated')), bool(item.get('flags', 0) & 1))
                    elif provider == 'bttv':
                        glob = await get('https://api.betterttv.net/3/cached/emotes/global')
                        try:
                            chan = await get(f'https://api.betterttv.net/3/cached/users/twitch/{room_id}')
                        except httpx.HTTPStatusError as exc:
                            if exc.response.status_code != 404: raise
                            chan = {}
                        for item in glob + chan.get('channelEmotes', []) + chan.get('sharedEmotes', []):
                            eid, code = str(item.get('id', '')), str(item.get('code', ''))
                            url = validate_emote_url(f'https://cdn.betterttv.net/emote/{eid}/2x')
                            if url and code and re.fullmatch(r'[A-Za-z0-9_-]+', eid):
                                tokens[code] = EmoteToken(eid, clean_preserve_spaces(code), provider, url, item.get('imageType') == 'gif')
                    else:
                        glob = await get('https://api.frankerfacez.com/v1/set/global')
                        try:
                            chan = await get(f'https://api.frankerfacez.com/v1/room/id/{room_id}')
                        except httpx.HTTPStatusError as exc:
                            if exc.response.status_code != 404: raise
                            if not re.fullmatch(r'[A-Za-z0-9_]+', channel): raise
                            try:
                                chan = await get(f'https://api.frankerfacez.com/v1/room/{channel}')
                            except httpx.HTTPStatusError as fallback:
                                if fallback.response.status_code != 404: raise
                                chan = {}
                        for payload in (glob, chan):
                            for emote_set in payload.get('sets', {}).values():
                                for item in emote_set.get('emoticons', []):
                                    eid, code = str(item.get('id', '')), str(item.get('name', ''))
                                    scale = '2' if '2' in item.get('urls', {}) else '1'
                                    url = validate_emote_url(f'https://cdn.frankerfacez.com/emoticon/{eid}/{scale}')
                                    if url and code and re.fullmatch(r'\d+', eid):
                                        tokens[code] = EmoteToken(eid, clean_preserve_spaces(code), provider, url, bool(item.get('animated')))
                    with self._lock:
                        self._tokens[provider] = tokens
                        self._status[provider] = f'ready ({len(tokens)})' if self._enabled[provider] else 'disabled'
                except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
                    self._status[provider] = 'error: unavailable' if self._enabled[provider] else 'disabled'
        finally:
            if self._client is None:
                await client.aclose()

    def ensure_channel(self, room_id, channel=''):
        key = (str(room_id), str(channel))
        with self._lock:
            self._last_channel = key
            if key in self._loading or time.monotonic() - self._loaded.get(key, 0) < 300 or self._closed or not any(self._enabled[p] for p in ('7tv', 'bttv', 'ffz')):
                return
            self._loading.add(key)
            generation = self._generation
        def run():
            try: asyncio.run(self.load_channel(*key))
            finally:
                with self._lock:
                    self._loading.discard(key)
                    reload_channel = self._last_channel if generation != self._generation else None
                    if reload_channel is None:
                        self._loaded[key] = time.monotonic()
                if reload_channel:
                    self.ensure_channel(*reload_channel)
        threading.Thread(target=run, name='nullchat-emotes', daemon=True).start()

    def expand(self, segments):
        with self._lock:
            tokens = {code: token for p in ('7tv', 'bttv', 'ffz') if self._enabled[p] for code, token in self._tokens[p].items()}
        if not tokens:
            return segments
        pattern = re.compile(r'(?<!\w)(' + '|'.join(re.escape(x) for x in sorted(tokens, key=len, reverse=True)) + r')(?!\w)')
        output = []
        for segment in segments:
            if segment.kind != 'text':
                output.append(segment)
                continue
            raw = html.unescape(segment.text)
            cursor = 0
            for match in pattern.finditer(raw):
                if match.start() > cursor:
                    output.append(MessageSegment('text', clean_preserve_spaces(raw[cursor:match.start()])))
                token = tokens[match.group()]
                output.append(MessageSegment('emote', token.code, token))
                cursor = match.end()
            if cursor < len(raw):
                output.append(MessageSegment('text', clean_preserve_spaces(raw[cursor:])))
        return output

    def close(self):
        self._closed = True
