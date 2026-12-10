"""Isolated exact actual-HA stock Watch route deny controls, no Relay enrollment proof."""
import asyncio
from verify_source_origin_http import SourceOriginLab, main
from custom_components.djconnect.watch_moment_first_key import BASE
from custom_components.djconnect.watch_moment_owner import WATCH_MOMENT_OWNER


async def qualify(self, client, identity, headers):
    cases = []
    for action in ("preference", "scope", "challenge", "register", "status"):
        method = "GET" if action == "preference" else "POST"
        for auth, expected in (({}, 400), ({"X-DJConnect-Client-Type":"watchos",
                           "X-DJConnect-Device-ID":"djconnect-watchos-ABCDEF123456",
                           "Authorization":"Bearer invalid-example"}, 401), ({**headers, "X-DJConnect-Client-Type":"ios"}, 401)):
            kwargs = {} if method == "GET" else {"json": {}}
            response = await client.request(method, BASE + action, headers=auth, **kwargs)
            assert response.status == expected, (action, expected, response.status)
            assert await response.json() == {"error": "unauthorized" if expected==401 else "invalid_request"}
        cases.append({"action": action, "malformed_headers": 400, "unknown_watch_bearer": 401, "wrong_client_paired_bearer": 401})
    assert self.hass.data["djconnect"][WATCH_MOMENT_OWNER] is not None
    return {"cases": cases, "scope":"actual HA HTTP registration + ordinary iPhone pair; no protected Watch binding or provider",
            "protected_watch_binding":"NOT_RUN", "deployment":"NOT_RUN", "provider":"NOT_RUN"}


SourceOriginLab.qualify = qualify
asyncio.run(main())
