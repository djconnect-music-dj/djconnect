"""Scoped v2 qualification over existing actual HA Direct Rich fixture."""
import asyncio
import sys
import uuid
from hashlib import sha256
from unittest.mock import patch

sys.path.insert(0, "/candidate/scripts/verification")
import verify_direct_rich_http as lab
from custom_components.djconnect.direct_rich_wire import (
    ACTIVITY_PROFILE,
    ACTIVITY_VERSION,
    BASE,
)


async def qualify(self, client, identity, headers):
    parent_end = self.manager.async_end
    cases = []

    async def check_before_original_end(*args, **kwargs):
        current = self.manager.current_active("profile-a")
        assert current is not None
        profile = {"contract_version": ACTIVITY_VERSION, "profile_id": ACTIVITY_PROFILE}
        paired = {**headers, "X-DJConnect-Client-Type": "ios"}
        body = {**profile, "operation_id": str(uuid.uuid4()), "device_id": identity["device_id"],
            "client_type": "ios", "session_id": current.session_id, "surface": "live_activity",
            "enabled": True, "os_snapshot_cache": True, "locked_display": True}
        response = await client.post(BASE + "/authorize", json=body, headers=paired)
        assert response.status == 200
        issued = await response.json()
        assert issued["profile_id"] == ACTIVITY_PROFILE
        clock = issued["activity_clock"]
        assert len(clock["anchor_id"]) == 64
        purpose = {"purpose_id": issued["purpose_id"]}
        read = {"Authorization": "Bearer " + issued["read_credential"]}
        asset = {"Authorization": "Bearer " + issued["asset_credential"]}
        response = await client.post(BASE + "/read", json={**profile, **purpose}, headers=read)
        assert response.status == 200
        current_frame = await response.json()
        assert current_frame["activity_clock"] == clock
        assert current_frame["frame"] == issued["frame"]
        assert "asset_credential" not in current_frame and "read_credential" not in current_frame
        assert 0 < clock["now_playing_deadline_offset_ms"] <= clock["frame_deadline_offset_ms"] <= clock["purpose_deadline_offset_ms"]
        assert current_frame["frame"]["artwork"]
        assert [x["asset_id"] for x in clock["artwork_deadline_offsets"]] == [
            x["asset_id"] for x in current_frame["frame"]["artwork"]]
        for descriptor, offset in zip(current_frame["frame"]["artwork"], clock["artwork_deadline_offsets"], strict=True):
            assert 0 < offset["deadline_offset_ms"] <= clock[descriptor["slot"] + "_deadline_offset_ms"]
            asset_body = {**profile, **purpose, "frame_id": current_frame["frame"]["frame_id"],
                "asset_id": descriptor["asset_id"]}
            response = await client.post(BASE + "/asset", json=asset_body, headers=asset)
            image = await response.read()
            assert response.status == 200 and sha256(image).hexdigest() == descriptor["bytes_sha256"]
            assert len(image) == descriptor["byte_length"]
        response = await client.post(BASE + "/read",
            json={"contract_version": 1, **purpose}, headers=read)
        assert response.status == 401 and (await response.json()) == {
            "success": False, "contract_version": 1, "error": "unauthorized"}
        cases.extend(("actual_paired_live_activity_v2_fixed_original_clock",
            "actual_prepared_complete_cover_retains_exact_asset_role_and_clock",
            "legacy_rich_read_cannot_use_explicit_activity_profile"))
        result = await parent_end(*args, **kwargs)
        response = await client.post(BASE + "/read", json={**profile, **purpose}, headers=read)
        assert response.status == 401
        cases.append("original_session_end_scrubs_v2_credentials")
        return result

    with patch.object(self.manager, "async_end", side_effect=check_before_original_end):
        receipt = await lab.qualify(self, client, identity, headers)
    return {**receipt, "cases": [*receipt["cases"], *cases],
        "classification": "DIRECT_RICH_ACTIVITY_ORIGINAL_CLOCK_ACTUAL_ISOLATED_HA_SOURCE_ONLY"}


lab.SourceOriginLab.qualify = qualify
asyncio.run(lab.main())
