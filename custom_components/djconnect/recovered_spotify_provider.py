"""Dedicated, non-client lifecycle for an explicitly recovered Spotify owner."""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

from .const import (
    CONF_HA_EXTERNAL_URL, CONF_MUSIC_BACKEND, CONF_SPOTIFY_CLIENT_ID,
    CONF_SPOTIFY_MARKET, CONF_SPOTIFY_REFRESH_TOKEN, CONF_SPOTIFY_SCOPES,
    DEFAULT_SPOTIFY_MARKET, DOMAIN, MUSIC_BACKEND_SPOTIFY_DIRECT,
)
from .domain.storage import ProfilePlatformStorage, ProfileStorageValidationError, STORE_KEY

ROLE = "spotify_recovered_owner_v1"
RECEIPT = "spotify_recovery_receipt"
NATIVE_INSTANCE_KEY = "owner_spotify_recovery_native_instance"
NATIVE_INSTANCE_FIELD = "recovery_ha_instance_id"
_PROOF_KEYS = frozenset({"version", "entry_id", "install_id", "profile_id", "account_id", "client_id",
                        "spotify_account_id", "confirmation_id"})
_ALLOWED_DATA = frozenset({ROLE, RECEIPT, "profile_id", "music_account_id", "music_backend_id",
                           CONF_HA_EXTERNAL_URL, NATIVE_INSTANCE_FIELD, CONF_MUSIC_BACKEND,
                           CONF_SPOTIFY_CLIENT_ID, CONF_SPOTIFY_MARKET, CONF_SPOTIFY_REFRESH_TOKEN,
                           CONF_SPOTIFY_SCOPES, "spotify_scope_evidence"})
_PREFIX = "djconnect-recovered-spotify-"


def marked(entry: Any) -> bool:
    unique = getattr(entry, "unique_id", None)
    return (
        isinstance(unique, str) and unique.startswith(_PREFIX)
        or ROLE in getattr(entry, "data", {}) or RECEIPT in getattr(entry, "data", {})
    )


def _binding(hass: Any, entry: Any) -> tuple[Any, ...]:
    entries = hass.config_entries
    data = entry.data
    receipt = data.get(RECEIPT)
    unique = getattr(entry, "unique_id", None)
    if (
        getattr(entry, "domain", None) != DOMAIN
        or getattr(entry, "disabled_by", None) is not None
        or entries.async_get_entry(entry.entry_id) is not entry
        or not isinstance(unique, str) or not unique.startswith(_PREFIX)
        or data.get(ROLE) != "published" or set(data) - _ALLOWED_DATA
        or not isinstance(receipt, dict) or set(receipt) != _PROOF_KEYS
        or type(receipt.get("version")) is not int or receipt["version"] != 1
        or any(not isinstance(receipt[key], str) or not receipt[key] for key in _PROOF_KEYS - {"version"})
        or receipt["entry_id"] != entry.entry_id or not data.get(CONF_SPOTIFY_REFRESH_TOKEN)
        or receipt["profile_id"] != data.get("profile_id")
        or receipt["account_id"] != data.get("music_account_id")
        or receipt["install_id"] != data.get(NATIVE_INSTANCE_FIELD)
        or receipt["install_id"] != hass.data.get(DOMAIN, {}).get(NATIVE_INSTANCE_KEY)
        or receipt["client_id"] != data.get(CONF_SPOTIFY_CLIENT_ID)
        or not re.fullmatch(r"[0-9a-fA-F]{32}", receipt["client_id"])
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", receipt["spotify_account_id"])
        or not re.fullmatch(r"[0-9a-f]{32}", receipt["confirmation_id"])
        or data.get(CONF_MUSIC_BACKEND) != MUSIC_BACKEND_SPOTIFY_DIRECT
        or data.get("music_backend_id") != MUSIC_BACKEND_SPOTIFY_DIRECT
        or bool(entry.options)
        or not isinstance(data.get(CONF_HA_EXTERNAL_URL),str)
        or data[CONF_HA_EXTERNAL_URL] != str(getattr(hass.config,"external_url","") or "").rstrip("/")
        or not data[CONF_HA_EXTERNAL_URL].startswith("https://")
    ):
        raise ProfileStorageValidationError("recovered_provider_binding_unavailable")
    manager = hass.data.get(DOMAIN, {}).get(STORE_KEY)
    if not isinstance(manager, ProfilePlatformStorage):
        raise ProfileStorageValidationError("recovered_provider_binding_unavailable")
    household = manager.household
    profile = household.profiles.get(receipt["profile_id"])
    account = household.music_accounts.get(receipt["account_id"])
    if (
        profile is None or str(profile.state) != "active"
        or profile.preferences.default_backend_id != MUSIC_BACKEND_SPOTIFY_DIRECT
        or profile.preferences.default_music_account_id != receipt["account_id"]
        or account is None or str(account.state) != "active"
        or account.backend_id != MUSIC_BACKEND_SPOTIFY_DIRECT
        or account.provider_account_id != receipt["client_id"]
        or profile.profile_id not in account.linked_profile_ids
        or (account.metadata.get("spotify_account_id")
            and account.metadata["spotify_account_id"] != receipt["spotify_account_id"])
    ):
        raise ProfileStorageValidationError("recovered_provider_binding_unavailable")
    for other in entries.async_entries(DOMAIN):
        if other is entry:
            continue
        config = {**other.data, **other.options}
        device = household.devices.get(config.get("device_id"))
        selected_profile = device.linked_profile_id if device is not None else config.get("profile_id")
        if (selected_profile == profile.profile_id and not config.get("profile_backend_entry_id")
                and (config.get(CONF_MUSIC_BACKEND) == MUSIC_BACKEND_SPOTIFY_DIRECT or marked(other))):
            # Disabled/unloaded owners and other recovery placeholders conflict.
            raise ProfileStorageValidationError("recovered_provider_binding_unavailable")
    return tuple(receipt[key] for key in sorted(_PROOF_KEYS))


