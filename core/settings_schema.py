from __future__ import annotations

import copy
import json
import math
import re
from dataclasses import asdict, dataclass, field, fields
from typing import Any

from core.models import EMOTE_PROVIDERS, PLATFORMS, PipelineConfig, sanitize_hex_color

SCHEMA_VERSION = 2
PRESET_SCHEMA_VERSION = 1
MAX_PRESET_BYTES = 65536
FORBIDDEN_SECRET_KEYS: frozenset[str] = frozenset(
    {
        "youtube_api_key",
        "twitch_oauth_token",
        "api_key",
        "oauth_token",
        "token",
        "secret",
        "password",
    }
)

_MODIFIER_MAP = {
    "ctrl": "Ctrl",
    "control": "Ctrl",
    "shift": "Shift",
    "alt": "Alt",
    "win": "Meta",
    "meta": "Meta",
    "super": "Meta",
}
_VALID_HOTKEY_KEYS = frozenset(
    list("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
    + [f"F{i}" for i in range(1, 13)]
    + ["Space", "Tab", "Esc", "Insert", "Delete", "Home", "End", "PageUp", "PageDown"]
)
_SAFE_FONT_RE = re.compile(r"^[A-Za-z0-9 _.\-]{1,64}$")


class PresetValidationError(ValueError):
    """Raised when an imported appearance preset fails schema or safety validation."""


@dataclass(slots=True)
class ThemeColors:
    background: str = "#1A1D21"
    surface: str = "#23272E"
    surface_alt: str = "#2C323B"
    text: str = "#F1F5F9"
    text_muted: str = "#A7B2C3"
    accent_primary: str = "#7FFFD4"
    accent_secondary: str = "#C8A2FF"
    border: str = "#3C424E"
    shadow: str = "#0B0D10"
    twitch: str = "#C8A2FF"
    youtube: str = "#FF8FA3"
    tiktok: str = "#7FFFD4"
    username_default: str = "#F8FAFC"
    message_text: str = "#E5E7EB"
    highlight_mention: str = "#7FFFD4"
    highlight_question: str = "#C8A2FF"
    highlight_moderator: str = "#6EE7B7"
    highlight_subscription: str = "#D8B4FE"
    highlight_raid: str = "#FDE68A"


THEME_COLOR_FIELDS: tuple[str, ...] = tuple(f.name for f in fields(ThemeColors))


@dataclass(slots=True)
class ThemePreset:
    theme_id: str
    name: str
    description: str
    colors: ThemeColors
    high_contrast: bool = False


BUILTIN_THEMES: dict[str, ThemePreset] = {
    "norb": ThemePreset(
        theme_id="norb",
        name="Null",
        description="Norb green and lilac on deep pine.",
        colors=ThemeColors(
            background="#0D1516", surface="#162324", surface_alt="#213335",
            text="#EFF9F4", text_muted="#A9C1BB", border="#314947", shadow="#060D10",
            accent_primary="#AEF6B2", accent_secondary="#D1B6FA",
            twitch="#D1B6FA", youtube="#FFA3AB", tiktok="#83EBD7",
            message_text="#E1EEE8", highlight_mention="#AEF6B2",
        ),
    ),
    "null_default": ThemePreset(
        theme_id="null_default",
        name="Classic",
        description="Signature translucent charcoal with mint and lilac accents.",
        colors=ThemeColors(),
    ),
    "null_midnight": ThemePreset(
        theme_id="null_midnight",
        name="Null Midnight",
        description="Deeper obsidian canvas with crisp luminous mint and lilac.",
        colors=ThemeColors(
            background="#101216",
            surface="#181B22",
            surface_alt="#202530",
            text="#F8FAFC",
            text_muted="#94A3B8",
            accent_primary="#6EE7B7",
            accent_secondary="#C8A2FF",
            border="#2E3545",
            shadow="#050608",
            twitch="#C8A2FF",
            youtube="#FF7A93",
            tiktok="#6EE7B7",
            username_default="#FFFFFF",
            message_text="#E2E8F0",
            highlight_mention="#6EE7B7",
            highlight_question="#C8A2FF",
            highlight_moderator="#7FFFD4",
            highlight_subscription="#D8B4FE",
            highlight_raid="#FCD34D",
        ),
    ),
    "null_lilac_mist": ThemePreset(
        theme_id="null_lilac_mist",
        name="Null Lilac Dusk",
        description="Plum-tinted charcoal with lilac-forward highlights and mint status.",
        colors=ThemeColors(
            background="#1E1B26",
            surface="#292436",
            surface_alt="#342D45",
            text="#F5F3FF",
            text_muted="#B8AEC9",
            accent_primary="#D8B4FE",
            accent_secondary="#7FFFD4",
            border="#4D4266",
            shadow="#0D0A14",
            twitch="#D8B4FE",
            youtube="#FFA3B5",
            tiktok="#7FFFD4",
            username_default="#FFFFFF",
            message_text="#EDE9FE",
            highlight_mention="#7FFFD4",
            highlight_question="#D8B4FE",
            highlight_moderator="#6EE7B7",
            highlight_subscription="#E9D5FF",
            highlight_raid="#FDE68A",
        ),
    ),
    "high_contrast": ThemePreset(
        theme_id="high_contrast",
        name="High Contrast",
        description="Maximum-legibility black/white accessibility theme with bright accents.",
        colors=ThemeColors(
            background="#000000",
            surface="#0A0A0A",
            surface_alt="#1A1A1A",
            text="#FFFFFF",
            text_muted="#E5E5E5",
            accent_primary="#00FFAA",
            accent_secondary="#E0B0FF",
            border="#FFFF00",
            shadow="#000000",
            twitch="#E0B0FF",
            youtube="#FF6B81",
            tiktok="#00FFAA",
            username_default="#FFFFFF",
            message_text="#FFFFFF",
            highlight_mention="#00FFAA",
            highlight_question="#E0B0FF",
            highlight_moderator="#00FFFF",
            highlight_subscription="#FFCC00",
            highlight_raid="#FFFF00",
        ),
        high_contrast=True,
    ),
}

DENSITY_PRESETS: dict[str, dict[str, int | float]] = {
    "compact": {
        "font_size": 12,
        "line_height": 1.25,
        "emote_size": 20,
        "message_padding": 4,
        "message_spacing": 2,
        "corner_radius": 6,
    },
    "comfortable": {
        "font_size": 13,
        "line_height": 1.40,
        "emote_size": 24,
        "message_padding": 6,
        "message_spacing": 4,
        "corner_radius": 8,
    },
    "spacious": {
        "font_size": 15,
        "line_height": 1.55,
        "emote_size": 28,
        "message_padding": 10,
        "message_spacing": 7,
        "corner_radius": 10,
    },
}


def _clamp_int(value: object, default: int, lo: int, hi: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)) and not (isinstance(value, float) and math.isnan(value)):
        return max(lo, min(hi, int(round(value))))
    return default


