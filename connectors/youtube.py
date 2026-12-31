from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

from connectors.backoff import cooldown
from connectors.runtime import ManagedConnector, RetryError, StopConnection
from connectors.sanitize import clean
from core.models import ChatMessage, validate_avatar_url

_YOUTUBE_HOST_SET = frozenset({'youtube.com', 'www.youtube.com', 'm.youtube.com'})
_YOUTU_BE_HOST_SET = frozenset({'youtu.be', 'www.youtu.be'})
_VIDEO_ID_RE = re.compile(r'[\w-]{11}')
_CHANNEL_ID_RE = re.compile(r'UC[\w-]{22}')
_HANDLE_RE = re.compile(r'@[A-Za-z0-9._-]{1,100}')
_BARE_HANDLE_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{2,99}')

_USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) '
    'Chrome/131.0.0.0 Safari/537.36'
)
_DEFAULT_HEADERS = {
    'User-Agent': _USER_AGENT,
    'Accept-Language': 'en-US,en;q=0.9',
}
_DEFAULT_COOKIES = {'CONSENT': 'YES+cb'}
_DEFAULT_CLIENT_VERSION = '2.20250101.00.00'
_VIEWER_REFRESH_INTERVAL = 30.0
_MIN_POLL_SECONDS = 1.0
_MAX_POLL_SECONDS = 15.0
_DEFAULT_POLL_SECONDS = 5.0

_CANONICAL_VID_RE = re.compile(
    r'<link[^>]+rel="canonical"[^>]+href="https://www\.youtube\.com/watch\?v=([\w-]{11})"'
)
_API_KEY_RE = re.compile(r'"INNERTUBE_API_KEY"\s*:\s*"([^"]+)"')
_CLIENT_VER_RE = re.compile(r'"INNERTUBE_CLIENT_VERSION"\s*:\s*"([^"]+)"')
_WATCHING_NOW_RE = re.compile(r'([\d,]+)\s+watching\s+now', re.IGNORECASE)
_DIGITS_RE = re.compile(r'[\d,]+')
_YT_INITIAL_DATA_MARKERS = (
    'var ytInitialData =',
    'window["ytInitialData"] =',
    "window['ytInitialData'] =",
)
_YT_PLAYER_RESPONSE_MARKERS = (
    'var ytInitialPlayerResponse =',
    'window["ytInitialPlayerResponse"] =',
    "window['ytInitialPlayerResponse'] =",
)
_CONTINUATION_KEYS = (
    'invalidationContinuationData',
    'timedContinuationData',
    'reloadContinuationData',
)


def video_id(value: str) -> str:
    """Extract an 11-character YouTube video ID from a raw ID or YouTube URL."""
    if not isinstance(value, str):
        return ''
    value = value.strip()
    if _VIDEO_ID_RE.fullmatch(value):
        return value
    if not value:
        return ''
    try:
        url = urlparse(value if '://' in value else 'https://' + value)
    except ValueError:
        return ''
    if url.scheme not in ('http', 'https'):
        return ''
    host = (url.hostname or '').lower()
    parts = [p for p in url.path.strip('/').split('/') if p]
    candidate = ''
    if host in _YOUTU_BE_HOST_SET:
        candidate = parts[0] if parts else ''
    elif host in _YOUTUBE_HOST_SET:
        if url.path == '/watch':
            candidate = parse_qs(url.query).get('v', [''])[0]
        elif len(parts) > 1 and parts[0] in ('live', 'shorts'):
            candidate = parts[1]
    return candidate if _VIDEO_ID_RE.fullmatch(candidate) else ''


