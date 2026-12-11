"""Fresh detached Watch witness from real Core pairing SQLite, local trial only."""
import asyncio
import base64
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time

from tests.test_watch_moment_owner import WatchMomentOwnerTests
from custom_components.djconnect.native_pair_enrollment import _durable_pair
from custom_components.djconnect.watch_moment_owner import _scope
from watch_ack_trial_signer import (
    ObservedWatchAck, WatchWitnessIssuer, issue_private_core_witness,
)

b64 = lambda part: base64.urlsafe_b64encode(part).decode().rstrip("=")
now_ms = lambda: time.time_ns() // 1_000_000


def raw_es256(der):
    if len(der) < 8 or der[0] != 0x30 or der[1] != len(der) - 2:
        raise ValueError("fixture signature")
    converted = bytearray()
    at = 2
    for _ in range(2):
        tag, size = der[at:at+2]
        integer = der[at+2:at+2+size]
        if tag != 2 or not 1 <= size <= 33 or not integer or integer[0] & 128:
            raise ValueError("fixture signature")
        converted.extend(int.from_bytes(integer).to_bytes(32))
        at += 2+size
    if at != len(der):
        raise ValueError("fixture signature")
    return bytes(converted)


async def issue(fixture_request):
    receipt = fixture_request["receipt"]
    assert receipt["installation"] == "SYNTHETIC-watch-installation"
    assert receipt["device"] == "djconnect-watchos-ABCDEF123458"
    ack = ObservedWatchAck(receipt["operation"], fixture_request["ack_registration"],
                           fixture_request["expected_token_sha256"], fixture_request["expected_owner_hash"],
                           fixture_request["expected_credential"], fixture_request["started_ms"],
                           fixture_request["ack_ms"])
    fixture = WatchMomentOwnerTests()
    await fixture.asyncSetUp()
    pair = None
    try:
        # The real D1 fixture returned this fresh ordinary ACK while mounting
        # only the protected write helper. Stock/public route is not extended.
        for saved in fixture.watch_runtime.push_status.values():
            saved.update(registration_id=ack.registration, push_environment="production")
        pair = fixture._pair()
        assert _scope(pair)[0].registration == ack.registration
        await _durable_pair(pair)
        pem = Path(fixture.temp.name) / "ephemeral-signing.key"
        subprocess.run(["openssl", "ecparam", "-genkey", "-noout", "-name", "prime256v1", "-out", pem],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        public = subprocess.check_output(["openssl", "ec", "-in", pem, "-pubout", "-outform", "DER"],
                                         stderr=subprocess.DEVNULL)
        assert public[-65] == 4
        jwk = {"kty": "EC", "crv": "P-256", "x": b64(public[-64:-32]), "y": b64(public[-32:])}
        issuer = WatchWitnessIssuer("local-core-ack-trial-key", "receiver-fixture", "incarnation-fixture",
                                    1, "d"*64, 1, receipt["expires_ms"])

        async def read(operation):
            assert operation == ack.operation
            return receipt, fixture_request["receipt_sha256"]

        async def reserve(prior, op, deadline):
            def write(tx):
                tx.execute("CREATE TABLE IF NOT EXISTS fixture_watch_claim (receipt TEXT PRIMARY KEY, op TEXT UNIQUE, expiry INTEGER)")
                if tx.fetchone("SELECT receipt FROM fixture_watch_claim WHERE receipt=?", (prior,)):
                    return False
                tx.execute("INSERT INTO fixture_watch_claim VALUES (?,?,?)", (prior, op, deadline))
                return True
            return await fixture.persistence.async_in_transaction(write)

        async def sign(pin, transcript):
            assert pin is issuer and pair.current()
            encoded = subprocess.check_output(["openssl", "dgst", "-sha256", "-sign", pem], input=transcript,
                                              stderr=subprocess.DEVNULL)
            return raw_es256(encoded)

        envelope = await issue_private_core_witness(pair, ack, fixture_request["claim_operation"], issuer=issuer,
            scope_capture=_scope, ensure_durable_pair=_durable_pair, read_protected_receipt=read,
            issuer_is_current=lambda pin, scope: pin is issuer and scope.installation == receipt["installation"],
            reserve_once=reserve, sign=sign, clock_ms=now_ms)
        assert envelope
        return {"envelope": envelope, "public_key": jwk}
    finally:
        if pair:
            pair.retire()
        await fixture.asyncTearDown()


if __name__ == "__main__":
    print(json.dumps(asyncio.run(issue(json.load(sys.stdin))), sort_keys=True))
