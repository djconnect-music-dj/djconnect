"""Authenticated private Relay composition for the stock native Watch routes."""
from abc import ABC, abstractmethod
import base64
from dataclasses import dataclass
import hashlib
import re
import secrets
import uuid

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils

from .const import DOMAIN
from .direct_rich_wire import canonical, digest, safe_integer
from .watch_moment_enrollment_port import WatchMomentEnrollmentPort, WatchMomentProtectedEnrollmentPeer
from .watch_moment_first_key import ROLE, WatchMomentNativeAdmission
from .watch_moment_owner import WatchMomentAuthority, WatchMomentEvidence, WatchMomentScope, WatchPreferenceEnrollment, _now_ms
from .watch_moment_pre_key_scope import WatchMomentPreKeyPin
from .watch_moment_protected_assembly import WatchMomentDeploymentAdmission
from .watch_moment_runtime import PROTECTED_WATCH_RELAY, ProtectedWatchRelay, VerifiedOwner, _matches
from .watch_preference_client import EnrolledWatchReceiver

AUDIENCE = "djconnect-watch-moment-private-actor-v1"
PROOF_DOMAIN = "DJC-WATCH-MOMENTS-CORE-MACHINE-PROOF-V1"
SNAPSHOT_DOMAIN = "DJC-WATCH-MOMENTS-OWNER-SNAPSHOT-V1"
SNAPSHOT_REQUEST_DOMAIN = "DJC-WATCH-MOMENTS-OWNER-SNAPSHOT-REQUEST-V1"
_HASH = re.compile(r"[a-f0-9]{64}")
_ID = re.compile(r"[A-Za-z0-9._~-]{1,160}")
_SIGNATURE = re.compile(r"[A-Za-z0-9_-]{86}")
_FIELDS = set((
    "version client_nonce installation credential_id machine_generation device_id pair_binding pair_generation profile_binding "
    "receiver incarnation epoch key_fingerprint registration_id apns_token_sha256 apns_environment "
    "protected_release_receipt_sha256 watch_build pre_key_issuer_sha256 pre_key_issuer_spki_b64 pre_key_issuer_generation "
    "preference issued_at_ms expires_at_ms ha_user_hash first_key_sha256 preference_accepted_at_ms"
).split())


def _match(pattern, value):
    return type(value) is str and pattern.fullmatch(value) is not None


def _b64url(value):
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


@dataclass(frozen=True, repr=False)
class Machine:
    installation: str
    credential_id: str
    generation: int
    receiver_audience: str
    expires_at_ms: int


@dataclass(frozen=True, repr=False)
class AcceptedSnapshot:
    deployment: WatchMomentDeploymentAdmission
    preference: WatchPreferenceEnrollment
    native: WatchMomentNativeAdmission | None
    evidence: WatchMomentEvidence | None


class BoundWatchRPC(ABC):
    """Protected programmatic binding selected by the product composition.

    No URL, ambient auth, HA configuration, client bearer or client token.
    Current selection and OFF/claim custody are owned by the real bound ports.
    """

    @abstractmethod
    def capture(self, pair, scope) -> Machine | None:
        """Resolve the actual enrolled machine/pair, independent of user input."""

    @abstractmethod
    def current(self, machine) -> bool:
        """Cheap authoritative revocation check for the protected machine."""

    @abstractmethod
    async def sign_machine(self, machine, transcript, guard) -> bytes:
        """Sign the exact machine proof, not with the Watch App Attest key."""

    @abstractmethod
    async def watch_owner_snapshot(self, proof, wire, guard) -> dict | None:
        """Exact named Relay read operation; response must be verified below."""

    @abstractmethod
    async def watch_enrollment(self, proof, action, wire, guard) -> dict | None:
        """Exact named Relay first-key/scope operation; never retry an effect."""

    @abstractmethod
    async def watch_publication(self, proof, action, wire, guard) -> dict | None:
        """Exact named Relay publication challenge or one-shot dispatch."""

    @abstractmethod
    def owner(self, snapshot) -> WatchMomentAuthority | None:
        """Exact enrolled receiver's durable preference, claim and publication ports."""

    async def persist_off(self, scope, intent):
        """Independent deny-only durable Core journal; must not read positive authority."""
        return False


