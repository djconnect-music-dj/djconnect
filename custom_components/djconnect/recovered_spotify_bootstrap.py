"""Opt-in existing-profile recovery using native HA identity, not archive secrets."""
from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import re

from .const import DOMAIN, MUSIC_BACKEND_SPOTIFY_DIRECT, SPOTIFY_SCOPES
from .domain.storage import ProfilePlatformStorage, STORE_KEY
from .owner_spotify_recovery import (
    Binding, OwnerSpotifyRecovery, RecoveryDenied, SpotifyFreshAccount,
    register_owner_preparation_websocket, _owner,
)
from .recovered_spotify_provider import NATIVE_INSTANCE_KEY, marked

REQUESTED = "owner_spotify_recovery_bootstrap_requested"
DEFERRED = "owner_spotify_recovery_regular_bootstrap_deferred"
CONTROLLER = "owner_spotify_recovery_controller"


def recovery_only(hass):
    entries = getattr(getattr(hass, "config_entries", None), "async_entries", lambda _: [])(DOMAIN)
    return (
        bool(getattr(hass, "data", {}).get(DOMAIN, {}).get(REQUESTED) or any(marked(e) for e in entries))
        and not any(not marked(e) for e in entries)
    )


async def read_existing_instance_id(hass):
    """Read the existing native HA installation ID, independent of Spotify.

    HA's normal helper generates a new ID if unavailable; the recovery path
    intentionally only reads and validates the already existing Store file.
    """
    path = Path(hass.config.path(".storage", "core.uuid"))

    def read():
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 4096:
            raise RecoveryDenied("existing_ha_instance_identity_required")
        value = json.loads(path.read_text(encoding="utf-8"))
        native = value.get("data", {}).get("uuid", "")
        if value.get("key") != "core.uuid" or value.get("version") != 1 or not re.fullmatch(r"[a-f0-9]{32}", native):
            raise RecoveryDenied("existing_ha_instance_identity_required")
        return sha256(("DJConnect owner-recovery HA instance\0"+native).encode()).hexdigest()

    return await hass.async_add_executor_job(read)


def build_lookup(hass):
    def lookup(profile_id, *, ignore_pending=None):
        domain = hass.data.get(DOMAIN, {})
        manager = domain.get(STORE_KEY)
        instance = domain.get(NATIVE_INSTANCE_KEY)
        if not isinstance(manager, ProfilePlatformStorage) or not instance:
            return None
        home = manager.household
        profile = home.profiles.get(profile_id)
        if (profile is None or str(profile.state) != "active" or profile.display_name != "DEFAULT"
                or sum(p.display_name == "DEFAULT" and str(p.state) == "active" for p in home.profiles.values()) != 1
                or profile.preferences.default_backend_id != MUSIC_BACKEND_SPOTIFY_DIRECT):
            return None
        music = home.music_accounts.get(profile.preferences.default_music_account_id)
        if (music is None or str(music.state) != "active" or music.backend_id != MUSIC_BACKEND_SPOTIFY_DIRECT
                or profile_id not in music.linked_profile_ids):
            return None
        owners = 0
        for entry in hass.config_entries.async_entries(DOMAIN):
            if entry is ignore_pending:
                continue
            data = {**entry.data, **entry.options}
            device = home.devices.get(data.get("device_id"))
            selected = device.linked_profile_id if device is not None else data.get("profile_id")
            aliases = data.get("profile_backend_entry_id")
            if selected == profile_id and not aliases and (marked(entry) or data.get("music_backend") == MUSIC_BACKEND_SPOTIFY_DIRECT):
                owners += 1
        active_links = sum(row.backend_id == MUSIC_BACKEND_SPOTIFY_DIRECT and str(row.state) == "active"
                           and profile_id in row.linked_profile_ids for row in home.music_accounts.values())
        revision = sha256(repr((profile, music, instance)).encode()).hexdigest()
        return Binding(instance,profile_id,music.account_id,music.provider_account_id,revision,
            frozenset(SPOTIFY_SCOPES),MUSIC_BACKEND_SPOTIFY_DIRECT, music.metadata.get("spotify_account_id",""),
            matching_owners=owners,profile_account_links=active_links)

    return lookup


