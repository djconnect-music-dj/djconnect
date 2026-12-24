"""Proof of one explicit alert choice from a currently paired native Apple device.

The ordinary register and unregister routes do not select this proof.
The per-channel relay receipt does not depend on transport token rotation.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re

from homeassistant.helpers.storage import Store

from .direct_rich_wire import original_uuid
from .native_alert_platform import ordinary_alert_device_platform, ordinary_alert_realm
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
_COMMON_FIELDS = frozenset(("version", "action", "operation_id", "transport_operation_id", "apns_environment"))
_CHOICE_FIELDS = _COMMON_FIELDS | {"enabled", "channel", "previous"}
_ROTATION_FIELDS = _COMMON_FIELDS | {"previous_registration_id", "apns_token"}
_STATUS_FIELDS = {"version", "operation_id", "transport_operation_id", "apns_environment"}
_SCOPE_FIELDS = ("ha_install_id", "install_credential_id", "device_id", "client_type", "profile_binding",
                 "transport_operation_id", "pairing_generation", "apns_environment")
_STORE_KEY = "djconnect_ordinary_alert_consent_attempts"
_READBACK_SECONDS = 10


class OrdinaryAlertNotDispatched(SurfacePushError):
    """The relay challenge failed before this operation could be applied."""

    def __init__(self, operation_id):
        super().__init__("ordinary_alert_not_dispatched", 409)
        self.operation_id = operation_id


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
    _installation_token: str
    _pair_expires_at_ms: int

    @property
    def original(self):
        return json.loads(self._original_json)


def _apns_token_digest(token):
    require(type(token) is str and 0 < len(token) <= 4096 and token.isascii() and token.isprintable()
            and not any(character.isspace() or character in "<>" for character in token), "invalid_request", 400)
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _wire_choice(input):
    require(type(input) is dict, "invalid_request", 400)
    action = input.get("action")
    require(action in ("register", "withdraw", "rotate"), "invalid_request", 400)
    registering = action == "register"
    if action == "rotate":
        fields = _ROTATION_FIELDS
    elif registering:
        fields = _CHOICE_FIELDS | {"apns_token", "private_reply_readback"}
    else:
        fields = _CHOICE_FIELDS
    _closed(input, fields, "invalid_request", 400)
    original = {key: input[key] for key in _COMMON_FIELDS}
    transport_operation = original["transport_operation_id"]
    require(original_uuid(original["operation_id"])
            and type(transport_operation) is str and _ID.fullmatch(transport_operation)
            and original["apns_environment"] in ("sandbox", "production"), "invalid_request", 400)
    if action == "rotate":
        registration_id = input["previous_registration_id"]
        require(type(registration_id) is str and _ID.fullmatch(registration_id), "invalid_request", 400)
        return {**original, "previous_registration_id": registration_id,
                "apns_token_sha256": _apns_token_digest(input["apns_token"])}

    channel = input["channel"]
    previous = input["previous"]
    require(input["enabled"] is registering and type(channel) is str and channel in _CHANNELS, "invalid_request", 400)
    if previous is not None or not registering:
        _closed(previous, {"registration_id", "consent_generation"}, "invalid_request", 400)
        require(type(previous["registration_id"]) is str and _ID.fullmatch(previous["registration_id"])
                and type(previous["consent_generation"]) is str
                and re.fullmatch(r"[a-f0-9]{32}", previous["consent_generation"]), "invalid_request", 400)
    token_digest = None
    private_reply = False
    if registering:
        private_reply = input["private_reply_readback"]
        require(type(private_reply) is bool and (channel == "ask_dj" or not private_reply), "invalid_request", 400)
        token_digest = _apns_token_digest(input["apns_token"])
    return {**original, "channel": channel, "previous": dict(previous) if previous is not None else None,
            "apns_token_sha256": token_digest, "private_reply_readback": private_reply}


def _scope_key(original):
    return _digest(["DJC-ORDINARY-ALERT-PENDING-READBACK-V1",
                    *[original[field] for field in _SCOPE_FIELDS], original.get("channel")])


def _stored_exactly(store, records):
    try:
        contents = json.loads(Path(store.path).read_bytes())
        return contents["key"] == store.key and contents["version"] == 1 and contents["data"] == records
    except (OSError, ValueError, KeyError, TypeError):
        return False


class OrdinaryAlertConsentProofs:
    """Capture a genuine request and sign precisely one relay challenge."""

    def __init__(self, neutral):
        self.neutral = neutral
        self._choices = {}
        self._latest = {}
        self._store_lock = asyncio.Lock()

    async def capture(self, headers, input):
        from .native_installation_runtime import _loaded
        from .push import app_moment_recipient_binding

        original = _wire_choice(input)
        del input  # The proof retains only a digest of a registration token.
        neutral = self.neutral
        epoch = neutral._epoch
        pair = neutral._alert_pair(headers)
        if pair.alert_recovery_epoch is not None:
            await neutral._check_recovery(pair)
        client_type = pair.client_type
        require(ordinary_alert_realm(client_type, original["apns_environment"]) and pair.current(), _ERROR, 403)
        hass, runtime, device = pair.hass, pair.runtime, pair.device_id
        profile = app_moment_recipient_binding(hass, runtime, device, client_type)
        require(profile is not None, _ERROR, 403)
        pair_key = neutral._pair_key(pair)
        scope = (pair_key, profile, original["apns_environment"], original.get("channel"))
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
                    and app_moment_recipient_binding(hass, runtime, device, client_type) == profile)

        require(current(), _ERROR, 403)
        evidence, pair_expires_at_ms, verify_pair = await neutral.registered_alert_evidence(
            pair, transport_operation, original["apns_environment"],
        )
        original_credential = evidence.credentials.original
        install = original_credential[2]
        require(current() and evidence.original["owner_binding"] == _digest(
                    ["DJC-INSTALLATION-PAIRED-TRANSPORT-OWNER-V1", install, profile])
                and evidence.original["device_binding"] == _digest(
                    ["DJC-INSTALLATION-PAIRED-TRANSPORT-DEVICE-V1", install, client_type, device]), _ERROR, 403)
        # A recovered neutral receipt does not reset or extend the captured choice.
        claim.deadline = min(claim.deadline, now() + (pair_expires_at_ms - neutral._wall_ms()) / 1000)
        claim.wall_end = min(claim.wall_end, pair_expires_at_ms)
        original.update(ha_install_id=install, install_credential_id=evidence.credentials.credential_id,
                        pairing_generation=evidence.original["pairing_generation"], device_id=device,
                        client_type=client_type, profile_binding=profile)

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
        return _AlertConsentProof(canonical(original), claim, require_current, verify, sign,
                                  original_credential[1], pair_expires_at_ms)

    def _store(self):
        return Store(self.neutral.service.hass, 1, _STORE_KEY, private=True, atomic_writes=True)

    async def _records(self, store):
        records = await store.async_load()
        if records is None:
            return {}
        require(type(records) is dict and len(records) <= _MAX_OPERATIONS, _ERROR, 503)
        for key, record in records.items():
            require(type(record) is dict and set(record) == {"pair_expires_at_ms", "proof"}
                    and safe_integer(record["pair_expires_at_ms"], 1), _ERROR, 503)
            proof = record["proof"]
            _closed(proof, {"version", "original", "challenge", "core_signature_b64url"}, _ERROR, 503)
            original = proof["original"]
            require(type(original) is dict and all(field in original for field in _SCOPE_FIELDS)
                    and original_uuid(original.get("operation_id")) and _scope_key(original) == key, _ERROR, 503)
        return records

    async def has_channel_claim(self, runtime, device_id, channel):
        """A captured choice keeps this recipient on the ordinary route."""
        from .const import CONF_HA_INSTALL_ID

        entry = runtime.entry
        installation = entry.options.get(CONF_HA_INSTALL_ID) or entry.data.get(CONF_HA_INSTALL_ID)
        client_type = ordinary_alert_device_platform(device_id)
        if not isinstance(installation, str) or not installation or client_type is None:
            return False
        async with self._store_lock:
            records = await self._records(self._store())
        return any(original["ha_install_id"] == installation and original["device_id"] == device_id
                   and original["client_type"] == client_type
                   and original.get("channel") == channel
                   for original in (record["proof"]["original"] for record in records.values()))

    async def _remember(self, capture, proof):
        guard = capture._require_current
        async with self._store_lock:
            guard()
            store = self._store()
            records = await self._records(store)
            guard()
            original = capture.original
            # The captured expiry belongs to one transport read. A renewal of
            # that exact operation does not rewrite either consent receipt.
            # Keep each device's last lane (including OFF) until superseded.
            # Never collect the other lane on a write or a token rotation.
            key = _scope_key(original)
            now = self.neutral._wall_ms()
            for old_key, row in tuple(records.items()):
                prior = row["proof"]["original"]
                if (row["pair_expires_at_ms"] <= now and old_key != key
                        and prior.get("channel") == original.get("channel")
                        and all(prior[field] == original[field] for field in
                                ("ha_install_id", "device_id", "client_type", "apns_environment"))):
                    del records[old_key]
            saved = records.get(key)
            require(saved is None or saved["proof"]["original"]["operation_id"] != original["operation_id"],
                    "ordinary_alert_consent_already_captured", 409)
            records[key] = {"pair_expires_at_ms": capture._pair_expires_at_ms, "proof": proof}
            require(len(records) <= _MAX_OPERATIONS, _ERROR, 503)
            await store.async_save(records)
            guard()
            require(await self.neutral.service.hass.async_add_executor_job(_stored_exactly, store, records), _ERROR, 503)
            guard()

    async def status(self, headers, input):
        """Read the exact pre-send proof using the still-current ordinary pair."""
        from .native_installation_runtime import _loaded
        from .push import app_moment_recipient_binding

        _closed(input, _STATUS_FIELDS, "invalid_request", 400)
        operation = input["operation_id"]
        transport_operation = input["transport_operation_id"]
        environment = input["apns_environment"]
        require(original_uuid(operation) and type(transport_operation) is str and _ID.fullmatch(transport_operation)
                and environment in ("sandbox", "production"), "invalid_request", 400)
        neutral = self.neutral
        epoch = neutral._epoch
        pair = neutral._alert_pair(headers)
        if pair.alert_recovery_epoch is not None:
            await neutral._check_recovery(pair)
        client_type = pair.client_type
        require(ordinary_alert_realm(client_type, environment) and pair.current(), _ERROR, 403)
        hass, runtime, device = pair.hass, pair.runtime, pair.device_id
        profile = app_moment_recipient_binding(hass, runtime, device, client_type)
        require(profile is not None, _ERROR, 403)
        pair_key = neutral._pair_key(pair)
        # Recover an uncertain Mac consent response without opening a fresh
        # transport renewal. The existing iOS time/receipt behavior is kept.
        recovery = {"permit_renewal": False} if client_type == "macos" else {}
        evidence, pair_expires_at_ms, verify = await neutral.registered_alert_evidence(
            pair, transport_operation, environment, **recovery)
        credential = evidence.credentials.original
        expected = {"ha_install_id": credential[2], "install_credential_id": evidence.credentials.credential_id,
                    "device_id": device, "client_type": client_type, "profile_binding": profile,
                    "transport_operation_id": transport_operation, "pairing_generation": evidence.original["pairing_generation"],
                    "apns_environment": environment}
        require(evidence.original["owner_binding"] == _digest(
                    ["DJC-INSTALLATION-PAIRED-TRANSPORT-OWNER-V1", credential[2], profile])
                and evidence.original["device_binding"] == _digest(
                    ["DJC-INSTALLATION-PAIRED-TRANSPORT-DEVICE-V1", credential[2], client_type, device]), _ERROR, 403)
        wall_end = min(pair_expires_at_ms, neutral._wall_ms() + _READBACK_SECONDS * 1000)
        clock = neutral.service.monotonic
        deadline = clock() + (wall_end - neutral._wall_ms()) / 1000

        def guard():
            neutral.custody.selected()
            require(neutral._epoch is epoch and clock() < deadline and neutral._wall_ms() < wall_end
                    and pair.current() and not neutral._retiring_original(pair_key, transport_operation)
                    and app_moment_recipient_binding(hass, runtime, device, client_type) == profile
                    and evidence.owner_current() and _loaded(pair.entry) == credential, _ERROR, 403)

        guard()
        async with self._store_lock:
            records = await self._records(self._store())
            guard()
            # The current registered original bounds this read. A stored
            # proof can identify the exact status but can never authorize a send.
            eligible = [row["proof"] for row in records.values()
                        if row["proof"]["original"]["operation_id"] == operation
                        and all(row["proof"]["original"][field] == value for field, value in expected.items())]
        require(len(eligible) == 1, _ERROR, 409)
        proof, = eligible
        await verify()
        guard()
        reply = await neutral.transport.post_alert_consent("status", proof, credential[1], guard=guard, deadline=deadline)
        await verify()
        guard()
        return self._receipt(reply, proof["original"])

    async def submit(self, headers, input):
        """Forward a genuine paired choice once and read back an uncertain reply."""
        capture = await self.capture(headers, input)
        original = capture.original
        body = {"apns_token": input["apns_token"]} if original["action"] != "withdraw" else {}
        token = capture._installation_token
        claim = capture._revision
        guard = capture._require_current
        post = self.neutral.transport.post_alert_consent

        await capture._verify()
        try:
            challenge = await post("challenge", original, token, guard=guard, deadline=claim.deadline)
        except SurfacePushError as error:
            if error.code != "surface_issuer_outcome_unknown":
                raise
            # Only challenge was attempted. Any earlier apply still has to be
            # excluded by the durable proof check for this exact operation.
            challenge = None
        guard()
        if challenge is None or challenge.status != 200:
            async with self._store_lock:
                records = await self._records(self._store())
                guard()
                saved = records.get(_scope_key(original))
                if saved is not None and saved["proof"]["original"]["operation_id"] == original["operation_id"]:
                    raise SurfacePushError(_ERROR, 502)
            raise OrdinaryAlertNotDispatched(original["operation_id"])
        proof = await self.sign_challenge(capture, challenge.body)
        guard()
        await self._remember(capture, proof)
        await capture._verify()
        clock = self.neutral.service.monotonic
        remaining = (proof["challenge"]["deadline_ms"] - self.neutral._wall_ms()) / 1000
        require(remaining > 0, _ERROR, 403)
        deadline = min(claim.deadline, clock() + remaining)
        try:
            reply = await post("apply", {"proof": proof, **body}, token, guard=guard, deadline=deadline)
            await capture._verify()
            if reply.status < 500:
                return self._receipt(reply, original)
        except SurfacePushError as error:
            if error.code != "surface_issuer_outcome_unknown":
                raise
        # The relay can have committed before the response failed. Read its
        # exact proof on the same pair; never open a new mutation attempt.
        await capture._verify()
        reply = await post("status", proof, token, guard=guard, deadline=claim.deadline)
        await capture._verify()
        return self._receipt(reply, original)

    @staticmethod
    def _receipt(reply, original):
        require(reply.status == 200, _ERROR, 502)
        receipt = reply.body
        fields = {"version", "state", "operation_id", "pairing_generation", "registration_id"}
        rotating = original["action"] == "rotate"
        fields |= {"recipient_generation"} if rotating else {"channel", "consent_generation"}
        _closed(receipt, fields, _ERROR, 502)
        require(receipt["operation_id"] == original["operation_id"]
                and receipt["pairing_generation"] == original["pairing_generation"]
                and type(receipt["registration_id"]) is str and _ID.fullmatch(receipt["registration_id"]), _ERROR, 502)
        if rotating:
            require(receipt["state"] == "rotated" and safe_integer(receipt["recipient_generation"], 2)
                    and receipt["registration_id"] != original["previous_registration_id"], _ERROR, 502)
        else:
            registering = original["action"] == "register"
            require(receipt["state"] == ("registered" if registering else "withdrawn")
                    and receipt["channel"] == original["channel"] and type(receipt["consent_generation"]) is str
                    and re.fullmatch(r"[a-f0-9]{32}", receipt["consent_generation"]), _ERROR, 502)
            if not registering:
                previous = original["previous"]
                require(receipt["registration_id"] == previous["registration_id"]
                        and receipt["consent_generation"] == previous["consent_generation"], _ERROR, 502)
        return dict(receipt)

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
