from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

import connectors.youtube as youtube
from connectors.runtime import RetryError, StopConnection
from connectors.youtube import (
    YouTubeConnector,
    extract_canonical_video_id,
    extract_initial_data,
    extract_initial_viewer_count,
    extract_innertube_config,
    extract_player_response,
    find_chat_continuation,
    parse_chat_action,
    parse_updated_metadata_viewer_count,
    resolve_target,
    video_id,
)
from core.bus import ChatEventBus
from core.models import ConnectionStatus


def _make_watch_html(
    *,
    vid: str = '4t4AQ15yj1M',
    api_key: str = 'AIzaTestKey123',
    client_version: str = '2.20261222.00.00',
    continuation: str | None = 'CONT_TOKEN_INITIAL',
    is_live: bool = True,
    viewer_count: int | None = 3170,
    include_chat_in_watch: bool = True,
    playability_status: str = 'OK',
) -> str:
    initial_data: dict = {
        'currentVideoEndpoint': {'watchEndpoint': {'videoId': vid}},
        'contents': {},
    }
    if viewer_count is not None:
        initial_data['contents']['videoViewCountRenderer'] = {
            'isLive': is_live,
            'originalViewCount': str(viewer_count),
            'viewCount': {'simpleText': f'{viewer_count:,} watching now'},
        }
    if include_chat_in_watch and continuation:
        initial_data['contents']['liveChatRenderer'] = {
            'continuations': [
                {'reloadContinuationData': {'continuation': continuation}}
            ]
        }
    player_response = {
        'playabilityStatus': {'status': playability_status},
        'videoDetails': {'videoId': vid, 'isLive': is_live},
    }
    return (
        '<!doctype html><html><head>'
        f'<link rel="canonical" href="https://www.youtube.com/watch?v={vid}">'
        '</head><body><script>'
        f'ytcfg.set({{"INNERTUBE_API_KEY":"{api_key}","INNERTUBE_CLIENT_VERSION":"{client_version}"}});'
        f'var ytInitialPlayerResponse = {json.dumps(player_response)};'
        f'var ytInitialData = {json.dumps(initial_data)};'
        '</script></body></html>'
    )


def _make_popout_html(continuation: str = 'POPOUT_TOKEN') -> str:
    data = {
        'continuationContents': {
            'liveChatContinuation': {
                'continuations': [
                    {'reloadContinuationData': {'continuation': continuation}}
                ],
                'actions': [],
            }
        }
    }
    return f'<script>window["ytInitialData"] = {json.dumps(data)};</script>'


def test_connection_status_viewer_count_and_runtime_tracking():
    s_default = ConnectionStatus('youtube', 'connected', 'ok')
    assert s_default.viewer_count is None
    s_pos = ConnectionStatus('youtube', 'connected', 'ok', 0.0, False, 0, 123.0, 42)
    assert s_pos.viewer_count == 42

    bus = ChatEventBus()
    c = YouTubeConnector(bus)
    c._set_viewer_count(500)
    assert c.status.state == 'disconnected'
    assert c.status.viewer_count is None

    c._status('connected', 'Live')
    assert c.status.viewer_count == 500
    c._set_viewer_count(1234)
    assert c.status.state == 'connected'
    assert c.status.detail == 'Live'
    assert c.status.viewer_count == 1234

    # Connected status updates preserve viewer_count.
    c._status('connected', 'Still live')
    assert c.status.viewer_count == 1234

    # Setting None clears it while staying connected.
    c._set_viewer_count(None)
    assert c.status.state == 'connected'
    assert c.status.viewer_count is None

    # Non-connected states reset viewer_count.
    c._set_viewer_count(77)
    assert c.status.viewer_count == 77
    c._status('connecting', '')
    assert c.status.viewer_count is None
    c._status('connected', 'Back')
    assert c.status.viewer_count is None

    c._set_viewer_count(99)
    c._status('error', 'boom')
    assert c.status.viewer_count is None

    c._status('connected', 'Back')
    c._set_viewer_count(-5)
    assert c.status.viewer_count == 0
    c._status('disconnected', 'bye')
    assert c.status.viewer_count is None


