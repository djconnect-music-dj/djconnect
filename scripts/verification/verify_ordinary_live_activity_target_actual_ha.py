"""Actual HA loopback endpoint/SQLite/crypto; external API transport modeled."""
import asyncio
import base64
import hashlib
from types import SimpleNamespace
import uuid

import verify_direct_rich_http as direct
from verify_source_origin_http import SourceOriginLab, main
from custom_components.djconnect import direct_rich_runtime as rich, native_paired_transport as neutral
from custom_components.djconnect.direct_rich_wire import ACTIVITY_PROFILE, canonical, digest
from custom_components.djconnect.live_activity_target_wire import PREFIX, signing_transcripts
from custom_components.djconnect.native_pair_enrollment import KEY

TOKEN = "djci_" + "A" * 43
original_setup = direct.setup


async def setup(hass, config):
    result = await original_setup(hass, config)
    entry = hass.data["djconnect"]["owner-entry"].entry
    hass.config_entries.async_update_entry(entry, options={**entry.options, "djconnect_install_token": TOKEN})
    return result


def verify_signature(spki, signature, statement):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    from cryptography.hazmat.primitives.serialization import load_der_public_key

    raw = base64.urlsafe_b64decode(signature + "==")
    load_der_public_key(spki).verify(encode_dss_signature(int.from_bytes(raw[:32]),
        int.from_bytes(raw[32:])), statement, ec.ECDSA(hashes.SHA256()))


