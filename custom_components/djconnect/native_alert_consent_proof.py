"""Proof of one explicit alert choice from a currently paired mobile device.

The ordinary register and unregister routes do not select this proof. A relay
caller needs a separate operation that owns the durable per-channel receipt.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import json
import re

from .direct_rich_wire import original_uuid
from .native_paired_transport import _ID, _closed, _digest, _sign
from .surface_push_contract import SurfacePushError, require
from .surface_push_wire import canonical, safe_integer

_PATH = "/v1/push/native/installation/alerts/consent"
_AUDIENCE = "djconnect-ordinary-alert-consent"
_DOMAIN = "DJC-ORDINARY-ALERT-CONSENT-V1"
_ERROR = "ordinary_alert_consent_unavailable"
_LIFE_SECONDS = 30
_MAX_CHALLENGE_MS = 5_000
_MAX_OPERATIONS = 128
_CHANNELS = frozenset(("ask_dj", "dj_moments_v1"))
_FIELDS = frozenset(("version", "action", "enabled", "operation_id", "transport_operation_id",
                     "apns_environment", "channel", "previous"))


@dataclass(eq=False, repr=False)
class _Choice:
    scope: tuple
    deadline: float
    wall_end: int
    spending: bool = False


@dataclass(eq=False, frozen=True, repr=False)
class _AlertConsentProof:
    _original_json: str
    _revision: _Choice
    _require_current: object
    _verify: object
    _sign: object

    @property
    def original(self):
        return json.loads(self._original_json)


def _wire_choice(input):
    require(type(input) is dict, "invalid_request", 400)
    action = input.get("action")
    require(action in ("register", "withdraw"), "invalid_request", 400)
    registering = action == "register"
    fields = _FIELDS | {"apns_token", "private_reply_readback"} if registering else _FIELDS
    _closed(input, fields, "invalid_request", 400)
    operation = input["operation_id"]
    transport_operation = input["transport_operation_id"]
    channel = input["channel"]
    previous = input["previous"]
    require(input["enabled"] is registering and original_uuid(operation)
            and type(transport_operation) is str and _ID.fullmatch(transport_operation)
            and type(channel) is str and channel in _CHANNELS
            and input["apns_environment"] in ("sandbox", "production"), "invalid_request", 400)
    if previous is not None or not registering:
        _closed(previous, {"registration_id", "consent_generation"}, "invalid_request", 400)
        require(type(previous["registration_id"]) is str and _ID.fullmatch(previous["registration_id"])
                and type(previous["consent_generation"]) is str
                and re.fullmatch(r"[a-f0-9]{32}", previous["consent_generation"]), "invalid_request", 400)
    token_digest = None
    private_reply = False
    if registering:
        token = input["apns_token"]
        private_reply = input["private_reply_readback"]
        require(type(token) is str and 0 < len(token) <= 4096 and token.isascii() and token.isprintable()
                and not any(character.isspace() or character in "<>" for character in token)
                and type(private_reply) is bool and (channel == "ask_dj" or not private_reply),
                "invalid_request", 400)
        token_digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    return {"version": 1, "action": action, "operation_id": operation, "channel": channel,
            "transport_operation_id": transport_operation, "apns_environment": input["apns_environment"],
            "previous": dict(previous) if previous is not None else None, "apns_token_sha256": token_digest,
            "private_reply_readback": private_reply}


class OrdinaryAlertConsentProofs:
    """Capture a genuine request and sign precisely one relay challenge."""

    def __init__(self, neutral):
        self.neutral = neutral
        self._choices = {}
        self._latest = {}

    async def capture(self, headers, input):
        from .native_installation_runtime import _loaded
        from .push import app_moment_recipient_binding

        original = _wire_choice(input)
        del input  # The proof retains only a digest of a registration token.
        neutral = self.neutral
        epoch = neutral._epoch
        pair = neutral._pair(headers)
        require(pair.client_type == "ios" and pair.current(), _ERROR, 403)
        hass, runtime, device = pair.hass, pair.runtime, pair.device_id
        profile = app_moment_recipient_binding(hass, runtime, device, "ios")
        require(profile is not None, _ERROR, 403)
        pair_key = neutral._pair_key(pair)
        scope = (pair_key, profile, original["channel"])
        operation = original["operation_id"]
        transport_operation = original["transport_operation_id"]
        now = neutral.service.monotonic
        for key, choice in tuple(self._choices.items()):
            if now() >= choice.deadline:
                del self._choices[key]
                if self._latest.get(choice.scope) is choice:
                    del self._latest[choice.scope]
        key = (pair_key, operation)
        require(key not in self._choices, "ordinary_alert_consent_already_captured", 409)
        require(len(self._choices) < _MAX_OPERATIONS, _ERROR, 503)
        claim = _Choice(scope, now() + _LIFE_SECONDS, neutral._wall_ms() + _LIFE_SECONDS * 1000)
        self._choices[key] = self._latest[scope] = claim

        def current():
            return (neutral._epoch is epoch and self._latest.get(scope) is claim
                    and now() < claim.deadline and neutral._wall_ms() < claim.wall_end
                    and pair.current() and not neutral._retiring_original(pair_key, transport_operation)
                    and app_moment_recipient_binding(hass, runtime, device, "ios") == profile)

        require(current(), _ERROR, 403)
        evidence, pair_expires_at_ms, verify_pair = await neutral.direct_activity_evidence(
            pair, transport_operation, original["apns_environment"],
        )
        original_credential = evidence.credentials.original
        install = original_credential[2]
        require(current() and evidence.original["owner_binding"] == _digest(
                    ["DJC-INSTALLATION-PAIRED-TRANSPORT-OWNER-V1", install, profile])
                and evidence.original["device_binding"] == _digest(
                    ["DJC-INSTALLATION-PAIRED-TRANSPORT-DEVICE-V1", install, "ios", device]), _ERROR, 403)
        # A recovered neutral receipt does not reset or extend the captured choice.
        claim.deadline = min(claim.deadline, now() + (pair_expires_at_ms - neutral._wall_ms()) / 1000)
        claim.wall_end = min(claim.wall_end, pair_expires_at_ms)
        original.update(ha_install_id=install, install_credential_id=evidence.credentials.credential_id,
                        pairing_generation=evidence.original["pairing_generation"], device_id=device,
                        client_type="ios", profile_binding=profile)

        def require_current():
            neutral.custody.selected()
            require(current() and evidence.owner_current() and _loaded(pair.entry) == original_credential,
                    _ERROR, 403)

        async def verify():
            require_current()
            await verify_pair()
            require_current()

        async def sign(transcript):
            return await hass.async_add_executor_job(_sign, evidence.key, transcript)

        require_current()
        return _AlertConsentProof(canonical(original), claim, require_current, verify, sign)

    async def sign_challenge(self, capture, challenge):
        require(type(capture) is _AlertConsentProof and self._latest.get(capture._revision.scope) is capture._revision,
                _ERROR, 403)
        claim = capture._revision
        require(not claim.spending, "ordinary_alert_consent_already_signed", 409)
        capture._require_current()
        fields = {"version", "audience", "operation_id", "transport_operation_id", "pairing_generation",
                  "request_sha256", "nonce", "deadline_ms"}
        _closed(challenge, fields, _ERROR, 502)
        challenge = dict(challenge)
        original = capture.original
        deadline = challenge["deadline_ms"]
        nonce = challenge["nonce"]
        require(challenge["audience"] == _AUDIENCE and challenge["request_sha256"] == _digest(original)
                and all(challenge[key] == original[key] for key in
                        ("operation_id", "transport_operation_id", "pairing_generation"))
                and type(nonce) is str and re.fullmatch(r"[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]", nonce)
                and safe_integer(deadline, 1)
                and self.neutral._wall_ms() < deadline <= min(claim.wall_end,
                    self.neutral._wall_ms() + _MAX_CHALLENGE_MS), _ERROR, 502)
        monotonic = self.neutral.service.monotonic
        budget = min((deadline - self.neutral._wall_ms()) / 1000, claim.deadline - monotonic())
        require(budget > 0, _ERROR, 403)
        end = monotonic() + budget
        transcript = canonical([_DOMAIN, "POST", _PATH, challenge, original]).encode()
        # Once the proof may have been produced, the existing capture never
        # returns another one. Loss of its response is not a new opt-in.
        claim.spending = True
        try:
            async with asyncio.timeout(budget):
                await capture._verify()
                signature = await capture._sign(transcript)
                await capture._verify()
        except TimeoutError:
            raise SurfacePushError(_ERROR, 403) from None
        require(monotonic() < end and self.neutral._wall_ms() < deadline, _ERROR, 403)
        return {"version": 1, "original": original, "challenge": challenge,
                "core_signature_b64url": signature}