@pytest.mark.parametrize(
    ('raw', 'expected'),
    [
        ('abcdefghijk', 'abcdefghijk'),
        ('https://youtu.be/abcdefghijk?t=3', 'abcdefghijk'),
        ('https://www.youtube.com/watch?v=abcdefghijk&x=1', 'abcdefghijk'),
        ('https://youtube.com/live/abcdefghijk?x=1', 'abcdefghijk'),
        ('https://m.youtube.com/shorts/abcdefghijk?feature=share', 'abcdefghijk'),
        ('@LofiGirl', ''),
        ('UC1234567890123456789012', ''),
        ('https://evil.com/watch?v=abcdefghijk', ''),
        ('', ''),
    ],
)
def test_video_id_backward_compatible(raw, expected):
    assert video_id(raw) == expected


@pytest.mark.parametrize(
    ('raw', 'expected'),
    [
        ('@LofiGirl', ('handle', 'https://www.youtube.com/@LofiGirl/live', None)),
        ('LofiGirl', ('handle', 'https://www.youtube.com/@LofiGirl/live', None)),
        ('abc.news_24', ('handle', 'https://www.youtube.com/@abc.news_24/live', None)),
        ('https://www.youtube.com/@LofiGirl', ('handle', 'https://www.youtube.com/@LofiGirl/live', None)),
        ('https://www.youtube.com/@LofiGirl/live', ('handle', 'https://www.youtube.com/@LofiGirl/live', None)),
        ('youtube.com/@ABCNews/live', ('handle', 'https://www.youtube.com/@ABCNews/live', None)),
        (
            'UC1234567890123456789012',
            ('channel', 'https://www.youtube.com/channel/UC1234567890123456789012/live', None),
        ),
        (
            'https://www.youtube.com/channel/UC1234567890123456789012/live',
            ('channel', 'https://www.youtube.com/channel/UC1234567890123456789012/live', None),
        ),
        (
            'https://www.youtube.com/channel/UC1234567890123456789012',
            ('channel', 'https://www.youtube.com/channel/UC1234567890123456789012/live', None),
        ),
        ('abcdefghijk', ('video', 'https://www.youtube.com/watch?v=abcdefghijk', 'abcdefghijk')),
        (
            'https://www.youtube.com/watch?v=abcdefghijk&feature=share',
            ('video', 'https://www.youtube.com/watch?v=abcdefghijk', 'abcdefghijk'),
        ),
        (
            'https://www.youtube.com/live/abcdefghijk?si=xyz',
            ('video', 'https://www.youtube.com/watch?v=abcdefghijk', 'abcdefghijk'),
        ),
        (
            'https://youtu.be/abcdefghijk?t=42',
            ('video', 'https://www.youtube.com/watch?v=abcdefghijk', 'abcdefghijk'),
        ),
    ],
)
def test_resolve_target_valid(raw, expected):
    assert resolve_target(raw) == expected


@pytest.mark.parametrize(
    'raw',
    [
        '',
        '   ',
        'a',
        '@@bad',
        'not a valid target',
        'https://evil.example/@LofiGirl/live',
        'javascript:alert(1)',
        'https://www.youtube.com/feed/subscriptions',
        'https://www.youtube.com/watch?v=short',
        'foo/bar',
    ],
)
def test_resolve_target_invalid(raw):
    assert resolve_target(raw) is None


def test_html_extraction_helpers():
    html = _make_watch_html(vid='4t4AQ15yj1M', api_key='AIzaXYZ', client_version='2.20260101.01.00', viewer_count=12345)
    assert extract_innertube_config(html) == ('AIzaXYZ', '2.20260101.01.00')
    data = extract_initial_data(html)
    pr = extract_player_response(html)
    assert extract_canonical_video_id(html, data, pr) == '4t4AQ15yj1M'
    assert find_chat_continuation(data) == 'CONT_TOKEN_INITIAL'
    assert extract_initial_viewer_count(html, data) == 12345

    popout = _make_popout_html('POP_123')
    assert find_chat_continuation(extract_initial_data(popout)) == 'POP_123'

    # Regex fallback for watching now text without ytInitialData.
    assert extract_initial_viewer_count('<span>4,567 watching now</span>', None) == 4567
    assert extract_initial_viewer_count('no viewers here', None) is None


