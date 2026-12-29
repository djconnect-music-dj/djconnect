"""Two explicit output families. No playback, Cast or SwitchBot credential copy."""
from __future__ import annotations
from hashlib import sha256
from html import unescape
from ipaddress import ip_address
import re
from urllib.parse import urlsplit
from uuid import UUID

from .music_canvas import CanvasError, digest, need

_SWITCHBOT_FRAME_LIMIT = re.compile(r"\bcode=7301\s+message=image count limit reached:")


class SwitchBotDeliveryError(CanvasError):
    """Fixed Canvas status with an optional allowlisted upstream code."""

    def __init__(self, code, status, *, upstream_code=None, rejected=False):
        super().__init__(code, status)
        self.upstream_code = upstream_code
        self.rejected = rejected


def _check_switchbot_upload(reply):
    status = reply.get("statusCode")
    message = reply.get("message")
    if type(status) is not int:
        raise SwitchBotDeliveryError("canvas_switchbot_cloud_error", 503)
    if status == 100:
        return
    if status == 190 and isinstance(message, str) and _SWITCHBOT_FRAME_LIMIT.search(message):
        raise SwitchBotDeliveryError("canvas_switchbot_album_full", 409, upstream_code=7301, rejected=True)
    if status in (161, 171):
        raise SwitchBotDeliveryError("canvas_switchbot_offline", 503, upstream_code=status, rejected=True)
    if status in (151, 152, 160):
        raise SwitchBotDeliveryError("canvas_switchbot_setup_required", 503, upstream_code=status, rejected=True)
    raise SwitchBotDeliveryError("canvas_switchbot_cloud_error", 503)


# Prefer the original target to preserve existing Canvas IDs whenever advertised.
SAMSUNG_SSDP_TARGETS = (
    "urn:schemas-upnp-org:device:MediaRenderer:1",
    "urn:samsung.com:device:RemoteControlReceiver:1",
    "urn:samsung.com:service:MainTVAgent2:1",
    "urn:schemas-upnp-org:service:RenderingControl:1",
)


def _samsung_target(udn, host, name):
    key = "samsung:" + digest(udn)[:32]
    return dict(id=key, name=unescape(str(name or "Samsung"))[:128], adapter="samsung",
                host=host, stable_identity=udn, state="discovered", screen={},
                epoch=0, owned_content=[])


def samsung_entry_target(entry):
    """Resolve a loaded HA entry without reading its remote-control credential."""
    host, identifier = entry.data.get("host"), entry.unique_id
    if entry.state.value != "loaded" or not isinstance(host, str) or not isinstance(identifier, str):
        return None
    try:
        address = ip_address(host)
        uid = UUID(identifier.removeprefix("uuid:"))
    except ValueError:
        return None
    if address.is_loopback or address.is_multicast or address.is_unspecified:
        return None
    return _samsung_target("uuid:" + str(uid), str(address), entry.title)


def switchbot_device_target(hass, device):
    if device is None or device.model != "AI Art Frame" or not any(
        domain == "switchbot_cloud" for domain, _ in device.identifiers
    ):
        return None
    for entry_id in device.config_entries:
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry and entry.domain == "switchbot_cloud" and entry.state.value == "loaded":
            key = "switchbot:" + device.id
            return dict(id=key, name=device.name_by_user or device.name or "SwitchBot",
                        adapter="switchbot", ha_device_id=device.id,
                        state="needs_setup", screen={}, epoch=0, owned_content=[])
    return None


