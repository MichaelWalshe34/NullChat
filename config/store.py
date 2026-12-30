from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass, fields
from pathlib import Path
from tempfile import NamedTemporaryFile

from keyring.errors import PasswordDeleteError

from core.settings_schema import (
    FORBIDDEN_SECRET_KEYS, AppSettings, app_settings_from_dict, app_settings_to_dict,
)


def clamp_opacity(value: object) -> float:
    if type(value) not in (int, float) or (type(value) is float and math.isnan(value)):
        return 0.90
    return max(0.25, min(1.0, value))


@dataclass
class Preferences:
    twitch_channel: str = ""
    youtube_video: str = ""
    tiktok_username: str = ""
    window_x: int | None = None
    window_y: int | None = None
    window_width: int = 420
    window_height: int = 620
    pinned: bool = True
    opacity: float = 0.90


class CredentialError(RuntimeError):
    """Windows Credential Manager could not complete a request."""


class ConfigStore:
    def __init__(
        self,
        config_dir: Path | None = None,
        keyring_module=None,
        service_name: str = "NullChat",
    ) -> None:
        self.config_dir = (
            config_dir if config_dir is not None else
            Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / "NullChat"
        )
        self.path = self.config_dir / "config.json"
        self._keyring = keyring_module
        self._service = service_name

    def _read(self) -> dict:
        try:
            values = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return {}
        return values if isinstance(values, dict) else {}

    def load_settings(self) -> AppSettings:
        try:
            return app_settings_from_dict(self._read())
        except (OverflowError, ValueError):
            return AppSettings()

    def load(self) -> Preferences:
        settings = self.load_settings()
        values = {f.name: getattr(settings, f.name) for f in fields(Preferences) if f.name not in ("pinned", "opacity")}
        return Preferences(**values, pinned=settings.streamer.always_on_top, opacity=settings.appearance.window_opacity)

    def save(self, prefs: Preferences) -> None:
        settings = self.load_settings()
        for field in fields(Preferences):
            if field.name not in ("opacity", "pinned"):
                setattr(settings, field.name, getattr(prefs, field.name))
        settings.appearance.window_opacity = clamp_opacity(prefs.opacity)
        settings.streamer.always_on_top = prefs.pinned
        self.save_settings(settings)

    def save_settings(self, settings: AppSettings) -> None:
        def safe_keys(value):
            if isinstance(value, dict):
                return {k: safe_keys(v) for k, v in value.items() if k.casefold() not in FORBIDDEN_SECRET_KEYS}
            if isinstance(value, list):
                return [safe_keys(item) for item in value]
            return value

        values = safe_keys(app_settings_to_dict(settings))
        self.config_dir.mkdir(parents=True, exist_ok=True)
        temp_path = None
        try:
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.config_dir,
                prefix=".config-", suffix=".tmp", delete=False,
            ) as temp:
                temp_path = Path(temp.name)
                json.dump(values, temp, indent=2)
                temp.write("\n")
            temp_path.replace(self.path)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

    def _backend(self):
        if self._keyring is None:
            # Do not allow keyring auto-discovery to select a plaintext backend.
            from keyring.backends.Windows import WinVaultKeyring

            self._keyring = WinVaultKeyring()
        return self._keyring

    def _get_secret(self, name: str) -> str:
        try:
            return self._backend().get_password(self._service, name) or ""
        except Exception:
            raise CredentialError("Could not read Windows Credential Manager.") from None

    def _set_secret(self, name: str, value: str) -> None:
        try:
            backend = self._backend()
            if value:
                backend.set_password(self._service, name, value)
            else:
                try:
                    backend.delete_password(self._service, name)
                except PasswordDeleteError:
                    pass
        except Exception:
            raise CredentialError("Could not update Windows Credential Manager.") from None

    def get_youtube_api_key(self) -> str:
        return self._get_secret("youtube_api_key")

    def set_youtube_api_key(self, value: str) -> None:
        self._set_secret("youtube_api_key", value)

    def delete_youtube_api_key(self) -> None:
        self.set_youtube_api_key("")

    def get_twitch_oauth_token(self) -> str:
        return self._get_secret("twitch_oauth_token")

    def set_twitch_oauth_token(self, value: str) -> None:
        self._set_secret("twitch_oauth_token", value)

    def delete_twitch_oauth_token(self) -> None:
        self.set_twitch_oauth_token("")
