"""Versioned Music Canvas domain; no HA, provider, transport or client authority."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import uuid

VERSION = 1
CADENCES = ("track", "900", "1800", "3600")
COMPOSITIONS = ("central", "free", "full")
MATTES = ("off", "matching", "contrast")
FRAME_MATTE_PREFIX = "frame:"
FRAME_FINISHES = ("white", "teak", "walnut", "sand_gold", "terracotta")
DEFAULT_FRAME_FINISH = "teak"
MATTE_SIZES = ("small", "medium", "large")
DEFAULT_MATTE_SIZE = "medium"
DEFAULTS = dict(enabled=False, selected_targets=[], composition="central",
                matte="off", cadence="1800", cadence_overrides={}, show_track_title=False,
                presentation_overrides={})
IDENTITY = {"contract_version", "device_id", "client_type"}
FIELDS = {
    "read": set(),
    "update": {"binding", "operation_id", "expected_revision", "patch"},
    "operation": {"binding", "operation_id"},
    "new_artwork": {"binding", "operation_id", "expected_revision", "target_id"},
    "setup": {"binding", "operation_id", "target_id", "screen"},
    "forget": {"binding", "operation_id", "target_id", "cleanup_remote", "allow_remaining_art"},
    "preview": {"target_id"},
}


class CanvasError(ValueError):
    def __init__(self, code, status=400):
        super().__init__(code)
        self.code, self.status = code, status


def need(ok, code="invalid_canvas_request", status=400):
    if not ok:
        raise CanvasError(code, status)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                    allow_nan=False).encode()).hexdigest()


def identifier(value, maximum=128):
    return type(value) is str and 0 < len(value) <= maximum and all(
        c.isascii() and (c.isalnum() or c in "-_:") for c in value)


def validate_request(kind, data):
    need(kind in FIELDS and type(data) is dict)
    fields = IDENTITY | FIELDS[kind]
    if kind == "preview":
        revisions = {"preview_revision", "last_confirmed_preview_revision"} & data.keys()
        need(len(revisions) <= 1)
        fields |= revisions
        for key in revisions:
            revision = data[key]
            need(type(revision) is str and len(revision) == 64 and all(c in "0123456789abcdef" for c in revision))
    need(set(data) == fields)
    need(type(data["contract_version"]) is int and data["contract_version"] == VERSION,
         "canvas_contract_upgrade_required", 426)
    need(identifier(data["device_id"]) and data["client_type"] in {"ios", "macos", "raspberry_pi"})
    if "binding" in data:
        need(type(data["binding"]) is str and len(data["binding"]) == 64)
    if "operation_id" in data:
        try:
            need(str(uuid.UUID(data["operation_id"])) == data["operation_id"].lower())
        except (ValueError, TypeError, AttributeError):
            raise CanvasError("invalid_canvas_operation") from None
    if "target_id" in data:
        need(identifier(data["target_id"]))
    if "expected_revision" in data:
        need(type(data["expected_revision"]) is int and 0 <= data["expected_revision"] < 2**53)
    if kind == "update":
        patched(DEFAULTS, data["patch"])
    if kind == "setup":
        validate_screen(data["screen"])
    if kind == "forget":
        need(type(data["cleanup_remote"]) is bool and type(data["allow_remaining_art"]) is bool)


def validate_screen(screen):
    need(type(screen) is dict and set(screen) <= {"width", "height", "orientation", "diagonal_inches"})
    for key in ("width", "height"):
        if key in screen:
            need(type(screen[key]) is int and 256 <= screen[key] <= 8192)
    if "orientation" in screen:
        need(screen["orientation"] in {"portrait", "landscape"})
    if "diagonal_inches" in screen:
        need(type(screen["diagonal_inches"]) in {int, float} and 5 <= screen["diagonal_inches"] <= 150)


def patched(current, patch):
    need(type(patch) is dict and bool(patch) and set(patch) <= set(DEFAULTS))
    result = {**deepcopy(current), **deepcopy(patch)}
    result.setdefault("show_track_title", False)
    result.setdefault("presentation_overrides", {})
    need(type(result["enabled"]) is bool and type(result["show_track_title"]) is bool)
    targets = result["selected_targets"]
    need(type(targets) is list and len(targets) <= 16 and len(set(targets)) == len(targets)
         and all(identifier(x) for x in targets))
    need(result["composition"] in COMPOSITIONS and result["matte"] in MATTES
         and result["cadence"] in CADENCES)
    overrides = result["cadence_overrides"]
    need(type(overrides) is dict and set(overrides) <= set(targets)
         and all(x in CADENCES for x in overrides.values()))
    presentation = result["presentation_overrides"]
    need(type(presentation) is dict and len(presentation) <= 64)
    prior_presentation = current.get("presentation_overrides", {})
    style_fields = {"matte", "show_track_title", "composition", "cadence", "matte_size", "match_frame", "frame_finish"}
    for target, style in presentation.items():
        need(identifier(target) and type(style) is dict
             and {"matte", "show_track_title"} <= set(style) <= style_fields
             and style["matte"] in MATTES and type(style["show_track_title"]) is bool)
        need(type(style.get("match_frame", False)) is bool
             and (not style.get("match_frame") or style["matte"] == "matching"))
        need("frame_finish" not in style or style["frame_finish"] in FRAME_FINISHES)
        need("composition" not in style or style["composition"] in COMPOSITIONS)
        need(style.get("matte_size", DEFAULT_MATTE_SIZE) in MATTE_SIZES)
        need("cadence" not in style or style["cadence"] in CADENCES)
        presentation[target] = {**prior_presentation.get(target, {}), **style}
        if style["matte"] != "matching":
            presentation[target].pop("match_frame", None)
    return result


def screen_presentation(prefs, target, device):
    """Keep legacy defaults on TVs and leave photo frames borderless by default."""
    style = prefs.get("presentation_overrides", {}).get(target)
    if style is None:
        style = {"matte": "off", "show_track_title": False} if device["adapter"] == "switchbot" else prefs
    matte = style["matte"]
    if matte == "matching" and style.get("match_frame"):
        matte = FRAME_MATTE_PREFIX + style.get("frame_finish", DEFAULT_FRAME_FINISH)
    return style.get("composition", prefs["composition"]), matte, style.get("show_track_title", False)


def screen_matte_size(prefs, target, matte):
    if matte == "off":
        return DEFAULT_MATTE_SIZE
    return prefs.get("presentation_overrides", {}).get(target, {}).get("matte_size", DEFAULT_MATTE_SIZE)


def screen_cadence(prefs, target):
    """Resolve the interval for this screen, including existing saved overrides."""
    style = prefs.get("presentation_overrides", {}).get(target, {})
    return style.get("cadence", prefs["cadence_overrides"].get(target, prefs["cadence"]))


def fresh_state():
    return {"profiles": {}, "devices": {}, "operations": {}, "asset_origin": None}


def ensure_asset_origin(state, https_origin):
    """Use the existing installation address or enable explicitly confirmed access."""
    if not state.get("asset_origin"):
        need(bool(https_origin), "canvas_https_origin_required")
        state["asset_origin"] = https_origin


def profile(state, owner):
    result = deepcopy(state["profiles"].get(owner, {"revision": 0, "preferences": DEFAULTS}))
    result["preferences"].setdefault("show_track_title", False)
    result["preferences"].setdefault("presentation_overrides", {})
    return result


def apply_update(state, owner, binding, data, now):
    """Pure transaction: receipt and preferences change together, bounded replay."""
    state["operations"] = {k: v for k, v in state["operations"].items() if v["expires"] > now}
    key = digest([owner, binding, data["operation_id"]])
    fingerprint = digest(data)
    prior = state["operations"].get(key)
    if prior:
        need(prior["digest"] == fingerprint, "canvas_operation_conflict", 409)
        return deepcopy(prior["result"])
    need(len(state["operations"]) < 256, "canvas_receipts_full", 503)
    current = profile(state, owner)
    need(current["revision"] == data["expected_revision"], "canvas_revision_conflict", 409)
    prefs = patched(current["preferences"], data["patch"])
    need(all(x in state["devices"] and not state["devices"][x].get("forgetting")
             for x in prefs["selected_targets"]), "canvas_target_unavailable", 409)
    need(set(prefs["presentation_overrides"]) <= state["devices"].keys(), "canvas_target_unavailable", 409)
    changed = prefs != current["preferences"]
    result = {"revision": current["revision"] + int(changed), "preferences": prefs}
    if changed:
        state["profiles"][owner] = deepcopy(result)
    state["operations"][key] = dict(owner=owner, digest=fingerprint, result=deepcopy(result), expires=now+86400)
    return result


def reserve_forget(state, target):
    """Fence before yielding to transport; remove only this target's references."""
    device = state["devices"].get(target)
    need(device is not None, "canvas_target_unavailable", 404)
    device["epoch"] = device.get("epoch", 0) + 1
    device["forgetting"] = True