async def discover(hass):
    """Read shared HA registries/SSDP cache only, never perform a LAN scan."""
    from homeassistant.helpers import device_registry as dr
    from homeassistant.components.ssdp import async_get_discovery_info_by_st
    targets = {}
    registry = dr.async_get(hass)
    cloud_devices = {}
    for entry in hass.config_entries.async_entries("switchbot_cloud"):
        if entry.state.value == "loaded":
            for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
                cloud_devices[device.id] = device
    for device in cloud_devices.values():
        target = switchbot_device_target(hass, device)
        if target:
            targets[target["id"]] = target
    samsung_hosts = set()
    for search_target in SAMSUNG_SSDP_TARGETS:
        for info in await async_get_discovery_info_by_st(hass, search_target):
            description = info.upnp or {}
            manufacturer = str(description.get("manufacturer") or "").lower()
            udn = description.get("UDN") or info.ssdp_usn
            if "samsung" not in manufacturer or not isinstance(udn, str) or not udn:
                continue
            try:
                host = urlsplit(info.ssdp_location or "").hostname
            except ValueError:
                continue
            if not host or host in samsung_hosts:
                continue
            if search_target != SAMSUNG_SSDP_TARGETS[0]:
                udn = udn.partition("::")[0]
                if not udn:
                    continue
            target = _samsung_target(udn, host, description.get("friendlyName"))
            targets[target["id"]] = target
            samsung_hosts.add(host)
    for entry in hass.config_entries.async_entries("samsungtv"):
        target = samsung_entry_target(entry)
        if target is None or target["host"] in samsung_hosts:
            continue
        targets.setdefault(target["id"], target)
        samsung_hosts.add(target["host"])
    return targets


def _art_peer_sha256(art):
    connection = getattr(art, "connection", None)
    socket = getattr(connection, "sock", None)
    certificate = socket.getpeercert(binary_form=True) if socket is not None else None
    need(bool(certificate), "canvas_pairing_denied", 409)
    return sha256(certificate).hexdigest()