async def machine_proof(binding, machine, action, request_hash, guard):
    guard()
    now = _now_ms()
    if (type(machine) is not Machine or not _match(_ID, machine.installation)
            or not _match(_ID, machine.credential_id) or not safe_integer(machine.generation, 1)
            or not safe_integer(machine.expires_at_ms, now + 1) or not _match(_HASH, request_hash)
            or action not in {"owner_snapshot", "native_challenge", "native_register", "native_status", "pre_key_scope",
                              "publication_challenge", "publication_dispatch"}):
        raise PermissionError("watch_relay_machine_unavailable")
    claims = {"version": 1, "installation": machine.installation, "credential_id": machine.credential_id,
              "machine_generation": machine.generation, "action": action, "request_sha256": request_hash,
              "issued_at_ms": now, "submit_before_ms": min(machine.expires_at_ms, now + 8_000)}
    signature = await binding.sign_machine(machine, canonical([PROOF_DOMAIN, AUDIENCE, ROLE, claims]), guard)
    guard()
    if type(signature) is not bytes or len(signature) != 64 or _now_ms() >= claims["submit_before_ms"]:
        raise PermissionError("watch_relay_machine_unavailable")
    return "v1." + _b64url(canonical(claims)) + "." + _b64url(signature)


def verify_snapshot(seal, *, public, machine, scope, nonce, started, now):
    """Closed Relay statement; the verifier key is external pinned authority."""
    try:
        if (type(seal) is not dict or set(seal) != {"payload", "signature_b64url"}
                or type(seal["payload"]) is not dict or set(seal["payload"]) != _FIELDS
                or not _match(_SIGNATURE, seal["signature_b64url"])):
            return None
        body = seal["payload"]
        raw = base64.urlsafe_b64decode(seal["signature_b64url"] + "==")
        if len(raw) != 64 or _b64url(raw) != seal["signature_b64url"]:
            return None
        der = utils.encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
        public.verify(der, canonical([SNAPSHOT_DOMAIN, body]), ec.ECDSA(hashes.SHA256()))
        issued, expires = body["issued_at_ms"], body["expires_at_ms"]
        signed_scope = WatchMomentScope(body["installation"], body["device_id"], body["pair_binding"],
            body["pair_generation"], body["profile_binding"], body["registration_id"], body["apns_environment"])
        if (not safe_integer(body["version"], 1) or body["version"] != 1
                or body["client_nonce"] != nonce or body["installation"] != machine.installation
                or body["credential_id"] != machine.credential_id
                or not safe_integer(body["machine_generation"], 1) or body["machine_generation"] != machine.generation
                or signed_scope != scope
                or not safe_integer(issued, max(1, started - 1000)) or not safe_integer(expires, now + 1)
                or not issued <= now < expires <= min(issued + 5_000, machine.expires_at_ms)):
            return None
        receiver = EnrolledWatchReceiver(machine.receiver_audience, scope.installation, body["receiver"],
            body["incarnation"], body["epoch"], body["key_fingerprint"])
        encoded = body["pre_key_issuer_spki_b64"]
        spki = base64.b64decode(encoded, validate=True)
        if base64.b64encode(spki).decode() != encoded or hashlib.sha256(spki).hexdigest() != body["pre_key_issuer_sha256"]:
            return None
        verifier_spki = public.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        if spki == verifier_spki or hashlib.sha256(verifier_spki).hexdigest() == receiver.key_fingerprint:
            return None
        pin = WatchMomentPreKeyPin(scope.installation, body["pre_key_issuer_generation"], spki,
                                  body["pre_key_issuer_sha256"], expires)
        generation_digest = hashlib.sha256(canonical([machine.installation, machine.credential_id, machine.generation])).digest()
        development = scope.apns_environment == "sandbox"
        admission = WatchMomentDeploymentAdmission("development" if development else "testflight", ROLE,
            str(uuid.UUID(bytes=generation_digest[:16], version=4)), scope, receiver, body["ha_user_hash"],
            body["apns_token_sha256"], body["protected_release_receipt_sha256"], body["watch_build"], pin, expires)
        if pin.public_key() is None or not admission.valid_at(now):
            return None
        preference = body["preference"]
        if (type(preference) is not dict or set(preference) != {"enabled", "sealed", "revision", "operation", "body_sha256"}
                or any(type(preference[flag]) is not int or preference[flag] not in (0, 1) for flag in ("enabled", "sealed"))
                or not safe_integer(preference["revision"])):
            return None
        enabled, sealed, revision = bool(preference["enabled"]), bool(preference["sealed"]), preference["revision"]
        operation, body_hash = preference["operation"], preference["body_sha256"]
        first_key, accepted = body["first_key_sha256"], body["preference_accepted_at_ms"]
        if revision == 0:
            if enabled or sealed or any(part is not None for part in (operation, body_hash, first_key, accepted)):
                return None
        elif (not _match(_ID, operation) or not _match(_HASH, body_hash)
                or (first_key is not None and not _match(_HASH, first_key))
                or (accepted is not None and (not safe_integer(accepted, 1) or accepted > issued))):
            return None
        local = WatchPreferenceEnrollment(scope, receiver, revision, sealed, expires)
        native = evidence = None
        if enabled and not sealed and accepted is not None:
            native = WatchMomentNativeAdmission(scope, receiver, body["ha_user_hash"], body["apns_token_sha256"],
                body["protected_release_receipt_sha256"], body["watch_build"], "development" if development else "production",
                revision, operation, body_hash, expires)
            if first_key:
                evidence = WatchMomentEvidence(scope, receiver, body["ha_user_hash"], body["apns_token_sha256"],
                    body["protected_release_receipt_sha256"], first_key, revision, operation, body_hash, accepted,
                    enabled, sealed, expires)
        return AcceptedSnapshot(admission, local, native, evidence)
    except (InvalidSignature, ValueError, TypeError, AttributeError):
        return None