def resolve_target(value: str) -> tuple[str, str, str | None] | None:
    """Resolve a user-supplied YouTube target into (kind, fetch_url, hint_video_id).

    Accepted forms: @handle, bare handle, youtube.com/@handle(/live),
    youtube.com/channel/UC...(/live), UC... channel ID, watch/live/shorts/youtu.be URLs,
    and 11-character video IDs.
    """
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None

    if _CHANNEL_ID_RE.fullmatch(raw):
        return ('channel', f'https://www.youtube.com/channel/{raw}/live', None)
    if _VIDEO_ID_RE.fullmatch(raw):
        return ('video', f'https://www.youtube.com/watch?v={raw}', raw)
    if raw.startswith('@'):
        if _HANDLE_RE.fullmatch(raw):
            return ('handle', f'https://www.youtube.com/{raw}/live', None)
        return None

    looks_like_url = (
        '://' in raw
        or raw.lower().startswith(('www.', 'youtube.com', 'm.youtube.com', 'youtu.be'))
    )
    if looks_like_url:
        try:
            url = urlparse(raw if '://' in raw else 'https://' + raw)
        except ValueError:
            return None
        if url.scheme not in ('http', 'https'):
            return None
        host = (url.hostname or '').lower()
        parts = [p for p in url.path.strip('/').split('/') if p]
        if host in _YOUTU_BE_HOST_SET:
            if parts and _VIDEO_ID_RE.fullmatch(parts[0]):
                vid = parts[0]
                return ('video', f'https://www.youtube.com/watch?v={vid}', vid)
            return None
        if host in _YOUTUBE_HOST_SET:
            if url.path == '/watch':
                vid = parse_qs(url.query).get('v', [''])[0]
                if _VIDEO_ID_RE.fullmatch(vid):
                    return ('video', f'https://www.youtube.com/watch?v={vid}', vid)
                return None
            if len(parts) >= 2 and parts[0] in ('live', 'shorts'):
                vid = parts[1]
                if _VIDEO_ID_RE.fullmatch(vid):
                    return ('video', f'https://www.youtube.com/watch?v={vid}', vid)
                return None
            if parts and parts[0].startswith('@'):
                handle = parts[0]
                if _HANDLE_RE.fullmatch(handle) and (len(parts) == 1 or parts[1] == 'live'):
                    return ('handle', f'https://www.youtube.com/{handle}/live', None)
                return None
            if len(parts) >= 2 and parts[0] == 'channel':
                cid = parts[1]
                if _CHANNEL_ID_RE.fullmatch(cid) and (len(parts) == 2 or parts[2] == 'live'):
                    return ('channel', f'https://www.youtube.com/channel/{cid}/live', None)
                return None
        return None

    if _BARE_HANDLE_RE.fullmatch(raw):
        return ('handle', f'https://www.youtube.com/@{raw}/live', None)
    return None


def _extract_json_after_marker(html: str, markers: tuple[str, ...]) -> dict[str, Any] | None:
    decoder = json.JSONDecoder()
    for marker in markers:
        idx = html.find(marker)
        while idx != -1:
            start = idx + len(marker)
            while start < len(html) and html[start] in ' \t\r\n':
                start += 1
            if start < len(html) and html[start] == '{':
                try:
                    obj, _ = decoder.raw_decode(html, start)
                except json.JSONDecodeError:
                    obj = None
                if isinstance(obj, dict):
                    return obj
            idx = html.find(marker, start)
    return None


def extract_initial_data(html: str) -> dict[str, Any] | None:
    """Extract ytInitialData JSON object from a YouTube HTML page."""
    return _extract_json_after_marker(html, _YT_INITIAL_DATA_MARKERS)


def extract_player_response(html: str) -> dict[str, Any] | None:
    """Extract ytInitialPlayerResponse JSON object from a YouTube HTML page."""
    return _extract_json_after_marker(html, _YT_PLAYER_RESPONSE_MARKERS)


def extract_innertube_config(html: str) -> tuple[str, str]:
    """Extract (INNERTUBE_API_KEY, INNERTUBE_CLIENT_VERSION) from HTML."""
    key_match = _API_KEY_RE.search(html)
    ver_match = _CLIENT_VER_RE.search(html)
    api_key = key_match.group(1).strip() if key_match else ''
    client_version = ver_match.group(1).strip() if ver_match else _DEFAULT_CLIENT_VERSION
    return api_key, client_version


def extract_canonical_video_id(
    html: str,
    initial_data: dict[str, Any] | None = None,
    player_response: dict[str, Any] | None = None,
    hint_vid: str | None = None,
) -> str:
    """Extract the canonical 11-char videoId for a live page."""
    match = _CANONICAL_VID_RE.search(html)
    if match:
        return match.group(1)
    if isinstance(player_response, dict):
        vid = player_response.get('videoDetails', {}).get('videoId', '')
        if isinstance(vid, str) and _VIDEO_ID_RE.fullmatch(vid):
            return vid
    if isinstance(initial_data, dict):
        vid = (
            initial_data.get('currentVideoEndpoint', {})
            .get('watchEndpoint', {})
            .get('videoId', '')
        )
        if isinstance(vid, str) and _VIDEO_ID_RE.fullmatch(vid):
            return vid
    if hint_vid and _VIDEO_ID_RE.fullmatch(hint_vid):
        return hint_vid
    return ''