def _clamp_float(value: object, default: float, lo: float, hi: float) -> float:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        return max(lo, min(hi, float(value)))
    return default


def _clean_bool(value: object, default: bool) -> bool:
    return value if isinstance(value, bool) else default


def _clean_str(value: object, default: str = "", max_len: int = 256) -> str:
    if not isinstance(value, str):
        return default
    cleaned = "".join(ch for ch in value if ord(ch) >= 0x20 and ord(ch) != 0x7F).strip()
    return cleaned[:max_len]


def _clean_str_list(value: object, max_items: int = 50, max_item_len: int = 64) -> list[str]:
    if not isinstance(value, list):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        cleaned = _clean_str(item, "", max_item_len)
        key = cleaned.lower()
        if cleaned and key not in seen:
            seen.add(key)
            result.append(cleaned)
            if len(result) >= max_items:
                break
    return result


def validate_hotkey(value: object, default: str) -> str:
    """Validate and normalize a shortcut string like 'Ctrl+Shift+U'."""
    if not isinstance(value, str):
        return default
    raw = value.strip()
    if not raw or len(raw) > 40 or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        return default
    parts = [p.strip() for p in raw.split("+") if p.strip()]
    if len(parts) < 2:
        return default
    mods: list[str] = []
    for part in parts[:-1]:
        canonical = _MODIFIER_MAP.get(part.lower())
        if not canonical:
            return default
        if canonical not in mods:
            mods.append(canonical)
    key_raw = parts[-1]
    key_upper = key_raw.upper()
    canonical_key = ""
    if key_upper in _VALID_HOTKEY_KEYS:
        canonical_key = key_upper
    else:
        for allowed in _VALID_HOTKEY_KEYS:
            if allowed.lower() == key_raw.lower():
                canonical_key = allowed
                break
    if not mods or not canonical_key:
        return default
    order = {"Ctrl": 0, "Alt": 1, "Shift": 2, "Meta": 3}
    mods.sort(key=lambda m: order[m])
    return "+".join([*mods, canonical_key])