async def async_bootstrap_recovery_state(hass):
    """Cold native setup path; no normal persistence, runtime, push or producers."""
    domain = hass.data.setdefault(DOMAIN,{})
    from .profile_observation import publish_manager

    manager = domain.get(STORE_KEY)
    if manager is None:
        manager = ProfilePlatformStorage(hass)
        await manager.async_load_existing_recovery_read_only()
        publish_manager(hass, domain, manager)
    elif isinstance(manager, ProfilePlatformStorage):
        await manager.async_load_existing_recovery_read_only()
    else:
        raise RecoveryDenied("existing_profile_store_unavailable")
    domain[NATIVE_INSTANCE_KEY] = await read_existing_instance_id(hass)


async def async_register_recovery_transport(hass):
    """Register native scoped WS commands only after explicit setup bootstrap.

    A separate UI can present these native command results. This function does
    not authorize or start an OAuth attempt, and needs no browser secrets.
    """
    domain = hass.data.setdefault(DOMAIN,{})
    if CONTROLLER in domain:
        return
    from homeassistant.helpers.aiohttp_client import async_get_clientsession
    from homeassistant.components import websocket_api
    import voluptuous as vol
    from .recovered_spotify_writer import NativeRecoveredSpotifyWriter
    from .http import register_spotify_callback_view

    origin = getattr(hass.config,"external_url",None)
    if not origin or not domain.get(NATIVE_INSTANCE_KEY):
        raise RecoveryDenied("configured_https_origin_required")
    lookup = build_lookup(hass)
    controller = OwnerSpotifyRecovery(lookup,SpotifyFreshAccount(async_get_clientsession(hass)),external_origin=origin)
    writer = NativeRecoveredSpotifyWriter(hass,lookup,origin=origin)
    register_spotify_callback_view(hass)
    register_owner_preparation_websocket(hass,controller)

    @websocket_api.websocket_command({vol.Required("type"):"djconnect/owner_spotify_recovery/candidate"})
    @websocket_api.async_response
    async def candidate(_hass,connection,msg):
        try:
            _owner(connection)
            manager = hass.data[DOMAIN][STORE_KEY]
            eligible = [p for p in manager.household.profiles.values()
                        if p.display_name == "DEFAULT" and str(p.state) == "active"]
            if len(eligible) != 1 or lookup(eligible[0].profile_id) is None:
                raise RecoveryDenied("existing_default_unavailable")
        except RecoveryDenied as exc:
            connection.send_error(msg["id"],"repair_denied",str(exc))
        else:
            connection.send_result(msg["id"],{"profile":eligible[0].profile_id})

    @websocket_api.websocket_command({
        vol.Required("type"):"djconnect/owner_spotify_recovery/confirm",
        vol.Required("receipt"):vol.Match(r"^[A-Za-z0-9_-]{43}$"),
        vol.Required("account"):vol.Match(r"^[A-Za-z0-9_-]{1,128}$"),
        vol.Required("approve"):bool,
    })
    @websocket_api.async_response
    async def confirm(_hass,connection,msg):
        try:
            result=await writer.confirm_and_write(controller,connection,msg["receipt"],msg["account"],msg["approve"])
        except RecoveryDenied as exc:
            connection.send_error(msg["id"],"repair_denied",str(exc))
        except Exception:
            connection.send_error(msg["id"],"repair_unavailable","Recovery could not be verified.")
        else:
            connection.send_result(msg["id"],result)

    websocket_api.async_register_command(hass,candidate)
    websocket_api.async_register_command(hass,confirm)
    domain[CONTROLLER]=controller


async def async_register_recovery_panel(hass):
    """Same-origin HA admin panel (Spotify identity stays inside the native UI)."""
    from homeassistant.components.http.server import StaticPathConfig
    from homeassistant.components.panel_custom import async_register_panel

    data=hass.data.setdefault(DOMAIN,{})
    if data.get("owner_spotify_recovery_panel_registered"):
        return
    url="/djconnect/owner_spotify_recovery_panel.js"
    asset=Path(__file__).with_name("owner_spotify_recovery_panel.js")
    if not data.get("owner_spotify_recovery_asset_registered"):
        await hass.http.async_register_static_paths([StaticPathConfig(url,str(asset),False)])
        data["owner_spotify_recovery_asset_registered"]=True
    await async_register_panel(hass,frontend_url_path="djconnect-owner-spotify-recovery",
        webcomponent_name="djconnect-owner-spotify-recovery",module_url=url,require_admin=True,
        sidebar_title="DJConnect Spotify recovery",sidebar_icon="mdi:music",
        embed_iframe=False,trust_external=False)
    data["owner_spotify_recovery_panel_registered"]=True
