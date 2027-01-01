import asyncio
import random
import time
from datetime import datetime
from urllib.parse import urlparse

import httpx
import websockets
from core.models import ChatMessage
from connectors.runtime import ManagedConnector, RetryError
from connectors.sanitize import clean, color
from connectors.emotes import parse_twitch_emotes


def channel_name(value):
    value = value.strip()
    if '://' in value:
        value = urlparse(value).path.strip('/').split('/')[0]
    return value.lstrip('#@').lower()


def tags_decode(value):
    replacements = {'s': ' ', ':': ';', 'r': '\r', 'n': '\n', '\\': '\\'}
    result = ''
    i = 0
    while i < len(value):
        if value[i] == '\\' and i + 1 < len(value):
            i += 1
            result += replacements.get(value[i], value[i])
        else:
            result += value[i]
        i += 1
    return result


TWITCH_GQL_URL = 'https://gql.twitch.tv/gql'
TWITCH_PUBLIC_CLIENT_ID = 'kimne78kx3ncx6brgo4mv6wki5h1ko'
TWITCH_VIEWER_QUERY = 'query($login: String!) { user(login: $login) { stream { viewersCount createdAt } } }'
VIEWER_POLL_INTERVAL = 30.0


def parse_viewer_count(payload) -> tuple[bool, int | None]:
    """Return (valid, count). valid=False means leave the previous count unchanged."""
    if not isinstance(payload, dict):
        return False, None
    data = payload.get('data')
    if not isinstance(data, dict):
        return False, None
    user = data.get('user')
    if user is None:
        return True, None
    if not isinstance(user, dict):
        return False, None
    stream = user.get('stream')
    if stream is None:
        return True, None
    if not isinstance(stream, dict):
        return False, None
    count = stream.get('viewersCount')
    if isinstance(count, bool) or count is None:
        return False, None
    try:
        return True, max(0, int(count))
    except (TypeError, ValueError):
        return False, None


def parse_stream_start(stream) -> float | None:
    value = stream.get('createdAt') if isinstance(stream, dict) else None
    if not isinstance(value, str):
        return None
    try:
        started = datetime.fromisoformat(value)
        if started.tzinfo is not None:
            stamp = started.timestamp()
            if 0 < stamp <= time.time():
                return stamp
    except (ValueError, OverflowError, OSError):
        pass
    return None


class AuthError(Exception):
    pass


