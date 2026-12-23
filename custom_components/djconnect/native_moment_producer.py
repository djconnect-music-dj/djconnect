"""Ordinary native Apple pairing proof for a committed proactive Moment.

The App Moment publisher selects this producer only for an ordinary claim.
Central API qualification stays separate from the local publication proof.
"""
from __future__ import annotations

import asyncio
import base64
import re

from .native_installation_runtime import _loaded
from .native_paired_transport import _closed, _digest, _sign_raw
from .push_alert_recovery import reserve_alert_challenge
from .push_evidence import PushOutcome, confirmed_push_outcome
from .surface_push_contract import SurfacePushError, require
from .surface_push_wire import safe_integer

_AUDIENCE = "djconnect-moment-outbound-paired-transport"
_MAC_AUDIENCE = "djconnect-moment-outbound-paired-transport-macos"
_ERROR = "portable_moment_unavailable"
_CHALLENGE_LIFETIME_MS = 5_000
_MOMENT_LIFETIME_MS = 300_000
_MAX_IN_FLIGHT_AND_RECENT = 1024


class PortableAppMomentProducer:
    """Prove the exact Core publication once for the enrolled Apple recipient."""

    def __init__(self, neutral):
        self.neutral = neutral
        self._publications = {}

    async def send_once(self, runtime, device_id, publication, verify_original, *, client_type="ios"):
        from .push import app_moment_recipient_binding
        from .session_runtime import WatchMomentPublication

        require(type(publication) is WatchMomentPublication and client_type in ("ios", "macos"), _ERROR, 403)
        audience = _MAC_AUDIENCE if client_type == "macos" else _AUDIENCE
        neutral = self.neutral
        service = neutral.service
        epoch = neutral._epoch
        recipient = neutral.registered_alert_recipient(runtime, device_id, client_type)
        require(recipient is not None, _ERROR, 403)

        def owner_binding():
            return app_moment_recipient_binding(
                service.hass, runtime, device_id, client_type, owner_profile_id=publication.owner_profile_id,
            )

        binding = owner_binding()
        require(binding is not None, _ERROR, 403)
        require(safe_integer(publication.created_at_ms, 1) and safe_integer(publication.expires_at_ms, 1)
                and 0 < publication.expires_at_ms - publication.created_at_ms <= _MOMENT_LIFETIME_MS
                and publication.created_at_ms <= neutral._wall_ms() + _CHALLENGE_LIFETIME_MS
                and neutral._wall_ms() < publication.expires_at_ms, _ERROR, 403)
        require(await verify_original() is True
                and neutral.registered_alert_recipient(runtime, device_id, client_type) is recipient
                and owner_binding() == binding, _ERROR, 403)
        recipient, attempt, pair_expires_at_ms, verify_pair = await neutral.verify_committed_alert_recipient(recipient)
        pair = recipient.pair
        credential = attempt.credentials.original
        install_id = credential[2]
        event = publication.envelope(ha_install_id=install_id, ha_user_hash=binding, device_id=device_id)
        require(attempt.original["owner_binding"] == _digest(
                    ["DJC-INSTALLATION-PAIRED-TRANSPORT-OWNER-V1", install_id, binding])
                and attempt.original["device_binding"] == _digest(
                    ["DJC-INSTALLATION-PAIRED-TRANSPORT-DEVICE-V1", install_id, client_type, device_id]),
                _ERROR, 403)
        body = {"version": 1, "event": event, "transport_operation_id": recipient.operation_id}
        expires_at_ms = min(publication.expires_at_ms, recipient.expires_at_ms, pair_expires_at_ms)
        remaining = (expires_at_ms - neutral._wall_ms()) / 1000
        deadline = min(recipient.deadline, service.monotonic() + remaining)

        def guard():
            require(neutral._epoch is epoch and service.monotonic() < deadline
                    and neutral._wall_ms() < expires_at_ms
                    and neutral.registered_alert_recipient(runtime, device_id, client_type) is recipient
                    and attempt.owner_current() and _loaded(pair.entry) == credential
                    and owner_binding() == binding, _ERROR, 403)

        async def verify():
            guard()
            await verify_pair()
            guard()
            current = await verify_original()
            guard()
            return current is True

        # A retry cannot reopen a send after timeout, cancellation or loss of
        # the receipt. The API independently enforces this across restarts.
        publication_key = (install_id, client_type, device_id, publication.event_id)
        for key, until in tuple(self._publications.items()):
            if service.monotonic() >= until:
                del self._publications[key]
        require(publication_key not in self._publications, "portable_moment_already_attempted", 409)
        require(len(self._publications) < _MAX_IN_FLIGHT_AND_RECENT, _ERROR, 503)
        self._publications[publication_key] = service.monotonic() + _MOMENT_LIFETIME_MS / 1000
        dispatched = False

        async def verify_reservation():
            require(await verify(), _ERROR, 403)

        async def dispatch():
            nonlocal dispatched
            reply = await reserve_alert_challenge(
                lambda: neutral.transport.post_portable_moment(
                    "challenge", body, credential[1], guard=guard, deadline=deadline, client_type=client_type,
                ),
                verify=verify_reservation, deadline=deadline, clock=service.monotonic,
            )
            guard()
            require(reply.status == 200, _ERROR, 502)
            challenge = reply.body
            _closed(challenge, {"version", "event_sha256", "challenge", "deadline_ms", "pairing_generation",
                                "transport_operation_id", "audience"}, _ERROR, 502)
            end = challenge["deadline_ms"]
            nonce = challenge["challenge"]
            require(challenge["event_sha256"] == _digest(event)
                    and challenge["transport_operation_id"] == recipient.operation_id
                    and challenge["pairing_generation"] == attempt.original["pairing_generation"]
                    and challenge["audience"] == audience and safe_integer(end, 1)
                    and neutral._wall_ms() < end <= min(expires_at_ms, neutral._wall_ms() + _CHALLENGE_LIFETIME_MS)
                    and type(nonce) is str and re.fullmatch(r"[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]", nonce),
                    _ERROR, 502)
            dispatch_deadline = min(deadline, service.monotonic() + (end - neutral._wall_ms()) / 1000)

            def dispatch_guard():
                guard()
                require(service.monotonic() < dispatch_deadline and neutral._wall_ms() < end, _ERROR, 403)

            async def sign(transcript):
                return await pair.hass.async_add_executor_job(_sign_raw, attempt.key, transcript)

            try:
                signature = await publication.sign_core_challenge(
                    audience=audience, challenge=nonce, action="send", deadline_ms=end, ha_install_id=install_id,
                    ha_user_hash=binding, device_id=device_id, verify_current=verify, sign=sign,
                )
            except (TimeoutError, PermissionError, ValueError):
                raise SurfacePushError(_ERROR, 403) from None
            dispatch_guard()
            dispatched = True
            sent = await neutral.transport.post_portable_moment(
                "dispatch", {**body, "challenge": nonce, "deadline_ms": end,
                             "pairing_generation": attempt.original["pairing_generation"],
                             "signature": base64.urlsafe_b64encode(signature).decode("ascii").rstrip("=")},
                credential[1], guard=dispatch_guard, deadline=dispatch_deadline, client_type=client_type,
            )
            guard()
            receipt = sent.body
            _closed(receipt, {"event_id", "state", "provider_status", "expires_at_ms", "retry_at_ms"}, _ERROR, 502)
            require(sent.status == 200 and receipt["event_id"] == publication.event_id
                    and type(receipt["expires_at_ms"]) is int
                    and receipt["expires_at_ms"] == publication.expires_at_ms, _ERROR, 502)
            return receipt

        try:
            for index in range(3):
                receipt = await dispatch()
                outcome = confirmed_push_outcome(receipt["state"], receipt["provider_status"])
                if outcome in (PushOutcome.PROVIDER_ACCEPTED, PushOutcome.PROVIDER_REJECTED):
                    require(receipt["retry_at_ms"] is None, _ERROR, 502)
                    return dict(receipt)

                status, retry_at = receipt["provider_status"], receipt["retry_at_ms"]
                require(receipt["state"] == "retryable" and type(status) is int
                        and (status == 429 or 500 <= status <= 599)
                        and safe_integer(retry_at, publication.created_at_ms)
                        and retry_at < publication.expires_at_ms, _ERROR, 502)
                delay = max(0, retry_at - neutral._wall_ms()) / 1000
                if index == 2 or service.monotonic() + delay >= deadline or retry_at >= expires_at_ms:
                    return {**receipt, "state": PushOutcome.PROVIDER_REJECTED, "retry_at_ms": None}
                await asyncio.sleep(delay)
        finally:
            if not dispatched:
                self._publications.pop(publication_key, None)