def test_parse_chat_action_text_emoji_badges_and_sanitization():
    action = {
        'addChatItemAction': {
            'item': {
                'liveChatTextMessageRenderer': {
                    'id': 'msg-1',
                    'timestampUsec': '1700000000500000',
                    'authorName': {'simpleText': '<Alice>'},
                    'authorExternalChannelId': 'UC_ALICE',
                    'authorPhoto': {
                        'thumbnails': [
                            {'url': 'https://evil.example/a.png', 'width': 32},
                            {'url': 'https://yt4.ggpht.com/abc=s64', 'width': 64},
                        ]
                    },
                    'authorBadges': [
                        {'liveChatAuthorBadgeRenderer': {'icon': {'iconType': 'OWNER'}, 'tooltip': 'Owner'}},
                        {'liveChatAuthorBadgeRenderer': {'icon': {'iconType': 'MODERATOR'}, 'tooltip': 'Moderator'}},
                        {'liveChatAuthorBadgeRenderer': {'customThumbnail': {'thumbnails': []}, 'tooltip': 'Member (1 year)'}},
                        {'liveChatAuthorBadgeRenderer': {'icon': {'iconType': 'VERIFIED'}, 'tooltip': 'Verified'}},
                    ],
                    'message': {
                        'runs': [
                            {'text': 'hi <world> '},
                            {'emoji': {'emojiId': '🎉', 'shortcuts': [':tada:']}},
                            {'text': ' '},
                            {'emoji': {'emojiId': '🔥'}},
                        ]
                    },
                }
            }
        }
    }
    msg = parse_chat_action(action, channel_id='4t4AQ15yj1M')
    assert msg is not None
    assert msg.message_id == 'msg-1'
    assert msg.platform == 'youtube'
    assert msg.event_type == 'message'
    assert msg.username == '&lt;Alice&gt;'
    assert msg.text == 'hi &lt;world&gt; :tada: 🔥'
    assert msg.timestamp == pytest.approx(1700000000.5)
    assert msg.author_id == 'UC_ALICE'
    assert msg.avatar_url == 'https://yt4.ggpht.com/abc=s64'
    assert msg.badges == ['owner', 'mod', 'sponsor', 'verified']
    assert msg.roles == ['broadcaster', 'moderator', 'member', 'verified']
    assert msg.channel == '4t4AQ15yj1M'


def test_parse_chat_action_rejects_untrusted_avatar():
    action = {
        'addChatItemAction': {
            'item': {
                'liveChatTextMessageRenderer': {
                    'id': 'msg-2',
                    'authorName': {'simpleText': 'Bob'},
                    'authorPhoto': {'thumbnails': [{'url': 'https://evil.example/x.png'}]},
                    'message': {'runs': [{'text': 'hello'}]},
                }
            }
        }
    }
    msg = parse_chat_action(action)
    assert msg is not None
    assert msg.avatar_url == ''


def test_parse_chat_action_superchat_membership_and_gift():
    sc_action = {
        'addChatItemAction': {
            'item': {
                'liveChatPaidMessageRenderer': {
                    'id': 'sc-1',
                    'authorName': {'simpleText': 'Donor'},
                    'purchaseAmountText': {'simpleText': '$10.00'},
                    'message': {'runs': [{'text': 'Keep it up & rock!'}]},
                }
            }
        }
    }
    sc = parse_chat_action(sc_action, 'vid12345678')
    assert sc is not None
    assert sc.event_type == 'subscription'
    assert sc.metadata == {'kind': 'superchat', 'amount': '$10.00'}
    assert sc.system_text == 'Super Chat $10.00: Keep it up &amp; rock!'
    assert sc.text == 'Keep it up &amp; rock!'

    mem_action = {
        'addChatItemAction': {
            'item': {
                'liveChatMembershipItemRenderer': {
                    'id': 'mem-1',
                    'authorName': {'simpleText': 'MemberOne'},
                    'headerPrimaryText': {'runs': [{'text': 'Member for 3 months'}]},
                    'message': {'runs': [{'text': 'Love the stream'}]},
                }
            }
        }
    }
    mem = parse_chat_action(mem_action)
    assert mem is not None
    assert mem.event_type == 'subscription'
    assert mem.metadata['kind'] == 'membership'
    assert 'Member for 3 months' in mem.system_text
    assert 'Love the stream' in mem.system_text

    gift_action = {
        'addChatItemAction': {
            'item': {
                'liveChatSponsorshipsGiftPurchaseAnnouncementRenderer': {
                    'id': 'gift-1',
                    'authorExternalChannelId': 'UC_GIFTER',
                    'header': {
                        'liveChatSponsorshipsHeaderRenderer': {
                            'authorName': {'simpleText': 'Gifter'},
                            'primaryText': {'runs': [{'text': 'Gifted 5 memberships'}]},
                            'authorBadges': [
                                {'liveChatAuthorBadgeRenderer': {'customThumbnail': {}, 'tooltip': 'Member'}}
                            ],
                        }
                    },
                }
            }
        }
    }
    gift = parse_chat_action(gift_action)
    assert gift is not None
    assert gift.event_type == 'subscription'
    assert gift.username == 'Gifter'
    assert gift.system_text == 'Gifted 5 memberships'
    assert gift.metadata == {'kind': 'gift_membership'}
    assert gift.badges == ['sponsor']
    assert gift.roles == ['member']