def sanitize_theme_colors(raw: object, base: ThemeColors | None = None) -> ThemeColors:
    fallback = base if base is not None else ThemeColors()
    if not isinstance(raw, dict):
        return copy.deepcopy(fallback)
    kwargs = {}
    for name in THEME_COLOR_FIELDS:
        kwargs[name] = sanitize_hex_color(raw.get(name), getattr(fallback, name))
    return ThemeColors(**kwargs)


@dataclass(slots=True)
class AppearanceSettings:
    theme_id: str = "norb"
    custom_colors: dict[str, str] = field(default_factory=dict)
    density: str = "comfortable"
    font_family: str = "Segoe UI"
    font_size: int = 13
    font_weight: int = 400
    line_height: float = 1.40
    emote_size: int = 24
    message_padding: int = 6
    message_spacing: int = 4
    corner_radius: int = 8
    show_avatars: bool = True
    show_timestamps: bool = False
    show_usernames: bool = True
    show_platform_badges: bool = True
    message_style: str = "bubbles"  # "bubbles" | "lines"
    window_opacity: float = 0.92
    background_opacity: float = 0.94
    show_shadows: bool = True
    show_borders: bool = True
    animations_enabled: bool = True
    minimal_header: bool = False
    show_header_status: bool = True
    show_header_opacity: bool = True
    show_sidebar: bool = False
    max_visible_messages: int = 500


@dataclass(slots=True)
class StreamerSettings:
    always_on_top: bool = True
    click_through: bool = False
    click_through_hotkey: str = "Ctrl+Shift+U"
    capture_excluded: bool = False
    toggle_visibility_hotkey: str = "Ctrl+Shift+H"


@dataclass(slots=True)
class FilterSettings:
    enabled_platforms: dict[str, bool] = field(
        default_factory=lambda: {"twitch": True, "youtube": True, "tiktok": True}
    )
    emote_providers: dict[str, bool] = field(
        default_factory=lambda: {
            "twitch": True,
            "7tv": False,
            "bttv": False,
            "ffz": False,
        }
    )
    mention_aliases: list[str] = field(default_factory=list)
    spam_filter_enabled: bool = False
    duplicate_filter_enabled: bool = False
    duplicate_window_seconds: float = 15.0
    spam_max_repeated_chars: int = 12
    spam_max_messages_per_window: int = 5
    spam_window_seconds: float = 5.0
    blocked_terms: list[str] = field(default_factory=list)
    highlight_mentions: bool = True
    highlight_questions: bool = True
    highlight_moderators: bool = True
    highlight_subscriptions: bool = True
    highlight_raids: bool = True

    def to_pipeline_config(self) -> PipelineConfig:
        return PipelineConfig(
            enabled_platforms=dict(self.enabled_platforms),
            emote_providers=dict(self.emote_providers),
            mention_aliases=list(self.mention_aliases),
            spam_filter_enabled=self.spam_filter_enabled,
            duplicate_filter_enabled=self.duplicate_filter_enabled,
            duplicate_window_seconds=self.duplicate_window_seconds,
            spam_max_repeated_chars=self.spam_max_repeated_chars,
            spam_max_messages_per_window=self.spam_max_messages_per_window,
            spam_window_seconds=self.spam_window_seconds,
            blocked_terms=list(self.blocked_terms),
            highlight_mentions=self.highlight_mentions,
            highlight_questions=self.highlight_questions,
            highlight_moderators=self.highlight_moderators,
            highlight_subscriptions=self.highlight_subscriptions,
            highlight_raids=self.highlight_raids,
        )


