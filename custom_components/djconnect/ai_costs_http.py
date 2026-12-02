"""Paired, read-only AI spend for the current Profile."""
import json

from aiohttp import web
from homeassistant.components.http import HomeAssistantView

from .const import API_BASE


def _response(payload, status):
    return web.Response(body=json.dumps(payload).encode("utf-8"), status=status,
                        content_type="application/json",
                        headers={"Cache-Control": "private, no-store"})


class AiCostsView(HomeAssistantView):
    url = API_BASE + "/ai/usage/costs"
    name = "api:djconnect:ai-usage-costs"
    requires_auth = False

    def __init__(self, hass):
        self.hass = hass

    async def get(self, request):
        from .ai_costs import ledger
        from .ask_dj.help_observation import paired_runtime
        from .profile_observation import capture_committed

        if request.query_string or request.body_exists:
            return _response({"error": "invalid_request"}, 400)
        try:
            original = paired_runtime(self.hass, request.headers)
            snapshot = capture_committed(self.hass)
            if snapshot is None:
                return _response({"error": "observation_unavailable"}, 503)
            _, device_id, client_type = original
            device = snapshot.household.devices.get(device_id)
            if (device is None or device.client_type != client_type
                    or str(device.pairing_state) != "paired" or not device.binding_generation):
                raise PermissionError
            profile = snapshot.household.profiles.get(device.linked_profile_id)
            if profile is None or str(profile.state) != "active":
                raise PermissionError
            result = await ledger(self.hass).summary(device.linked_profile_id)
            if not snapshot.current() or paired_runtime(self.hass, request.headers) != original:
                raise PermissionError
        except PermissionError:
            return _response({"error": "unauthorized"}, 401)
        except (OSError, ValueError, TypeError, KeyError):
            return _response({"error": "observation_unavailable"}, 503)
        return _response(result, 200)
