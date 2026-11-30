"""Protected local owner of signed installation evidence for host-wake handoff."""

from datetime import timedelta
import os
import time

from .direct_rich_runtime import KEY, DirectRichService
from .direct_rich_wire import HASH, RichError, digest, require
from .host_wake_proxy_attempt import ROLE_OWNER_BINDINGS, SignedHostSelection, role_owner_bindings
from .host_wake_proxy_wire import validate_host_target
from .native_widget_runtime import _read_config

_CONFIG_ENV = "DJCONNECT_HOST_WAKE_SIGNED_INSTALLATIONS_FILE"
_PURPOSE = "host-wake-signed-installations-v1"
_SELECTION_FIELDS = {
    "host_bundle_id", "installation_id", "platform", "apns_environment",
    "artifact_sha256", "signed_environment_receipt_sha256",
}
_HASH_FIELDS = (
    *ROLE_OWNER_BINDINGS, "artifact_sha256", "signed_environment_receipt_sha256",
)


def _load(path):
    config = _read_config(path)
    require(type(config) is dict and config.keys() == {"purpose", "revision", "expires_at_ms", "installations"}
        and config["purpose"] == _PURPOSE)
    revision, expires = config["revision"], config["expires_at_ms"]
    require(type(revision) is int and 0 < revision < 2**53
        and type(expires) is int and 0 < expires < 2**53
        and type(config["installations"]) is list and len(config["installations"]) <= 64)
    rows = {}
    for row in config["installations"]:
        require(type(row) is dict and row.keys() == set(ROLE_OWNER_BINDINGS) | _SELECTION_FIELDS)
        require(all(type(row[key]) is str and HASH.fullmatch(row[key]) for key in _HASH_FIELDS))
        validate_host_target(
            {key: row[key] for key in ("host_bundle_id", "installation_id")},
            row["platform"], row["apns_environment"],
        )
        owner = tuple(row[key] for key in ROLE_OWNER_BINDINGS)
        require(owner not in rows)
        rows[owner] = SignedHostSelection(**{key: row[key] for key in _SELECTION_FIELDS})
    return revision, expires, digest(config), rows


class _Selection:
    def __init__(self, rows, expires):
        self.rows, self.expires = rows, expires
        self.deadline = time.monotonic() + max(0, expires - _utc_ms()) / 1000
        self.expired = False

    def __call__(self, attempt):
        attempt.check()
        if self.expired or _utc_ms() >= self.expires or time.monotonic() >= self.deadline:
            self.expired = True
            return None
        require(attempt.parent.original.surface == "live_activity", "rich_not_allowed", 403)
        bindings = role_owner_bindings(attempt.pair, attempt.parent.original, attempt.context)
        return self.rows.get(tuple(bindings[key] for key in ROLE_OWNER_BINDINGS))


def _utc_ms():
    return time.time_ns() // 1_000_000


class SignedHostOwner:
    def __init__(self, service, path):
        self.service, self.path = service, path
        self.closed = self.refreshing = False
        self.revision = 0
        self.fingerprint = None
        self.unsubscribe = None

    async def refresh(self, _now=None):
        if self.closed or self.refreshing:
            return
        self.refreshing = True
        try:
            try:
                revision, expires, fingerprint, rows = await self.service.hass.async_add_executor_job(_load, self.path)
            except (OSError, RecursionError, ValueError, RichError):
                if not self.closed:
                    self.service.host_wake_signed_host_selector = None
                return
            if self.closed or self.service.hass.is_stopping:
                return
            if revision == self.revision and fingerprint == self.fingerprint:
                return  # Do not reopen invalidated custody or extend its original clock.
            if revision <= self.revision:
                self.service.host_wake_signed_host_selector = None
                return
            self.revision, self.fingerprint = revision, fingerprint
            self.service.host_wake_signed_host_selector = (
                _Selection(rows, expires) if rows and expires > _utc_ms() else None
            )
        finally:
            self.refreshing = False

    def close(self):
        self.closed = True
        self.service.host_wake_signed_host_selector = None
        if self.unsubscribe is not None:
            self.unsubscribe()
            self.unsubscribe = None


async def async_setup_signed_host_owner(hass):
    path = os.environ.get(_CONFIG_ENV)
    if not path:
        return
    service = hass.data.get("djconnect", {}).get(KEY)
    if type(service) is not DirectRichService or service.host_wake_signed_host_owner is not None:
        return
    from homeassistant.helpers.event import async_track_time_interval

    owner = SignedHostOwner(service, path)
    service.host_wake_signed_host_owner = owner
    owner.unsubscribe = async_track_time_interval(hass, owner.refresh, timedelta(seconds=30),
        cancel_on_shutdown=True)
    await owner.refresh()
