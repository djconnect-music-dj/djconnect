"""Actual ordinary paired HA registration and independent signed readback."""
import asyncio
import os
import sys
import uuid
from base64 import b64encode, urlsafe_b64decode, urlsafe_b64encode
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import (
    decode_dss_signature,
    encode_dss_signature,
)
from multidict import CIMultiDict

sys.path.insert(0, "/candidate/scripts/verification")
import verify_direct_rich_http as lab
from custom_components.djconnect import host_wake_operator_consent as operator
from custom_components.djconnect import host_wake_signed_host_runtime as selector
from custom_components.djconnect.direct_rich_runtime import KEY
from custom_components.djconnect.direct_rich_wire import BASE, canonical, digest
from custom_components.djconnect.host_wake_proxy_attempt import (
    role_resolve_request,
)
from custom_components.djconnect.host_wake_proxy_wire import request_sha256

previous_setup = lab.bootstrap.async_setup


def enc(raw):
    return urlsafe_b64encode(raw).decode().rstrip("=")


def file(data, name):
    path = Path("/lab") / name
    with path.open("xb") as out:
        os.chmod(path, 0o600)
        out.write(canonical(data))
    return str(path)


async def setup(hass, config):
    result = await previous_setup(hass, config)
    entry = hass.config_entries.async_get_entry("owner-entry")
    hass.config_entries.async_update_entry(entry, options={**entry.options,
        "djconnect_install_token": "djci_" + "A" * 43})
    return result