class _VerifiedSnapshotOwner(WatchMomentAuthority):
    """Keep admission observations on the signed snapshot, not port claims."""

    def __init__(self, snapshot, delegate, publication):
        self.snapshot, self.delegate, self.publication = snapshot, delegate, publication

    def current_evidence(self, scope):
        return self.snapshot.evidence if scope == self.snapshot.deployment.scope else None

    def preference_enrollment(self, scope):
        return self.snapshot.preference if _matches(self.snapshot.deployment, scope) else None

    async def claim_once(self, *args):
        return await self.delegate.claim_once(*args)

    async def challenge(self, event):
        return await self.publication(self.snapshot, "publication_challenge", event)

    async def dispatch(self, command):
        return await self.publication(self.snapshot, "publication_dispatch", command)

    async def sign_publication(self, *args):
        return await self.delegate.sign_publication(*args)

    async def stage_preference(self, *args):
        return await self.delegate.stage_preference(*args)

    def preference_is_current(self, *args):
        return self.delegate.preference_is_current(*args)

    async def sign_preference(self, *args):
        return await self.delegate.sign_preference(*args)

    async def post_preference(self, *args):
        return await self.delegate.post_preference(*args)


class SnapshotVerifiedWatchRelay(ProtectedWatchRelay, WatchMomentProtectedEnrollmentPeer):
    """Binding from a genuinely sealed Relay observation to scoped Watch ports."""

    def __init__(self, hass, binding, public_key_spki):
        if not isinstance(binding, BoundWatchRPC):
            raise TypeError("protected_watch_rpc_required")
        key = serialization.load_der_public_key(public_key_spki)
        if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
            raise ValueError("watch_owner_snapshot_key_invalid")
        self.hass = hass
        self.binding, self.public = binding, key
        self.records = {}
        self.enrollment = WatchMomentEnrollmentPort(self)

    def _record(self, selector):
        now = _now_ms()
        for scope, (machine, state, _) in tuple(self.records.items()):
            if not state.deployment.valid_at(now) or self.binding.current(machine) is not True:
                self.records.pop(scope, None)
        matching = [row for row in self.records.values() if _matches(row[1].deployment, selector)]
        return matching[0] if len(matching) == 1 else None

    def resolve(self, hass, identity):
        row = self._record(identity) if hass is self.hass else None
        return row[2] if row else None

    async def refresh(self, hass, pair, scope, guard):
        if hass is not self.hass:
            return
        machine = self.binding.capture(pair, scope)
        self.records.pop(scope, None)
        if type(machine) is not Machine or machine.installation != scope.installation:
            return
        def current():
            guard()
            if self.binding.current(machine) is not True:
                raise PermissionError("watch_relay_machine_unavailable")
        current()
        started = _now_ms()
        nonce = _b64url(secrets.token_bytes(32))
        original = {"version": 1, "device_id": scope.device, "client_nonce": nonce}
        action = "owner_snapshot"
        request_hash = digest([SNAPSHOT_REQUEST_DOMAIN, AUDIENCE, ROLE, action, original])
        proof = await machine_proof(self.binding, machine, action, request_hash, current)
        seal = await self.binding.watch_owner_snapshot(proof, canonical(original).decode("utf-8"), current)
        current()
        accepted = verify_snapshot(seal, public=self.public, machine=machine, scope=scope,
                                   nonce=nonce, started=started, now=_now_ms())
        if accepted is None:
            return
        delegate = self.binding.owner(accepted)
        if not isinstance(delegate, WatchMomentAuthority) or len(self.records) >= 64:
            return
        current()
        self.records[scope] = (machine, accepted,
            VerifiedOwner(accepted.deployment, _VerifiedSnapshotOwner(accepted, delegate, self.publish),
                          self.enrollment, self.enrollment))

    async def publish(self, snapshot, action, body):
        row = self._record(snapshot.deployment.scope)
        if row is None or row[1] is not snapshot or snapshot.evidence is None:
            return None
        machine = row[0]

        def current():
            if self._record(snapshot.deployment.scope) is not row:
                raise PermissionError("watch_relay_machine_unavailable")

        wire = canonical(body)
        if not 0 < len(wire) <= 16_384:
            return None
        request_hash = digest(["DJC-WATCH-MOMENTS-PRIVATE-ACTOR-V1", AUDIENCE, ROLE, action, body])
        proof = await machine_proof(self.binding, machine, action, request_hash, current)
        response = await self.binding.watch_publication(proof, action, wire.decode("utf-8"), current)
        current()
        return response if type(response) is dict else None

    async def stage_unavailable_off(self, hass, scope, intent):
        if hass is not self.hass or intent.enabled is not False:
            return False
        return await self.binding.persist_off(scope, intent) is True

    def current_admission(self, scope):
        row = self._record(scope)
        return row[1].native if row else None

    def issuer_is_current(self, pin, admission):
        row = self._record(admission.scope)
        return bool(row and row[1].native == admission and row[1].deployment.pre_key_pin == pin)

    async def exchange(self, *, audience, role, action, request_sha256, body, admission, guard):
        row = self._record(admission.scope)
        if row is None or row[1].native != admission or audience != AUDIENCE or role != ROLE:
            return None
        machine = row[0]
        def current():
            guard()
            if self._record(admission.scope) is not row:
                raise PermissionError("watch_relay_machine_unavailable")
        proof = await machine_proof(self.binding, machine, action, request_sha256, current)
        response = await self.binding.watch_enrollment(proof, action, body.decode("utf-8"), current)
        current()
        return response


def bind_stock_watch_relay(hass, binding, owner_snapshot_spki):
    """Attach a provisioned product transport, not a client-facing setting."""
    domain = hass.data.setdefault(DOMAIN, {})
    if hass.is_stopping or PROTECTED_WATCH_RELAY in domain:
        return None
    relay = SnapshotVerifiedWatchRelay(hass, binding, owner_snapshot_spki)
    domain[PROTECTED_WATCH_RELAY] = relay
    return relay
