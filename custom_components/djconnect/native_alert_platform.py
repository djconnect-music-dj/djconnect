"""Closed platform/realm choices for ordinary native alert source routes."""

from .surface_push_contract import require


def ordinary_alert_realm(client_type, environment):
    """Mac App Attest/APNs is qualified for the isolated development lane only."""
    return ((client_type == "ios" and environment in ("sandbox", "production"))
            or (client_type == "macos" and environment == "sandbox"))


def ordinary_alert_device_platform(device_id):
    """Read the real paired identifier's platform without assigning authority."""
    from .direct_rich_wire import DEVICE

    match = DEVICE.fullmatch(device_id) if type(device_id) is str else None
    return match[1] if match else None


def ordinary_alert_outbound_prefix(channel, client_type):
    """Never infer an Apple platform or accept an arbitrary route string."""
    require(channel in ("ask-dj", "moments") and client_type in ("ios", "macos"),
            "ordinary_alert_transport_unavailable", 403)
    return f"/v1/push/{channel}/outbound/{client_type}/"
