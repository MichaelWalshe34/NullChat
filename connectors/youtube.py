import asyncio
import json
import re
import time
from urllib.parse import parse_qs, urlparse

import httpx
from core.models import ChatMessage, validate_avatar_url
from connectors.backoff import cooldown
from connectors.runtime import ManagedConnector, RetryError, StopConnection
from connectors.sanitize import clean

BASE = 'https://youtube.googleapis.com/youtube/v3'


def video_id(value):
    value = value.strip()
    if re.fullmatch(r'[\w-]{11}', value):
        return value
    url = urlparse(value if '://' in value else 'https://' + value)
    host = (url.hostname or '').lower()
    parts = url.path.strip('/').split('/')
    if host in ('youtu.be', 'www.youtu.be'):
        candidate = parts[0]
    elif host in ('youtube.com', 'www.youtube.com', 'm.youtube.com'):
        candidate = parse_qs(url.query).get('v', [''])[0] if url.path == '/watch' else parts[1] if len(parts) > 1 and parts[0] in ('live', 'shorts') else ''
    else:
        candidate = ''
    return candidate if re.fullmatch(r'[\w-]{11}', candidate) else ''


async def json_stream(response):
    decoder = json.JSONDecoder()
    buffer = ''
    async for chunk in response.aiter_text():
        buffer += chunk
        while True:
            buffer = buffer.lstrip(' \r\n\t[,]')
            if not buffer:
                break
            try:
                obj, end = decoder.raw_decode(buffer)
            except json.JSONDecodeError:
                break
            buffer = buffer[end:]
            if isinstance(obj, dict):
                yield obj
            elif isinstance(obj, list):
                for item in obj:
                    if isinstance(item, dict):
                        yield item
    if buffer.strip(' \r\n\t,[]'):
        raise ValueError('Incomplete streamed JSON')


class YouTubeConnector(ManagedConnector):
    platform = 'youtube'

    async def _connect(self, channel, secret):
        vid = video_id(channel)
        if not vid:
            raise RetryError('Invalid YouTube video ID or URL.')
        if not secret:
            raise RetryError('A YouTube API key is required.')
        async with httpx.AsyncClient(timeout=httpx.Timeout(30, read=60)) as client:
            response = await client.get(BASE + '/videos', params={'part': 'liveStreamingDetails', 'id': vid, 'key': secret})
            self._check(response)
            items = response.json().get('items', [])
            if not items:
                raise RetryError('YouTube video not found.')
            chat = items[0].get('liveStreamingDetails', {}).get('activeLiveChatId')
            if not chat:
                raise RetryError('This video has no active live chat.')
            params = {'liveChatId': chat, 'part': 'snippet,authorDetails', 'key': secret}
            failures = 0
            polling = False
            while True:
                if polling:
                    response = await client.get(BASE + '/liveChat/messages', params=params)
                    self._check(response)
                    payload = response.json()
                    self._process(payload, params)
                    self._status('connected', 'Polling live chat')
                    await asyncio.sleep(max(0, payload.get('pollingIntervalMillis', 5000) / 1000))
                    continue
                try:
                    async with client.stream('GET', BASE + '/liveChat/messages/stream', params=params) as response:
                        if response.status_code in (400, 403, 404, 405, 501):
                            if response.status_code == 403:
                                await response.aread()
                                try:
                                    error = response.json().get('error', {})
                                    reasons = {item.get('reason') for item in error.get('errors', [])}
                                    reasons.add(error.get('status'))
                                except (ValueError, AttributeError, TypeError):
                                    reasons = set()
                                if reasons & {'quotaExceeded', 'rateLimitExceeded', 'userRateLimitExceeded', 'dailyLimitExceeded', 'RESOURCE_EXHAUSTED'}:
                                    self._check(response)
                            if cooldown(response.headers):
                                self._check(response)
                            polling = True
                            continue
                        self._check(response)
                        count = 0
                        started = time.monotonic()
                        async for payload in json_stream(response):
                            count += 1
                            self._process(payload, params)
                            self._status('connected', 'Streaming live chat')
                        failures = 0 if count or time.monotonic() - started >= 5 else failures + 1
                except (httpx.TransportError, ValueError):
                    failures += 1
                if failures >= 3:
                    polling = True
                elif failures:
                    await asyncio.sleep(min(2 ** (failures - 1), 30))

    def _check(self, response):
        if response.status_code == 429 or response.status_code >= 400:
            delay = cooldown(response.headers)
            if response.status_code == 403 or (response.status_code == 429 and not delay):
                delay = max(60, delay)
            raise RetryError(f'YouTube API returned HTTP {response.status_code}; check access or quota.', delay)

    def _process(self, payload, params):
        if payload.get('nextPageToken'):
            params['pageToken'] = payload['nextPageToken']
        for item in payload.get('items', []):
            snippet = item.get('snippet', {})
            author = item.get('authorDetails', {})
            from datetime import datetime
            try:
                timestamp = datetime.fromisoformat(snippet.get('publishedAt', '').replace('Z', '+00:00')).timestamp()
            except ValueError:
                timestamp = time.time()
            text = snippet.get('displayMessage') or snippet.get('textMessageDetails', {}).get('messageText', '')
            badges = [label for key, label in (('isChatOwner', 'owner'), ('isChatModerator', 'mod'), ('isChatSponsor', 'sponsor'), ('isVerified', 'verified')) if author.get(key)]
            roles = [label for key, label in (('isChatOwner', 'broadcaster'), ('isChatModerator', 'moderator'), ('isChatSponsor', 'member'), ('isVerified', 'verified')) if author.get(key)]
            event = 'subscription' if snippet.get('type') in ('newSponsorEvent', 'memberMilestoneChatEvent', 'membershipGiftingEvent', 'membershipGiftReceivedEvent') else 'message'
            self._publish(ChatMessage(str(item.get('id', '')), 'youtube', clean(author.get('displayName', '')), clean(text), timestamp, badges=badges, author_id=clean(author.get('channelId', '')), avatar_url=validate_avatar_url(author.get('profileImageUrl', '')), roles=roles, event_type=event, system_text=clean(text) if event == 'subscription' else ''))
        if payload.get('offlineAt'):
            self._status('disconnected', 'YouTube live chat has ended.')
            raise StopConnection()