@dataclass(slots=True)
class AppSettings:
    schema_version: int = SCHEMA_VERSION
    twitch_channel: str = ""
    youtube_video: str = ""
    tiktok_username: str = ""
    window_x: int | None = None
    window_y: int | None = None
    window_width: int = 440
    window_height: int = 660
    screen_name: str = ""
    dpi_scale: float = 1.0
    appearance: AppearanceSettings = field(default_factory=AppearanceSettings)
    streamer: StreamerSettings = field(default_factory=StreamerSettings)
    filters: FilterSettings = field(default_factory=FilterSettings)
    saved_presets: dict[str, dict[str, Any]] = field(default_factory=dict)


APPEARANCE_FIELDS: tuple[str, ...] = tuple(f.name for f in fields(AppearanceSettings))


def resolve_theme_colors(appearance: AppearanceSettings) -> ThemeColors:
    base_preset = BUILTIN_THEMES.get(appearance.theme_id, BUILTIN_THEMES["null_default"])
    if not appearance.custom_colors:
        return copy.deepcopy(base_preset.colors)
    return sanitize_theme_colors(appearance.custom_colors, base_preset.colors)


def appearance_to_dict(appearance: AppearanceSettings) -> dict[str, Any]:
    data = asdict(appearance)
    data["custom_colors"] = {
        k: sanitize_hex_color(v)
        for k, v in appearance.custom_colors.items()
        if k in THEME_COLOR_FIELDS and sanitize_hex_color(v)
    }
    return data


def appearance_from_dict(raw: object, *, strict: bool = False) -> AppearanceSettings:
    if not isinstance(raw, dict):
        if strict:
            raise PresetValidationError("Appearance section must be a JSON object.")
        return AppearanceSettings()
    defaults = AppearanceSettings()
    if strict:
        unknown = set(raw.keys()) - set(APPEARANCE_FIELDS)
        if unknown:
            raise PresetValidationError(f"Unknown appearance field(s): {', '.join(sorted(unknown))}")

    theme_id = raw.get("theme_id", defaults.theme_id)
    if theme_id not in BUILTIN_THEMES:
        if strict:
            raise PresetValidationError(f"Unknown theme_id: {theme_id!r}")
        theme_id = defaults.theme_id

    density = raw.get("density", defaults.density)
    if density not in DENSITY_PRESETS:
        if strict:
            raise PresetValidationError(f"Unknown density preset: {density!r}")
        density = defaults.density

    message_style = raw.get("message_style", defaults.message_style)
    if message_style not in ("bubbles", "lines"):
        if strict:
            raise PresetValidationError(f"Invalid message_style: {message_style!r}")
        message_style = defaults.message_style

    font_family_raw = raw.get("font_family", defaults.font_family)
    if isinstance(font_family_raw, str) and _SAFE_FONT_RE.fullmatch(font_family_raw.strip()):
        font_family = font_family_raw.strip()
    elif strict and "font_family" in raw:
        raise PresetValidationError("Invalid font_family value.")
    else:
        font_family = defaults.font_family

    custom_raw = raw.get("custom_colors", {})
    if strict and not isinstance(custom_raw, dict):
        raise PresetValidationError("custom_colors must be a JSON object.")
    custom_colors: dict[str, str] = {}
    if isinstance(custom_raw, dict):
        for k, v in custom_raw.items():
            if k not in THEME_COLOR_FIELDS:
                if strict:
                    raise PresetValidationError(f"Unknown theme color key: {k!r}")
                continue
            hex_val = sanitize_hex_color(v)
            if not hex_val:
                if strict:
                    raise PresetValidationError(f"Invalid hex color for {k!r}: {v!r}")
                continue
            custom_colors[k] = hex_val

    return AppearanceSettings(
        theme_id=theme_id,
        custom_colors=custom_colors,
        density=density,
        font_family=font_family,
        font_size=_clamp_int(raw.get("font_size"), defaults.font_size, 9, 28),
        font_weight=_clamp_int(raw.get("font_weight"), defaults.font_weight, 300, 800),
        line_height=_clamp_float(raw.get("line_height"), defaults.line_height, 1.0, 2.2),
        emote_size=_clamp_int(raw.get("emote_size"), defaults.emote_size, 14, 64),
        message_padding=_clamp_int(raw.get("message_padding"), defaults.message_padding, 0, 24),
        message_spacing=_clamp_int(raw.get("message_spacing"), defaults.message_spacing, 0, 20),
        corner_radius=_clamp_int(raw.get("corner_radius"), defaults.corner_radius, 0, 24),
        show_avatars=_clean_bool(raw.get("show_avatars"), defaults.show_avatars),
        show_timestamps=_clean_bool(raw.get("show_timestamps"), defaults.show_timestamps),
        show_usernames=_clean_bool(raw.get("show_usernames"), defaults.show_usernames),
        show_platform_badges=_clean_bool(raw.get("show_platform_badges"), defaults.show_platform_badges),
        message_style=message_style,
        window_opacity=_clamp_float(raw.get("window_opacity"), defaults.window_opacity, 0.25, 1.0),
        background_opacity=_clamp_float(raw.get("background_opacity"), defaults.background_opacity, 0.0, 1.0),
        show_shadows=_clean_bool(raw.get("show_shadows"), defaults.show_shadows),
        show_borders=_clean_bool(raw.get("show_borders"), defaults.show_borders),
        animations_enabled=_clean_bool(raw.get("animations_enabled"), defaults.animations_enabled),
        minimal_header=_clean_bool(raw.get("minimal_header"), defaults.minimal_header),
        show_header_status=_clean_bool(raw.get("show_header_status"), defaults.show_header_status),
        show_header_opacity=_clean_bool(raw.get("show_header_opacity"), defaults.show_header_opacity),
        show_sidebar=_clean_bool(raw.get("show_sidebar"), defaults.show_sidebar),
        max_visible_messages=_clamp_int(raw.get("max_visible_messages"), defaults.max_visible_messages, 50, 1000),
    )


