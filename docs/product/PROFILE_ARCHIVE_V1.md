# DJConnect profile archive v1

Use **Manage profiles → Export profile** in Home Assistant or **Settings → Profile**
on a paired Apple or Pi client. Keep this unencrypted file private. The download
contains personal conversations and listening history. Core creates the ZIP in
both cases. Clients save the returned bytes without keeping another profile store.

Use **Manage profiles → Import profile** in Home Assistant. Upload one DJConnect
ZIP and enter an unused profile name. The import creates a separate local profile.
No existing profile is replaced. Music DNA learning resumes only when it was
enabled in the archive and the administrator explicitly selects it on import.
Link accounts and devices again after import.

## Transport

Paired clients POST JSON to `/api/djconnect/v1/profile/export` with the usual
bearer and top-level device_id, client_type and integer archive_version 1. A profile_id hint must match
the bound profile. Core checks ownership again after assembling the archive.
The administrative flow offers a five-minute signed HA download path. Both
responses are application/zip and no-store. There is no paired import, public
upload route, WebSocket file transfer or standalone chat or DNA download.
Older clients using the retired routes need updating.

## Release compatibility

The manifest records the DJConnect Core writer release in `release_version`,
the container schema in `version` and an integer schema per file in
`section_versions`. Core is the writer even when Apple or Pi saves the bytes.
An app build number or transport protocol alone cannot establish compatibility.

Patch differences within a major.minor line are accepted automatically only when
all schemas are supported. A different release line or unsupported optional
section requires explicit confirmation in HA, listing included and skipped
files first. Unknown optional schemas are never passed to their readers.
The DJ settings contract is checked separately. No supported profile reader,
missing release information or an unknown container format stops the import.
An unconfirmed plan is held only in the options flow and cannot be replayed.

## Files

Each ZIP has exactly six root-level UTF-8 JSON files. The manifest declares
format `djconnect.profile`, integer version 1 and the five data filenames.

| File | Data |
| --- | --- |
| profile.json | Profile identity, type, metadata, preferences, privacy, mood, likes and dislikes, descriptive policy and references |
| dj_settings.json | Saved DJ defaults with their contract version when present |
| music_dna.json | Retained listening profile, facts, signals and recommendations, including disabled profiles |
| chat.json | Retained, visible profile chat, independent of the client cache |
| sessions.json | Saved sessions and paginated visible timeline entries, including the current snapshot |

Core enforces a 32 MiB limit on both ZIP and combined JSON. It rejects duplicate
members, unexpected paths, unsupported container versions and duplicate JSON keys.
Files are read in memory without extraction. Legacy single JSON files are not
accepted. The archive is a portable data export, not a backup of HA credentials,
unavailable or deleted content, local media grants, playback actions or device state.
It cannot grant account access, permissions or entitlements. Restored chats
and session entries receive new identifiers. Historical snapshots retain text
and selected display metadata without reactivating playback or provider access.
Session aggregates are derived locally. Normal retention still applies.

The importer commits session data and DJ defaults in SQL, stages both personal
stores and publishes the profile last. If a normal publication error occurs,
it compensates the staged writes. These separate stores do not constitute a
single crash-atomic transaction across a host power loss.