def test_parse_updated_metadata_viewer_count():
    assert parse_updated_metadata_viewer_count({
        'actions': [{
            'updateViewershipAction': {
                'viewCount': {
                    'videoViewCountRenderer': {
                        'originalViewCount': '3168',
                        'viewCount': {'simpleText': '3,168 watching now'},
                        'isLive': True,
                    }
                }
            }
        }]
    }) == (True, 3168)

    assert parse_updated_metadata_viewer_count({
        'actions': [{
            'updateViewershipAction': {
                'viewCount': {
                    'videoViewCountRenderer': {
                        'viewCount': {'runs': [{'text': '1,234'}, {'text': ' watching now'}]},
                        'isLive': True,
                    }
                }
            }
        }]
    }) == (True, 1234)

    assert parse_updated_metadata_viewer_count({
        'actions': [{
            'updateViewershipAction': {
                'viewCount': {
                    'videoViewCountRenderer': {'isLive': False}
                }
            }
        }]
    }) == (True, None)

    assert parse_updated_metadata_viewer_count({'actions': []}) == (False, None)


@pytest.mark.asyncio
async def test_connect_full_flow_popout_polling_clamp_metadata_and_offline(monkeypatch):
    requests: list[tuple[str, str, dict | None]] = []
    sleeps: list[float] = []
    post_count = 0
    clock = [100.0]

    monkeypatch.setattr(youtube.time, 'monotonic', lambda: clock[0])

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock[0] += 31.0  # Trigger metadata refresh on next loop iteration.

    monkeypatch.setattr(youtube.asyncio, 'sleep', fake_sleep)

    class FakeResp:
        def __init__(self, status_code=200, text='', data=None, headers=None):
            self.status_code = status_code
            self.text = text
            self._data = data
            self.headers = headers or {}

        def json(self):
            return self._data

    class FakeClient:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, params=None):
            requests.append(('GET', url, params))
            if '/live_chat' in url:
                return FakeResp(text=_make_popout_html('POP_CONT_1'))
            return FakeResp(
                text=_make_watch_html(
                    vid='4t4AQ15yj1M',
                    api_key='KEY_ABC',
                    client_version='2.20261222.00.00',
                    include_chat_in_watch=False,
                    viewer_count=1000,
                )
            )

        async def post(self, url, json=None):
            nonlocal post_count
            requests.append(('POST', url, json))
            if 'updated_metadata' in url:
                return FakeResp(data={
                    'actions': [{
                        'updateViewershipAction': {
                            'viewCount': {
                                'videoViewCountRenderer': {
                                    'originalViewCount': '1555',
                                    'isLive': True,
                                }
                            }
                        }
                    }]
                })
            post_count += 1
            if post_count == 1:
                return FakeResp(data={
                    'continuationContents': {
                        'liveChatContinuation': {
                            'actions': [{
                                'addChatItemAction': {
                                    'item': {
                                        'liveChatTextMessageRenderer': {
                                            'id': 'm1',
                                            'authorName': {'simpleText': 'Viewer1'},
                                            'message': {'runs': [{'text': 'first'}]},
                                        }
                                    }
                                }
                            }],
                            'continuations': [
                                {'invalidationContinuationData': {'continuation': 'CONT_2', 'timeoutMs': 100}}
                            ],
                        }
                    }
                })
            if post_count == 2:
                return FakeResp(data={
                    'continuationContents': {
                        'liveChatContinuation': {
                            'actions': [{
                                'addChatItemAction': {
                                    'item': {
                                        'liveChatTextMessageRenderer': {
                                            'id': 'm2',
                                            'authorName': {'simpleText': 'Viewer2'},
                                            'message': {'runs': [{'text': 'second'}]},
                                        }
                                    }
                                }
                            }],
                            'continuations': [
                                {'timedContinuationData': {'continuation': 'CONT_3', 'timeoutMs': 90000}}
                            ],
                        }
                    }
                })
            # Third response has no continuation -> stream ended.
            return FakeResp(data={
                'continuationContents': {
                    'liveChatContinuation': {
                        'actions': [],
                        'continuations': [],
                    }
                }
            })

    monkeypatch.setattr(youtube.httpx, 'AsyncClient', FakeClient)

    bus = ChatEventBus()
    connector = YouTubeConnector(bus)
    # Secret is ignored (no API key needed).
    with pytest.raises(StopConnection):
        await connector._connect('@LofiGirl', secret=None)

    assert [m.message_id for m in bus.get_recent_messages()] == ['m1', 'm2']
    # Clamped: 100ms -> 1.0s, 90000ms -> 15.0s.
    assert sleeps == [1.0, 15.0]
    assert connector.status.state == 'disconnected'
    assert 'ended' in connector.status.detail.lower()
    assert connector.status.viewer_count is None

    statuses = bus.drain_statuses()
    viewer_counts = [s.viewer_count for s in statuses if s.state == 'connected']
    assert 1000 in viewer_counts
    assert 1555 in viewer_counts

    # Confirm popout fallback and updated_metadata were called.
    assert any('/live_chat' in url for m, url, _ in requests if m == 'GET')
    assert any('updated_metadata' in url for m, url, _ in requests if m == 'POST')