def reset_appearance_field(appearance: AppearanceSettings, field_name: str) -> AppearanceSettings:
    defaults = AppearanceSettings()
    if field_name not in APPEARANCE_FIELDS:
        raise ValueError(f"Unknown appearance field: {field_name}")
    updated = copy.deepcopy(appearance)
    setattr(updated, field_name, copy.deepcopy(getattr(defaults, field_name)))
    return updated


def default_app_settings() -> AppSettings:
    return AppSettings()


def _check_no_forbidden_keys(obj: object) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str) and k.lower() in FORBIDDEN_SECRET_KEYS:
                raise PresetValidationError(f"Secret key {k!r} is not allowed in presets.")
            _check_no_forbidden_keys(v)
    elif isinstance(obj, list):
        for item in obj:
            _check_no_forbidden_keys(item)


def export_preset_json(name: str, appearance: AppearanceSettings) -> str:
    clean_name = _clean_str(name, "Custom Preset", 64) or "Custom Preset"
    payload = {
        "preset_schema_version": PRESET_SCHEMA_VERSION,
        "name": clean_name,
        "appearance": appearance_to_dict(appearance),
    }
    return json.dumps(payload, indent=2) + "\n"


def import_preset_json(raw_json: str) -> tuple[str, AppearanceSettings]:
    if not isinstance(raw_json, str):
        raise PresetValidationError("Preset content must be text.")
    if len(raw_json.encode("utf-8")) > MAX_PRESET_BYTES:
        raise PresetValidationError("Preset JSON exceeds the 64 KB size limit.")
    try:
        payload = json.loads(raw_json)
    except ValueError as exc:
        raise PresetValidationError("Preset file is not valid JSON.") from exc
    if not isinstance(payload, dict):
        raise PresetValidationError("Preset JSON root must be an object.")
    _check_no_forbidden_keys(payload)
    if payload.get("preset_schema_version") != PRESET_SCHEMA_VERSION:
        raise PresetValidationError(f"Unsupported preset schema version (expected {PRESET_SCHEMA_VERSION}).")
    allowed_root = {"preset_schema_version", "name", "appearance"}
    extra_root = set(payload.keys()) - allowed_root
    if extra_root:
        raise PresetValidationError(f"Unexpected root field(s): {', '.join(sorted(extra_root))}")
    name = _clean_str(payload.get("name"), "", 64)
    if not name:
        raise PresetValidationError("Preset name is required.")
    appearance = appearance_from_dict(payload.get("appearance"), strict=True)
    return name, appearance


