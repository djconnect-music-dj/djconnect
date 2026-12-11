"""Native HA writer for an owner-confirmed, recovered Spotify-only entry.

No archive credentials or client identity are accepted. The installation must
come from the authenticated live instance authority, not from the caller.
"""
from __future__ import annotations

import asyncio
from hashlib import sha256
import re
import secrets
from types import MappingProxyType

from .const import DOMAIN, MUSIC_BACKEND_SPOTIFY_DIRECT
from .owner_spotify_recovery import Binding, RecoveryDenied, _external_redirect, _owner
from .recovered_spotify_provider import NATIVE_INSTANCE_FIELD, ROLE, RECEIPT, async_setup_provider, marked


class NativeRecoveredSpotifyWriter:
    def __init__(self, hass, lookup, *, origin, create_native=None, flush=None, current_instance=None):
        self.hass = hass
        self.lookup = lookup
        self.origin = _external_redirect(origin).split("/api/", 1)[0]
        self.lock = asyncio.Lock()
        self.create_native = create_native or self._create_native
        if flush is None:
            from .retired_provider import _save_verified

            flush = _save_verified
        self.flush = flush
        if current_instance is None:
            from .recovered_spotify_bootstrap import read_existing_instance_id

            current_instance = read_existing_instance_id
        self.current_instance = current_instance

    async def _require_live_instance(self, binding):
        if await self.current_instance(self.hass) != binding.installation:
            raise RecoveryDenied("live_ha_installation_changed")

    @staticmethod
    def _create_native(entry_data, unique_id):
        from homeassistant.config_entries import ConfigEntry, SOURCE_USER

        return ConfigEntry(data=entry_data, discovery_keys=MappingProxyType({}),
            domain=DOMAIN, minor_version=1, options={}, source=SOURCE_USER, subentries_data=(),
            title="DJConnect Spotify connection (recovered)", unique_id=unique_id, version=1)

    @staticmethod
    def _pending(binding):
        return {ROLE: "pending", "profile_id": binding.profile, "music_account_id": binding.account,
                "music_backend": MUSIC_BACKEND_SPOTIFY_DIRECT, "music_backend_id": MUSIC_BACKEND_SPOTIFY_DIRECT}

    def _assert_current(self, binding, *, ignore_pending=None):
        value = self.lookup(binding.profile, ignore_pending=ignore_pending)
        if value != binding or value.matching_owners or value.profile_account_links != 1:
            raise RecoveryDenied("binding_changed_or_conflicting_owner")

    async def confirm_and_write(self, controller, connection, receipt, account, approve):
        """Only the session-bound HA owner controller may supply the fresh grant."""
        _owner(connection)
        async with self.lock:
            binding, grant = await controller.take_confirmed(connection, receipt,
                confirmed_spotify_account=account, approve=approve)
            _owner(connection)
            if (type(binding) is not Binding or grant.spotify_account != account
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", account)
                    or not grant.refresh_token or not binding.scopes.issubset(grant.scopes)):
                raise RecoveryDenied("exact_fresh_account_confirmation_required")
            await self._require_live_instance(binding)
            self._assert_current(binding)
            unique = "djconnect-recovered-spotify-" + sha256(
                f"{binding.installation}\0{binding.profile}\0{binding.account}".encode()
            ).hexdigest()
            entries = self.hass.config_entries
            if entries.async_entry_for_domain_unique_id(DOMAIN, unique) is not None:
                raise RecoveryDenied("existing_recovery_entry")
            candidate = self.create_native(self._pending(binding), unique)
            try:
                await entries.async_add(candidate)
                _owner(connection)
                await self._require_live_instance(binding)
                self._assert_current(binding, ignore_pending=candidate)
                if (entries.async_get_entry(candidate.entry_id) is not candidate or not marked(candidate)
                    or candidate.disabled_by is not None
                    or getattr(candidate.state, "value", candidate.state) != "loaded"
                    or dict(candidate.data) != self._pending(binding) or candidate.options):
                    raise RecoveryDenied("native_inert_stage_not_verified")
                receipt_data = {"version": 1, "entry_id": candidate.entry_id,
                    "install_id": binding.installation, "profile_id": binding.profile,
                    "account_id": binding.account, "client_id": binding.client_id,
                    "spotify_account_id": grant.spotify_account, "confirmation_id": secrets.token_hex(16)}
                updates = {**self._pending(binding), ROLE:"published", RECEIPT:receipt_data,
                    NATIVE_INSTANCE_FIELD:binding.installation, "ha_external_url":self.origin,
                    "spotify_client_id":binding.client_id, "spotify_refresh_token":grant.refresh_token,
                    "spotify_scopes":" ".join(sorted(grant.scopes))}
                if not entries.async_update_entry(candidate, data=updates):
                    raise RecoveryDenied("native_recovery_update_failed")
                await self.flush(self.hass)
                _owner(connection)
                await self._require_live_instance(binding)
                self._assert_current(binding, ignore_pending=candidate)
                if not await async_setup_provider(self.hass, candidate):
                    raise RecoveryDenied("durable_recovery_readback_failed")
                return {"status":"provider_owner_recovered","profile":binding.profile}
            except BaseException:
                await self._quarantine_candidate(entries, candidate, binding)
                raise

    async def _quarantine_candidate(self, entries, candidate, binding):
        from .recovered_spotify_provider import async_unload_provider

        if entries.async_get_entry(candidate.entry_id) is not candidate:
            return  # Never touch another owner's concurrently replaced entry.
        await async_unload_provider(self.hass,candidate)
        pending = self._pending(binding)
        if dict(candidate.data) != pending:
            if not entries.async_update_entry(candidate,data=pending):
                raise RecoveryDenied("native_recovery_quarantine_unverified")
        await self.flush(self.hass)
        if (entries.async_get_entry(candidate.entry_id) is not candidate
                or not marked(candidate) or dict(candidate.data) != pending or candidate.options):
            raise RecoveryDenied("exact_inert_cleanup_target_unverified")
        await entries.async_remove(candidate.entry_id)
        await self.flush(self.hass)
