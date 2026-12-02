"""Paired, read-only AI spend for the current Profile."""
import json
import unicodedata

from aiohttp import web
from homeassistant.components.http import HomeAssistantView

from .const import API_BASE


def _response(payload, status):
    return web.Response(body=json.dumps(payload).encode("utf-8"), status=status,
                        content_type="application/json",
                        headers={"Cache-Control": "private, no-store"})


def _expected_profile(headers):
    header = "X-DJConnect-Profile-ID"
    values = headers.getall(header, []) if hasattr(headers, "getall") else [headers.get(header)]
    if len(values) != 1 or not isinstance(values[0], str):
        return None
    value = values[0]
    if (not 0 < len(value) <= 256 or value != value.strip()
            or any(unicodedata.category(char).startswith("C") for char in value)):
        return None
    return value


class AiCostsView(HomeAssistantView):
    url = API_BASE + "/ai/usage/costs"
    name = "api:djconnect:ai-usage-costs"
    requires_auth = False

    def __init__(self, hass):
        self.hass = hass

    async def get(self, request):
        from .ai_costs import ledger, paired_cost_profile, paired_cost_profile_current

        if request.query_string or request.body_exists:
            return _response({"error": "invalid_request"}, 400)
        try:
            original, snapshot, profile_id = paired_cost_profile(self.hass, request.headers)
            expected_profile = _expected_profile(request.headers)
            if expected_profile is None:
                return _response({"error": "invalid_request"}, 400)
            if expected_profile != profile_id:
                return _response({"error": "profile_binding_changed"}, 409)
            result = await ledger(self.hass).summary(profile_id)
            if not paired_cost_profile_current(self.hass, request.headers, original, snapshot):
                raise PermissionError
        except PermissionError:
            return _response({"error": "unauthorized"}, 401)
        except (OSError, ValueError, TypeError, KeyError):
            return _response({"error": "observation_unavailable"}, 503)
        return _response({**result, "profile_id": profile_id}, 200)