def _samsung_current_preview(art, device, owned_preview_id, preview_file, *, require_current=False,
                             probe=False, art_mode="on"):
    from samsungtvws.exceptions import ResponseError
    from .music_canvas_render import samsung_preview_jpeg

    current = art.get_current()
    shown = current.get("content_id") if isinstance(current, dict) else None
    need(isinstance(shown, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", shown),
         "canvas_preview_unavailable", 404)
    need(not require_current or shown == owned_preview_id, "canvas_preview_unavailable", 404)
    need(shown not in device["owned_content"] or shown == owned_preview_id,
         "canvas_preview_unavailable", 404)
    if shown == owned_preview_id and preview_file is not None and preview_file.is_file():
        jpeg = preview_file.read_bytes()
    else:
        # The library takes a second socket address and byte lengths from the TV.
        # Limit this read to the original peer and one small, bounded thumbnail.
        open_socket, receive = art._open_d2d_socket, art._recv_exact
        read_file = art._recv_d2d_file

        def open_same_peer(info):
            peer = art.connection.sock.getpeername()[0]
            need(ip_address(info["ip"]) == ip_address(peer), "canvas_preview_unavailable", 404)
            return open_socket(info)

        def receive_bounded(sock, size):
            need(0 < size <= 2 * 1024 * 1024, "canvas_preview_unavailable", 404)
            return receive(sock, size)

        def receive_one(sock):
            name, data, index, total = read_file(sock)
            need(total == 1, "canvas_preview_unavailable", 404)
            return name, data, index, total

        art._open_d2d_socket = open_same_peer
        art._recv_exact = receive_bounded
        art._recv_d2d_file = receive_one
        try:
            thumbnails = art.get_thumbnail_list(shown)
        except ResponseError:
            thumbnails = art.get_thumbnail(shown, as_dict=True)
        need(isinstance(thumbnails, dict), "canvas_preview_unavailable", 404)
        image = next((data for key, data in thumbnails.items() if isinstance(key, str)
                      and (key == shown or key.rpartition(".")[0] == shown)), None)
        jpeg = samsung_preview_jpeg(image)

    after = art.get_current()
    need(isinstance(after, dict) and after.get("content_id") == shown and art.get_artmode() == art_mode,
         "canvas_preview_unavailable", 404)
    if probe:
        return {"matches_owned_preview": shown == owned_preview_id}
    return {"image": jpeg}


def samsung_action(device, action, *, content=None, content_id=None, displayed_content_id=None,
                   preserve_current_content_id=None, preview_file=None, require_current=False,
                   last_confirmed_id=None, on_upload_start=None):
    """Blocking protocol library is confined to an executor and one connection."""
    from samsungtvws import SamsungTVWS
    timeout = 3 if action in {"preview", "preview_available"} else 10
    remote = SamsungTVWS(device["host"], port=8002, token=device.get("token"),
                         timeout=timeout, name="DJConnect Music Canvas")
    art = remote.art()
    try:
        if action == "pair":
            version = art.get_api_version()
            need(type(version) is str and bool(version), "canvas_samsung_unsupported", 409)
            token = art.token
            if type(token) is str and token:
                return {"token": token, "api_version": version,
                        "art_registry_entry_id": None, "art_tls_peer_sha256": None}
            # Some Frames intentionally expose Art over TLS without an Art token.
            # Only the explicit HA-admin setup can nominate the loaded registry entry.
            entry_id = device.get("art_registry_entry_id")
            need(entry_id, "canvas_pairing_denied", 409)
            need(art.get_artmode() == "on", "canvas_manual_takeover", 409)
            need(isinstance(art.get_current(), dict), "canvas_pairing_denied", 409)
            return {"api_version": version, "art_registry_entry_id": entry_id,
                    "art_tls_peer_sha256": _art_peer_sha256(art)}
        if not device.get("token"):
            pin = device.get("art_tls_peer_sha256")
            need(device.get("art_registry_entry_id") and pin, "canvas_pairing_required", 409)
            art.open()
            need(_art_peer_sha256(art) == pin, "canvas_pairing_denied", 409)
        # Never call set_artmode, power, remote keys, HDMI, volume or sound APIs.
        mode = art.get_artmode()
        if action in {"preview", "preview_available"}:
            probe = action == "preview_available"
            if mode == "off" and last_confirmed_id is not None:
                need(last_confirmed_id == content_id == device.get("last_selected_content")
                     and last_confirmed_id in device["owned_content"] and not require_current,
                     "canvas_preview_unavailable", 404)
                result = _samsung_current_preview(art, device, last_confirmed_id, preview_file,
                                                  require_current=True, probe=probe, art_mode="off")
                return {**result, "last_confirmed": True}
            need(mode == "on" and (probe or last_confirmed_id is None), "canvas_preview_unavailable", 404)
            return _samsung_current_preview(art, device, content_id, preview_file,
                                            require_current=require_current, probe=probe)
        need(mode == "on", "canvas_manual_takeover", 409)
        if action == "upload":
            if on_upload_start is not None:
                on_upload_start()
            uploaded = art.upload(content, matte="none", portrait_matte="none", file_type="jpg")
            need(type(uploaded) is str and bool(uploaded), "canvas_upload_unknown", 503)
            return {"content_id": uploaded}
        if action == "select":
            art.select_image(content_id, show=True)
            observed = art.get_current()
            return {"displayed": isinstance(observed, dict) and observed.get("content_id") == content_id}
        if action == "cleanup":
            need(content_id in device.get("owned_content", []), "canvas_content_not_owned", 403)
            if displayed_content_id is not None:
                need(displayed_content_id != content_id and displayed_content_id in device["owned_content"],
                     "canvas_content_not_owned", 403)
            if preserve_current_content_id is not None:
                need(preserve_current_content_id != content_id and
                     displayed_content_id in (None, preserve_current_content_id), "canvas_cleanup_required", 409)
            preserved = displayed_content_id or preserve_current_content_id
            if preserved is not None:
                available = art.available()
                shown = art.get_current()
                need(isinstance(shown, dict) and shown.get("content_id") == preserved,
                     "canvas_cleanup_required", 409)
                if isinstance(available, list) and all(
                    isinstance(row, dict) and isinstance(row.get("content_id"), str) and row["content_id"]
                    for row in available
                ):
                    available_ids = {row["content_id"] for row in available}
                    if preserved in available_ids and content_id not in available_ids:
                        return {"deleted": True}  # Confirmed absent after an earlier cleanup.
            return {"deleted": art.delete(content_id) is True}
        if action == "observe":
            return {"current": art.get_current()}
        raise CanvasError("canvas_adapter_action_invalid")
    finally:
        art.close()


async def deliver_switchbot(hass, device, image_url, authorize):
    need(authorize(), "canvas_context_changed", 409)
    need(hass.services.has_service("switchbot_cloud", "upload_art_frame_image"),
         "canvas_switchbot_setup_required", 503)
    parts = urlsplit(image_url)
    need(parts.scheme == "https" and bool(parts.hostname) and not parts.username
         and not parts.password and not parts.fragment, "canvas_public_asset_required", 503)
    need(authorize(), "canvas_context_changed", 409)
    await _upload_switchbot(hass, device, image_url, authorize)
    # Irrevocable submitted cloud action can still complete after withdrawal.
    return {"state": "delivered_unknown", "displayed": False}


def switchbot_art_client(hass, ha_device_id):
    """Resolve the loaded native client for exactly this registered frame."""
    from homeassistant.helpers import device_registry as dr

    device = dr.async_get(hass).async_get(ha_device_id)
    if device is None or device.model != "AI Art Frame":
        return None
    ids = [identifier for domain, identifier in device.identifiers
           if domain == "switchbot_cloud" and re.fullmatch(r"[0-9A-Fa-f]{12}", identifier)]
    if len(ids) != 1:
        return None
    clients = []
    for entry_id in device.config_entries:
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry and entry.domain == "switchbot_cloud" and entry.state.value == "loaded":
            if client := getattr(getattr(entry, "runtime_data", None), "api", None):
                clients.append(client)
    return (clients[0], ids[0]) if len(clients) == 1 else None


async def _upload_switchbot(hass, device, image_url, authorize):
    """Classify the official API reply using the native integration binding."""
    import asyncio
    from aiohttp import ClientError
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    ha_device_id = device["ha_device_id"]
    binding = switchbot_art_client(hass, ha_device_id)
    if binding is None:
        raise SwitchBotDeliveryError("canvas_switchbot_setup_required", 503, rejected=True)
    client, cloud_device_id = binding
    session = async_get_clientsession(hass)
    endpoint = f"https://api.switch-bot.com/v1.1/devices/{cloud_device_id}"

    async def request(path, command=None, parameter=None):
        current = switchbot_art_client(hass, ha_device_id)
        need(authorize() and current and current[0] is client and current[1] == cloud_device_id,
             "canvas_context_changed", 409)
        payload = None if command is None else {
            "commandType": "command", "command": command, "parameter": parameter,
        }
        try:
            # Authenticate only to SwitchBot using the loaded integration's
            # signer. Nothing from the config entry is copied into Canvas.
            async with asyncio.timeout(15):
                async with session.request("GET" if payload is None else "POST", endpoint + path,
                        json=payload, headers=client.make_headers(client.token, client.secret),
                        allow_redirects=False) as response:
                    if response.status == 429:
                        raise SwitchBotDeliveryError("canvas_switchbot_rate_limited", 429,
                                                     upstream_code=429, rejected=True)
                    if response.status in (401, 403):
                        raise SwitchBotDeliveryError("canvas_switchbot_access_denied", 503,
                                                     upstream_code=response.status, rejected=True)
                    if response.status != 200:
                        raise SwitchBotDeliveryError("canvas_switchbot_cloud_error", 503)
                    data = await response.json()
        except TimeoutError:
            raise SwitchBotDeliveryError("canvas_switchbot_timeout", 503) from None
        except SwitchBotDeliveryError:
            raise
        except (ClientError, ValueError):
            raise SwitchBotDeliveryError("canvas_switchbot_cloud_error", 503) from None
        if not isinstance(data, dict):
            raise SwitchBotDeliveryError("canvas_switchbot_cloud_error", 503)
        return data

    parameters = {"imageUrl": image_url}
    uploaded = await request("/commands", "uploadImage", parameters)
    try:
        _check_switchbot_upload(uploaded)
        return
    except SwitchBotDeliveryError as exc:
        if exc.code != "canvas_switchbot_album_full" or device.get("switchbot_replace_oldest") is not True:
            raise

    status = await request("/status")
    current = status.get("body")
    need(status.get("statusCode") == 100 and isinstance(current, dict)
         and current.get("deviceId") == cloud_device_id and current.get("deviceType") == "AI Art Frame"
         and type(current.get("displayMode")) is int and current["displayMode"] == 0
         and isinstance(current.get("imageUrl"), str) and current["imageUrl"],
         "canvas_cleanup_required", 409)
    deleted = await request("/commands", "deleteImage", "oldest")
    receipt = deleted.get("body")
    need(deleted.get("statusCode") == 100 and isinstance(receipt, dict)
         and type(receipt.get("deletedImageIndex")) is int and receipt["deletedImageIndex"] > 0
         and type(receipt.get("remainingCount")) is int and receipt["remainingCount"] >= 1,
         "canvas_cleanup_required", 409)
    retried = await request("/commands", "uploadImage", parameters)
    _check_switchbot_upload(retried)
