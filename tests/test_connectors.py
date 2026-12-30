import asyncio
import threading
import time
from datetime import datetime, timezone
from email.utils import format_datetime
from types import SimpleNamespace

import pytest
from core.bus import ChatEventBus
from core.models import ChatMessage, ConnectionStatus
from connectors import create_connectors, shutdown_connectors
from connectors.backoff import backoff, cooldown
from connectors.sanitize import clean, color
from connectors.twitch import TwitchConnector, channel_name
from connectors.youtube import YouTubeConnector, video_id, json_stream
from connectors.tiktok import TikTokConnector, username
from connectors.runtime import RetryError


def msg(i, platform='twitch'):
    return ChatMessage(str(i), platform, 'user', 'text', 0)


def test_bus_bounds_dedup_and_clear():
    b = ChatEventBus(max_queue_size=2, max_status_queue_size=2, dedup_window_size=2)
    for i in range(510):
        assert b.publish_message(msg(i))
    assert [m.message_id for m in b.drain_messages()] == ['508', '509']
    assert len(b.get_recent_messages()) == 500
    assert not b.publish_message(msg(509))
    assert b.publish_message(msg(509, 'youtube'))
    assert b.publish_message(msg('')) and b.publish_message(msg(''))
    for i in range(3):
        b.publish_status(ConnectionStatus('twitch', 'error', str(i)))
    assert [s.detail for s in b.drain_statuses()] == ['1', '2']
    b.clear()
    assert b.get_recent_messages() == [] and b.get_status('twitch').state == 'disconnected'
    assert b.publish_message(msg(509))


def test_bus_threads():
    b = ChatEventBus(max_queue_size=10000, max_buffer_size=10000, dedup_window_size=10000)
    threads = [threading.Thread(target=lambda: [b.publish_message(msg(i)) for i in range(1000)]) for _ in range(4)]
    for t in threads: t.start()
    for t in threads: t.join()
    assert len(b.drain_messages()) == 1000


def test_backoff_and_headers():
    assert [backoff(i) for i in range(7)] == [1, 2, 4, 8, 16, 30, 30]
    assert cooldown({'Retry-After': '90'}, 1000) == 90
    assert cooldown({'Retry-After': format_datetime(datetime.fromtimestamp(1100, timezone.utc))}, 1000) == 100
    assert cooldown({'RateLimit-Reset': '1100', 'RateLimit-Remaining': '0'}, 1000) == 100
    assert cooldown({'X-RateLimit-Reset': '1100'}, 1000) == 100


def test_sanitize():
    assert clean('<b>"x"</b>\n\t\x00\u202ey') == '&lt;b&gt;&quot;x&quot;&lt;/b&gt; y'
    assert color('#aA1234') == '#aA1234'
    assert color('red; bad') == ''


@pytest.mark.parametrize('value', ['abcdefghijk', 'https://youtu.be/abcdefghijk?t=3', 'https://www.youtube.com/watch?v=abcdefghijk&x=1', 'https://youtube.com/live/abcdefghijk?x=1'])
def test_video_id(value):
    assert video_id(value) == 'abcdefghijk'


def test_names():
    assert channel_name('https://twitch.tv/Foo') == 'foo'
    assert username('https://www.tiktok.com/@foo/live') == 'foo'


@pytest.mark.asyncio
async def test_stream_parser():
    class Response:
        async def aiter_text(self):
            for x in ['[{"items":', ' []}, {"nextPage', 'Token":"abc"}]']:
                yield x
    assert [x async for x in json_stream(Response())] == [{'items': []}, {'nextPageToken': 'abc'}]


def test_youtube_process_dedup_and_redaction():
    b = ChatEventBus()
    c = YouTubeConnector(b)
    p = {}
    payload = {'nextPageToken':'next', 'items':[{'id':'same', 'snippet':{'displayMessage':'<hello>'}, 'authorDetails':{'displayName':'"a"'}}]}
    c._process(payload, p)
    c._process(payload, p)
    assert p['pageToken'] == 'next'
    assert len(b.get_recent_messages()) == 1
    assert b.get_recent_messages()[0].text == '&lt;hello&gt;'
    with pytest.raises(RetryError) as e:
        c._check(SimpleNamespace(status_code=429, headers={'Retry-After':'90'}))
    assert e.value.delay == 90
    assert 'key=' not in str(e.value)


def test_twitch_parse():
    b = ChatEventBus()
    c = TwitchConnector(b)
    c._message('@id=123;display-name=Name;color=#AABBCC;badges=subscriber/2;tmi-sent-ts=1000 :name!a PRIVMSG #test :<hello>')
    m = b.get_recent_messages()[0]
    assert (m.message_id, m.username, m.text, m.color, m.badges, m.timestamp) == ('123', 'Name', '&lt;hello&gt;', '#AABBCC', ['subscriber'], 1)


def test_shutdown_interrupts_sleep():
    b = ChatEventBus()
    cs = create_connectors(b)
    async def wait(channel, secret):
        raise RetryError('cooldown', 300)
    cs['twitch']._connect = wait
    cs['twitch'].start('x')
    for _ in range(100):
        if cs['twitch'].status.state == 'error': break
        time.sleep(.01)
    start = time.monotonic()
    shutdown_connectors(cs)
    assert time.monotonic() - start < 2
    assert not any(t.name.startswith('nullchat-') for t in threading.enumerate())