def finish_forget(state, target):
    state["devices"].pop(target, None)
    for item in state["profiles"].values():
        prefs = item["preferences"]
        selected = target in prefs["selected_targets"]
        style = prefs.get("presentation_overrides", {}).pop(target, None)
        if selected:
            prefs["selected_targets"].remove(target)
            prefs["cadence_overrides"].pop(target, None)
        if selected or style is not None:
            item["revision"] += 1


class Cadence:
    """Use accepted playback immediately, without catching up missed intervals."""
    def __init__(self):
        self.completed = {}

    def mood_changed(self, key, mood_revision):
        last = self.completed.get(key)
        return mood_revision != (last[2] if last is not None else 0)

    def settings_changed(self, key, settings_revision):
        last = self.completed.get(key)
        return settings_revision != (last[3] if last is not None else 0)

    def due(self, key, occurrence, cadence, now, mood_revision=0, settings_revision=0):
        if self.mood_changed(key, mood_revision) or self.settings_changed(key, settings_revision):
            return True
        last = self.completed.get(key)
        return last is None or (last[0] != occurrence if cadence == "track"
                                else now-last[1] >= int(cadence))

    def mark(self, key, occurrence, now, mood_revision=0, settings_revision=0):
        self.completed[key] = (occurrence, now, mood_revision, settings_revision)

    def release(self, key, attempt):
        """Allow replacement of this attempt only before sending it to a device."""
        if self.completed.get(key) == attempt:
            self.completed.pop(key)