def _strip_forbidden(raw: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in raw.items() if not (isinstance(k, str) and k.lower() in FORBIDDEN_SECRET_KEYS)}


def app_settings_to_dict(settings: AppSettings) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "twitch_channel": _clean_str(settings.twitch_channel, "", 128),
        "youtube_video": _clean_str(settings.youtube_video, "", 256),
        "tiktok_username": _clean_str(settings.tiktok_username, "", 128),
        "window_x": settings.window_x if isinstance(settings.window_x, int) and not isinstance(settings.window_x, bool) else None,
        "window_y": settings.window_y if isinstance(settings.window_y, int) and not isinstance(settings.window_y, bool) else None,
        "window_width": _clamp_int(settings.window_width, 440, 280, 7680),
        "window_height": _clamp_int(settings.window_height, 660, 220, 4320),
        "screen_name": _clean_str(settings.screen_name, "", 128),
        "dpi_scale": _clamp_float(settings.dpi_scale, 1.0, 0.5, 4.0),
        "appearance": appearance_to_dict(settings.appearance),
        "streamer": {
            "always_on_top": bool(settings.streamer.always_on_top),
            "click_through": bool(settings.streamer.click_through),
            "click_through_hotkey": validate_hotkey(settings.streamer.click_through_hotkey, "Ctrl+Shift+U"),
            "capture_excluded": bool(settings.streamer.capture_excluded),
            "toggle_visibility_hotkey": validate_hotkey(settings.streamer.toggle_visibility_hotkey, "Ctrl+Shift+H"),
        },
        "filters": {
            "enabled_platforms": {p: bool(settings.filters.enabled_platforms.get(p, True)) for p in PLATFORMS},
            "emote_providers": {p: bool(settings.filters.emote_providers.get(p, p == "twitch")) for p in EMOTE_PROVIDERS},
            "mention_aliases": _clean_str_list(settings.filters.mention_aliases, 25, 48),
            "spam_filter_enabled": bool(settings.filters.spam_filter_enabled),
            "duplicate_filter_enabled": bool(settings.filters.duplicate_filter_enabled),
            "duplicate_window_seconds": _clamp_float(settings.filters.duplicate_window_seconds, 15.0, 1.0, 300.0),
            "spam_max_repeated_chars": _clamp_int(settings.filters.spam_max_repeated_chars, 12, 3, 100),
            "spam_max_messages_per_window": _clamp_int(settings.filters.spam_max_messages_per_window, 5, 2, 50),
            "spam_window_seconds": _clamp_float(settings.filters.spam_window_seconds, 5.0, 1.0, 60.0),
            "blocked_terms": _clean_str_list(settings.filters.blocked_terms, 100, 64),
            "highlight_mentions": bool(settings.filters.highlight_mentions),
            "highlight_questions": bool(settings.filters.highlight_questions),
            "highlight_moderators": bool(settings.filters.highlight_moderators),
            "highlight_subscriptions": bool(settings.filters.highlight_subscriptions),
            "highlight_raids": bool(settings.filters.highlight_raids),
        },
        "saved_presets": {
            _clean_str(name, "", 64): appearance_to_dict(appearance_from_dict(preset_data))
            for name, preset_data in list(settings.saved_presets.items())[:30]
            if _clean_str(name, "", 64) and isinstance(preset_data, dict)
        },
    }