async def qualify(self, client, identity, headers):
    end = self.manager.async_end
    cases = []

    async def verify_before_end(*args, **kwargs):
        active = self.manager.current_active("profile-a")
        paired = {**headers, "X-DJConnect-Client-Type": "ios"}
        request = {"contract_version": 1, "operation_id": str(uuid.uuid4()),
            "device_id": identity["device_id"], "client_type": "ios", "session_id": active.session_id,
            "surface": "live_activity", "enabled": True, "os_snapshot_cache": True, "locked_display": True}
        initial = await client.post(BASE + "/authorize", headers=paired, json=request)
        assert initial.status == 200
        display = await initial.json()
        rich = self.hass.data["djconnect"][KEY]
        parent = rich.purposes[display["purpose_id"]]
        prepare = {name: request[name] for name in ("contract_version", "device_id", "client_type", "session_id", "surface")}
        prepare.update(operation_id=str(uuid.uuid4()), purpose_id=parent.original.purpose_id,
            target={"host_bundle_id": "dev.djconnect.ios", "installation_id": "fixture-installed-host"},
            platform="ios", apns_environment="sandbox",
            native_key_id_b64=b64encode(bytes(range(32))).decode(), native_token_sha256="b" * 64)
        handoff = {"contract_version": 1, "handoff_id": str(uuid.uuid4()), "prepare": prepare}
        scope = role_resolve_request(prepare, parent.context.pair, parent.original, parent.context)["scope"]
        signed_host = {"artifact_sha256": "a" * 64, "signed_environment_receipt_sha256": "c" * 64}
        hostfile = file({"purpose":"host-wake-signed-installations-v1", "revision":1,
            "expires_at_ms":operator.wire.utc_ms() + 60000,
            "installations":[{**{name: scope[name] for name in selector.ROLE_OWNER_BINDINGS},
                **prepare["target"], "platform": "ios", "apns_environment": "sandbox", **signed_host}]},
            "fixture-signed-host.json")
        api, core = (ec.generate_private_key(ec.SECP256R1()) for _ in range(2))
        install = operator._loaded(parent.context.pair.entry)[2]
        keyfile = file({"purpose": "host-wake-operator-consent-v1", "installation_id": install,
            "api_intake_origin": "https://fixture-protected-api.invalid",
            "api_verify_spki_b64url": enc(api.public_key().public_bytes(
                serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)),
            "core_signing_pkcs8_b64url": enc(core.private_bytes(serialization.Encoding.DER,
                serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))}, "fixture-consent-keys.json")
        with patch.dict(os.environ, {"DJCONNECT_HOST_WAKE_SIGNED_INSTALLATIONS_FILE": hostfile,
                "DJCONNECT_HOST_WAKE_OPERATOR_CONSENT_FILE": keyfile}):
            await selector.async_setup_signed_host_owner(self.hass)
            await operator.async_setup_operator_consent(self.hass)
        broker = rich.host_wake_operator_consent
        assert broker is not None

        queued = asyncio.Event()
        outgoing = []
        observed_roles = []
        actor = "fixture-independent-api-authorization"
        wire, api_wire = operator.wire, operator.api
        policy = {"selected_ha_origin_sha256": "e" * 64, "identity_policy_sha256": "f" * 64,
            "deployment_policy_sha256": "0" * 64}

        def signature(key, message):
            r, s = decode_dss_signature(key.sign(message, ec.ECDSA(hashes.SHA256())))
            return enc(r.to_bytes(32, "big") + s.to_bytes(32, "big"))

        def check_signature(key, encoded, message):
            raw = urlsafe_b64decode(encoded + "==")
            der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
            key.public_key().verify(der, message, ec.ECDSA(hashes.SHA256()))

        class Reply:
            status = 202

            def __init__(self, value):
                self.payload = canonical(value)
                self.headers = CIMultiDict({"Content-Type": "application/json", wire.REQUEST_SIGNATURE:
                    signature(api, b"DJC-HOST-WAKE-CONSENT-INTENT-ACK-V1\n" + self.payload)})
                self.content = self

            async def iter_chunked(self, _):
                yield self.payload

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                pass

        class Session:
            def __init__(self, **options):
                assert options["trust_env"] is options["auto_decompress"] is False

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                queued.set()

            def post(self, url, *, data, headers, allow_redirects, timeout):
                assert url == "https://fixture-protected-api.invalid" + wire.INTAKE_PATH
                assert not allow_redirects and timeout.total <= 5 and "Authorization" not in headers
                check_signature(core, headers[wire.RESPONSE_SIGNATURE], b"DJC-HOST-WAKE-CONSENT-INTENT-V1\n" + data)
                value = operator.decode_json(data)
                assert value["role_scope"] == scope and value["scope_sha256"] == digest(scope)
                assert value["original_generation"] == parent.generation and value["handoff_id"] == handoff["handoff_id"]
                outgoing.append(value)
                now = wire.utc_ms()
                return Reply({"version": wire.VERSION, "audience": wire.AUDIENCE,
                    "intent_request_sha256": sha256(data).hexdigest(),
                    "nonce": value["nonce"], "handoff_id": handoff["handoff_id"],
                    "authorization_id": actor, "accepted_at_ms": now})

        async def resolve(channel, route, body):
            channel._current()
            value = operator.decode_json(body)
            assert route == "authorization/resolve" and value["scope"] == scope
            observed_roles.append(route)
            channel.close()
            if len(observed_roles) == 1:
                return 503, canonical({"version": api_wire.VERSION, "success":False,
                    "error":"host_wake_authorization_unavailable"})
            return 200, canonical({"version": api_wire.VERSION, "resolution": "existing",
                "authorization_id": actor, "request_sha256": api_wire.request_hash(route, value),
                "scope_sha256": digest(scope), "original_authorization_issued_at_ms": parent.original.issued_ms,
                "original_authorization_expires_at_ms": parent.original.expires_ms, "max_original_purpose_ms": 3600000,
                "max_operations": 16, "max_reserved_sends": 8, "native_proof_kind": "app_attest_attestation",
                "registration_mode": "single_original_no_rotation", **policy})

        isolated = SimpleNamespace(ClientSession=Session, ClientTimeout=lambda **args: SimpleNamespace(**args),
            DummyCookieJar=object)
        with patch.object(operator, "aiohttp", isolated), patch.object(operator.HostWakeApiChannel, "post", resolve), \
                patch.object(operator, "_PROBE_DELAYS", (.025, .04)):
            original = asyncio.create_task(client.post(wire.PAIRED_PATH, headers=paired, json=handoff))
            try:
                await asyncio.wait_for(queued.wait(), 2)
                assert not original.done() and len(outgoing) == 1 and not observed_roles
                before = await client.post(wire.PAIRED_PATH.removesuffix("/handoff") + "/prepare",
                    headers=paired, json=prepare)
                assert before.status == 403 and not rich.host_wake_children.children
                now = operator.wire.utc_ms()
                nonce = enc(os.urandom(32))
                challenge = canonical({"version": wire.VERSION, "audience": wire.AUDIENCE,
                    "installation_id": install, "authorization_id": actor,
                    "handoff_id": handoff["handoff_id"], "prepare_request_sha256": request_sha256("prepare", prepare),
                    "scope_sha256": digest(scope), "signed_artifact_sha256": signed_host["artifact_sha256"],
                    "signed_environment_receipt_sha256": signed_host["signed_environment_receipt_sha256"],
                    "nonce": nonce, "issued_at_ms": now, "expires_at_ms": now + 8000})
                request_headers = {"Content-Type": "application/json", wire.REQUEST_SIGNATURE:
                    signature(api, b"DJC-HOST-WAKE-CONSENT-REQUEST-V1\n" + challenge)}
                response = await client.post(wire.PATH, headers=request_headers, data=challenge)
                assert response.status == 200
                body = await response.read()
                witness = await response.json()
                check_signature(core, response.headers[wire.RESPONSE_SIGNATURE],
                    b"DJC-HOST-WAKE-CONSENT-RESPONSE-V1\n" + body)
                assert witness["original_generation"] == parent.generation and witness["nonce"] == nonce
                assert witness["request_sha256"] == sha256(challenge).hexdigest()
                replay = await client.post(wire.PATH, headers=request_headers, data=challenge)
                assert replay.status == 403
                ready = await asyncio.wait_for(original, 2)
                assert ready.status == 200 and (await ready.json()) == {"contract_version":1,
                    "handoff_id":handoff["handoff_id"], "prepare_request_sha256": request_sha256("prepare", prepare),
                    "state":"role_ready"}
                assert observed_roles == ["authorization/resolve", "authorization/resolve"]
                after = await client.post(wire.PAIRED_PATH.removesuffix("/handoff") + "/prepare",
                    headers=paired, json={**prepare, "native_token_sha256": "f" * 64})
                assert after.status == 403
                cases.extend(("actual_HA_paired_intake_and_independent_signed_queue_ACK",
                    "actual_Core_signed_original_callback_and_replay_rejection",
                    "actual_Core_role_ready_after_independent_exact_role_selector_only"))
            finally:
                if not original.done():
                    original.cancel()
                await asyncio.gather(original, return_exceptions=True)
        assert not broker.pending and not rich.host_wake_children.children
        cases.append("no_live_child_or_queued_readback_after_original_task_ends")
        return await end(*args, **kwargs)

    with patch.object(self.manager, "async_end", side_effect=verify_before_end):
        receipt = await lab.qualify(self, client, identity, headers)
    return {**receipt, "cases": [*receipt["cases"], *cases],
        "classification": "CORE_PAIRED_OPERATOR_INTAKE_ACTUAL_HA_LOCAL_ONLY"}


lab.bootstrap.async_setup = setup
lab.SourceOriginLab.qualify = qualify
asyncio.run(lab.main())
