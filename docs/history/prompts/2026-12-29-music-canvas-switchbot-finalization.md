# Music Canvas SwitchBot finalization

SwitchBot Cloud rejected the HA Dev upload with status 190 and error 7301.
The frame had 10 of 10 album slots occupied. After the owner freed a slot,
the installed client submitted new artwork and the owner confirmed that it
appeared on the physical SwitchBot frame. Automatic deletion was off.

[Core source #2192](https://github.com/djconnect-music-dj/djconnect/pull/2192)
merged as `505c57463a6c87633c0e7d4ab03405f478fd62cb`. Core reports specific
SwitchBot upload states, keeps the previous preview on rejection and frees
the asset lease after an explicit rejection. The accepted-upload status
continues to require separate physical display confirmation.
[Apple #794](https://github.com/djconnect-music-dj/djconnect-app/pull/794) and
[Pi #288](https://github.com/djconnect-music-dj/djconnect-pi/pull/288) consume
those states in the five supported languages.

[CI repair #2194](https://github.com/djconnect-music-dj/djconnect/pull/2194)
merged as `5b51cbce55f245c0d8fe125743f9ee14ca8f4c84`. It changes only the
post-merge coverage job time budget. [Exact main validation](https://github.com/djconnect-music-dj/djconnect/actions/runs/52499637347)
and [release qualification](https://github.com/djconnect-music-dj/djconnect/actions/runs/52500793691)
passed. The record reports POST_MERGE_RELEASE_EVIDENCE_QUALIFIED for that commit.

The [internal HA release](https://github.com/djconnect-music-dj/djconnect/releases/tag/internal-ha-5b51cbce55f245c0d8fe125743f9ee14ca8f4c84)
contains Core 4.1.39. The downloaded archive is 6,042,961 bytes with SHA-256
`fe16bd36fcf67ea640d850c58d01e2ef1a2429ed9cb952f3aa422fd4f5ebc45b`.
All 410 product files match the Music Canvas source merge byte for byte.
The 58 isolated Home Assistant replays and their scope are recorded in the
[qualification matrix](../../verification/core-switchbot-delivery-matrix-20261229.json).
The EN/NL-only Help release remains 28 qualified leaves, with 42 pending
DE/FR/ES leaves preserved.

The approved installation target is HA Dev. Installation and runtime readback
follow this separate Finalization. The earlier physical confirmation used
the preceding installation. Acceptance of the newly installed Core and
native client builds requires separate evidence.
