"""Core owner of bounded live Moment submissions and their original proof."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
import time
from urllib.parse import urlsplit

from aiohttp import ClientError, ClientTimeout
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import CONF_API_BASE_URL, CONF_DJCONNECT_INSTALL_TOKEN, CONF_HA_INSTALL_ID, DEFAULT_API_BASE_URL, DOMAIN
from .domain.storage import STORE_KEY
from .push import app_moment_recipient_binding
from .request_auth import runtime_matches_device

_MAX_ACTIVE = 32


def _event_hash(event):
    return hashlib.sha256(json.dumps(event, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _enrollment(authority, runtime, transport):
    origin, installation, bearer = transport
    return authority.current_enrollment(
        runtime.entry.entry_id, installation, origin, hashlib.sha256(bearer.encode()).hexdigest(),
    )


def _transport(runtime):
    entry = runtime.entry
    conf = {**entry.data, **entry.options}
    bearer = conf.get(CONF_DJCONNECT_INSTALL_TOKEN)
    install = conf.get(CONF_HA_INSTALL_ID)
    origin = conf.get(CONF_API_BASE_URL, DEFAULT_API_BASE_URL)
    if (not isinstance(bearer, str) or not re.fullmatch(r"djci_[A-Za-z0-9_-]{43}", bearer)
            or not isinstance(install, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", install)
            or not isinstance(origin, str) or not origin.isascii() or re.search(r"\s", origin)):
        return None
    try:
        url = urlsplit(origin)
    except ValueError:
        return None
    if (url.scheme != "https" or not url.hostname or url.username is not None or url.password is not None
            or url.path not in ("", "/") or url.query or url.fragment):
        return None
    return origin.rstrip("/"), install, bearer


@dataclass(frozen=True, repr=False)
class _Pending:
    publication: object
    event: dict
    enrollment: object
    runtime: object
    device: str
    platform: str
    transport: tuple[str, str, str]
    verify_original: object


class AppMomentRelay:
    """Only an independently enrolled producer can open a Core submission."""

    def __init__(self, hass):
        self.hass = hass
        self.pending = {}

    def publish(self, publication, verify_original):
        domain = self.hass.data.get(DOMAIN, {})
        authority = domain.get("app_moment_producer_authority")
        storage = domain.get(STORE_KEY)
        if authority is None or storage is None:
            return
        for device in storage.household.devices.values():
            if len(self.pending) >= _MAX_ACTIVE:
                return
            if device.linked_profile_id != publication.owner_profile_id or device.client_type not in ("ios", "macos"):
                continue
            runtimes = [runtime for entry_id, runtime in domain.items()
                        if getattr(getattr(runtime, "entry", None), "entry_id", None) == entry_id
                        and runtime_matches_device(runtime, device.device_id)]
            if len(runtimes) == 1:
                self._enqueue(publication, verify_original, authority, runtimes[0], device)

    def _enqueue(self, publication, verify_original, authority, runtime, device):
        binding = app_moment_recipient_binding(self.hass, runtime, device.device_id, device.client_type,
                                              owner_profile_id=publication.owner_profile_id)
        transport = _transport(runtime)
        if binding is None or transport is None:
            return
        enrollment = _enrollment(authority, runtime, transport)
        if enrollment is None:
            return
        event = publication.envelope(ha_install_id=transport[1], ha_user_hash=binding, device_id=device.device_id)
        digest = _event_hash(event)
        if digest in self.pending:
            return
        pending = _Pending(publication, event, enrollment, runtime, device.device_id,
                           device.client_type, transport, verify_original)
        self.pending[digest] = pending
        self.hass.async_create_task(self._send(digest, pending, authority))

    def _recipient_is_current(self, digest, pending, authority):
        domain = self.hass.data.get(DOMAIN, {})
        return (self.pending.get(digest) is pending
                and domain.get("app_moment_relay") is self
                and domain.get("app_moment_producer_authority") is authority
                and _transport(pending.runtime) == pending.transport
                and _enrollment(authority, pending.runtime, pending.transport) is pending.enrollment
                and app_moment_recipient_binding(
                    self.hass, pending.runtime, pending.device, pending.platform,
                    owner_profile_id=pending.publication.owner_profile_id,
                ) == pending.event["ha_user_hash"])

    async def _send(self, digest, pending, authority):
        try:
            if not self._recipient_is_current(digest, pending, authority) or not await pending.verify_original():
                return
            if not self._recipient_is_current(digest, pending, authority):
                return
            origin, _install, bearer = pending.transport
            remaining = pending.publication.expires_at_ms - time.time_ns() // 1_000_000
            if remaining <= 0:
                return
            async with async_get_clientsession(self.hass).post(
                origin + "/v1/push/moments/" + pending.platform, json=pending.event,
                headers={"Authorization": "Bearer " + bearer}, allow_redirects=False,
                timeout=ClientTimeout(total=min(remaining / 1000, 25)),
            ):
                pass
        except (ClientError, OSError, TimeoutError):
            return
        finally:
            self.pending.pop(digest, None)

    async def sign_original(self, authority, enrollment, event, challenge, action, deadline_ms):
        """Called by the enrolled authority on the original Core process."""
        digest = _event_hash(event)
        pending = self.pending.get(digest)
        if (pending is None or enrollment is not pending.enrollment
                or pending.event != event or not self._recipient_is_current(digest, pending, authority)):
            raise PermissionError("Moment publication unavailable")

        async def verify():
            return (self._recipient_is_current(digest, pending, authority)
                    and await pending.verify_original()
                    and self._recipient_is_current(digest, pending, authority))

        return await pending.publication.sign_core_challenge(
            audience=enrollment.audience, challenge=challenge, action=action, deadline_ms=deadline_ms,
            ha_install_id=event["ha_install_id"], ha_user_hash=event["ha_user_hash"], device_id=event["device_id"],
            verify_current=verify, sign=enrollment.sign,
        )
