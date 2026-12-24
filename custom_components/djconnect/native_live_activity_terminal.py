"""Content-free terminal dispatch from one confirmed Activity and Session end."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import hashlib
import logging
import uuid

from .direct_rich_wire import require
from .persistence.sessions import ENDED, PersistentSession
from .push_evidence import PushChannel, PushOutcome, PushRoute, log_push_evidence

_LOGGER = logging.getLogger(__name__)
_UNAVAILABLE = "native_live_activity_terminal_unavailable"


@dataclass(eq=False, repr=False)
class ConfirmedActivityTarget:
    controller: object
    pair: object
    pair_scope: tuple
    display: dict
    original: dict
    consent: object
    manager: object
    broadcast: object
    owner: str
    clock_end: float
    retired: bool = False
    expiration: object = None
    updates: object = None
    subscription_retry: object = None

    def stop_updates(self):
        if self.subscription_retry is not None:
            self.subscription_retry.cancel()
            self.subscription_retry = None
        updates, self.updates = self.updates, None
        if updates is not None:
            updates.close()

    def close(self):
        if self.retired:
            return
        self.retired = True
        self.stop_updates()
        if self.expiration is not None:
            self.expiration.cancel()
        self.controller.ending.discard(self)
        self.pair.retire()
        for key in ("controller", "pair", "manager", "broadcast", "expiration"):
            setattr(self, key, None)

    def current(self):
        require(not self.retired and self.pair.current(), _UNAVAILABLE, 403)
        controller = self.controller
        controller._selected()
        require(controller.service.monotonic() < self.clock_end
            and controller.neutral._wall_ms() < self.original["original_activity_expires_at_ms"], _UNAVAILABLE, 403)


@dataclass(eq=False, repr=False)
class OriginalActivityEnd:
    target: ConfirmedActivityTarget
    owner_task: object = field(repr=False)
    operation_id: str
    captured_ms: int
    deadline_ms: int
    deadline: float
    released: bool = False

    def abandon(self, _task=None):
        if not self.released:
            if self.owner_task is not None:
                self.owner_task.remove_done_callback(self.abandon)
            self.owner_task = None
            self.target.close()

    def release(self, manager, active, terminal):
        target = self.target
        require(not self.released and asyncio.current_task() is self.owner_task
            and manager is target.manager and active.broadcast is target.broadcast
            and type(terminal) is PersistentSession and terminal.lifecycle_status == ENDED
            and terminal.session_id == target.display["session_id"] == active.session_id
            and terminal.owner_profile_id == target.owner, _UNAVAILABLE, 403)
        target.current()
        self.released = True
        self.owner_task.remove_done_callback(self.abandon)
        self.owner_task = None
        work = self.run()
        try:
            target.pair.hass.async_create_task(work)
        except BaseException:
            work.close()
            target.close()
            raise

    async def run(self):
        target = self.target
        try:
            await self._send()
        except asyncio.CancelledError:
            raise
        except Exception:
            # An optional sent-or-unknown terminal effect cannot restart.
            log_push_evidence(_LOGGER, PushChannel.LIVE_ACTIVITY, PushRoute.ACTIVITYKIT_END,
                              PushOutcome.UNKNOWN)
        finally:
            target.close()

    async def _send(self):
        from .live_activity_target_wire import activity_effect_receipt, end_request, end_signing_transcript
        from .native_live_activity_consent import live_activity_consent_generation
        from .native_paired_transport import _sign

        target = self.target
        controller, pair, original = target.controller, target.pair, target.original
        neutral = controller.neutral
        epoch = neutral._epoch
        wall_limit, mono_limit = self.deadline_ms, self.deadline

        def guard():
            target.current()
            require(self.released and neutral._epoch is epoch and controller.service.monotonic() < mono_limit
                and self.captured_ms <= neutral._wall_ms() < wall_limit, _UNAVAILABLE, 403)
            return True

        guard()
        attempt, evidence_expires, pair_current = await neutral.direct_activity_evidence(
            pair, original["transport_operation_id"], original["apns_environment"])
        require(attempt.original["owner_binding"] == original["owner_binding_sha256"]
            and attempt.original["device_binding"] == original["device_binding_sha256"], _UNAVAILABLE, 403)

        async def verify():
            guard()
            await pair_current()
            require(neutral._wall_ms() < evidence_expires, _UNAVAILABLE, 403)
            await live_activity_consent_generation(pair, service_current=guard, expected=target.consent)

        key, _store = await neutral._key(pair, attempt.credentials, verify, existing_only=True,
            activity_pair_binding=attempt.original["pair_binding"])
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
        spki = key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
        require(hashlib.sha256(spki).hexdigest() == original["role_core_key_thumbprint"], _UNAVAILABLE, 403)
        request = end_request(original, self.operation_id, captured_ms=self.captured_ms, deadline_ms=self.deadline_ms)
        transaction = neutral.transport.post_activity_end
        credential = attempt.credentials.original[1]
        reply = await transaction("challenge", request, credential, guard=guard, deadline=self.deadline)
        require(reply.status == 200 and type(reply.body) is dict, _UNAVAILABLE, 503)
        await verify()
        require(reply.body.get("deadline_ms", 0) <= evidence_expires, _UNAVAILABLE, 403)
        transcript = end_signing_transcript(original, self.operation_id, reply.body,
            captured_ms=self.captured_ms, deadline_ms=self.deadline_ms, now_ms=neutral._wall_ms())
        wall_limit = reply.body["deadline_ms"]
        mono_limit = min(mono_limit, controller.service.monotonic() + (wall_limit - neutral._wall_ms()) / 1000)
        result = await transaction("end", {"version": 1, "request": request,
            "challenge_id": reply.body["challenge_id"], "role_core_signature_b64url": _sign(key, transcript)},
            credential, guard=guard, deadline=mono_limit)
        outcome, provider_status = activity_effect_receipt(result, self.operation_id, _UNAVAILABLE)
        require(outcome is PushOutcome.PROVIDER_ACCEPTED, _UNAVAILABLE, 503)
        log_push_evidence(_LOGGER, PushChannel.LIVE_ACTIVITY, PushRoute.ACTIVITYKIT_END,
                          outcome, provider_status)


def capture_activity_end(manager, owner, session_id):
    """Reserve before existing DirectRich retirement; no remote side effects."""
    hass = getattr(manager, "_hass", None)
    if hass is None:
        return ()
    # Standalone sessions can end without loading the native installation and
    # transport dependencies. Only an already selected controller can send.
    service = hass.data.get("djconnect", {}).get("native_pair_enrollment")
    controller = getattr(service, "_live_activity_target", None)
    active = manager.current_active(owner)
    if controller is None or active is None or (session_id and active.session_id != session_id):
        return ()
    captured = []
    for locator, target in tuple(controller.confirmed.items()):
        if target.manager is not manager or target.owner != owner or target.broadcast is not active.broadcast:
            continue
        controller.confirmed.pop(locator)
        target.stop_updates()  # Negative fence before any Session/end await.
        try:
            target.current()
            controller._purpose(target.pair, target.display, target.original["operation_id"])
            wall = controller.neutral._wall_ms()
            mono = controller.service.monotonic()
            deadline_ms = min(wall + 15_000, target.original["original_activity_expires_at_ms"])
            deadline = min(mono + (deadline_ms - wall) / 1000, target.clock_end)
            task = asyncio.current_task()
            require(task is not None and not task.cancelling() and mono < deadline, _UNAVAILABLE, 403)
            end = OriginalActivityEnd(target, task, str(uuid.uuid4()), wall, deadline_ms, deadline)
            controller.ending.add(target)
            task.add_done_callback(end.abandon)
            captured.append(end)
        except Exception:
            target.close()
    return tuple(captured)


def release_activity_ends(manager, active, terminal, captured):
    for end in captured:
        try:
            end.release(manager, active, terminal)
        except Exception:
            end.abandon()


def abandon_activity_ends(captured):
    for end in captured:
        end.abandon()
