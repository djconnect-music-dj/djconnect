"""Sign an already committed Ask DJ response for its ordinary paired device."""
from __future__ import annotations

import asyncio
import re

from .native_alert_platform import ordinary_alert_outbound_prefix
from .native_paired_transport import _closed, _digest, _sign
from .push_alert_recovery import reserve_alert_challenge
from .push_evidence import PushOutcome, ask_dj_correlation, confirmed_push_outcome
from .surface_push_contract import SurfacePushError, require
from .surface_push_wire import canonical, safe_integer

PREFIX = ordinary_alert_outbound_prefix("ask-dj", "ios")
UNCLAIMED = "ordinary_ask_dj_unclaimed"
_AUDIENCE = "djconnect-ordinary-ask-dj-outbound"
_DOMAIN = "DJC-ORDINARY-ASK-DJ-OUTBOUND-V1"
_ERROR = "ordinary_ask_dj_unavailable"
_CHALLENGE_MS = 5_000
_EVENT_MS = 300_000
_MAX_PENDING = 1024
_NONCE = re.compile(r"[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]\Z")


def _notification(history_revision, needs_confirmation, client_message_id, private_reply_expires_at):
    correlation = ask_dj_correlation(client_message_id)
    require(type(needs_confirmation) is bool and correlation is not None, _ERROR, 403)
    if private_reply_expires_at is not None:
        require(safe_integer(private_reply_expires_at, 1) and history_revision is None
                and not needs_confirmation, _ERROR, 403)
        return {"kind": "private_reply", "client_message_id": correlation}
    require(safe_integer(history_revision, 1), _ERROR, 403)
    return {"kind": "history", "history_revision": history_revision,
            "needs_confirmation": needs_confirmation, "client_message_id": correlation}


