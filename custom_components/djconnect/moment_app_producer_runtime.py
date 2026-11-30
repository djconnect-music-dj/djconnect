"""Load and rotate the protected Core app-Moments producer assignment."""

from __future__ import annotations

import base64
from datetime import timedelta
import hashlib
import json
import os
import re
from urllib.parse import urlsplit

from .const import DOMAIN
from .moment_app_proof_http import AppMomentProducerAuthority, AppMomentProducerEnrollment
from .native_widget_runtime import _read_config

_CONFIG_ENV = "DJCONNECT_APP_MOMENT_PRODUCERS_FILE"
_PURPOSE = "app-moment-core-producers-v1"
_AUTHORITY_KEY = "app_moment_producer_authority"
_RELOAD_KEY = "app_moment_producer_reload"
_RELOAD_INTERVAL = timedelta(seconds=30)
_MAX_GENERATION_HISTORY = 4096
_FIELDS = {"entry_id", "installation", "api_origin", "audience", "generation", "expires_at_ms",
           "credential_fingerprint", "callback_public_spki_b64", "core_signing_key_der_b64"}


def _load_assignment(hass, path):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, utils

    def enrollment(item):
        if (type(item) is not dict or set(item) != _FIELDS
                or any(not isinstance(item[field], str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", item[field])
                       for field in ("entry_id", "installation"))
                or not isinstance(item["audience"], str) or not re.fullmatch(r"[!-~]{1,160}", item["audience"])
                or not isinstance(item["api_origin"], str) or not re.fullmatch(r"https://[A-Za-z0-9.:-]+", item["api_origin"])):
            raise ValueError("Invalid Moment producer assignment")
        origin = urlsplit(item["api_origin"])
        if not origin.hostname or origin.username is not None or origin.password is not None:
            raise ValueError("Invalid Moment producer origin")
        private = serialization.load_der_private_key(base64.b64decode(item["core_signing_key_der_b64"], validate=True), None)
        if not isinstance(private, ec.EllipticCurvePrivateKey) or not isinstance(private.curve, ec.SECP256R1):
            raise ValueError("Invalid Moment signing key")

        def sign_raw(transcript):
            r, s = utils.decode_dss_signature(private.sign(transcript, ec.ECDSA(hashes.SHA256())))
            return r.to_bytes(32, "big") + s.to_bytes(32, "big")

        async def sign(transcript):
            return await hass.async_add_executor_job(sign_raw, transcript)

        return AppMomentProducerEnrollment(
            item["entry_id"], item["installation"], item["api_origin"], item["audience"], item["generation"],
            item["expires_at_ms"], item["credential_fingerprint"],
            base64.b64decode(item["callback_public_spki_b64"], validate=True), sign,
        )

    config = _read_config(path)
    if (type(config) is not dict or set(config) != {"purpose", "producers"} or config["purpose"] != _PURPOSE
            or type(config["producers"]) is not list or not config["producers"]):
        raise ValueError("Invalid Moment producer assignment")
    rows = {}
    installations = set()
    for item in config["producers"]:
        current = enrollment(item)
        identity = current.entry_id, current.installation
        install_generation = current.installation, current.generation
        if identity in rows or install_generation in installations:
            raise ValueError("Ambiguous Moment producer enrollment")
        installations.add(install_generation)
        digest = hashlib.sha256(json.dumps(item, sort_keys=True, separators=(",", ":")).encode()).digest()
        rows[identity] = digest, current
    return rows


class _ProducerReload:
    def __init__(self, hass, domain, path):
        self.hass = hass
        self.domain = domain
        self.path = path
        self.active = {}
        self.generations = {}
        self.refreshing = False

    async def refresh(self, _now=None):
        if self.refreshing or self.hass.is_stopping:
            return
        self.refreshing = True
        try:
            from cryptography.exceptions import UnsupportedAlgorithm

            try:
                loaded = await self.hass.async_add_executor_job(_load_assignment, self.hass, self.path)
                if self.hass.is_stopping:
                    return
                self._replace(loaded)
            except (OSError, ValueError, TypeError, RecursionError, UnsupportedAlgorithm):
                self._close()
        except ImportError:
            self._close()
        finally:
            self.refreshing = False

    def _replace(self, loaded):
        if len(self.generations.keys() | loaded.keys()) > _MAX_GENERATION_HISTORY:
            raise ValueError("Moment producer rotation history is full")
        selected = {}
        for identity, (digest, enrollment) in loaded.items():
            previous = self.active.get(identity)
            latest_generation = self.generations.get(identity, 0)
            if previous is not None and previous[0] == digest:
                # An unchanged row must keep its original monotonic deadline.
                if previous[1].is_current():
                    selected[identity] = previous
            elif enrollment.generation > latest_generation and enrollment.is_current():
                selected[identity] = digest, enrollment
        authority = AppMomentProducerAuthority(item for _, item in selected.values())
        # Record even expired rows so updating their deadline cannot revive a generation.
        self.generations.update(
            (identity, max(self.generations.get(identity, 0), item.generation))
            for identity, (_, item) in loaded.items()
        )
        if selected == self.active:
            return
        if not selected:
            self._close()
            return
        self.active = selected
        # Pending proofs recheck this exact authority before and after signing.
        self.domain[_AUTHORITY_KEY] = authority

    def _close(self):
        self.active = {}
        self.domain.pop(_AUTHORITY_KEY, None)


async def select_app_moment_producer_authority(hass):
    path = os.environ.get(_CONFIG_ENV)
    if not path:
        return
    domain = hass.data.setdefault(DOMAIN, {})
    loader = domain.get(_RELOAD_KEY)
    if loader is None:
        from homeassistant.helpers.event import async_track_time_interval

        loader = _ProducerReload(hass, domain, path)
        domain[_RELOAD_KEY] = loader
        # Home Assistant owns the interval for this integration instance.
        async_track_time_interval(hass, loader.refresh, _RELOAD_INTERVAL, cancel_on_shutdown=True)
    await loader.refresh()
