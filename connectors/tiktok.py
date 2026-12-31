import hashlib
import time
from urllib.parse import urlparse

from TikTokLive import TikTokLiveClient
from TikTokLive.events import CommentEvent, ConnectEvent, DisconnectEvent, LiveEndEvent
import TikTokLive.events as tiktok_events
from core.models import ChatMessage, validate_avatar_url
from connectors.backoff import cooldown
from connectors.runtime import ManagedConnector, RetryError
from connectors.sanitize import clean


def username(value):
    value = value.strip()
    if '://' in value:
        value = urlparse(value).path.strip('/').split('/')[0]
    return value.lstrip('@')


def _avatar(user):
    for field in ('avatar_thumb', 'profile_picture'):
        value = getattr(user, field, None)
        candidates = [value] if isinstance(value, (str, list, tuple)) else [getattr(value, name, None) for name in ('m_urls', 'url_list', 'urls')]
        for urls in candidates:
            if isinstance(urls, str):
                urls = [urls]
            try:
                for url in urls or []:
                    valid = validate_avatar_url(url)
                    if valid:
                        return valid
            except TypeError:
                continue
    return ''


def _roles(user):
    return [role for field, role in (('is_moderator', 'moderator'), ('is_subscriber', 'subscriber'), ('is_broadcaster', 'broadcaster')) if getattr(user, field, False)]


def _extract_viewer_count(event) -> int | None:
    for attr in ('m_total', 'viewer_count', 'total'):
        raw = getattr(event, attr, None)
        if raw is None or isinstance(raw, bool):
            continue
        try:
            value = int(raw)
        except (TypeError, ValueError):
            continue
        if value >= 0:
            return value
    return None


class TikTokConnector(ManagedConnector):
    platform = 'tiktok'

    def __init__(self, bus, *, client_factory=TikTokLiveClient):
        super().__init__(bus)
        self._client_factory = client_factory

    async def _connect(self, channel, secret):
        name = username(channel)
        if not name:
            raise RetryError('A TikTok username is required.')
        client = self._client_factory(unique_id=name)

        @client.on(CommentEvent)
        async def comment(event):
            user = event.user
            who = getattr(user, 'nickname', '') or getattr(user, 'unique_id', '')
            text = getattr(event, 'comment', '')
            common = getattr(event, 'common', None)
            mid = getattr(common, 'msg_id', '')
            if not mid:
                mid = hashlib.sha256(f'{who}\0{text}\0{getattr(common, "create_time", "")}'.encode()).hexdigest()
            self._publish(ChatMessage(str(mid), 'tiktok', clean(who), clean(text), time.time(), author_id=clean(getattr(user, 'unique_id', '')), avatar_url=_avatar(user), roles=_roles(user), channel=clean(name)))

        async def subscription(event):
            user = getattr(event, 'user', None)
            who = getattr(user, 'nickname', '') or getattr(user, 'unique_id', '')
            text = clean(getattr(event, 'description', '') or 'Subscribed')
            common = getattr(event, 'common', None)
            self._publish(ChatMessage(clean(getattr(common, 'msg_id', '')), 'tiktok', clean(who), '', time.time(), event_type='subscription', system_text=text, author_id=clean(getattr(user, 'unique_id', '')), avatar_url=_avatar(user), roles=_roles(user), channel=clean(name)))

        for event_name in ('SubNotifyEvent', 'SuperFanEvent', 'SuperFanJoinEvent'):
            event_class = getattr(tiktok_events, event_name, None)
            if event_class is not None:
                client.on(event_class)(subscription)

        room_user_seq = getattr(tiktok_events, 'RoomUserSeqEvent', None)
        if room_user_seq is not None:
            @client.on(room_user_seq)
            async def viewers(event):
                count = _extract_viewer_count(event)
                if count is not None:
                    self._set_viewer_count(count)

        @client.on(ConnectEvent)
        async def connected(event):
            self._status('connected')

        @client.on(DisconnectEvent)
        async def disconnected(event):
            self._status('connecting', 'TikTok disconnected; reconnecting.')

        @client.on(LiveEndEvent)
        async def ended(event):
            self._status('error', 'TikTok live stream ended.')

        try:
            task = await client.start()
            await task
        except Exception as exc:
            name = type(exc).__name__
            response = getattr(exc, 'response', None)
            delay = cooldown(getattr(response, 'headers', {}))
            if 'RateLimit' in name or getattr(response, 'status_code', None) == 429:
                if not delay:
                    try:
                        retry_after = getattr(exc, 'retry_after', 0) or 0
                        delay = max(60, float(retry_after))
                    except Exception:
                        delay = 60
                raise RetryError(f'TikTok signing rate limit; retrying in {delay:.0f} seconds.', delay) from None
            if 'Offline' in name:
                raise RetryError('TikTok user is offline; retrying.') from None
            if 'NotFound' in name:
                raise RetryError('TikTok user not found; check the username.') from None
            if 'Sign' in name:
                raise RetryError('TikTok signing service failed; retrying.', delay) from None
            raise RetryError('TikTok connection failed; retrying.', delay) from None
        finally:
            try:
                await client.disconnect(close_client=True)
            except Exception:
                pass