@pytest.mark.asyncio
async def test_connect_not_live_raises_retry_error(monkeypatch):
    class FakeClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, params=None):
            return SimpleNamespace(
                status_code=200,
                headers={},
                text=_make_watch_html(
                    is_live=False,
                    include_chat_in_watch=False,
                    playability_status='LIVE_STREAM_OFFLINE',
                ),
            )

    monkeypatch.setattr(youtube.httpx, 'AsyncClient', FakeClient)
    connector = YouTubeConnector(ChatEventBus())
    with pytest.raises(RetryError) as exc:
        await connector._connect('@OfflineChannel', None)
    assert 'not currently live' in str(exc.value).lower()


@pytest.mark.asyncio
async def test_connect_invalid_target_raises_retry_error():
    connector = YouTubeConnector(ChatEventBus())
    with pytest.raises(RetryError):
        await connector._connect('https://evil.example/watch?v=abcdefghijk', None)


@pytest.mark.asyncio
async def test_metadata_errors_do_not_break_chat(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(youtube.time, 'monotonic', lambda: clock[0])

    async def fake_sleep(seconds: float) -> None:
        clock[0] += 35.0

    monkeypatch.setattr(youtube.asyncio, 'sleep', fake_sleep)

    calls = {'chat': 0, 'meta': 0}

    class FakeResp:
        def __init__(self, status_code=200, text='', data=None, headers=None):
            self.status_code = status_code
            self.text = text
            self._data = data
            self.headers = headers or {}

        def json(self):
            return self._data

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, params=None):
            return FakeResp(text=_make_watch_html(viewer_count=None))

        async def post(self, url, json=None):
            if 'updated_metadata' in url:
                calls['meta'] += 1
                raise httpx.ConnectError('boom')
            calls['chat'] += 1
            if calls['chat'] == 1:
                return FakeResp(data={
                    'continuationContents': {
                        'liveChatContinuation': {
                            'actions': [{
                                'addChatItemAction': {
                                    'item': {
                                        'liveChatTextMessageRenderer': {
                                            'id': 'ok-1',
                                            'authorName': {'simpleText': 'U'},
                                            'message': {'runs': [{'text': 'still alive'}]},
                                        }
                                    }
                                }
                            }],
                            'continuations': [
                                {'timedContinuationData': {'continuation': 'C2', 'timeoutMs': 2000}}
                            ],
                        }
                    }
                })
            return FakeResp(data={'continuationContents': {'liveChatContinuation': {'actions': [], 'continuations': []}}})

    monkeypatch.setattr(youtube.httpx, 'AsyncClient', FakeClient)
    bus = ChatEventBus()
    with pytest.raises(StopConnection):
        await YouTubeConnector(bus)._connect('4t4AQ15yj1M', None)
    assert calls['meta'] >= 1
    assert [m.text for m in bus.get_recent_messages()] == ['still alive']
