"""Load the protected Core app-Moments producer assignment during HA startup."""

from __future__ import annotations

import base64
import os
import re
from urllib.parse import urlsplit

from .const import DOMAIN
from .moment_app_proof_http import AppMomentProducerAuthority, AppMomentProducerEnrollment
from .native_widget_runtime import _read_config

_CONFIG_ENV = "DJCONNECT_APP_MOMENT_PRODUCERS_FILE"
_PURPOSE = "app-moment-core-producers-v1"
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
                or type(item["expires_at_ms"]) is not int or not 0 < item["expires_at_ms"] < 2**53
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
    return AppMomentProducerAuthority(enrollment(item) for item in config["producers"])


async def select_app_moment_producer_authority(hass):
    path = os.environ.get(_CONFIG_ENV)
    if not path:
        return
    domain = hass.data.setdefault(DOMAIN, {})
    try:
        from cryptography.exceptions import UnsupportedAlgorithm
    except ImportError:
        return
    try:
        authority = await hass.async_add_executor_job(_load_assignment, hass, path)
    except (OSError, ValueError, TypeError, RecursionError, UnsupportedAlgorithm):
        return
    domain.setdefault("app_moment_producer_authority", authority)
