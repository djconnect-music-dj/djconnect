"""Owner-only, unmounted native Watch preference entry.

This preference GET purposely differs from the local five-channel diagnostic:
it has to read the exact signed private lifecycle actor. An ACK is not first
key, APNs acceptance, or a displayed alert. Nothing is mounted by stock Core.
"""

import re
import time

from homeassistant.components.http import HomeAssistantView

from .const import DOMAIN
from .direct_rich_pair import capture_watch_moment_pair
from .direct_rich_wire import RichError, one_header, safe_integer
from .native_pair_enrollment_http import _payload, _request_headers, _response
from .surface_push_contract import SurfacePushError, require
from .watch_moment_first_key import BASE, ROLE
from .watch_moment_owner import WATCH_MOMENT_OWNER, WatchMomentOwner, WatchPreferenceConflict
from .watch_preference_client import WatchPreferenceIntent

_PATH = BASE + "preference"
_OPERATION = re.compile(r"[A-Za-z0-9_-]{1,128}")
_UNAVAILABLE = "watch_moment_preference_unavailable"
_CHANGED = "watch_moment_preference_changed"
_UNKNOWN = "watch_moment_preference_outcome_unknown"
_FIELDS = {"scope", "operation_id", "expected_revision", "enabled"}


class WatchMomentPreferenceView(HomeAssistantView):
    requires_auth = False  # Exact original Watch pair, not HA operator or phone bearer.
    url = _PATH
    name = "api:djconnect:watch-moment-preference"

    def __init__(self, hass, owner, *, prepare=None):
        self.hass = hass
        self.owner = owner
        self.prepare = prepare

    async def get(self, request):
        return await self._execute(request, write=False)

    async def post(self, request):
        return await self._execute(request, write=True)

    async def _execute(self, request, *, write):
        pair = None
        started = False
        try:
            _request_headers(request, self.url)
            device = one_header(request.headers, "X-DJConnect-Device-ID")
            pair = capture_watch_moment_pair(self.hass, request.headers, device_id=device)
            require(self.hass.data.get(DOMAIN, {}).get(WATCH_MOMENT_OWNER) is self.owner, _UNAVAILABLE, 403)
            if write:
                body = await _payload(request, limit=1024, fields=_FIELDS, version_key="version")
                operation, expected, enabled = body["operation_id"], body["expected_revision"], body["enabled"]
                require(body["scope"] == ROLE and type(operation) is str and _OPERATION.fullmatch(operation)
                        and safe_integer(expected) and expected < 9_007_199_254_740_991 and type(enabled) is bool,
                        "invalid_request")
                if enabled and self.prepare:
                    await self.prepare(pair)
                # No signed network read/async resolution before the local
                # OFF fence. The owner stages it even if private API is down.
                intent = self.owner.begin_preference(
                    pair, WatchPreferenceIntent(operation, expected, enabled, int(time.time()) + 25),
                )
                started = True
                outcome = await intent
                if outcome == "superseded":
                    return _response({"error": _CHANGED}, 409)
                if outcome != "confirmed":
                    return _response({"error": _UNKNOWN}, 503)
            else:
                require(not request.can_read_body, "invalid_request")
            if self.prepare:
                await self.prepare(pair)
            receipt = await self.owner.read_preference(pair)
            if receipt is None:
                return _response({"error": _UNKNOWN if started else _UNAVAILABLE}, 503)
            if write and (receipt.revision != expected + 1 or receipt.operation != operation or receipt.enabled is not enabled):
                return _response({"error": _CHANGED}, 409)
            return _response({
                "version": 1, "scope": ROLE, "state": "confirmed", "revision": receipt.revision,
                "operation_id": receipt.operation, "enabled": receipt.enabled, "sealed": receipt.sealed,
            })
        except (SurfacePushError, RichError) as error:
            status = error.status
            code = ("unauthorized" if status == 401 else
                    "invalid_request" if status == 400 else
                    "payload_too_large" if status == 413 else _UNKNOWN if started else _UNAVAILABLE)
            return _response({"error": code}, status if status in (400, 401, 403, 413) else 503)
        except WatchPreferenceConflict:
            return _response({"error": _CHANGED}, 409)
        except PermissionError:
            return _response({"error": _UNKNOWN if started else _UNAVAILABLE}, 503 if started else 403)
        except (ValueError, RecursionError):
            return _response({"error": "invalid_request"}, 400)
        except Exception:
            return _response({"error": _UNKNOWN if started else _UNAVAILABLE}, 503)
        finally:
            if pair is not None:
                pair.retire()


def watch_moment_preference_views(hass, *, owner=None):
    """Build only for a separately admitted protected owner. Never register."""
    if (type(owner) is not WatchMomentOwner or owner.hass is not hass
            or hass.data.get(DOMAIN, {}).get(WATCH_MOMENT_OWNER) is not owner):
        return ()
    return (WatchMomentPreferenceView(hass, owner),)