def _extract_continuation_from_list(continuations: Any) -> tuple[str, float] | None:
    if not isinstance(continuations, list):
        return None
    for entry in continuations:
        if not isinstance(entry, dict):
            continue
        for key in _CONTINUATION_KEYS:
            data = entry.get(key)
            if isinstance(data, dict):
                token = data.get('continuation')
                if isinstance(token, str) and token:
                    timeout_ms = data.get('timeoutMs')
                    if isinstance(timeout_ms, (int, float)):
                        delay = timeout_ms / 1000.0
                    else:
                        delay = _DEFAULT_POLL_SECONDS
                    delay = max(_MIN_POLL_SECONDS, min(_MAX_POLL_SECONDS, delay))
                    return token, delay
    return None


def find_chat_continuation(initial_data: dict[str, Any] | None) -> str:
    """Find the initial live chat continuation token inside ytInitialData."""
    if not isinstance(initial_data, dict):
        return ''

    # Direct path on popout live_chat pages.
    lc = initial_data.get('continuationContents', {}).get('liveChatContinuation')
    if isinstance(lc, dict):
        found = _extract_continuation_from_list(lc.get('continuations'))
        if found:
            return found[0]

    # Watch/live page path: search recursively for liveChatRenderer.
    stack: list[Any] = [initial_data]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            lcr = node.get('liveChatRenderer')
            if isinstance(lcr, dict):
                found = _extract_continuation_from_list(lcr.get('continuations'))
                if found:
                    return found[0]
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return ''


