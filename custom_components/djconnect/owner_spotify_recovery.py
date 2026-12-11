"""Owner-authenticated preparation for recovering an existing Spotify backend.

This transport registers no routes by itself and cannot write a ConfigEntry.
An eventual staged writer must separately prove native HA commit semantics.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
import hmac
import json
import re
import secrets
import time
from urllib.parse import urlsplit

from aiohttp import ClientTimeout

from .spotify_oauth import (
    SPOTIFY_TOKEN_URL, build_authorize_url, build_redirect_uri, create_code_verifier,
)

_SPOTIFY_ME = "https://api.spotify.com/v1/me"
_LIFETIME = 180
_BOUNDED = 32768
_CLIENT = re.compile(r"[0-9a-fA-F]{32}")
_STATE = re.compile(r"[A-Za-z0-9_-]{43}")
_ACCOUNT = re.compile(r"[A-Za-z0-9_-]{1,128}")
_PROVIDER = "spotify_direct"


class RecoveryDenied(ValueError):
    """Fixed error category. Never include provider payloads or secrets."""


@dataclass(frozen=True)
class Binding:
    installation: str
    profile: str
    account: str
    client_id: str
    revision: str
    scopes: frozenset[str]
    provider: str
    existing_spotify_account: str = ""
    profile_active: bool = True
    account_active: bool = True
    matching_owners: int = 0
    profile_account_links: int = 1


@dataclass(frozen=True)
class Grant:
    spotify_account: str
    display_name: str
    scopes: frozenset[str]
    refresh_token: str = field(repr=False)


@dataclass
class _Intent:
    identity: Binding
    connection: object = field(repr=False)
    owner_id: str
    deadline: float
    verifier: str = field(repr=False)
    redirect: str
    in_exchange: bool = False
    used: bool = False
    grant: Grant | None = field(default=None, repr=False)


def _external_redirect(url: str) -> str:
    words = urlsplit(url)
    if (words.scheme != "https" or not words.hostname or words.username is not None
            or words.password is not None or words.path not in ("", "/")
            or words.query or words.fragment):
        raise RecoveryDenied("configured_https_origin_required")
    return build_redirect_uri(url)


def _owner(connection) -> str:
    user = getattr(connection, "user", None)
    if (user is None or getattr(user, "is_owner", None) is not True
            or getattr(user, "is_admin", None) is not True
            or getattr(user, "is_active", None) is not True
            or not isinstance(user.id, str) or not user.id):
        raise RecoveryDenied("ha_owner_required")
    return user.id


def _binding(value: Binding | None, profile: str) -> Binding:
    if (value is None or value.profile != profile
            or not value.installation or not value.profile or not value.account or not value.revision
            or not value.profile_active or not value.account_active or value.provider != _PROVIDER
            or value.profile_account_links != 1 or not _CLIENT.fullmatch(value.client_id)
            or not value.scopes or (value.existing_spotify_account and not _ACCOUNT.fullmatch(value.existing_spotify_account))):
        raise RecoveryDenied("exact_existing_binding_required")
    if value.matching_owners != 0:
        raise RecoveryDenied("provider_owner_or_conflict_exists")
    return value


class OwnerSpotifyRecovery:
    """In-memory, per-profile and per-authenticated-connection preparation."""

    def __init__(self, lookup: Callable[[str], Binding | None], exchange, *,
                 external_origin: str, now=time.monotonic):
        self.lookup = lookup
        self.exchange = exchange
        self.redirect = _external_redirect(external_origin)
        self.now = now
        self.lock = asyncio.Lock()
        self.by_state = {}
        self.by_receipt = {}

    def _expire(self, state, receipt):
        self.by_state.pop(state, None)
        self.by_receipt.pop(receipt, None)

    def _prune(self):
        for records in (self.by_state, self.by_receipt):
            for key, intent in tuple(records.items()):
                if not intent.in_exchange and intent.deadline <= self.now():
                    del records[key]

    def _recheck(self, attempt):
        if (_binding(self.lookup(attempt.identity.profile), attempt.identity.profile) != attempt.identity
                or attempt.deadline <= self.now()):
            raise RecoveryDenied("binding_changed_or_expired")

    async def begin(self, connection, profile: str, *, consent: bool) -> dict:
        owner = _owner(connection)
        if consent is not True:
            raise RecoveryDenied("explicit_owner_intent_required")
        async with self.lock:
            self._prune()
            identity = _binding(self.lookup(profile), profile)
            pending = (*self.by_state.values(), *self.by_receipt.values())
            if len(pending) >= 16 or any(a.identity.profile == profile for a in pending):
                raise RecoveryDenied("repair_in_progress")
            state, receipt = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            verifier = create_code_verifier()
            self.by_state[state] = attempt = _Intent(
                identity, connection, owner, self.now() + _LIFETIME, verifier, self.redirect,
            )
            self.by_receipt[receipt] = attempt
            # Explicit expiry drops the raw fresh grant even if the tab is abandoned.
            asyncio.get_running_loop().call_later(_LIFETIME, self._expire, state, receipt)
        auth = build_authorize_url(identity.client_id, self.redirect, " ".join(sorted(identity.scopes)), state, verifier)
        return {"receipt": receipt, "authorize_url": auth + "&show_dialog=true"}

    async def receive_oauth(self, *, state: str, code: str) -> None:
        if not _STATE.fullmatch(state) or not code or len(code) > 2048:
            raise RecoveryDenied("oauth_callback_refused")
        async with self.lock:
            self._prune()
            attempt = self.by_state.pop(state, None)
            if attempt is None or attempt.used:
                raise RecoveryDenied("oauth_callback_refused")
            self._recheck(attempt)
            attempt.used = attempt.in_exchange = True
        try:
            grant = await self.exchange(attempt.identity, code, attempt.verifier, attempt.redirect)
            if not _ACCOUNT.fullmatch(grant.spotify_account) or not attempt.identity.scopes.issubset(grant.scopes):
                raise RecoveryDenied("fresh_spotify_identity_required")
            expected = attempt.identity.existing_spotify_account
            if expected and not hmac.compare_digest(expected, grant.spotify_account):
                raise RecoveryDenied("spotify_account_mismatch")
            async with self.lock:
                self._recheck(attempt)
                attempt.grant = grant
        finally:
            async with self.lock:
                attempt.in_exchange = False
                attempt.verifier = ""

    def _receipt_for(self, connection, receipt: str):
        actor = _owner(connection)
        self._prune()
        attempt = self.by_receipt.get(receipt)
        if attempt is None or attempt.connection is not connection or attempt.owner_id != actor:
            raise RecoveryDenied("owner_session_receipt_required")
        self._recheck(attempt)
        return attempt

    async def inspect(self, connection, receipt: str) -> dict:
        async with self.lock:
            attempt = self._receipt_for(connection, receipt)
            if attempt.grant is None:
                return {"status": "spotify_authorization_pending_or_denied"}
            return {
                "status": "confirmation_required", "profile": attempt.identity.profile,
                "spotify_account": attempt.grant.spotify_account,
                "spotify_display_name": attempt.grant.display_name,
                "previous_account_independently_verified": bool(attempt.identity.existing_spotify_account),
            }

    async def take_confirmed(self, connection, receipt: str, *,
                             confirmed_spotify_account: str, approve: bool) -> tuple[Binding, Grant]:
        """Internal only. Never serialize this result or call a writer from a public callback."""
        async with self.lock:
            attempt = self._receipt_for(connection, receipt)
            if (approve is not True or attempt.grant is None
                    or not _ACCOUNT.fullmatch(confirmed_spotify_account)
                    or not hmac.compare_digest(attempt.grant.spotify_account, confirmed_spotify_account)):
                raise RecoveryDenied("exact_fresh_account_confirmation_required")
            del self.by_receipt[receipt]
            return attempt.identity, attempt.grant


class SpotifyFreshAccount:
    """Read only Spotify /me after a fresh PKCE grant, no redirect or response-body logs."""

    def __init__(self, session):
        self.session = session

    @staticmethod
    async def _json(response):
        if response.status != 200:
            raise RecoveryDenied("spotify_provider_rejected")
        payload = bytearray()
        async for part in response.content.iter_chunked(4096):
            payload.extend(part)
            if len(payload) > _BOUNDED:
                raise RecoveryDenied("spotify_provider_rejected")
        result = json.loads(payload)
        if not isinstance(result, dict):
            raise RecoveryDenied("spotify_provider_rejected")
        return result

    async def __call__(self, identity, code, verifier, redirect):
        try:
            data = {"grant_type": "authorization_code", "client_id": identity.client_id,
                    "code": code, "code_verifier": verifier, "redirect_uri": redirect}
            async with self.session.post(SPOTIFY_TOKEN_URL, data=data, allow_redirects=False,
                                         timeout=ClientTimeout(total=12)) as response:
                token = await self._json(response)
            access, refresh, scope = (token.get(key) for key in ("access_token", "refresh_token", "scope"))
            if (not all(isinstance(value, str) and value for value in (access, refresh, scope))
                    or not str(token.get("token_type", "")).casefold() == "bearer"
                    or len(access) > 4096 or len(refresh) > 4096
                    or not re.fullmatch(r"[!-~]+", access)):
                raise RecoveryDenied("fresh_spotify_token_required")
            scopes = frozenset(scope.split())
            if not identity.scopes.issubset(scopes):
                raise RecoveryDenied("fresh_spotify_scope_required")
            async with self.session.get(_SPOTIFY_ME, headers={"Authorization": "Bearer " + access},
                                        allow_redirects=False, timeout=ClientTimeout(total=12)) as response:
                body = await self._json(response)
            account = body.get("account_id")
            if not isinstance(account, str) or not _ACCOUNT.fullmatch(account):
                raise RecoveryDenied("fresh_spotify_identity_required")
            display = body.get("display_name")
            display = "".join(c for c in display if c.isprintable())[:120] if isinstance(display, str) else ""
            return Grant(account, display, scopes, refresh)
        except RecoveryDenied:
            raise
        except Exception:
            raise RecoveryDenied("spotify_provider_unavailable") from None


def register_owner_preparation_websocket(hass, controller) -> None:
    """Register only preparation, not confirmation or config writes.

    Call from an opt-in authenticated setup adapter, not generic app pairing.
    A browser reconnect invalidates the proof by losing the original connection.
    """
    from homeassistant.components import websocket_api
    import voluptuous as vol

    @websocket_api.websocket_command({
        vol.Required("type"): "djconnect/owner_spotify_recovery/start",
        vol.Required("profile"): vol.All(str, vol.Length(min=1, max=128)),
        vol.Required("consent"): bool,
    })
    @websocket_api.async_response
    async def start(_hass, connection, msg):
        try:
            payload = await controller.begin(connection, msg["profile"], consent=msg["consent"])
        except RecoveryDenied as exc:
            connection.send_error(msg["id"], "repair_denied", str(exc))
        else:
            connection.send_result(msg["id"], payload)

    @websocket_api.websocket_command({
        vol.Required("type"): "djconnect/owner_spotify_recovery/inspect",
        vol.Required("receipt"): vol.Match(_STATE),
    })
    @websocket_api.async_response
    async def inspect(_hass, connection, msg):
        try:
            payload = await controller.inspect(connection, msg["receipt"])
        except RecoveryDenied as exc:
            connection.send_error(msg["id"], "repair_denied", str(exc))
        else:
            connection.send_result(msg["id"], payload)

    websocket_api.async_register_command(hass, start)
    websocket_api.async_register_command(hass, inspect)


async def try_owner_spotify_callback(controller, request):
    """Candidate branch for existing Spotify callback; None preserves old flow.

    The caller should use the same existing registered callback, not create a
    second route or a new Spotify redirect-URI whitelist entry.
    """
    from aiohttp import web

    states = request.query.getall("state", ())
    if not any(state in controller.by_state for state in states):
        return None
    origin = urlsplit(controller.redirect)
    headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
               "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'"}
    try:
        if (request.method != "GET" or not request.secure or request.host != origin.netloc
                or request.path != origin.path or len(states) != 1
                or set(request.query) != {"state", "code"}
                or len(request.query.getall("code", ())) != 1):
            raise RecoveryDenied("oauth_callback_refused")
        await controller.receive_oauth(state=states[0], code=request.query["code"])
    except RecoveryDenied:
        return web.Response(status=400, text="Spotify recovery could not be prepared.", headers=headers)
    return web.Response(text="Return to Home Assistant to confirm the account.", headers=headers)