class TwitchConnector(ManagedConnector):
    platform = 'twitch'
    _viewer_poll_interval = VIEWER_POLL_INTERVAL

    async def _fetch_viewer_count(self, client, channel):
        try:
            async with asyncio.timeout(10):
                response = await client.post(
                    TWITCH_GQL_URL,
                    headers={'Client-ID': TWITCH_PUBLIC_CLIENT_ID},
                    json={'query': TWITCH_VIEWER_QUERY, 'variables': {'login': channel}},
                )
            if response.status_code != 200:
                return
            payload = response.json()
        except asyncio.CancelledError:
            raise
        except Exception:
            return
        valid, count = parse_viewer_count(payload)
        if valid:
            user = payload['data'].get('user')
            start = parse_stream_start(user.get('stream') if user else None)
            self._set_viewer_count(count, stream_started_at=start)

    async def _poll_viewers(self, channel):
        async with httpx.AsyncClient() as client:
            while True:
                await self._fetch_viewer_count(client, channel)
                await asyncio.sleep(self._viewer_poll_interval)

    async def _connect(self, channel, secret):
        channel = channel_name(channel)
        if not channel or not channel.replace('_', '').isalnum():
            raise RetryError('Invalid Twitch channel.')
        try:
            await self._session(channel, None)
        except AuthError:
            if not secret:
                raise RetryError('Anonymous Twitch login failed; supply a chat:read OAuth token.')
            try:
                await self._session(channel, secret)
            except AuthError:
                raise RetryError('Twitch OAuth login failed; check the chat:read token.')

    async def _session(self, channel, secret):
        nick = f'justinfan{random.randrange(100000, 999999999)}'
        if secret is not None:
            async with httpx.AsyncClient() as client:
                response = await client.get('https://id.twitch.tv/oauth2/validate', headers={'Authorization': 'OAuth ' + secret.removeprefix('oauth:')})
                if response.status_code != 200:
                    raise AuthError()
                nick = response.json().get('login', '')
                if not nick:
                    raise AuthError()
        password = 'SCHMOOPIIE' if secret is None else 'oauth:' + secret.removeprefix('oauth:')
        async with websockets.connect('wss://irc-ws.chat.twitch.tv:443') as ws:
            await ws.send('CAP REQ :twitch.tv/tags twitch.tv/commands')
            await ws.send(f'PASS {password}')
            await ws.send(f'NICK {nick}')
            await ws.send(f'JOIN #{channel}')
            welcome = joined = False
            try:
                async with asyncio.timeout(15):
                    while not (welcome and joined):
                        data = await ws.recv()
                        for line in data.splitlines():
                            if line.startswith('@'):
                                self._message(line)
                            if line.startswith('PING'):
                                await ws.send('PONG' + line[4:])
                            if 'Login authentication failed' in line or 'Login unsuccessful' in line:
                                raise AuthError()
                            if ' 001 ' in line:
                                welcome = True
                            if f' join #{channel}' in line.lower():
                                joined = True
                self._status('connected')
                poll_task = asyncio.create_task(self._poll_viewers(channel))
                try:
                    async for data in ws:
                        for line in data.splitlines():
                            if line.startswith('PING'):
                                await ws.send('PONG' + line[4:])
                            else:
                                self._message(line)
                finally:
                    poll_task.cancel()
                    await asyncio.gather(poll_task, return_exceptions=True)
            except (TimeoutError, websockets.exceptions.ConnectionClosed) as exc:
                if not (welcome and joined):
                    raise AuthError() from exc
                raise

    def _message(self, line):
        tagpart, _, rest = line.partition(' ')
        tags = dict(item.split('=', 1) for item in tagpart[1:].split(';') if '=' in item) if tagpart.startswith('@') else {}
        command_line = rest if tagpart.startswith('@') else line
        parts = command_line.split(' ', 3)
        if len(parts) < 3:
            return
        command, channel = parts[1], parts[2].lstrip('#')
        room_id = tags.get('room-id', '')
        if room_id and self._pipeline:
            self._pipeline.ensure_channel_emotes(room_id, channel)
        if command not in ('PRIVMSG', 'USERNOTICE'):
            return
        notice = tags.get('msg-id', '')
        if command == 'USERNOTICE' and notice not in ('sub', 'resub', 'subgift', 'submysterygift', 'raid'):
            return
        prefix = rest if tags else line
        username = tags_decode(tags.get('display-name', '')) or prefix.lstrip(':').split('!', 1)[0]
        text = parts[3][1:] if len(parts) > 3 and parts[3].startswith(':') else ''
        try:
            timestamp = int(tags.get('tmi-sent-ts', '')) / 1000
        except ValueError:
            timestamp = time.time()
        badges = [clean(x.split('/')[0]) for x in tags.get('badges', '').split(',') if x]
        roles = [role for role in ('broadcaster', 'moderator', 'vip', 'subscriber') if role in badges or (role == 'moderator' and tags.get('mod') == '1')]
        event = 'message' if command == 'PRIVMSG' else 'raid' if notice == 'raid' else 'subscription'
        metadata = {key: clean(tags_decode(tags.get('msg-param-' + key, ''))) for key in ('months', 'viewers', 'sub-plan', 'cumulative-months', 'viewerCount', 'displayName') if tags.get('msg-param-' + key)}
        self._publish(ChatMessage(tags.get('id', ''), 'twitch', clean(username), clean(text), timestamp, color(tags.get('color', '')), badges, event_type=event, author_id=clean(tags.get('user-id', '')), channel=clean(channel), roles=roles, system_text=clean(tags_decode(tags.get('system-msg', ''))), metadata=metadata, segments=parse_twitch_emotes(text, tags.get('emotes', ''))))
