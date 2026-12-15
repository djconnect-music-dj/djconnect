"""Connect an existing manual Profile through one explicitly authorized Spotify owner."""

from dataclasses import dataclass, replace
from typing import Any

from .client_retirement import is_retired_entry
from .const import (
    CONF_DEVICE_ID,
    CONF_HA_EXTERNAL_URL,
    CONF_MUSIC_BACKEND,
    CONF_MUSIC_BACKEND_REVISION,
    CONF_SPOTIFY_CLIENT_ID,
    CONF_SPOTIFY_REFRESH_TOKEN,
    DOMAIN,
    MUSIC_BACKEND_LATER_MANUAL,
    MUSIC_BACKEND_SPOTIFY_DIRECT,
)
from .domain.backend import BackendProvider, MusicBackendCapabilities, MusicBackendRegistration
from .domain.music_account import MusicAccount, MusicAccountKind
from .domain.profile import Profile, ProfileType
from .domain.storage import ProfilePlatformStorage, ProfileStorageValidationError, STORE_KEY
from .profile_backend import PROFILE_BACKEND_ENTRY_ID, _profile_for_entry


@dataclass(frozen=True)
class FirstSpotifyConnection:
    """Keep the original Profile, device bindings and entry versions through OAuth."""

    profile: Profile
    devices: tuple[tuple[str, str], ...]
    entries: tuple[tuple[str, int, str, str, int, Any], ...]


def first_connection(hass, owner) -> FirstSpotifyConnection | None:
    """Admit only a current paired entry on a Profile with no provider connection."""
    manager = hass.data.get(DOMAIN, {}).get(STORE_KEY)
    if not isinstance(manager, ProfilePlatformStorage):
        return None
    entries = hass.config_entries
    if (entries.async_get_entry(owner.entry_id) is not owner or owner.disabled_by is not None
            or is_retired_entry(owner)):
        return None
    household = manager.household
    entry_data = owner.data
    device = household.devices.get(entry_data.get(CONF_DEVICE_ID))
    if device is None or device.client_type != entry_data.get("client_type"):
        return None
    profile = household.profiles.get(device.linked_profile_id)
    if (profile is None or str(profile.state) != "active"
            or profile.preferences.default_backend_id != MUSIC_BACKEND_LATER_MANUAL
            or profile.preferences.default_music_account_id
            or any(profile.profile_id in account.linked_profile_ids
                   for account in household.music_accounts.values())):
        return None
    devices = tuple(sorted(
        (key, item.binding_generation)
        for key, item in household.devices.items()
        if item.linked_profile_id == profile.profile_id
    ))
    members = []
    for entry in entries.async_entries(DOMAIN):
        if _profile_for_entry(household, entry) != profile.profile_id:
            continue
        data, options = entry.data, entry.options
        config = {**data, **options}
        if (is_retired_entry(entry) or config.get(CONF_MUSIC_BACKEND) != MUSIC_BACKEND_LATER_MANUAL
                or any(container.get(key) for container in (data, options) for key in (
                    PROFILE_BACKEND_ENTRY_ID, "music_account_id",
                    CONF_SPOTIFY_CLIENT_ID, CONF_SPOTIFY_REFRESH_TOKEN,
                ))):
            return None
        members.append((
            entry.entry_id, id(entry), str(config.get(CONF_DEVICE_ID) or ""),
            str(config.get("client_type") or ""), config.get(CONF_MUSIC_BACKEND_REVISION) or 0,
            entry.disabled_by,
        ))
    if not any(member[0] == owner.entry_id for member in members):
        return None
    return FirstSpotifyConnection(profile, devices, tuple(sorted(members)))


async def async_commit_first_connection(hass, owner, expected, credentials, external_url) -> None:
    """Persist the authorized backend and bind existing peers to its single owner."""
    def validate() -> None:
        if first_connection(hass, owner) != expected:
            raise ProfileStorageValidationError("profile_connection_unavailable")

    validate()
    manager = hass.data[DOMAIN][STORE_KEY]
    before = manager.household
    profile = expected.profile
    backend_id = MUSIC_BACKEND_SPOTIFY_DIRECT
    account_id = f"account-{backend_id}-{profile.profile_id}"
    backend = before.music_backends.get(backend_id) or MusicBackendRegistration(
        backend_id=backend_id,
        provider=BackendProvider.SPOTIFY_DIRECT,
        display_name="Spotify Direct",
        capabilities=MusicBackendCapabilities(search=True, playlists=True, outputs=True, volume=True),
    )
    if (str(backend.state) != "active" or backend.provider != BackendProvider.SPOTIFY_DIRECT
            or account_id in before.music_accounts):
        raise ProfileStorageValidationError("profile_connection_unavailable")
    account = MusicAccount(
        account_id=account_id,
        backend_id=backend_id,
        kind=MusicAccountKind.HOUSEHOLD if profile.profile_type == ProfileType.HOUSEHOLD else MusicAccountKind.PERSONAL,
        display_name="Spotify Direct",
        linked_profile_ids=frozenset({profile.profile_id}),
        provider_account_id=credentials[CONF_SPOTIFY_CLIENT_ID],
    )
    updated = replace(
        before,
        music_backends={**before.music_backends, backend_id: backend},
        music_accounts={**before.music_accounts, account_id: account},
        profiles={**before.profiles, profile.profile_id: replace(profile, preferences=replace(
            profile.preferences, default_backend_id=backend_id, default_music_account_id=account_id,
        ))},
    )
    from .config_flow import _next_backend_revision

    await manager.async_commit_onboarding(before, updated, validate=validate)
    for entry_id, *_ in expected.entries:
        entry = hass.config_entries.async_get_entry(entry_id)
        data, options = dict(entry.data), dict(entry.options)
        binding = {
            "profile_id": profile.profile_id,
            "music_backend_id": backend_id,
            "music_account_id": account_id,
            CONF_MUSIC_BACKEND: backend_id,
            CONF_MUSIC_BACKEND_REVISION: _next_backend_revision({**data, **options}),
        }
        for key in (*binding, PROFILE_BACKEND_ENTRY_ID):
            options.pop(key, None)
            data.pop(key, None)
        data.update(binding)
        if entry is owner:
            data.update(credentials)
            data[CONF_HA_EXTERNAL_URL] = external_url
            for key in (*credentials, CONF_HA_EXTERNAL_URL):
                options.pop(key, None)
        else:
            data[PROFILE_BACKEND_ENTRY_ID] = owner.entry_id
        hass.config_entries.async_update_entry(entry, data=data, options=options)