class RecoveredSpotifyProvider:
    """Only provider operations, never a generic paired device or HA runtime."""

    def __init__(self, hass, entry, durable_binding):
        self.hass = hass
        self.entry = entry
        self.durable_binding = durable_binding
        self.spotify_access_token = None
        self.spotify_access_token_expires_at = 0
        self.spotify_token_refresh_lock = asyncio.Lock()
        self.spotify_favorite_lookup = None
        self._refresh_token = None

    def available(self) -> bool:
        try:
            data = self.hass.data.get(DOMAIN, {})
            return (
                data.get(self.entry.entry_id) is self
                and getattr(self.entry.state, "value", self.entry.state) == "loaded"
                and _binding(self.hass, self.entry) == self.durable_binding
            )
        except (ProfileStorageValidationError, AttributeError, KeyError, TypeError):
            return False

    @property
    def config(self):
        if not self.available():
            raise ProfileStorageValidationError("recovered_provider_binding_unavailable")
        return {k: v for k, v in self.entry.data.items() if k not in {ROLE, RECEIPT}}

    @property
    def latest_spotify_refresh_token(self):
        return self._refresh_token if self.available() else None

    def update_spotify_refresh_token(self, refresh_token):
        if not self.available() or not refresh_token or refresh_token == self._refresh_token:
            return False
        self._refresh_token = refresh_token
        return True

    def get_current_spotify_credentials(self):
        conf = self.config
        client, token = conf[CONF_SPOTIFY_CLIENT_ID], self._refresh_token or conf[CONF_SPOTIFY_REFRESH_TOKEN]
        scopes = str(conf.get(CONF_SPOTIFY_SCOPES, "")).split()
        market = conf.get(CONF_SPOTIFY_MARKET, DEFAULT_SPOTIFY_MARKET)
        return {"client_id": client, "refresh_token": token, "spotify_client_id": client,
                "spotify_refresh_token": token, "spotify_market": market, "spotify_scopes": scopes,
                "market": market, "scopes": scopes}

    spotify_payload = get_current_spotify_credentials


def recovered_entry_is_available(hass: Any, entry: Any) -> bool:
    runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    return type(runtime) is RecoveredSpotifyProvider and runtime.entry is entry and runtime.available()


async def async_setup_provider(hass: Any, entry: Any) -> bool:
    """Read exact native Store persistence before exposing the provider."""
    try:
        binding = _binding(hass, entry)
        store = getattr(hass.config_entries, "_store", None)
        path = Path(store.path)

        def persisted():
            payload = json.loads(path.read_text(encoding="utf-8"))
            found = [row for row in payload["data"]["entries"] if row.get("entry_id") == entry.entry_id]
            return (
                len(found) == 1 and found[0].get("domain") == DOMAIN
                and found[0].get("unique_id") == entry.unique_id
                and found[0].get("disabled_by") is None and not found[0].get("options")
                and found[0].get("data") == dict(entry.data)
            )

        if not await hass.async_add_executor_job(persisted) or _binding(hass, entry) != binding:
            return False
    except (ProfileStorageValidationError, OSError, ValueError, TypeError, AttributeError, KeyError):
        return False
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = RecoveredSpotifyProvider(hass, entry, binding)
    return True


async def async_unload_provider(hass: Any, entry: Any) -> bool:
    data = hass.data.get(DOMAIN, {})
    item = data.get(entry.entry_id)
    if type(item) is RecoveredSpotifyProvider and item.entry is entry:
        data.pop(entry.entry_id)
    return True