async def qualify(self, client, identity, headers):
    paired = {**headers, "X-DJConnect-Client-Type": "ios"}
    self.owner = {"client": client, "identity": identity, "headers": paired}
    await self.start()
    await self.step(1)
    await self.hass.async_block_till_done()
    rich.setup_service(self.hass)
    active = self.manager.current_active("profile-a")
    installation = self.hass.data["djconnect"][KEY]
    entry = installation.hass.data["djconnect"]["owner-entry"].entry
    install_id = {**entry.data, **entry.options}["ha_install_id"]
    assert install_id
    clock = installation._paired_transport._wall_ms
    neutral_original = neutral_challenge = neutral_spki = target_nonce = None
    target_calls = []
    raw_token = b"A" * 32

    async def modeled(origin, path, body, auth, *, guard, deadline):
        nonlocal neutral_original, neutral_challenge, neutral_spki, target_nonce
        assert origin == "https://api.djconnect.dev" and auth == {"Authorization": "Bearer " + TOKEN}
        guard()
        now = clock()
        if path.endswith("/resolve"):
            value = {"contract_version": 1, "install_credential_id": "lab-install", "ha_install_id": install_id}
        elif path == neutral.PREFIX + "challenge":
            neutral_original = body
            neutral_challenge = value = {"version": 1, "audience": neutral.AUDIENCE, "operation_id": body["operation_id"],
                "ha_install_id": install_id, "install_credential_id": "lab-install", "challenge_id": "fixture",
                "challenge_nonce": "A" * 43, "expires_at_ms": now + 60_000}
        elif path == neutral.PREFIX + "register":
            neutral_spki = base64.b64decode(body["core_public_key_spki_b64"])
            message = canonical([neutral.DOMAIN, "POST", path, neutral_challenge, neutral_original])
            verify_signature(neutral_spki, body["core_signature_b64url"], message)
            value = {key: neutral_original[key] for key in ("version", "operation_id", "pairing_generation",
                "core_key_thumbprint", "client_type", "apns_environment")}
            value.update(state="registered", audience=neutral.AUDIENCE, ha_install_id=install_id,
                install_credential_id="lab-install", transcript_sha256=hashlib.sha256(message).hexdigest(),
                evidence_expires_at_ms=now + 90_000)
        elif path == neutral.PREFIX + "status":
            assert neutral_spki is not None and body["operation_id"] == neutral_original["operation_id"]
            value = {"version": 1, "state": "registered", "expires_at_ms": now + 90_000}
        elif path == PREFIX + "challenge":
            target_calls.append("challenge")
            assert "apns_token" not in body and body["owner_binding_sha256"] == neutral_original["owner_binding"]
            target_nonce = value = {"version": 1, "challenge_id": str(uuid.uuid4()),
                "nonce_b64url": "A" * 43, "first_role": True, "original_sha256": digest(body),
                "deadline_ms": min(now + 4800, body["expires_at_ms"])}
        elif path == PREFIX + "confirm":
            target_calls.append("confirm")
            original = body["original"]
            role_spki = base64.b64decode(body["role_core_public_key_spki_b64"])
            assert neutral_spki != role_spki and bytes.fromhex(body["apns_token"]) == raw_token
            role_bytes, first_bytes = signing_transcripts(original, target_nonce, now_ms=now,
                paired_evidence_expires_ms=now + 90_000)
            verify_signature(role_spki, body["role_core_signature_b64url"], role_bytes)
            verify_signature(neutral_spki, body["neutral_core_signature_b64url"], first_bytes)
            value = {key: original[key] for key in ("activity_id", "presentation_id", "presentation_generation",
                "consent_generation", "apns_environment")}
            value.update(version=1, state="registered", token_role="live_activity_update",
                registration_operation_id=original["operation_id"], expires_at_ms=original["original_activity_expires_at_ms"])
        else:
            raise AssertionError(path)
        guard()
        return SimpleNamespace(status=200, body=value)

    installation.transport._post = modeled

    async def post(path, body, status=200):
        response = await client.post("/api/djconnect/v1/" + path, json=body, headers=paired)
        value = await response.json()
        assert response.status == status, (path, response.status, value.get("error"))
        assert response.headers["Cache-Control"] == "no-store"
        return value

    from custom_components.djconnect.native_pair_enrollment import _read_entry
    pair = installation._paired_transport._pair(paired)
    try:
        async with asyncio.timeout(12):
            while not _read_entry(self.hass.config.path(".storage", "core.config_entries"),
                                  pair.entry.entry_id, pair.coordinates):
                await asyncio.sleep(.2)
    finally:
        pair.retire()
    bootstrap = await post("push/native/paired-transport/bootstrap", {"version": 1})
    assert bootstrap == {"version": 1, "state": "ready"}
    neutral_offer = await post("push/native/paired-transport/challenge",
        {"version": 1, "apns_environment": "production"})
    transport_id = neutral_offer["original"]["operation_id"]
    await post("push/native/paired-transport/register", {"version": 1, "operation_id": transport_id,
        "apple_proof": {"key_id_b64": "QUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUE=", "proof_b64": "QQ=="}})
    consent_id = str(uuid.uuid4())
    await post("push/native/consent/live-activity", {"contract_version": 1, "enabled": True,
        "operation_id": consent_id, "expected_revision": 0})
    display = await post("session/rich/authorize", {**identity, "contract_version": 2,
        "profile_id": ACTIVITY_PROFILE, "operation_id": str(uuid.uuid4()), "session_id": active.session_id,
        "surface": "live_activity", "enabled": True, "os_snapshot_cache": True, "locked_display": True})
    target = {"contract_version": 1, "session_id": active.session_id, "purpose_id": display["purpose_id"],
        "original_authorize_request_sha256": display["request_sha256"], "consent_revision": 1,
        "transport_operation_id": transport_id, "activity_id": "synthetic-activity:", "presentation_id": "demo",
        "presentation_generation": "demo-generation", "apns_environment": "production", "platform": "ipados",
        "attributes_utf8_b64u": base64.urlsafe_b64encode(b'{"presentationID":"demo"}').decode().rstrip("="),
        "native_token_sha256": hashlib.sha256(raw_token).hexdigest(), "expected_registration_operation_id": None}
    offer = await post("push/native/live-activity/target/challenge", target)
    assert offer["original"]["consent_generation"] == consent_id
    confirm = {"contract_version": 1, "challenge_id": offer["challenge"]["challenge_id"], "apns_token": raw_token.hex(),
        "apple_proof": {"key_id_b64": base64.b64encode(b"A"*32).decode(),
            "public_key_spki_b64": base64.b64encode(b"S"*91).decode(), "assertion_b64": "QQ==", "bundle_version": "40564"}}
    await post("push/native/live-activity/target/confirm", confirm | {"apns_token": (b"B"*32).hex()}, 403)
    receipt = await post("push/native/live-activity/target/confirm", confirm)
    assert receipt["expires_at_ms"] == display["purpose_expires_at_ms"]
    await post("push/native/live-activity/target/confirm", confirm, 403)
    assert target_calls == ["challenge", "confirm"]
    return {"cases": ["actual_paired_HA_HTTP_neutral_bootstrap_challenge_register",
        "actual_locked_Activity_original_and_durable_consent",
        "actual_distinct_Core_P256_proofs_original_token_rejection_and_once_confirm"],
        "external_boundary": "modeled isolated API/Apple SDK; no provider dispatch or native device"}


direct.bootstrap.async_setup = setup
SourceOriginLab.qualify = qualify
asyncio.run(main())