def _parse_int_count(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw >= 0 else None
    text = str(raw).strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    match = _DIGITS_RE.search(text)
    if match:
        digits = match.group(0).replace(',', '')
        if digits.isdigit():
            return int(digits)
    return None


def _runs_text(obj: Any) -> str:
    if not isinstance(obj, dict):
        return ''
    simple = obj.get('simpleText')
    if isinstance(simple, str):
        return simple
    runs = obj.get('runs')
    if not isinstance(runs, list):
        return ''
    parts: list[str] = []
    for run in runs:
        if not isinstance(run, dict):
            continue
        text = run.get('text')
        if isinstance(text, str):
            parts.append(text)
            continue
        emoji = run.get('emoji')
        if isinstance(emoji, dict):
            shortcuts = emoji.get('shortcuts')
            if isinstance(shortcuts, list) and shortcuts and isinstance(shortcuts[0], str):
                parts.append(shortcuts[0])
            else:
                emoji_id = emoji.get('emojiId')
                if isinstance(emoji_id, str):
                    parts.append(emoji_id)
    return ''.join(parts)


def _extract_viewership_count(renderer: dict[str, Any]) -> tuple[bool, int | None]:
    """Return (is_live_present_and_offline, viewer_count) from a videoViewCountRenderer."""
    if renderer.get('isLive') is False:
        return True, None
    ovc = _parse_int_count(renderer.get('originalViewCount'))
    if ovc is not None:
        return False, ovc
    vc_text = _runs_text(renderer.get('viewCount'))
    if vc_text:
        match = _WATCHING_NOW_RE.search(vc_text)
        if match:
            count = _parse_int_count(match.group(1))
            if count is not None:
                return False, count
        if renderer.get('isLive') is True:
            count = _parse_int_count(vc_text)
            if count is not None:
                return False, count
    return False, None


def extract_initial_viewer_count(
    html: str,
    initial_data: dict[str, Any] | None = None,
) -> int | None:
    """Extract initial live concurrent viewer count from ytInitialData or watch HTML."""
    if isinstance(initial_data, dict):
        stack: list[Any] = [initial_data]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                vcr = node.get('videoViewCountRenderer')
                if isinstance(vcr, dict) and vcr.get('isLive') is True:
                    _, count = _extract_viewership_count(vcr)
                    if count is not None:
                        return count
                stack.extend(node.values())
            elif isinstance(node, list):
                stack.extend(node)

    match = _WATCHING_NOW_RE.search(html)
    if match:
        count = _parse_int_count(match.group(1))
        if count is not None:
            return count

    ovc_match = re.search(r'"originalViewCount"\s*:\s*"(\d+)"', html)
    if ovc_match:
        return int(ovc_match.group(1))
    return None


def parse_updated_metadata_viewer_count(payload: dict[str, Any]) -> tuple[bool, int | None]:
    """Parse viewer count from an InnerTube updated_metadata response.

    Returns (found, count) where found=True, count=None means stream went offline.
    """
    actions = payload.get('actions')
    if not isinstance(actions, list):
        return False, None
    for action in actions:
        if not isinstance(action, dict):
            continue
        uva = action.get('updateViewershipAction')
        if not isinstance(uva, dict):
            continue
        vcr = uva.get('viewCount', {}).get('videoViewCountRenderer')
        if not isinstance(vcr, dict):
            continue
        offline, count = _extract_viewership_count(vcr)
        if offline:
            return True, None
        if count is not None:
            return True, count
    return False, None


def _is_stream_live(
    html: str,
    player_response: dict[str, Any] | None,
    has_chat_continuation: bool,
) -> bool:
    if isinstance(player_response, dict):
        playability = player_response.get('playabilityStatus', {})
        if isinstance(playability, dict) and playability.get('status') in (
            'LIVE_STREAM_OFFLINE',
            'ERROR',
            'UNPLAYABLE',
        ):
            return False
        vd = player_response.get('videoDetails', {})
        if isinstance(vd, dict):
            if vd.get('isLive') is True:
                return True
            if vd.get('isLive') is False:
                return False
    if '"status":"LIVE_STREAM_OFFLINE"' in html:
        return False
    if '"isLive":true' in html or '"isLiveNow":true' in html:
        return True
    if '"isLive":false' in html and '"isLive":true' not in html and not has_chat_continuation:
        return False
    return has_chat_continuation


def _extract_avatar(renderer: dict[str, Any]) -> str:
    thumbs = renderer.get('authorPhoto', {}).get('thumbnails')
    if not isinstance(thumbs, list) or not thumbs:
        return ''
    for thumb in reversed(thumbs):
        if isinstance(thumb, dict):
            validated = validate_avatar_url(thumb.get('url', ''))
            if validated:
                return validated
    return ''


def _extract_timestamp(renderer: dict[str, Any]) -> float:
    usec = renderer.get('timestampUsec')
    if isinstance(usec, (int, float)):
        return float(usec) / 1_000_000.0
    if isinstance(usec, str) and usec.isdigit():
        return int(usec) / 1_000_000.0
    return time.time()


def _extract_badges_and_roles(renderer: dict[str, Any]) -> tuple[list[str], list[str]]:
    badges: list[str] = []
    roles: list[str] = []
    raw_badges = renderer.get('authorBadges')
    if not isinstance(raw_badges, list):
        return badges, roles

    def add(badge: str, role: str) -> None:
        if badge not in badges:
            badges.append(badge)
        if role not in roles:
            roles.append(role)

    for entry in raw_badges:
        if not isinstance(entry, dict):
            continue
        br = entry.get('liveChatAuthorBadgeRenderer')
        if not isinstance(br, dict):
            continue
        icon_type = str(br.get('icon', {}).get('iconType', '')).upper()
        tooltip = str(br.get('tooltip', '')).lower()
        has_custom = bool(br.get('customThumbnail'))
        if 'OWNER' in icon_type or 'owner' in tooltip:
            add('owner', 'broadcaster')
        elif 'MODERATOR' in icon_type or 'moderator' in tooltip:
            add('mod', 'moderator')
        elif 'VERIFIED' in icon_type or 'verified' in tooltip:
            add('verified', 'verified')
        elif has_custom or 'member' in tooltip or 'sponsor' in tooltip:
            add('sponsor', 'member')
    return badges, roles


def parse_chat_action(action: dict[str, Any], channel_id: str = '') -> ChatMessage | None:
    """Parse a single InnerTube liveChatContinuation action into a ChatMessage."""
    if not isinstance(action, dict):
        return None
    item = action.get('addChatItemAction', {}).get('item')
    if not isinstance(item, dict):
        return None

    clean_channel = clean(channel_id) if channel_id else ''

    if 'liveChatTextMessageRenderer' in item:
        r = item['liveChatTextMessageRenderer']
        if not isinstance(r, dict):
            return None
        badges, roles = _extract_badges_and_roles(r)
        return ChatMessage(
            message_id=str(r.get('id', '')),
            platform='youtube',
            username=clean(_runs_text(r.get('authorName'))),
            text=clean(_runs_text(r.get('message'))),
            timestamp=_extract_timestamp(r),
            badges=badges,
            event_type='message',
            author_id=clean(r.get('authorExternalChannelId', '')),
            avatar_url=_extract_avatar(r),
            roles=roles,
            channel=clean_channel,
        )

    if 'liveChatPaidMessageRenderer' in item:
        r = item['liveChatPaidMessageRenderer']
        if not isinstance(r, dict):
            return None
        badges, roles = _extract_badges_and_roles(r)
        raw_amount = _runs_text(r.get('purchaseAmountText'))
        raw_body = _runs_text(r.get('message'))
        raw_sys = f'Super Chat {raw_amount}: {raw_body}' if raw_body else f'Super Chat {raw_amount}'.strip()
        return ChatMessage(
            message_id=str(r.get('id', '')),
            platform='youtube',
            username=clean(_runs_text(r.get('authorName'))),
            text=clean(raw_body or raw_sys),
            timestamp=_extract_timestamp(r),
            badges=badges,
            event_type='subscription',
            author_id=clean(r.get('authorExternalChannelId', '')),
            avatar_url=_extract_avatar(r),
            roles=roles,
            system_text=clean(raw_sys),
            channel=clean_channel,
            metadata={'kind': 'superchat', 'amount': clean(raw_amount)},
        )

    if 'liveChatMembershipItemRenderer' in item:
        r = item['liveChatMembershipItemRenderer']
        if not isinstance(r, dict):
            return None
        badges, roles = _extract_badges_and_roles(r)
        primary = _runs_text(r.get('headerPrimaryText'))
        subtext = _runs_text(r.get('headerSubtext'))
        raw_body = _runs_text(r.get('message'))
        header = primary or subtext
        if header and raw_body:
            raw_sys = f'{header} - {raw_body}'
        else:
            raw_sys = header or raw_body or 'New member'
        meta: dict[str, Any] = {'kind': 'membership'}
        if primary:
            meta['header'] = clean(primary)
        if subtext:
            meta['subtext'] = clean(subtext)
        return ChatMessage(
            message_id=str(r.get('id', '')),
            platform='youtube',
            username=clean(_runs_text(r.get('authorName'))),
            text=clean(raw_body or raw_sys),
            timestamp=_extract_timestamp(r),
            badges=badges,
            event_type='subscription',
            author_id=clean(r.get('authorExternalChannelId', '')),
            avatar_url=_extract_avatar(r),
            roles=roles,
            system_text=clean(raw_sys),
            channel=clean_channel,
            metadata=meta,
        )

    if 'liveChatSponsorshipsGiftPurchaseAnnouncementRenderer' in item:
        r = item['liveChatSponsorshipsGiftPurchaseAnnouncementRenderer']
        if not isinstance(r, dict):
            return None
        header = r.get('header', {}).get('liveChatSponsorshipsHeaderRenderer', {})
        if not isinstance(header, dict):
            header = {}
        badges, roles = _extract_badges_and_roles(header)
        raw_primary = _runs_text(header.get('primaryText')) or 'Gifted memberships'
        return ChatMessage(
            message_id=str(r.get('id', '')),
            platform='youtube',
            username=clean(_runs_text(header.get('authorName'))),
            text=clean(raw_primary),
            timestamp=_extract_timestamp(r),
            badges=badges,
            event_type='subscription',
            author_id=clean(r.get('authorExternalChannelId', '')),
            avatar_url=_extract_avatar(header),
            roles=roles,
            system_text=clean(raw_primary),
            channel=clean_channel,
            metadata={'kind': 'gift_membership'},
        )

    return None


class YouTubeConnector(ManagedConnector):
    platform = 'youtube'

    async def _connect(self, channel: str, secret: str | None = None) -> None:
        del secret  # Public InnerTube web endpoints require no API key.
        resolved = resolve_target(channel)
        if resolved is None:
            raise RetryError('Invalid YouTube channel, handle, URL, or video ID.')
        _, fetch_url, hint_vid = resolved

        async with httpx.AsyncClient(
            headers=_DEFAULT_HEADERS,
            cookies=_DEFAULT_COOKIES,
            follow_redirects=True,
            timeout=httpx.Timeout(30.0, read=60.0),
        ) as client:
            page_resp = await client.get(fetch_url)
            self._check_response(page_resp)
            html = page_resp.text

            api_key, client_version = extract_innertube_config(html)
            if not api_key:
                raise RetryError('Could not read YouTube page configuration; retrying.')

            initial_data = extract_initial_data(html)
            player_response = extract_player_response(html)
            vid = extract_canonical_video_id(html, initial_data, player_response, hint_vid)
            if not vid:
                raise RetryError('YouTube stream is not currently live; retrying.')

            continuation = find_chat_continuation(initial_data)
            if not continuation and _is_stream_live(html, player_response, True):
                popout_resp = await client.get(
                    'https://www.youtube.com/live_chat',
                    params={'is_popout': '1', 'v': vid},
                )
                self._check_response(popout_resp)
                popout_data = extract_initial_data(popout_resp.text)
                continuation = find_chat_continuation(popout_data)

            if not _is_stream_live(html, player_response, bool(continuation)) or not continuation:
                raise RetryError('YouTube stream is not currently live; retrying.')

            initial_viewers = extract_initial_viewer_count(html, initial_data)
            context = {'client': {'clientName': 'WEB', 'clientVersion': client_version}}

            self._status('connected', 'Connected to live chat')
            if initial_viewers is not None:
                self._set_viewer_count(initial_viewers)
                last_metadata_check = time.monotonic()
            else:
                last_metadata_check = 0.0
            chat_url = f'https://www.youtube.com/youtubei/v1/live_chat/get_live_chat?key={api_key}'
            metadata_url = f'https://www.youtube.com/youtubei/v1/updated_metadata?key={api_key}'

            while True:
                response = await client.post(
                    chat_url,
                    json={'context': context, 'continuation': continuation},
                )
                self._check_response(response)
                payload = response.json()
                next_continuation, sleep_seconds = self._process_chat_payload(payload, vid)

                now = time.monotonic()
                if now - last_metadata_check >= _VIEWER_REFRESH_INTERVAL:
                    last_metadata_check = now
                    await self._refresh_viewer_count(client, metadata_url, context, vid)

                if not next_continuation:
                    self._status('disconnected', 'YouTube live chat has ended.')
                    raise StopConnection()

                continuation = next_continuation
                await asyncio.sleep(sleep_seconds)

    def _check_response(self, response: Any) -> None:
        status_code = getattr(response, 'status_code', 200)
        if status_code == 429 or status_code >= 400:
            delay = cooldown(getattr(response, 'headers', None))
            if status_code == 429 and not delay:
                delay = 60
            raise RetryError(f'YouTube returned HTTP {status_code}; retrying.', delay)

    def _process_chat_payload(self, payload: dict[str, Any], vid: str) -> tuple[str | None, float]:
        lc = payload.get('continuationContents', {}).get('liveChatContinuation')
        if not isinstance(lc, dict):
            return None, _DEFAULT_POLL_SECONDS

        actions = lc.get('actions')
        if isinstance(actions, list):
            for action in actions:
                msg = parse_chat_action(action, channel_id=vid)
                if msg is not None:
                    self._publish(msg)

        next_cont = _extract_continuation_from_list(lc.get('continuations'))
        if next_cont is None:
            return None, _DEFAULT_POLL_SECONDS
        return next_cont

    async def _refresh_viewer_count(
        self,
        client: httpx.AsyncClient,
        metadata_url: str,
        context: dict[str, Any],
        vid: str,
    ) -> None:
        try:
            response = await client.post(
                metadata_url,
                json={'context': context, 'videoId': vid},
            )
            if getattr(response, 'status_code', 0) != 200:
                return
            payload = response.json()
            if not isinstance(payload, dict):
                return
            found, count = parse_updated_metadata_viewer_count(payload)
            if found:
                self._set_viewer_count(count)
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return
