"""Re-run the For-you lifecycle through an ordinary paired Pi and actual HA TLS."""
from __future__ import annotations

import asyncio
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid7

from aiohttp import TCPConnector
from verify_for_you_refresh_http import qualify
from verify_hybrid_transport_http import LAB, tls
import verify_session_conversation_history_http as history_lab


async def paired_actions_request(client, identity, headers, method, operation, payload):
    async with client.ws_connect("/api/djconnect/v1/actions/paired") as socket:
        required = await socket.receive_json(timeout=4)
        assert required["type"] == "auth_required", required["type"]
        await socket.send_json({
            "type": "auth", "protocol_version": 1, "audience": "paired_owner_actions",
            **identity, "device_token": headers["Authorization"].removeprefix("Bearer "),
        })
        ready = await socket.receive_json(timeout=4)
        assert ready["type"] == "auth_ok" and ready["requires_authenticated_tls"], ready["type"]
        fields = {"id": 1, "payload": payload}
        if operation == "profile/settings" and method == "PATCH":
            fields["type"] = "djconnect/profile/settings/update"
        elif method == "GET":
            fields.update(type="djconnect/read", operation=operation)
        else:
            fields.update(type="djconnect/operation/execute", operation=operation, contract_version=1,
                          operation_id=str(uuid7()), operation_epoch=ready["operation_epoch"])
        await socket.send_json(fields)
        response = await socket.receive_json(timeout=5)
        assert response["id"] == 1 and response["type"] == "result", response
        return response.get("result") or response.get("error"), response["status"]


async def main(qualifier=qualify):
    with TemporaryDirectory(dir=LAB) as directory:
        server_ssl, client_ssl = tls(Path(directory))
        client_type = history_lab.TestClient

        class TLSServer(history_lab.TestServer):
            async def start_server(self, **kwargs):
                await super().start_server(ssl=server_ssl, **kwargs)

        with patch.object(history_lab, "TestServer", TLSServer), patch.object(
            history_lab, "TestClient", partial(client_type, connector=TCPConnector(ssl=client_ssl))
        ):
            await history_lab.main(qualification_extension=partial(qualifier, pi_actions_request=paired_actions_request),
                                   extension_only=True)


if __name__ == "__main__":
    asyncio.run(main())
