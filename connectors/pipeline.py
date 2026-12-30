import html
import re
import threading
import time
from collections import deque

from core.models import ChatPipelineInterface, MessageSegment, PipelineConfig, sanitize_hex_color, validate_avatar_url, validate_emote_url
from connectors.cache import BoundedMediaCache
from connectors.emotes import EmoteCatalog
from connectors.sanitize import clean, clean_preserve_spaces


class ChatPipeline(ChatPipelineInterface):
    def __init__(self, config=None, cache=None, catalog=None, max_history=500, cache_dir=None):
        self.config = config or PipelineConfig()
        self._cache = cache or BoundedMediaCache(cache_dir=cache_dir)
        self._catalog = catalog or EmoteCatalog()
        self._history = deque(maxlen=max(0, max_history))
        self._seen = deque(maxlen=10000)
        self._rates = deque(maxlen=10000)
        self._lock = threading.RLock()
        self._catalog.set_enabled(self.config.emote_providers)

    @property
    def emote_cache(self): return self._cache

    def update_config(self, config):
        with self._lock:
            self.config = config
            self._catalog.set_enabled(config.emote_providers)

    def set_emote_providers(self, providers):
        with self._lock:
            self.config.emote_providers.update(providers)
            self._catalog.set_enabled(providers)

    def emote_provider_status(self): return self._catalog.provider_status()

    def ensure_channel_emotes(self, room_id, channel): self._catalog.ensure_channel(room_id, channel)

    def process_message(self, message):
        with self._lock:
            cfg = self.config
            if not cfg.enabled_platforms.get(message.platform, True): return None
            message.avatar_url = validate_avatar_url(message.avatar_url)
            message.color = sanitize_hex_color(message.color)
            message.username = clean(html.unescape(message.username))
            message.text = clean(html.unescape(message.text))
            message.system_text = clean(html.unescape(message.system_text))
            message.channel = clean(html.unescape(message.channel))
            message.badges = [clean(html.unescape(badge)) for badge in message.badges]
            if not message.segments: message.segments = [MessageSegment('text', message.text)]
            safe_segments = []
            for segment in message.segments:
                if segment.kind == 'emote' and segment.emote:
                    token = segment.emote
                    token.url = validate_emote_url(token.url)
                    token.code = clean_preserve_spaces(html.unescape(token.code))
                    if token.url and (token.provider != 'twitch' or cfg.emote_providers.get('twitch', True)):
                        safe_segments.append(segment)
                    else:
                        safe_segments.append(MessageSegment('text', token.code))
                elif segment.kind == 'text':
                    safe_segments.append(MessageSegment('text', clean_preserve_spaces(html.unescape(segment.text))))
            message.segments = safe_segments
            if message.platform == 'twitch': message.segments = self._catalog.expand(message.segments)
            text = html.unescape(message.text)
            flags = []
            if cfg.highlight_mentions and any(re.search(r'(?<!\w)@?' + re.escape(alias.strip().lstrip('@')) + r'(?!\w)', text, re.I) for alias in cfg.mention_aliases if alias.strip().lstrip('@')): flags.append('mention')
            if cfg.highlight_questions and message.event_type == 'message' and ('?' in text or (len(text.split()) >= 3 and re.match(r'^(?:how|what|why|when|where|who|can|could|would|should|is|are|do|does)\s', text.strip(), re.I))): flags.append('question')
            if cfg.highlight_moderators and set(message.roles) & {'moderator', 'broadcaster'}: flags.append('moderator')
            if cfg.highlight_subscriptions and message.event_type == 'subscription': flags.append('subscription')
            if cfg.highlight_raids and message.event_type == 'raid': flags.append('raid')
            for flag in flags:
                if flag not in message.highlights: message.highlights.append(flag)
            if message.event_type == 'message':
                normalized = ' '.join(text.casefold().split())
                author = (message.platform, (message.author_id or message.username).casefold())
                now = time.monotonic()
                if any(term.strip() and term.casefold() in normalized for term in cfg.blocked_terms): return None
                while self._seen and now - self._seen[0][0] > max(0, cfg.duplicate_window_seconds): self._seen.popleft()
                while self._rates and now - self._rates[0][0] > max(0, cfg.spam_window_seconds): self._rates.popleft()
                if cfg.duplicate_filter_enabled and any(key == (author, normalized) for _, key in self._seen): return None
                if cfg.spam_filter_enabled:
                    if re.search(r'(.)\1{' + str(max(0, cfg.spam_max_repeated_chars)) + r',}', text, re.DOTALL): return None
                    if sum(key == author for _, key in self._rates) >= cfg.spam_max_messages_per_window: return None
                self._seen.append((now, (author, normalized)))
                self._rates.append((now, author))
            self._history.append(message)
            return message

    def search_recent(self, query):
        needle = query.text.casefold()
        with self._lock:
            matches = [m for m in self._history if (not needle or any(needle in html.unescape(x).casefold() for x in (m.username, m.text, m.system_text, m.channel))) and (query.platforms is None or m.platform in query.platforms) and (query.event_types is None or m.event_type in query.event_types) and (query.highlights is None or bool(set(m.highlights) & query.highlights))]
            return matches[-query.limit:] if query.limit > 0 else []

    def close(self):
        self._catalog.close()
        self._cache.close()