class OrdinaryAskDJProducer:
    """Prove one original to the relay without authorizing any notification."""

    def __init__(self, neutral):
        self.neutral = neutral
        self._publications = {}

    async def send_once(self, headers, runtime, *, device_id, owner_profile_id, created_at_ms,
                        history_revision, needs_confirmation, client_message_id,
                        private_reply_expires_at, is_current, client_type="ios"):
        from .native_installation_runtime import _loaded
        from .push import app_moment_recipient_binding

        notification = _notification(history_revision, needs_confirmation, client_message_id, private_reply_expires_at)
        neutral = self.neutral
        service = neutral.service
        now = neutral._wall_ms
        clock = service.monotonic
        epoch = neutral._epoch
        pair = neutral._alert_pair(headers, event=True)
        require(client_type in ("ios", "macos") and pair.client_type == client_type and pair.runtime is runtime
                and pair.device_id == device_id and isinstance(owner_profile_id, str)
                and bool(owner_profile_id), _ERROR, 403)
        pair_key = neutral._pair_key(pair)
        require(safe_integer(created_at_ms, 1), _ERROR, 403)
        expires_at_ms = (created_at_ms + _EVENT_MS if private_reply_expires_at is None
                         else private_reply_expires_at * 1000)
        require(safe_integer(expires_at_ms, 1) and 0 < expires_at_ms - created_at_ms <= _EVENT_MS
                and created_at_ms <= now() < expires_at_ms, _ERROR, 403)

        def owner():
            return app_moment_recipient_binding(
                service.hass, runtime, device_id, client_type, owner_profile_id=owner_profile_id,
            )

        binding = owner()
        require(binding is not None and pair.current() and is_current(), _ERROR, 403)
        # Recover only the read-only credential lookup across an explicitly
        # recognized cache write. Every later publication guard stays strict.
        resolved = await neutral.custody.credential_for_status_read(pair, lambda: neutral._alert_pair(headers, event=True))
        pair = resolved.pair
        require(neutral._epoch is epoch and neutral._pair_key(pair) == pair_key
                and owner() == binding and is_current(), _ERROR, 403)
        attempt, pair_end, verify_pair = await neutral.registered_alert_event_evidence(pair, resolved=resolved)
        credential = attempt.credentials.original
        install_id = credential[2]
        operation = attempt.original["operation_id"]
        require(attempt.original["owner_binding"] == _digest(
                    ["DJC-INSTALLATION-PAIRED-TRANSPORT-OWNER-V1", install_id, binding])
                and attempt.original["device_binding"] == _digest(
                    ["DJC-INSTALLATION-PAIRED-TRANSPORT-DEVICE-V1", install_id, client_type, device_id]),
                _ERROR, 403)
        original = {"version": 1, "ha_install_id": install_id,
                    "install_credential_id": attempt.credentials.credential_id,
                    "transport_operation_id": operation, "pairing_generation": attempt.original["pairing_generation"],
                    "profile_binding": binding, "device_id": device_id, "client_type": client_type,
                    "apns_environment": attempt.original["apns_environment"],
                    "created_at_ms": created_at_ms, "expires_at_ms": expires_at_ms, "notification": notification}
        wall_end = min(expires_at_ms, pair_end)
        deadline = clock() + (wall_end - now()) / 1000

        def guard():
            neutral.custody.selected()
            require(neutral._epoch is epoch and clock() < deadline and now() < wall_end and pair.current()
                    and not neutral._retiring_original(pair_key, operation) and owner() == binding
                    and attempt.owner_current() and _loaded(pair.entry) == credential and is_current(), _ERROR, 403)

        async def verify():
            guard()
            await verify_pair()
            guard()

        publication = (install_id, binding, client_type, device_id, notification["kind"],
                       history_revision if private_reply_expires_at is None else notification["client_message_id"])
        for key, until in tuple(self._publications.items()):
            if clock() >= until:
                del self._publications[key]
        require(publication not in self._publications, "ordinary_ask_dj_already_attempted", 409)
        require(len(self._publications) < _MAX_PENDING, _ERROR, 503)
        self._publications[publication] = deadline
        dispatched = False
        prefix = ordinary_alert_outbound_prefix("ask-dj", client_type)
        post = neutral.transport.post_ordinary_ask_dj

        async def dispatch():
            nonlocal dispatched
            reply = await reserve_alert_challenge(
                lambda: post("challenge", original, credential[1], guard=guard, deadline=deadline, client_type=client_type),
                verify=verify, deadline=deadline, clock=clock,
            )
            guard()
            if reply.status == 404 and reply.body == {"error": UNCLAIMED}:
                # This relay disposition is possible before a challenge only.
                # An uncertain dispatch must never reopen the legacy sender.
                raise SurfacePushError(UNCLAIMED, 404)
            require(reply.status == 200, _ERROR, 502)
            challenge = reply.body
            _closed(challenge, {"version", "audience", "original_sha256", "nonce", "deadline_ms"}, _ERROR, 502)
            nonce = challenge["nonce"]
            end = challenge["deadline_ms"]
            require(challenge["audience"] == _AUDIENCE and challenge["original_sha256"] == _digest(original)
                    and type(nonce) is str and _NONCE.fullmatch(nonce) and safe_integer(end, 1)
                    and now() < end <= min(wall_end, now() + _CHALLENGE_MS), _ERROR, 502)
            dispatch_deadline = min(deadline, clock() + (end - now()) / 1000)

            def dispatch_guard():
                guard()
                require(now() < end and clock() < dispatch_deadline, _ERROR, 403)

            transcript = canonical([_DOMAIN, "POST", prefix + "dispatch", challenge, original]).encode()
            await verify()
            dispatch_guard()
            signature = await pair.hass.async_add_executor_job(_sign, attempt.key, transcript)
            await verify()
            dispatch_guard()
            proof = {"version": 1, "original": original, "challenge": challenge, "core_signature_b64url": signature}
            dispatched = True
            try:
                result = await post("dispatch", proof, credential[1], guard=dispatch_guard, deadline=dispatch_deadline,
                                    client_type=client_type)
                guard()
                if result.status < 500:
                    return self._receipt(result)
            except SurfacePushError as error:
                if error.code != "surface_issuer_outcome_unknown":
                    raise
            await verify()
            result = await post("status", proof, credential[1], guard=guard, deadline=deadline, client_type=client_type)
            guard()
            return self._receipt(result)

        try:
            for index in range(3):
                receipt = await dispatch()
                retry_at = receipt.pop("retry_at_ms", None)
                if retry_at is None:
                    return receipt
                require(created_at_ms <= retry_at < expires_at_ms, _ERROR, 502)
                delay = max(0, retry_at - now()) / 1000
                if index == 2 or retry_at >= wall_end or clock() + delay >= deadline:
                    return receipt
                await asyncio.sleep(delay)
        finally:
            if not dispatched:
                self._publications.pop(publication, None)

    @staticmethod
    def _receipt(response):
        require(response.status == 200, _ERROR, 502)
        receipt = response.body
        fields = {"version", "state", "provider_status"}
        if isinstance(receipt, dict) and "retry_at_ms" in receipt:
            fields.add("retry_at_ms")
        _closed(receipt, fields, _ERROR, 502)
        require(type(receipt["version"]) is int and receipt["version"] == 1, _ERROR, 502)
        state = receipt["state"]
        status = receipt["provider_status"]
        outcome = confirmed_push_outcome(state, status)
        require(outcome is not None, _ERROR, 502)
        if "retry_at_ms" in receipt:
            require(outcome is PushOutcome.PROVIDER_REJECTED and (status == 429 or 500 <= status <= 599)
                    and safe_integer(receipt["retry_at_ms"], 1), _ERROR, 502)
        return dict(receipt)
