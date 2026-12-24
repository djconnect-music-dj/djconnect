"""Ordinary paired transport enrollment, independent of any push category.

The private installation composition may construct this emitter without any
side effect. Only a selected caller may use it; this module mounts no routes.
"""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, replace
import fcntl
import hashlib
import logging
import os
from pathlib import Path
import re
import stat
import tempfile
from types import SimpleNamespace
import uuid

from .const import DEFAULT_API_BASE_URL
from .native_installation_key_custody import _claim, _private_read
from .surface_push_contract import SurfacePushError, require
from .surface_push_wire import canonical, safe_integer

PREFIX = "/v1/push/native/installation/transport/"
AUDIENCE = "djconnect-installation-paired-transport"
DOMAIN = "DJC-INSTALLATION-PAIRED-TRANSPORT-V1"
RENEWAL_DOMAIN = "DJC-INSTALLATION-PAIRED-TRANSPORT-RENEWAL-V1"
RESTORE_EVIDENCE_DOMAIN = "DJC-INSTALLATION-PAIRED-TRANSPORT-RESTORE-EVIDENCE-V1"
RECOVER_EXPIRED_EVIDENCE_DOMAIN = "DJC-INSTALLATION-PAIRED-TRANSPORT-RECOVER-EXPIRED-V1"
RESTORE_RECEIPT_HEADER = "X-DJConnect-Paired-Transport-Restore-Receipt"
ERROR = "native_transport_unavailable"
_ACTIVITY_HEADER = "X-DJConnect-Activity-Transport-Epoch"
_ALERT_HEADER = "X-DJConnect-Alert-Transport-Epoch"
_ALERT_CONTRACT = "X-DJConnect-Alert-Consent-Contract"
_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_MAX_ATTEMPTS = 64
_RENEWAL_LEAD_MS = 30_000
# Match Relay's renewal window for explicit refreshes using retained Apple evidence.
_RESTORE_RENEWAL_LEAD_MS = 300_000
MACOS_ATTESTATION_PROFILE = "macos_project_release_v1"
_OMITTED = object()
_LOGGER = logging.getLogger(__name__)


def _selector(headers, name):
    from .surface_registration import RegistrationReadError, _header
    try:
        return _header(headers, name)
    except RegistrationReadError:
        raise SurfacePushError("invalid_request", 400) from None


def _require_profile(client_type, apns_environment, profile):
    """Select an expected policy, never trust a client assertion of Apple evidence."""
    if client_type == "macos":
        require(apns_environment == "sandbox" and profile == MACOS_ATTESTATION_PROFILE, ERROR, 403)
    else:
        require(client_type == "ios" and profile is _OMITTED, "invalid_request")


def _profile_fields(original):
    return {"attestation_profile": original["attestation_profile"]} if "attestation_profile" in original else {}


def _registration_transcript(challenge, original):
    return canonical([DOMAIN, "POST", PREFIX + "register", challenge, original]).encode("utf-8")


def _registration_receipt_fields(attempt):
    original = attempt.original
    expected = {key: original[key] for key in ("version", "operation_id", "pairing_generation",
        "core_key_thumbprint", "client_type", "apns_environment")}
    expected.update(state="registered", audience=AUDIENCE, ha_install_id=attempt.credentials.original[2],
        install_credential_id=attempt.credentials.credential_id, **_profile_fields(original))
    return expected


def _digest(value):
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def _closed(value, fields, code, status):
    require(type(value) is dict and value.keys() == fields, code, status)
    if "version" in fields:
        require(type(value["version"]) is int and value["version"] == 1, code, status)


