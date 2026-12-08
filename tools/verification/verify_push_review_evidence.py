"""Offline completeness check for physical DJConnect push evidence.

The input is an operator's redacted record, not cryptographic proof. This tool
never contacts an HA, APNs, or the relay and does not authorize deployment.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re

SCHEMA_VERSION = 1
APNS = {"development": "sandbox", "distribution": "production"}
DEVICE_CHANNELS = {
    "iphone": ("ask_dj", "moments", "widgetkit", "live_activity"),
    "ipad": ("ask_dj", "moments", "widgetkit", "live_activity"),
    "mac": ("ask_dj", "moments", "widgetkit"),
    "watch": ("watch_smart_stack",),
}
EVENTS = {
    "ask_dj": ("exact_reply_tap",),
    "moments": ("exact_moment_tap",),
    "widgetkit": ("track_changed", "new_contribution", "host_not_active"),
    "live_activity": ("started_locally", "updated_in_background", "ended"),
    "watch_smart_stack": ("stack_changed", "host_not_active"),
}
RECOVERY = ("consent_toggle", "temporary_offline", "repair_or_rotation")


def _identifier(value):
    return type(value) is str and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}", value) is not None


def _digest(value):
    return type(value) is str and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def assess(record):
    """Report incomplete cells and invariant breaches without echoing input."""
    issues = []
    if (type(record) is not dict or type(record.get("version")) is not int
            or record["version"] != SCHEMA_VERSION or record.get("evidence_kind") != "physical"):
        return ["physical operator record required"]

    relay = record.get("relay")
    if type(relay) is not dict:
        return ["relay readback missing"]
    before, after = relay.get("before"), relay.get("after")
    if (type(before) is not dict or type(after) is not dict or before != after
            or not _identifier(before.get("worker_version"))
            or not _digest(before.get("configuration_digest"))):
        issues.append("two-HA run must preserve exact Worker version and configuration")

    installations, devices = record.get("installations"), record.get("devices")
    if (type(installations) is not list or len(installations) != 2
            or any(not _identifier(item) for item in installations)
            or len(set(installations)) != 2 or record.get("independent_pairings") is not True):
        return issues + ["two independently paired HA installations required"]
    if (type(devices) is not dict or any(not _identifier(alias) or type(platform) is not str
            or platform not in DEVICE_CHANNELS for alias, platform in devices.items())
            or not set(DEVICE_CHANNELS).issubset(devices.values())
            or sum(platform == "mac" for platform in devices.values()) < 2):
        return issues + ["iPhone, iPad, two Macs, and Watch must each have an opaque alias"]

    # Required product surfaces are explicit. Unsupported or optional features
    # (e.g. Dynamic Island on an iPad or a mirrored Watch alert) do not satisfy them.
    expected = {(ha, device, channel) for ha in installations for device, platform in devices.items()
                for channel in DEVICE_CHANNELS[platform]}
    artifact_by_device = {}
    seen = set()
    observations = set()
    signing_kinds = set()
    rows = record.get("cells")
    if type(rows) is not list or len(rows) > 256:
        return issues + ["bounded physical cells required"]
    for index, row in enumerate(rows):
        if type(row) is not dict or any(not _identifier(row.get(field)) for field in ("ha", "device", "channel")):
            issues.append(f"cell {index}: malformed coordinates")
            continue
        key = (row["ha"], row["device"], row["channel"])
        if key not in expected or key in seen:
            issues.append(f"cell {index}: unexpected or repeated coordinates")
            continue
        seen.add(key)
        kind = row.get("signing_type")
        artifact = row.get("artifact_sha256")
        if (type(kind) is not str or kind not in APNS or row.get("apns_environment") != APNS[kind]
                or not _digest(artifact) or row.get("installed_readback") is not True
                or row.get("signature_and_profile_verified") is not True):
            issues.append(f"cell {index}: exact signed artifact, realm, or installed readback missing")
        else:
            signing_kinds.add(kind)
            if artifact_by_device.setdefault(row["device"], (artifact, kind)) != (artifact, kind):
                issues.append(f"cell {index}: test the same signed artifact on both HA installations")
        attestation = row.get("app_attest")
        required = (devices[row["device"]] != "watch" or row["channel"] != "watch_smart_stack")
        if type(attestation) is not dict or not (
            (attestation.get("state") == "verified"
             and attestation.get("environment") in ("development", "production"))
            or (not required and attestation.get("state") == "not_required")
        ):
            issues.append(f"cell {index}: required App Attest evidence missing")
        # Separate product acceptance from optional APNs/provider evidence;
        # provider acceptance alone never fulfills any of these fields.
        events = row.get("visible_events")
        proofs = row.get("observations")
        recovery = row.get("recovery_case")
        if (type(events) is not dict or any(events.get(event) is not True for event in EVENTS[row["channel"]])
                or type(proofs) is not list or len(proofs) != 2 or any(not _identifier(p) for p in proofs)
                or len(set(proofs)) != 2 or any(p in observations for p in proofs)
                or recovery not in RECOVERY or row.get("recovery_passed") is not True
                or row.get("cross_install_denied") is not True or row.get("duplicate_visible") is not False):
            issues.append(f"cell {index}: visible event, independent proof, recovery, or isolation missing")
        else:
            observations.update(proofs)
    if expected - seen:
        issues.append(f"{len(expected - seen)} required physical cells missing")
    if not signing_kinds:
        issues.append("no signed build readback")
    # Signing comparison is a separate axis on the same HA, not a way to
    # mix build identity across the two installations.
    compare = record.get("signing_comparison")
    if (type(compare) is not dict or compare.get("ha") not in installations
            or compare.get("device") not in devices or compare.get("sandbox_verified") is not True
            or compare.get("production_verified") is not True
            or not _digest(compare.get("development_artifact"))
            or not _digest(compare.get("distribution_artifact"))
            or compare["development_artifact"] == compare["distribution_artifact"]):
        issues.append("same-HA sandbox/production comparison missing")
    return issues


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("record", type=Path)
    args = parser.parse_args()
    try:
        if args.record.stat().st_size > 256_000:
            raise ValueError("input too large")
        record = json.loads(args.record.read_text(encoding="utf-8"), object_pairs_hook=_unique_pairs)
        issues = assess(record)
    except (OSError, ValueError, UnicodeError, TypeError):
        print("INCOMPLETE: unreadable or malformed physical evidence")
        return 2
    if issues:
        print("INCOMPLETE")
        for issue in issues:
            print(f"- {issue}")
        return 1
    print("OPERATOR RECORD COMPLETE (evidence references still require review)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