@pytest.mark.asyncio
async def test_tiktok_rate_limit():
    class SignatureRateLimitError(Exception):
        response = SimpleNamespace(headers={'Retry-After':'120', 'RateLimit-Remaining':'0'})
        retry_after = 0
    class Client:
        def __init__(self, **kwargs): pass
        def on(self, event): return lambda fn: fn
        async def start(self): raise SignatureRateLimitError()
        async def disconnect(self, close_client=False): pass
    c = TikTokConnector(ChatEventBus(), client_factory=Client)
    with pytest.raises(RetryError) as e:
        await c._connect('abc', None)
    assert e.value.delay == 120 and 'rate limit' in str(e.value)

@pytest.mark.asyncio
async def test_twitch_handshake_and_ping(monkeypatch):
    import connectors.twitch as twitch
    class Socket:
        def __init__(self): self.sent=[]; self.incoming=iter([':server 001 guest :welcome', ':guest!u JOIN #foo'])
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def send(self, data): self.sent.append(data)
        async def recv(self): return next(self.incoming)
        def __aiter__(self):
            async def messages():
                yield 'PING :server\r\n@id=1;display-name=Foo :foo!a PRIVMSG #foo :hello'
            return messages()
    sock = Socket()
    monkeypatch.setattr(twitch.websockets, 'connect', lambda *a, **k: sock)
    bus = ChatEventBus()
    await TwitchConnector(bus)._connect('foo', None)
    assert 'PONG :server' in sock.sent
    assert bus.get_recent_messages()[0].text == 'hello'
    assert bus.get_status('twitch').state == 'connected'


@pytest.mark.asyncio
async def test_twitch_fallback(monkeypatch):
    from connectors.twitch import AuthError
    c = TwitchConnector(ChatEventBus())
    calls = []
    async def session(channel, secret):
        calls.append(secret)
        if secret is None: raise AuthError()
    monkeypatch.setattr(c, '_session', session)
    await c._connect('foo', 'oauth:private')
    assert calls == [None, 'oauth:private']
    with pytest.raises(RetryError) as e:
        await c._connect('foo', None)
    assert 'private' not in str(e.value)

@pytest.mark.asyncio
async def test_youtube_fallback_poll_interval_and_tokens(monkeypatch):
    import connectors.youtube as youtube
    calls = []
    sleeps = []
    class Response:
        status_code = 200
        headers = {}
        def __init__(self, data=None, status=200): self.data=data; self.status_code=status
        def json(self): return self.data
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
    class Client:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def get(self, url, params):
            calls.append((url, dict(params)))
            if url.endswith('/videos'):
                return Response({'items':[{'liveStreamingDetails':{'activeLiveChatId':'chat'}}]})
            return Response({'nextPageToken':'next', 'pollingIntervalMillis':90000, 'items':[]})
        def stream(self, method, url, params):
            return Response(status=404)
    async def sleep(seconds):
        sleeps.append(seconds)
        raise asyncio.CancelledError()
    monkeypatch.setattr(youtube.httpx, 'AsyncClient', Client)
    monkeypatch.setattr(youtube.asyncio, 'sleep', sleep)
    with pytest.raises(asyncio.CancelledError):
        await YouTubeConnector(ChatEventBus())._connect('abcdefghijk', 'secret')
    assert sleeps == [90]
    assert calls[1][1]['liveChatId'] == 'chat'


@pytest.mark.asyncio
async def test_tiktok_comment_and_lifecycle():
    from TikTokLive.events import CommentEvent, ConnectEvent, DisconnectEvent, LiveEndEvent
    class Client:
        def __init__(self, **kwargs): self.handlers={}
        def on(self, event):
            def register(fn): self.handlers[event]=fn; return fn
            return register
        async def start(self):
            async def events():
                await self.handlers[ConnectEvent](None)
                await self.handlers[CommentEvent](SimpleNamespace(user=SimpleNamespace(nickname='<Nick>', unique_id='id'), comment='hello <x>', common=SimpleNamespace(msg_id=42)))
                await self.handlers[DisconnectEvent](None)
                await self.handlers[LiveEndEvent](None)
            return asyncio.create_task(events())
        async def disconnect(self, close_client=False): assert close_client
    bus = ChatEventBus()
    await TikTokConnector(bus, client_factory=Client)._connect('@foo', None)
    assert bus.get_recent_messages()[0].username == '&lt;Nick&gt;'
    assert bus.get_recent_messages()[0].message_id == '42'
    assert bus.get_status('tiktok').detail == 'TikTok live stream ended.'

@pytest.mark.asyncio
async def test_youtube_stream_reopens_with_next_page_and_deduplicates(monkeypatch):
    import connectors.youtube as youtube
    seen = []
    class Response:
        status_code=200
        headers={}
        def json(self): return {'items':[{'liveStreamingDetails':{'activeLiveChatId':'chat'}}]}
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def aiter_text(self):
            yield '{"nextPageToken":"next","items":[{"id":"one","snippet":{"displayMessage":"hello"},"authorDetails":{}}]}'
    class Client:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def get(self, *args, **kwargs): return Response()
        def stream(self, method, url, params):
            seen.append(dict(params))
            if len(seen) == 3: raise asyncio.CancelledError()
            return Response()
    monkeypatch.setattr(youtube.httpx, 'AsyncClient', Client)
    bus = ChatEventBus()
    with pytest.raises(asyncio.CancelledError):
        await YouTubeConnector(bus)._connect('abcdefghijk', 'secret')
    assert seen[1]['pageToken'] == 'next'
    assert len(bus.get_recent_messages()) == 1
