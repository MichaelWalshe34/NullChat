import asyncio
import threading
import time

import httpx
import pytest

from core.bus import ChatEventBus
from core.models import ChatMessage, MessageSegment, PipelineConfig, SearchQuery
from connectors.cache import BoundedMediaCache
from connectors.emotes import EmoteCatalog, parse_twitch_emotes
from connectors.pipeline import ChatPipeline
from connectors.runtime import ManagedConnector, RetryError
from connectors.twitch import TwitchConnector
from connectors.youtube import YouTubeConnector


def message(text='hello', **kwargs):
    return ChatMessage('', kwargs.pop('platform', 'twitch'), kwargs.pop('username', 'alice'), text, 0, **kwargs)


def test_native_emote_indices_and_escaping():
    raw = '<&" Kappa > & Kappa'
    segments = parse_twitch_emotes(raw, '25:4-8,14-18')
    assert [(s.kind, s.text if s.kind == 'text' else s.emote.code) for s in segments] == [('text', '&lt;&amp;&quot; '), ('emote', 'Kappa'), ('text', ' &gt; &amp; '), ('emote', 'Kappa')]
    assert parse_twitch_emotes('a Kappa', '25:999-1000')[0].text == 'a Kappa'


@pytest.mark.asyncio
async def test_catalog_providers_and_boundaries():
    def respond(request):
        path = request.url.path
        if '7tv.io' in request.url.host:
            item = {'id': 'a', 'name': 'Seven', 'flags': 1, 'data': {'animated': True}}
            return httpx.Response(200, json={'emotes': [item]} if 'global' in path else {'emote_set': {'emotes': [item]}})
        if 'betterttv' in request.url.host:
            item = {'id': 'b', 'code': 'Better', 'imageType': 'gif'}
            return httpx.Response(200, json=[item] if 'global' in path else {'channelEmotes': [item], 'sharedEmotes': []})
        item = {'id': 3, 'name': 'Frank', 'urls': {'1': 'x'}, 'animated': True}
        return httpx.Response(200, json={'sets': {'1': {'emoticons': [item]}}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        catalog = EmoteCatalog(client)
        catalog.set_enabled({'7tv': True, 'bttv': True, 'ffz': True})
        await catalog.load_channel('123', 'channel')
        assert all(catalog.provider_status()[p] == 'ready (1)' for p in ('7tv', 'bttv', 'ffz'))
        result = catalog.expand([MessageSegment('text', 'Seven &amp; Better Frank SevenMore')])
        assert [s.emote.provider for s in result if s.emote] == ['7tv', 'bttv', 'ffz']
        assert result[0].emote.zero_width and result[0].emote.animated
        assert result[-1].text == ' SevenMore'
        catalog.set_enabled({'7tv': False})
        assert catalog.provider_status()['7tv'] == 'disabled'
        assert catalog.expand([MessageSegment('text', 'Seven')])[0].kind == 'text'


@pytest.mark.asyncio
async def test_catalog_failures_are_isolated():
    def respond(request):
        if '7tv' in request.url.host: return httpx.Response(500)
        if 'betterttv' in request.url.host: return httpx.Response(200, json=[] if 'global' in request.url.path else {'channelEmotes': [], 'sharedEmotes': []})
        return httpx.Response(200, json={'sets': {}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        catalog = EmoteCatalog(client)
        catalog.set_enabled({'7tv': True, 'bttv': True, 'ffz': True})
        await catalog.load_channel('1', 'x')
        assert catalog.provider_status()['7tv'].startswith('error:')
        assert catalog.provider_status()['bttv'] == 'ready (0)'


def test_pipeline_filter_search_highlights(tmp_path):
    config = PipelineConfig(mention_aliases=['mike'], blocked_terms=['bad'], duplicate_filter_enabled=True, spam_filter_enabled=True, spam_max_repeated_chars=3, spam_max_messages_per_window=2)
    p = ChatPipeline(config, cache_dir=tmp_path)
    m = p.process_message(message('Hey @Mike, how are you?', roles=['moderator']))
    assert set(m.highlights) == {'mention', 'question', 'moderator'}
    assert p.process_message(message('Hey @Mike, how are you?')) is None
    assert p.process_message(message('bad thing')) is None
    assert p.process_message(message('aaaa')) is None
    assert p.process_message(message('second'))
    assert p.process_message(message('third')) is None
    sub = p.process_message(message('bad aaaa', event_type='subscription'))
    raid = p.process_message(message('bad aaaa', event_type='raid'))
    assert sub.highlights == ['subscription'] and raid.highlights == ['raid']
    assert p.search_recent(SearchQuery(text='mike', platforms={'twitch'}, highlights={'mention'})) == [m]
    assert p.search_recent(SearchQuery(event_types={'raid'}, limit=1)) == [raid]
    config.enabled_platforms['twitch'] = False
    assert p.process_message(message('hello', event_type='raid')) is None
    p.close()


def test_connector_event_enrichment(tmp_path):
    bus = ChatEventBus()
    p = ChatPipeline(cache_dir=tmp_path)
    twitch = TwitchConnector(bus)
    twitch._pipeline = p
    twitch._message('@id=1;display-name=Bob;badges=moderator/1;msg-id=sub;system-msg=Bob\\ssubscribed;user-id=42 :tmi.twitch.tv USERNOTICE #abc')
    twitch._message('@id=2;display-name=Bob;msg-id=raid;msg-param-viewers=12 :tmi.twitch.tv USERNOTICE #abc')
    youtube = YouTubeConnector(bus)
    youtube._pipeline = p
    youtube._process({'items': [{'id': '3', 'snippet': {'type': 'newSponsorEvent', 'displayMessage': 'Joined'}, 'authorDetails': {'displayName': 'A', 'isChatModerator': True}}]}, {})
    events = bus.drain_messages()
    assert [m.event_type for m in events] == ['subscription', 'raid', 'subscription']
    assert events[0].system_text == 'Bob subscribed' and 'moderator' in events[0].highlights
    assert events[1].metadata['viewers'] == '12'
    assert 'subscription' in events[2].highlights
    p.close()


@pytest.mark.asyncio
async def test_cache_limits_and_validation(tmp_path):
    def respond(request):
        if request.url.path.endswith('bad'): return httpx.Response(200, headers={'Content-Type': 'text/html'}, content=b'x')
        if request.url.path.endswith('large'): return httpx.Response(200, headers={'Content-Type': 'image/png'}, content=b'12345')
        return httpx.Response(200, headers={'Content-Type': 'image/png'}, content=b'1234')
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        cache = BoundedMediaCache(tmp_path, max_memory_items=1, max_memory_bytes=4, max_disk_bytes=10000, max_asset_bytes=4, http_client=client)
        root = 'https://cdn.7tv.app/emote/'
        assert await cache.fetch_url('https://evil.test/x') is None
        assert await cache.fetch_url(root + 'bad') is None
        assert await cache.fetch_url(root + 'large') is None
        assert await cache.fetch_url(root + 'one')
        assert await cache.fetch_url(root + 'two')
        assert cache.stats()['memory_items'] == 1 and cache.stats()['evictions'] == 1
        assert cache.get(root + 'one').data == b'1234'
        cache.close()


def test_cache_deduplicates_requests_and_callbacks(tmp_path):
    calls = []
    async def respond(request):
        calls.append(1)
        await asyncio.sleep(.1)
        return httpx.Response(200, headers={'Content-Type': 'image/gif'}, content=b'GIF')
    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    cache = BoundedMediaCache(tmp_path, http_client=client)
    done = threading.Event()
    ready = []
    url = 'https://cdn.7tv.app/emote/one'
    cache.request_fetch(url, on_ready=lambda _: ready.append(1))
    cache.request_fetch(url, on_ready=lambda _: (ready.append(2), done.set()))
    assert done.wait(3)
    assert len(calls) == 1 and ready == [1, 2]
    cache.close()
    asyncio.run(client.aclose())


def test_retry_ticks_interruptible():
    class Broken(ManagedConnector):
        platform = 'twitch'
        _tick_interval = .02
        async def _connect(self, channel, secret): raise RetryError('wait', 60)
    bus = ChatEventBus()
    connector = Broken(bus)
    connector.start('x')
    time.sleep(.12)
    statuses = bus.drain_statuses()
    assert sum(s.retry_in_seconds > 0 and s.rate_limited and s.attempt == 1 and s.updated_at > 0 for s in statuses) >= 2
    start = time.monotonic()
    connector.stop()
    assert time.monotonic() - start < 1

@pytest.mark.asyncio
async def test_disk_lru_and_content_length(tmp_path):
    async def respond(request):
        if request.url.path.endswith('too-large'):
            return httpx.Response(200, headers={'Content-Type': 'image/png', 'Content-Length': '999'}, content=b'x')
        return httpx.Response(200, headers={'Content-Type': 'image/png'}, content=b'123456')
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        root = 'https://cdn.7tv.app/emote/'
        cache = BoundedMediaCache(tmp_path, max_memory_items=0, max_disk_bytes=210, http_client=client, max_asset_bytes=20)
        assert await cache.fetch_url(root + 'too-large') is None
        assert await cache.fetch_url(root + 'a')
        size = cache.stats()['disk_bytes']
        cache.max_disk_bytes = size * 2 + 5
        assert await cache.fetch_url(root + 'b')
        assert cache.get(root + 'a')
        assert await cache.fetch_url(root + 'c')
        assert cache.get(root + 'b') is None
        assert cache.get(root + 'a') and cache.get(root + 'c')
        assert cache.stats()['disk_bytes'] <= cache.max_disk_bytes
        cache.close()


def test_untrusted_segments_and_native_toggle(tmp_path):
    from core.models import EmoteToken
    cfg = PipelineConfig(emote_providers={'twitch': False})
    p = ChatPipeline(cfg, cache_dir=tmp_path)
    m = message('<x>', username='<script>', avatar_url='https://evil.test/a', segments=[MessageSegment('emote', emote=EmoteToken('x', '<x>', 'twitch', 'https://evil.test/x'))])
    result = p.process_message(m)
    assert result.username == '&lt;script&gt;' and result.text == '&lt;x&gt;' and result.avatar_url == ''
    assert result.segments[0].kind == 'text' and result.segments[0].text == '&lt;x&gt;'
    p.close()

@pytest.mark.asyncio
async def test_tiktok_subscription_event(tmp_path):
    from types import SimpleNamespace
    from TikTokLive.events import SubNotifyEvent
    from connectors.tiktok import TikTokConnector
    class Client:
        def __init__(self, **kwargs): self.handlers = {}
        def on(self, event):
            def register(handler):
                self.handlers[event] = handler
                return handler
            return register
        async def start(self):
            event = SimpleNamespace(user=SimpleNamespace(nickname='<nick>', unique_id='123', is_subscriber=True), description='<joined>', common=SimpleNamespace(msg_id='99'))
            return asyncio.create_task(self.handlers[SubNotifyEvent](event))
        async def disconnect(self, close_client=False): pass
    bus = ChatEventBus()
    pipeline = ChatPipeline(cache_dir=tmp_path)
    connector = TikTokConnector(bus, client_factory=Client)
    connector._pipeline = pipeline
    await connector._connect('test', None)
    msg = bus.drain_messages()[0]
    assert msg.event_type == 'subscription' and 'subscription' in msg.highlights
    assert msg.username == '&lt;nick&gt;' and msg.system_text == '&lt;joined&gt;' and msg.roles == ['subscriber']
    pipeline.close()