def _b64(value, minimum, maximum):
    require(type(value) is str and 0 < len(value) <= ((maximum + 2) // 3) * 4, "invalid_request")
    try:
        decoded = base64.b64decode(value, validate=True)
    except ValueError:
        raise SurfacePushError("invalid_request", 400) from None
    require(minimum <= len(decoded) <= maximum and base64.b64encode(decoded).decode("ascii") == value,
            "invalid_request")


def _key_store(pair, identity):
    from homeassistant.helpers.storage import Store
    return Store(pair.hass, 1, "djconnect_paired_transport_key." + identity, private=True, atomic_writes=True)


def _new_signing_key():
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
    key = ec.generate_private_key(ec.SECP256R1())
    return base64.b64encode(key.private_bytes(Encoding.DER, PrivateFormat.PKCS8, NoEncryption())).decode("ascii")


def _read_signing_key(document, store, claim):
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import load_der_private_key
    require(type(document) is dict and document.get("key") == store.key
            and type(document.get("version")) is int and document["version"] == 1, ERROR, 503)
    data = document.get("data")
    _closed(data, {"claim", "signing_key_der_b64"}, ERROR, 503)
    require(data["claim"] == claim, ERROR, 503)
    key = load_der_private_key(base64.b64decode(data["signing_key_der_b64"], validate=True), None)
    require(isinstance(key, ec.EllipticCurvePrivateKey) and isinstance(key.curve, ec.SECP256R1), ERROR, 503)
    return key


def _sign_raw(key, transcript):
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    from cryptography.hazmat.primitives.hashes import SHA256
    r, s = decode_dss_signature(key.sign(transcript, ec.ECDSA(SHA256())))
    return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def _sign(key, transcript):
    return base64.urlsafe_b64encode(_sign_raw(key, transcript)).decode("ascii").rstrip("=")


def _read_original_record(path, base, withdrawal=False):
    document = _private_read(path)
    if document is None:
        return None, None
    has_recovery = type(document) is dict and "expired_predecessor_id" in document
    fields = {"binding", "claim_id", "expired_predecessor_id"} if has_recovery else {"binding", "claim_id"}
    _closed(document, fields, ERROR, 503)
    original = document["binding"]
    _closed(original, set(base), ERROR, 503)
    if withdrawal:
        require(base["apns_environment"] is None and original["apns_environment"] in ("sandbox", "production"),
            ERROR, 503)
        base = {**base, "apns_environment": original["apns_environment"]}
    require(type(document["claim_id"]) is str and str(uuid.UUID(document["claim_id"])) == document["claim_id"]
            and uuid.UUID(document["claim_id"]).version == 4 and type(original["operation_id"]) is str
            and _ID.fullmatch(original["operation_id"])
            and all(original[field] == value for field, value in base.items() if field != "operation_id"), ERROR, 503)
    predecessor = document.get("expired_predecessor_id")
    require(not has_recovery or (type(predecessor) is str and _ID.fullmatch(predecessor)
            and predecessor != original["operation_id"] and original["client_type"] == "ios"), ERROR, 503)
    return original, predecessor


def _read_original(path, base, withdrawal=False):
    return _read_original_record(path, base, withdrawal)[0]


def _replace_original(path, previous, successor, *, expired_predecessor_id=None):
    """Local CAS only. Never hold the file lock across a proof or network call."""
    fd = os.open(path + ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "rb+") as lock:
        info = os.fstat(lock.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                and stat.S_IMODE(info.st_mode) == 0o600, ERROR, 503)
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(_read_original(path, previous) == previous, "native_transport_original_conflict", 409)
        parent = Path(path).parent
        with tempfile.NamedTemporaryFile(dir=parent, delete=False) as staged:
            name = staged.name
            try:
                body = {"binding": successor, "claim_id": str(uuid.uuid4())}
                if expired_predecessor_id is not None:
                    body["expired_predecessor_id"] = expired_predecessor_id
                staged.write(canonical(body).encode("utf-8"))
                staged.flush()
                os.fsync(staged.fileno())
                os.replace(name, path)
                directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            finally:
                if os.path.exists(name):
                    os.unlink(name)


@dataclass(repr=False)
class _Attempt:
    epoch: object
    original: dict
    credentials: object
    owner_current: object
    key: object
    spki: bytes
    deadline: float
    wall_end: int
    challenge: dict | None = None
    expired_predecessor_id: str | None = None
    register_digest: str | None = None
    signature: str | None = None
    busy: bool = False
    retired: bool = False


@dataclass(frozen=True, repr=False)
class _RegisteredRecipient:
    pair: object
    operation_id: str
    apns_environment: str
    expires_at_ms: int
    deadline: float
    attestation_profile: str | None = None


class NativePairedTransport:
    """Only the current ordinary pairing can submit an original or replay it."""

    def __init__(self, custody):
        self.custody = custody
        self.service = custody.service
        self.transport = custody.transport
        self._attempts = {}
        self._preparing = {}
        self._registered_recipients = {}
        self._key_lock = asyncio.Lock()
        self._epoch = object()

    def invalidate(self):
        self._epoch = object()
        self._attempts.clear()
        self._preparing.clear()
        self._registered_recipients.clear()

    def _retiring_original(self, key, operation_id):
        attempt = self._attempts.get(key)
        return (attempt is not None and attempt.retired
                and attempt.original["operation_id"] == operation_id)

    def _recipient_current(self, key, recipient):
        return (recipient.pair.current() and self.service.monotonic() < recipient.deadline
                and self._wall_ms() < recipient.expires_at_ms
                and not self._retiring_original(key, recipient.operation_id))

    def registered_ios_recipient(self, runtime, device_id):
        return self.registered_alert_recipient(runtime, device_id, "ios")

    def registered_alert_recipient(self, runtime, device_id, client_type):
        from .native_alert_platform import ordinary_alert_device_platform, ordinary_alert_realm

        self.custody.selected()
        if ordinary_alert_device_platform(device_id) != client_type or client_type not in ("ios", "macos"):
            return None
        recipients = self._registered_recipients
        for key, recipient in tuple(recipients.items()):
            if not self._recipient_current(key, recipient):
                del recipients[key]
        matching = [recipient for recipient in recipients.values()
                    if recipient.pair.runtime is runtime and recipient.pair.device_id == device_id
                    and recipient.pair.client_type == client_type
                    and ordinary_alert_realm(client_type, recipient.apns_environment)
                    and recipient.attestation_profile == (
                        MACOS_ATTESTATION_PROFILE if client_type == "macos" else None)]
        return matching[0] if len(matching) == 1 else None

    def _committed_alert_pair(self, runtime, device_id, client_type):
        from .direct_rich_pair import capture_committed_alert_pair
        from .direct_rich_wire import RichError

        try:
            pair = capture_committed_alert_pair(self.service.hass, runtime, device_id, client_type, recovered=True)
            return self._mark_alert_pair(pair)
        except RichError as error:
            raise SurfacePushError(error.code, error.status) from None

    async def restore_committed_alert_recipient(self, runtime, device_id, client_type):
        """Recover an existing event recipient without opening enrollment."""
        recipient = self.registered_alert_recipient(runtime, device_id, client_type)
        if recipient is not None and recipient.expires_at_ms > self._wall_ms() + _RENEWAL_LEAD_MS:
            return recipient
        epoch = self._epoch

        def recapture():
            return self._committed_alert_pair(runtime, device_id, client_type)

        resolved = await self.custody.credential_for_status_read(recapture(), recapture)
        require(self._epoch is epoch, ERROR, 403)
        pair = resolved.pair
        attempt, expires, verify = await self._registered_alert(pair, None, None, resolved=resolved)
        await verify()
        self._observe_alert_receipt(pair, attempt, "registered", expires, fresh_evidence=True)
        return self.registered_alert_recipient(runtime, device_id, client_type)

    async def verify_committed_alert_recipient(self, recipient):
        """Keep the original cached receipt across a proven cache-only credential read."""
        original = recipient.pair
        key = self._pair_key(original)
        epoch = self._epoch
        runtime, device_id, client_type = original.runtime, original.device_id, original.client_type

        def recapture():
            return self._committed_alert_pair(runtime, device_id, client_type)

        resolved = await self.custody.credential_for_status_read(original, recapture)
        pair = resolved.pair
        require(self._epoch is epoch and self._pair_key(pair) == key, ERROR, 403)
        attempt, expires, verify = await self._registered_alert(
            pair, recipient.operation_id, recipient.apns_environment, resolved=resolved,
        )
        current = recipient if pair is original else replace(recipient, pair=pair)
        require(self._epoch is epoch and self._registered_recipients.get(key) is recipient
                and self._recipient_current(key, current), ERROR, 403)
        if current is not recipient:
            self._registered_recipients[key] = current
        return current, attempt, expires, verify

    def _observe_alert_receipt(self, pair, attempt, state, expires_at_ms, *, fresh_evidence=False):
        from .native_alert_platform import ordinary_alert_realm

        profile = attempt.original.get("attestation_profile", _OMITTED)
        if (not pair.current() or (pair.registration.widget_only and pair.alert_recovery_epoch is None)
                or not ordinary_alert_realm(pair.client_type, attempt.original["apns_environment"])):
            return
        _require_profile(pair.client_type, attempt.original["apns_environment"], profile)
        key = self._pair_key(pair)
        recipients = self._registered_recipients
        existing = recipients.get(key)
        operation = attempt.original["operation_id"]
        if state != "registered" or not self._wall_ms() < expires_at_ms:
            if existing is not None and existing.operation_id == operation:
                del recipients[key]
            return
        if existing is not None and existing.operation_id == operation:
            # Only the dispatch-time authenticated evidence path can adopt
            # a strictly later bound. An equal read never rearms the clock.
            if expires_at_ms == existing.expires_at_ms or (
                    expires_at_ms > existing.expires_at_ms and not fresh_evidence):
                return
        remaining = (expires_at_ms - self._wall_ms()) / 1000
        candidate = _RegisteredRecipient(pair, operation, attempt.original["apns_environment"],
                                         expires_at_ms, self.service.monotonic() + remaining,
                                         None if profile is _OMITTED else profile)
        if not self._recipient_current(key, candidate):
            return
        for other_key, recipient in tuple(recipients.items()):
            if not self._recipient_current(other_key, recipient):
                del recipients[other_key]
        if key in recipients or len(recipients) < _MAX_ATTEMPTS:
            recipients[key] = candidate

    def _pair(self, headers, *, activity=False, alert=False):
        from .direct_rich_pair import capture_activity_pair, capture_alert_pair, capture_pair
        from .direct_rich_wire import RichError
        from .surface_registration import RegistrationReadError, _header
        self.custody.selected()
        try:
            device, client = (_header(headers, name) for name in ("X-DJConnect-Device-ID", "X-DJConnect-Client-Type"))
        except RegistrationReadError:
            raise SurfacePushError("invalid_request", 400) from None
        require(client in ("ios", "macos"), ERROR, 403)
        try:
            capture = capture_alert_pair if alert else capture_activity_pair if activity else capture_pair
            return capture(self.service.hass, headers, device_id=device, client_type=client)
        except RichError as error:
            raise SurfacePushError(error.code, error.status) from None

    def _activity_pair(self, headers):
        require(_ALERT_HEADER not in headers and _ALERT_CONTRACT not in headers, "invalid_request")
        return self._pair(headers, activity=True)

    @staticmethod
    def _mark_alert_pair(pair):
        from .direct_rich_pair import transport_epoch
        if pair.registration.widget_only:
            pair.alert_recovery_epoch = transport_epoch(pair)
        return pair

    async def alert_capability(self, headers):
        """Discovery never accepts a channel selector or acquires a new pairing."""
        from .native_pair_enrollment import _durable_pair
        require(_ACTIVITY_HEADER not in headers and _ALERT_HEADER not in headers, "invalid_request")
        if _ALERT_CONTRACT not in headers:
            pair = self._pair(headers)
            require(pair.current(), ERROR, 403)
            return {"version": 1, "not_dispatched_readback": True}
        require(_selector(headers, _ALERT_CONTRACT) == "2", "invalid_request")
        epoch = self._epoch
        try:
            pair = self._pair(headers, alert=True)
        except SurfacePushError as error:
            if error.code != "rich_unavailable":
                raise
            # Reattach a recorded successor after a RAM-only loss. No new
            # UUID, native generation, channel operation or user choice.
            from .native_widget_reenrollment import enroll_or_restore_widget
            def still_selected():
                self.custody.selected()
                return self._epoch is epoch
            await enroll_or_restore_widget(self.service.hass, headers, enabled=None,
                operation_id=None, expected_revision=None, service_current=still_selected)
            pair = self._pair(headers, alert=True)
        pair = self._mark_alert_pair(pair)
        result = {"version": 2, "not_dispatched_readback": True}
        if pair.alert_recovery_epoch is not None:
            await self._check_recovery(pair)
            result["alert_transport_epoch"] = pair.alert_recovery_epoch
        else:
            await _durable_pair(pair)
        self.custody.selected()
        require(pair.current() and self._epoch is epoch, ERROR, 403)
        return result

    def _alert_pair(self, headers, *, event=False):
        # Only a committed event may resolve the active alert identity from
        # its authenticated source. It can never register or change a choice.
        require(_ACTIVITY_HEADER not in headers and _ALERT_CONTRACT not in headers, "invalid_request")
        if event:
            require(_ALERT_HEADER not in headers, "invalid_request")
            return self._mark_alert_pair(self._pair(headers, alert=True))
        if _ALERT_HEADER not in headers:
            return self._pair(headers)
        epoch = _selector(headers, _ALERT_HEADER)
        pair = self._mark_alert_pair(self._pair(headers, alert=True))
        require(pair.alert_recovery_epoch == epoch, ERROR, 403)
        return pair

    def _transport_capture(self, headers, choice=None):
        from .direct_rich_pair import transport_epoch
        require(_ALERT_CONTRACT not in headers, "invalid_request")
        if _ACTIVITY_HEADER not in headers:
            require(choice is None, ERROR, 403)
            return self._alert_pair(headers)
        require(_ALERT_HEADER not in headers, "invalid_request")
        epoch = _selector(headers, _ACTIVITY_HEADER)
        pair = self._activity_pair(headers)
        require(pair.client_type == "ios" and pair.registration.widget_only
                and epoch == transport_epoch(pair), ERROR, 403)
        pair.activity_recovery_consent = choice
        return pair

    async def _transport_pair(self, headers):
        pair = self._transport_capture(headers)
        if pair.registration.widget_only:
            await self._check_recovery(pair)
        return pair

    async def _check_recovery(self, pair):
        if pair.alert_recovery_epoch is None:
            return await self._check_activity(pair)
        from .direct_rich_pair import verify_recovered_alert_pair
        epoch = self._epoch
        await verify_recovered_alert_pair(pair, service_current=lambda: epoch is self._epoch)
        self.custody.selected()

    async def _check_activity(self, pair):
        from .direct_rich_pair import bind_recovered_activity

        epoch = self._epoch
        await bind_recovered_activity(pair, service_current=lambda: epoch is self._epoch)
        self.custody.selected()

    @staticmethod
    def _pair_key(pair):
        return (pair.acknowledgement.instance_id, pair.acknowledgement.auth_generation, pair.registration.binding)

    def _owner(self, pair):
        from .domain.storage import STORE_KEY, STORE_VERSION, household_to_storage
        from .native_widget_selection import _matches_storage
        from .profile_observation import capture_source_committed
        from .push import app_moment_recipient_binding
        hass, runtime = pair.hass, pair.runtime
        device, client = pair.device_id, pair.client_type
        snapshot = capture_source_committed(hass)
        require(snapshot is not None, ERROR, 503)
        recipient = app_moment_recipient_binding(hass, runtime, device, client)
        require(type(recipient) is str and re.fullmatch(r"[a-f0-9]{64}", recipient), ERROR, 403)
        def current(candidate=pair):
            return (candidate.current() and snapshot.current()
                    and app_moment_recipient_binding(hass, runtime, device, client) == recipient)
        async def committed(candidate=pair):
            require(current(candidate), ERROR, 403)
            saved = await hass.async_add_executor_job(_matches_storage, snapshot.original.store.path,
                STORE_KEY, STORE_VERSION, household_to_storage(snapshot.household))
            require(saved and current(candidate), ERROR, 403)
        return recipient, current, committed

    async def _key(self, pair, credential, verify, *, existing_only=False,
            activity_pair_binding=None, host_wake_pair_binding=None):
        binding = {"origin": DEFAULT_API_BASE_URL, "ha_install_id": credential.original[2],
                   "install_credential_id": credential.credential_id, "purpose": DOMAIN}
        require(activity_pair_binding is None or host_wake_pair_binding is None, ERROR, 403)
        if activity_pair_binding is not None:
            binding.update(purpose="DJC-ORDINARY-ACTIVITY-TARGET-V1", pair_binding=activity_pair_binding)
        if host_wake_pair_binding is not None:
            binding.update(purpose="DJC-HOST-WAKE-ORDINARY-CONSENT-V1", pair_binding=host_wake_pair_binding)
        store = _key_store(pair, _digest(binding))
        async with self._key_lock:
            await verify()
            doc = await pair.hass.async_add_executor_job(_private_read, store.path)
            await verify()
            require(not existing_only or doc is not None, "native_transport_original_conflict", 409)
            claim, fresh = await pair.hass.async_add_executor_job(_claim, os.fspath(store.path) + ".claim",
                binding, doc is None)
            await verify()
            if doc is None:
                require(fresh, ERROR, 503)
                key = await pair.hass.async_add_executor_job(_new_signing_key)
                await verify()
                await store.async_save({"claim": claim, "signing_key_der_b64": key})
                await verify()
                doc = await pair.hass.async_add_executor_job(_private_read, store.path)
                await verify()
            else:
                require(not fresh, ERROR, 503)
            from cryptography.exceptions import UnsupportedAlgorithm
            try:
                return _read_signing_key(doc, store, claim), store
            except (TypeError, ValueError, KeyError, UnsupportedAlgorithm):
                raise SurfacePushError(ERROR, 503) from None

    def _wall_ms(self):
        return int(self.service.wall() * 1000)

    async def bootstrap(self, headers, *, bootstrap_proof=None):
        """Exchange the genuine pairing proof only for this owning entry."""
        from .central_api import async_ensure_install_token
        from .const import CONF_API_BASE_URL, CONF_DJCONNECT_INSTALL_TOKEN
        from .native_pair_enrollment import _durable_pair
        pair = await self._transport_pair(headers)
        epoch = self._epoch
        hass, entry = pair.hass, pair.entry
        config = {**pair.data, **pair.options}
        require(type(pair.coordinates[3]) is str and _ID.fullmatch(pair.coordinates[3])
                and config.get(CONF_API_BASE_URL, DEFAULT_API_BASE_URL) == DEFAULT_API_BASE_URL, ERROR, 503)
        if bootstrap_proof is not None:
            require(type(bootstrap_proof) is str and re.fullmatch(r"djcboot_[A-Za-z0-9_-]{43}", bootstrap_proof),
                    "invalid_request")
        _, owner_current, committed_owner = self._owner(pair)
        async def authorize():
            self.custody.selected()
            if pair.activity_recovery_consent is not None or pair.alert_recovery_epoch is not None:
                await self._check_recovery(pair)
            else:
                await _durable_pair(pair)
            await committed_owner()
            self.custody.selected()
            require(epoch is self._epoch and owner_current(), ERROR, 403)

        await authorize()
        if not config.get(CONF_DJCONNECT_INSTALL_TOKEN):
            require(bootstrap_proof is not None, "native_transport_bootstrap_proof_required", 428)
            result = await async_ensure_install_token(hass, SimpleNamespace(entry=entry),
                bootstrap_proof=bootstrap_proof, device_id=pair.device_id, client_type=pair.client_type,
                authorize=authorize)
            require(result.get("success") is True, ERROR, 502)
            if result.get("created") is True:
                # The configuration update changes the captured options. A
                # subsequent request must prove the new loaded/durable pair.
                return {"version": 1, "state": "pending"}
        await self.custody.credential(pair)
        await authorize()
        return {"version": 1, "state": "ready"}

    async def _context(self, pair, pair_key, environment, epoch, *, existing_only=False, resolved=None, recapture=None):
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
        deadline = self.service.monotonic() + 120
        wall_end = self._wall_ms() + 120_000
        recipient, owner_current, committed_owner = self._owner(pair)
        await committed_owner()
        if recapture is not None:
            require(resolved is None, ERROR, 403)
            credential = await self.custody.credential_for_status_read(pair, recapture)
            pair = credential.pair
            require(self._pair_key(pair) == pair_key, ERROR, 403)
            credential_id = credential.credential_id
        elif resolved is None:
            token, credential_id = await self.custody.credential(pair)
            credential = self.custody.tasks.get(asyncio.current_task())
            require(credential is not None and credential.credential_id == credential_id
                    and credential.original[1] == token, ERROR, 403)
        else:
            from .native_installation_runtime import _OriginalCredential
            require(existing_only and type(resolved) is _OriginalCredential, ERROR, 403)
            credential = resolved
            credential_id = credential.credential_id
        require(credential.pair is pair, ERROR, 403)

        async def verify():
            await committed_owner(pair)
            await self.custody.current(credential)
            if pair.activity_recovery_consent is not None or pair.alert_recovery_epoch is not None:
                await self._check_recovery(pair)
            require(epoch is self._epoch and owner_current(pair) and self.service.monotonic() < deadline
                    and self._wall_ms() < wall_end, ERROR, 403)

        key, store = await self._key(pair, credential, verify, existing_only=existing_only)
        spki = key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
        install = credential.original[2]
        # A previous Mac original has no evidence for the split realm. Keep its
        # exact journal bytes but give the new policy its own binding/operation.
        profile = MACOS_ATTESTATION_PROFILE if pair.client_type == "macos" else None
        profile_identity = [profile] if profile is not None else []
        pair_binding = _digest([DOMAIN, "pair", install, *pair_key, *profile_identity])
        original = {"version": 1, "operation_id": _digest([DOMAIN, "operation", credential_id, pair_binding]),
                    "pairing_generation": pair_key[1], "pair_binding": pair_binding,
                    "owner_binding": _digest(["DJC-INSTALLATION-PAIRED-TRANSPORT-OWNER-V1", install, recipient]),
                    "device_binding": _digest(["DJC-INSTALLATION-PAIRED-TRANSPORT-DEVICE-V1", install,
                                                pair.client_type, pair.device_id]),
                    "core_key_thumbprint": hashlib.sha256(spki).hexdigest(),
                    "client_type": pair.client_type, "apns_environment": environment}
        if profile is not None:
            original["attestation_profile"] = profile
        path = os.fspath(store.path) + "." + pair_binding + ".original"
        return _Attempt(epoch, original, credential, lambda: owner_current(pair), key, spki, deadline, wall_end), path, verify

    async def _prepare(self, pair, pair_key, environment, epoch, *, expired_predecessor_id=None, recapture=None):
        attempt, path, verify = await self._context(pair, pair_key, environment, epoch,
                                                    existing_only=expired_predecessor_id is not None,
                                                    recapture=recapture)
        pair = attempt.credentials.pair
        executor = pair.hass.async_add_executor_job
        previous, recovery = await executor(_read_original_record, path, attempt.original)
        await verify()
        if expired_predecessor_id is not None:
            await self._prepare_expired_recovery(pair, attempt, path, verify, previous, recovery,
                                                 expired_predecessor_id)
            return attempt
        require(recovery is None, "native_transport_original_conflict", 409)
        if previous is None:
            _, fresh = await executor(_claim, path, attempt.original)
            require(fresh, "native_transport_original_conflict", 409)
        else:
            attempt.original = previous
            status = await self._status(attempt)
            await verify()
            # Only API-owned terminal expiry permits a successor. Explicit
            # absence permits the same original, without restoring an old C0.
            if status["state"] == "expired":
                successor = {**previous, "operation_id": str(uuid.uuid4())}
                await executor(_replace_original, path, previous, successor)
                attempt.original = successor
            else:
                require(status["state"] == "absent", "native_transport_original_conflict", 409)
        await verify()
        return attempt

    async def _prepare_expired_recovery(self, pair, attempt, path, verify, previous, recovery, predecessor):
        require(previous is not None and (previous["operation_id"] == predecessor or recovery == predecessor),
                "native_transport_original_conflict", 409)
        attempt.original = {**previous, "operation_id": predecessor}
        status = await self._status(attempt, recover_expired_evidence=True)
        await verify()
        require(status["state"] == "expired_apple_evidence", "native_transport_original_conflict", 409)
        attempt.original = previous
        if previous["operation_id"] != predecessor:
            status = await self._status(attempt, recover_expired_evidence=True)
            await verify()
            require(status["state"] in ("expired_unregistered", "pending", "absent"),
                    "native_transport_original_conflict", 409)
            if status["state"] != "expired_unregistered":
                attempt.expired_predecessor_id = predecessor
                return
        successor = {**previous, "operation_id": str(uuid.uuid4())}
        await pair.hass.async_add_executor_job(
            lambda: _replace_original(path, previous, successor, expired_predecessor_id=predecessor))
        await verify()
        attempt.original = successor
        attempt.expired_predecessor_id = predecessor

    def _owned(self, pair, operation_id, *, allow_retired=False):
        attempt = self._attempts.get(self._pair_key(pair))
        require(attempt is not None and attempt.credentials.pair.registration is pair.registration
                and attempt.credentials.pair.activity_recovery_consent == pair.activity_recovery_consent
                and attempt.credentials.pair.alert_recovery_epoch == pair.alert_recovery_epoch
                and attempt.original["operation_id"] == operation_id
                and (allow_retired or not attempt.retired), "native_transport_original_conflict", 409)
        return attempt

    async def _post(self, attempt, action, body, *, confirmed_expiry=False, restore_receipt=False,
                    recover_expired_evidence=False):
        from .native_installation_runtime import _loaded
        record = attempt.credentials
        original = record.original
        retiring = action == "retire"
        status_only = action == "status"
        refreshing = action in ("renew", "restore-evidence")
        refresh_registration = (getattr(record.pair.runtime, "surface_pair_registration", None)
            if refreshing and record.pair.activity_cache_continuity else None)
        read_or_renew = status_only or refreshing
        deadline = self.service.monotonic() + 10 if retiring or read_or_renew else attempt.deadline

        def guard():
            self.custody.selected()
            # A proof renewal can already have mutated the remote original.
            # Even a diagnostic successor must not carry this attempt through
            # that boundary or let the same handle recover a lost response.
            if (refresh_registration is not None
                    and refresh_registration.runtime.surface_pair_registration is not refresh_registration):
                record.pair.retire()
                raise SurfacePushError(ERROR, 403)
            require(attempt.epoch is self._epoch and record.pair.current() and _loaded(record.pair.entry) == original
                    and self.service.monotonic() < deadline and (retiring or attempt.owner_current())
                    and (not refreshing or not self._retiring_original(
                        self._pair_key(record.pair), attempt.original["operation_id"]))
                    and (retiring or read_or_renew or (not attempt.retired and self._wall_ms() < attempt.wall_end
                        and (attempt.challenge is None or self._wall_ms() < attempt.challenge["expires_at_ms"]))),
                    ERROR, 403)
        require(not attempt.busy, "native_transport_original_conflict", 409)
        attempt.busy = True
        try:
            guard()
            await self.custody.current(record)
            if record.pair.activity_recovery_consent is not None or record.pair.alert_recovery_epoch is not None:
                await self._check_recovery(record.pair)
            guard()
            options = {"confirmed_expiry": True} if status_only and confirmed_expiry else {}
            if status_only and recover_expired_evidence:
                options["recover_expired_evidence"] = True
            if action == "restore-evidence" and restore_receipt:
                options["restore_receipt"] = True
            reply = await self.transport.post_paired_transport(action, body, original[1],
                guard=guard, deadline=deadline, **options)
            guard()
            await self.custody.current(record)
            if record.pair.activity_recovery_consent is not None or record.pair.alert_recovery_epoch is not None:
                await self._check_recovery(record.pair)
            guard()
            if refreshing and reply.status != 200:
                _LOGGER.debug("Native push refresh rejected lane=paired_transport phase=%s relay_http_status=%s",
                              action, reply.status)
            require(reply.status == 200 and type(reply.body) is dict, ERROR, 502)
            return reply.body
        finally:
            attempt.busy = False

    async def challenge(self, headers, *, apns_environment, attestation_profile=_OMITTED,
                        expired_predecessor_id=_OMITTED):
        require(apns_environment in ("sandbox", "production"), "invalid_request")
        pair = await self._transport_pair(headers)
        if expired_predecessor_id is _OMITTED:
            expired_predecessor_id = None
        else:
            require(pair.client_type == "ios" and type(expired_predecessor_id) is str
                    and _ID.fullmatch(expired_predecessor_id), "invalid_request")
        _require_profile(pair.client_type, apns_environment, attestation_profile)
        pair_key = self._pair_key(pair)
        choice = pair.activity_recovery_consent
        attempt = self._attempts.get(pair_key)
        if attempt is not None and (attempt.credentials.pair.registration is not pair.registration
                or attempt.credentials.pair.activity_recovery_consent != choice
                or attempt.credentials.pair.alert_recovery_epoch != pair.alert_recovery_epoch):
            require(not attempt.credentials.pair.current(), "native_transport_original_conflict", 409)
            self._attempts.pop(pair_key)
            attempt = None
        if attempt is not None:
            require(attempt.original["apns_environment"] == apns_environment
                    and attempt.original.get("attestation_profile", _OMITTED) == attestation_profile
                    and not attempt.retired and not attempt.busy, "native_transport_original_conflict", 409)
        if (attempt is None or attempt.expired_predecessor_id != expired_predecessor_id
                or attempt.register_digest is not None or self.service.monotonic() >= attempt.deadline
                or self._wall_ms() >= attempt.wall_end
                or (attempt.challenge is not None and self._wall_ms() >= attempt.challenge["expires_at_ms"])):
            require(pair_key not in self._preparing
                    and len(self._attempts) + len(self._preparing) < _MAX_ATTEMPTS, ERROR, 503)
            marker, epoch = object(), self._epoch
            self._preparing[pair_key] = marker
            try:
                try:
                    attempt = await self._prepare(pair, pair_key, apns_environment, epoch,
                                                  expired_predecessor_id=expired_predecessor_id,
                                                  recapture=lambda: self._transport_capture(headers, choice))
                except SurfacePushError:
                    raise
                except (OSError, ValueError, TypeError, KeyError):
                    raise SurfacePushError(ERROR, 503) from None
                self._attempts[pair_key] = attempt
            finally:
                if self._preparing.get(pair_key) is marker:
                    self._preparing.pop(pair_key)
        payload = dict(attempt.original)
        if expired_predecessor_id is not None:
            transcript = canonical([RECOVER_EXPIRED_EVIDENCE_DOMAIN, "POST", PREFIX + "challenge",
                payload["operation_id"], expired_predecessor_id, payload["pair_binding"]]).encode("utf-8")
            signature = await attempt.credentials.pair.hass.async_add_executor_job(_sign, attempt.key, transcript)
            payload.update(expired_predecessor_id=expired_predecessor_id, expired_predecessor_signature_b64url=signature)
        body = await self._post(attempt, "challenge", payload)
        profile = _profile_fields(attempt.original)
        _closed(body, {"version", "audience", "operation_id", "ha_install_id", "install_credential_id",
                       "challenge_id", "challenge_nonce", "expires_at_ms", *profile}, ERROR, 502)
        require(all(body[key] == value for key, value in profile.items())
                and body["audience"] == AUDIENCE and body["operation_id"] == attempt.original["operation_id"]
                and body["ha_install_id"] == attempt.credentials.original[2]
                and body["install_credential_id"] == attempt.credentials.credential_id
                and type(body["challenge_id"]) is str and _ID.fullmatch(body["challenge_id"])
                and type(body["challenge_nonce"]) is str and re.fullmatch(r"[A-Za-z0-9_-]{43}", body["challenge_nonce"])
                and safe_integer(body["expires_at_ms"], 1)
                and self._wall_ms() < body["expires_at_ms"] <= self._wall_ms() + 120_000
                and (attempt.challenge is None or attempt.challenge == body), ERROR, 502)
        attempt.challenge = dict(body)
        return {"version": 1, "challenge": dict(body), "original": dict(attempt.original)}

    async def _status(self, attempt, *, confirmed_expiry=False, recover_expired_evidence=False):
        profile = _profile_fields(attempt.original)
        result = await self._post(attempt, "status", {"version": 1,
            "operation_id": attempt.original["operation_id"], "pair_binding": attempt.original["pair_binding"],
            **profile}, confirmed_expiry=confirmed_expiry, recover_expired_evidence=recover_expired_evidence)
        _closed(result, {"version", "state", "expires_at_ms", *profile}, ERROR, 502)
        require(all(result[key] == value for key, value in profile.items()), ERROR, 502)
        state = result["state"]
        allowed_states = ("absent", "pending", "registered", "stale", "expired", "retired")
        if confirmed_expiry or recover_expired_evidence:
            allowed_states += ("expired_unregistered",)
        if recover_expired_evidence and attempt.original["client_type"] == "ios":
            allowed_states += ("expired_apple_evidence",)
        require(state in allowed_states
                and (result["expires_at_ms"] is None if state == "absent" else safe_integer(result["expires_at_ms"], 1)),
                ERROR, 502)
        return result

    async def _renew_evidence(self, attempt, receipt, verify, *, lead_ms=_RENEWAL_LEAD_MS):
        """Renew the same owner's verification without changing keys or grants."""
        expires = receipt["expires_at_ms"]
        if receipt["state"] not in ("registered", "stale") or expires > self._wall_ms() + lead_ms:
            return receipt
        operation = attempt.original["operation_id"]
        binding = attempt.original["pair_binding"]
        transcript = canonical([RENEWAL_DOMAIN, "POST", PREFIX + "renew", operation, binding, expires]).encode("utf-8")
        signature = await attempt.credentials.pair.hass.async_add_executor_job(_sign, attempt.key, transcript)
        await verify()
        try:
            renewed = await self._post(attempt, "renew", {"version": 1, "operation_id": operation,
                "pair_binding": binding, "previous_evidence_expires_at_ms": expires,
                "core_signature_b64url": signature})
        except SurfacePushError as error:
            # A lost renewal response is resolved by a pure status read.
            # Older relays may continue using their original unexpired proof.
            await verify()
            readback = await self._status(attempt)
            _LOGGER.debug("Native push refresh readback lane=paired_transport client_type=%s "
                          "http_status=%s state=%s expiry_advanced=%s",
                          attempt.original["client_type"], error.status, readback["state"],
                          bool(readback["expires_at_ms"] and readback["expires_at_ms"] > expires))
            return readback
        await verify()
        _closed(renewed, {"version", "state", "expires_at_ms"}, ERROR, 502)
        require(renewed["state"] == "registered" and safe_integer(renewed["expires_at_ms"], 1)
                and renewed["expires_at_ms"] >= expires, ERROR, 502)
        return renewed

    async def status(self, headers, *, operation_id, apns_environment, confirmed_expiry=False,
                     attestation_profile=_OMITTED, recover_expired_evidence=False):
        require(type(operation_id) is str and _ID.fullmatch(operation_id)
                and apns_environment in ("sandbox", "production"), "invalid_request")
        pair = await self._transport_pair(headers)
        _require_profile(pair.client_type, apns_environment, attestation_profile)
        attempt, path, verify = await self._context(pair, self._pair_key(pair), apns_environment,
                                                    self._epoch, existing_only=True)
        original = await pair.hass.async_add_executor_job(_read_original, path, attempt.original)
        await verify()
        require(original is not None, "native_transport_original_conflict", 409)
        historical = original["operation_id"] != operation_id
        attempt.original = {**original, "operation_id": operation_id}
        result = await self._status(attempt, confirmed_expiry=confirmed_expiry,
                                    recover_expired_evidence=recover_expired_evidence and pair.client_type == "ios")
        # API authenticates both the current installation and the exact pair
        # binding. Older operations only disclose an authoritative terminal.
        require(not historical or result["state"] in ("expired", "expired_unregistered", "retired",
                                                       "expired_apple_evidence"),
                "native_transport_original_conflict", 409)
        # Both selectors use one neutral original. Only a verified terminal
        # status for that exact original releases its in-memory challenge.
        # The successor still has to recheck the predecessor with Relay.
        if (not historical and pair.registration.widget_only
                and result["state"] in ("expired_unregistered", "expired_apple_evidence")
                and result["expires_at_ms"] <= self._wall_ms()):
            await verify()
            key = self._pair_key(pair)
            previous = self._attempts.get(key)
            if (previous is not None and not previous.busy and not previous.retired
                    and previous.epoch is self._epoch and previous.original == original
                    and previous.credentials.pair.registration is pair.registration
                    and key not in self._preparing):
                del self._attempts[key]
        if not historical:
            self._observe_alert_receipt(pair, attempt, result["state"], result["expires_at_ms"])
        return result

    async def direct_activity_evidence(self, pair, operation_id, environment, *, resolved=None):
        require(pair.client_type == "ios" and type(operation_id) is str and _ID.fullmatch(operation_id)
                and environment in ("sandbox", "production"), ERROR, 403)
        return await self._registered_alert(pair, operation_id, environment, resolved=resolved)

    async def registered_ios_evidence(self, pair, operation_id, environment):
        """Check already recorded neutral evidence without enrolling or rotating a key."""
        require(type(operation_id) is str and _ID.fullmatch(operation_id)
                and environment in ("sandbox", "production"), ERROR, 403)
        return await self._registered_ios(pair, operation_id, environment)

    async def registered_ios_withdrawal_evidence(self, pair):
        """Use the already registered realm and operation for this pair only."""
        return await self._registered_ios(pair, None, None)

    async def registered_ios_event_evidence(self, pair):
        """Recover the current event recipient from the original authenticated pair."""
        return await self._registered_ios(pair, None, None)

    async def registered_alert_evidence(self, pair, operation_id, environment, *, permit_renewal=True):
        from .native_alert_platform import ordinary_alert_realm

        require(type(operation_id) is str and _ID.fullmatch(operation_id)
                and ordinary_alert_realm(pair.client_type, environment), ERROR, 403)
        return await self._registered_alert(pair, operation_id, environment, permit_renewal=permit_renewal)

    async def registered_alert_event_evidence(self, pair, *, resolved=None):
        return await self._registered_alert(pair, None, None, resolved=resolved)

    async def _registered_ios(self, pair, operation_id, environment):
        require(pair.client_type == "ios", ERROR, 403)
        return await self._registered_alert(pair, operation_id, environment)

    async def _registered_alert(self, pair, operation_id, environment, *, permit_renewal=True, resolved=None):
        from .native_alert_platform import ordinary_alert_realm

        require(pair.client_type in ("ios", "macos") and (environment is None
                or ordinary_alert_realm(pair.client_type, environment)), ERROR, 403)
        attempt, path, verify = await self._context(pair, self._pair_key(pair), environment,
                                                    self._epoch, existing_only=True, resolved=resolved)
        original = await pair.hass.async_add_executor_job(_read_original, path, attempt.original, operation_id is None)
        await verify()
        require(original is not None and original["client_type"] == pair.client_type
                and ordinary_alert_realm(pair.client_type, original["apns_environment"])
                and (operation_id is None or original["operation_id"] == operation_id), ERROR, 403)
        attempt.original = original
        receipt = await self._status(attempt)
        await verify()
        # Exact profiled Mac pairs can refresh the original API-held proof
        # under the same signed operation, never via an Apple key replacement.
        # API revalidates the live protected install grant as well as Apple
        # evidence and returns no renewal authority when either is unavailable.
        if permit_renewal:
            receipt = await self._renew_evidence(attempt, receipt, verify)
            await verify()
        require(receipt["state"] == "registered" and receipt["expires_at_ms"] > self._wall_ms()
                and not self._retiring_original(self._pair_key(pair), original["operation_id"]), ERROR, 403)
        return attempt, receipt["expires_at_ms"], verify

    async def register(self, headers, *, operation_id, apple_proof):
        require(type(operation_id) is str and _ID.fullmatch(operation_id), "invalid_request")
        _closed(apple_proof, {"key_id_b64", "proof_b64"}, "invalid_request", 400)
        _b64(apple_proof["key_id_b64"], 32, 32)
        _b64(apple_proof["proof_b64"], 1, 10_000)
        pair = await self._transport_pair(headers)
        attempt = self._owned(pair, operation_id)
        _require_profile(pair.client_type, attempt.original["apns_environment"],
                         attempt.original.get("attestation_profile", _OMITTED))
        require(attempt.challenge is not None and attempt.owner_current()
                and self.service.monotonic() < attempt.deadline and self._wall_ms() < min(
                    attempt.wall_end, attempt.challenge["expires_at_ms"]), "native_transport_original_conflict", 409)
        digest = _digest(apple_proof)
        require(attempt.register_digest in (None, digest), "native_transport_original_conflict", 409)
        transcript = _registration_transcript(attempt.challenge, attempt.original)
        if attempt.signature is None:
            attempt.signature = _sign(attempt.key, transcript)
            attempt.register_digest = digest
        body = await self._post(attempt, "register", {"version": 1, "operation_id": operation_id,
            "core_public_key_spki_b64": base64.b64encode(attempt.spki).decode("ascii"),
            "core_signature_b64url": attempt.signature, "apple_proof": dict(apple_proof)})
        expected = _registration_receipt_fields(attempt)
        expected["transcript_sha256"] = hashlib.sha256(transcript).hexdigest()
        _closed(body, set(expected) | {"evidence_expires_at_ms"}, ERROR, 502)
        require(all(body[key] == value for key, value in expected.items())
                and safe_integer(body["evidence_expires_at_ms"], 1)
                and self._wall_ms() < body["evidence_expires_at_ms"], ERROR, 502)
        self._observe_alert_receipt(attempt.credentials.pair, attempt, "registered", body["evidence_expires_at_ms"])
        return dict(body)

    async def restore_evidence(self, headers, *, operation_id, apple_proof, restore_receipt=False):
        require(type(operation_id) is str and _ID.fullmatch(operation_id), "invalid_request")
        _closed(apple_proof, {"key_id_b64", "proof_b64"}, "invalid_request", 400)
        _b64(apple_proof["key_id_b64"], 32, 32)
        _b64(apple_proof["proof_b64"], 1, 10_000)
        pair = await self._transport_pair(headers)
        require(pair.client_type == "ios", ERROR, 403)
        pair_key = self._pair_key(pair)
        attempt, path, verify = await self._context(pair, pair_key, None, self._epoch, existing_only=True)
        original = await pair.hass.async_add_executor_job(_read_original, path, attempt.original, True)
        await verify()
        require(original is not None and original["operation_id"] == operation_id, ERROR, 403)
        attempt.original = original
        route = "restore-evidence"
        transcript = canonical([RESTORE_EVIDENCE_DOMAIN, "POST", PREFIX + route, operation_id,
                                original["pair_binding"], _digest(apple_proof)]).encode("utf-8")
        signature = await pair.hass.async_add_executor_job(_sign, attempt.key, transcript)
        await verify()
        result = await self._post(attempt, route, {"version": 1, "operation_id": operation_id,
            "core_public_key_spki_b64": base64.b64encode(attempt.spki).decode("ascii"),
            "core_signature_b64url": signature, "apple_proof": dict(apple_proof)}, restore_receipt=restore_receipt)
        await verify()
        _closed(result, {"version", "state", "receipt"} if restore_receipt else {"version", "state"}, ERROR, 502)
        require(result["state"] == "retained", ERROR, 502)
        original_receipt = result.get("receipt")
        if restore_receipt:
            expected = _registration_receipt_fields(attempt)
            _closed(original_receipt, set(expected) | {"transcript_sha256", "evidence_expires_at_ms"}, ERROR, 502)
            require(all(original_receipt[key] == value for key, value in expected.items())
                    and type(original_receipt["transcript_sha256"]) is str
                    and re.fullmatch(r"[a-f0-9]{64}", original_receipt["transcript_sha256"])
                    and safe_integer(original_receipt["evidence_expires_at_ms"], 1), ERROR, 502)
        receipt = await self._status(attempt)
        await verify()
        receipt = await self._renew_evidence(attempt, receipt, verify, lead_ms=_RESTORE_RENEWAL_LEAD_MS)
        await verify()
        require(receipt["state"] == "registered" and receipt["expires_at_ms"] > self._wall_ms()
                and not self._retiring_original(pair_key, operation_id), ERROR, 403)
        self._observe_alert_receipt(pair, attempt, "registered", receipt["expires_at_ms"], fresh_evidence=True)
        if restore_receipt:
            result = {**result, "receipt": {**original_receipt, "evidence_expires_at_ms": receipt["expires_at_ms"]}}
        return {**result, "expires_at_ms": receipt["expires_at_ms"]}

    async def retire(self, headers, *, operation_id):
        require(type(operation_id) is str and _ID.fullmatch(operation_id), "invalid_request")
        attempt = self._owned(await self._transport_pair(headers), operation_id, allow_retired=True)
        attempt.retired = True  # Never re-open locally on an ambiguous API result.
        pair = attempt.credentials.pair
        self._observe_alert_receipt(pair, attempt, "retired", None)
        result = await self._post(attempt, "retire", {"version": 1, "operation_id": operation_id,
                                                   "pair_binding": attempt.original["pair_binding"]})
        _closed(result, {"version", "state"}, ERROR, 502)
        require(result["state"] == "retired", ERROR, 502)
        return result