def app_settings_from_dict(raw: object) -> AppSettings:
    if not isinstance(raw, dict):
        return AppSettings()
    data = _strip_forbidden(raw)
    defaults = AppSettings()

    # Seamlessly migrate v1 flat fields (`pinned`, `opacity`).
    appearance_raw = data.get("appearance")
    if isinstance(appearance_raw, dict):
        appearance = appearance_from_dict(appearance_raw, strict=False)
    else:
        appearance = AppearanceSettings(
            window_opacity=_clamp_float(data.get("opacity"), defaults.appearance.window_opacity, 0.25, 1.0)
        )

    streamer_raw = data.get("streamer") if isinstance(data.get("streamer"), dict) else {}
    streamer = StreamerSettings(
        always_on_top=_clean_bool(
            streamer_raw.get("always_on_top", data.get("pinned")),
            defaults.streamer.always_on_top,
        ),
        click_through=_clean_bool(streamer_raw.get("click_through"), defaults.streamer.click_through),
        click_through_hotkey=validate_hotkey(
            streamer_raw.get("click_through_hotkey"),
            defaults.streamer.click_through_hotkey,
        ),
        capture_excluded=_clean_bool(streamer_raw.get("capture_excluded"), defaults.streamer.capture_excluded),
        toggle_visibility_hotkey=validate_hotkey(
            streamer_raw.get("toggle_visibility_hotkey"),
            defaults.streamer.toggle_visibility_hotkey,
        ),
    )

    filters_raw = data.get("filters") if isinstance(data.get("filters"), dict) else {}
    ep_raw = filters_raw.get("enabled_platforms") if isinstance(filters_raw.get("enabled_platforms"), dict) else {}
    em_raw = filters_raw.get("emote_providers") if isinstance(filters_raw.get("emote_providers"), dict) else {}
    filters = FilterSettings(
        enabled_platforms={p: _clean_bool(ep_raw.get(p), True) for p in PLATFORMS},
        emote_providers={p: _clean_bool(em_raw.get(p), p == "twitch") for p in EMOTE_PROVIDERS},
        mention_aliases=_clean_str_list(filters_raw.get("mention_aliases"), 25, 48),
        spam_filter_enabled=_clean_bool(filters_raw.get("spam_filter_enabled"), False),
        duplicate_filter_enabled=_clean_bool(filters_raw.get("duplicate_filter_enabled"), False),
        duplicate_window_seconds=_clamp_float(filters_raw.get("duplicate_window_seconds"), 15.0, 1.0, 300.0),
        spam_max_repeated_chars=_clamp_int(filters_raw.get("spam_max_repeated_chars"), 12, 3, 100),
        spam_max_messages_per_window=_clamp_int(filters_raw.get("spam_max_messages_per_window"), 5, 2, 50),
        spam_window_seconds=_clamp_float(filters_raw.get("spam_window_seconds"), 5.0, 1.0, 60.0),
        blocked_terms=_clean_str_list(filters_raw.get("blocked_terms"), 100, 64),
        highlight_mentions=_clean_bool(filters_raw.get("highlight_mentions"), True),
        highlight_questions=_clean_bool(filters_raw.get("highlight_questions"), True),
        highlight_moderators=_clean_bool(filters_raw.get("highlight_moderators"), True),
        highlight_subscriptions=_clean_bool(filters_raw.get("highlight_subscriptions"), True),
        highlight_raids=_clean_bool(filters_raw.get("highlight_raids"), True),
    )

    saved_raw = data.get("saved_presets") if isinstance(data.get("saved_presets"), dict) else {}
    saved_presets: dict[str, dict[str, Any]] = {}
    for name, preset_data in list(saved_raw.items())[:30]:
        clean_name = _clean_str(name, "", 64)
        if clean_name and isinstance(preset_data, dict):
            saved_presets[clean_name] = appearance_to_dict(appearance_from_dict(preset_data, strict=False))

    win_x = data.get("window_x")
    win_y = data.get("window_y")
    return AppSettings(
        schema_version=SCHEMA_VERSION,
        twitch_channel=_clean_str(data.get("twitch_channel"), "", 128),
        youtube_video=_clean_str(data.get("youtube_video"), "", 256),
        tiktok_username=_clean_str(data.get("tiktok_username"), "", 128),
        window_x=win_x if isinstance(win_x, int) and not isinstance(win_x, bool) else None,
        window_y=win_y if isinstance(win_y, int) and not isinstance(win_y, bool) else None,
        window_width=_clamp_int(data.get("window_width"), defaults.window_width, 280, 7680),
        window_height=_clamp_int(data.get("window_height"), defaults.window_height, 220, 4320),
        screen_name=_clean_str(data.get("screen_name"), "", 128),
        dpi_scale=_clamp_float(data.get("dpi_scale"), 1.0, 0.5, 4.0),
        appearance=appearance,
        streamer=streamer,
        filters=filters,
        saved_presets=saved_presets,
    )
