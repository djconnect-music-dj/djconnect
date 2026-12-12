# Samsung Music Canvas preview finalization

Core [PR #1986](https://github.com/djconnect-music-dj/djconnect/pull/1986) merged as `764a5d4f741011445982c6563c40980a7c87098a`. Its source tree
`25572248a96d00428f3b56f0406bd13c2a756b10` matches reviewed revision `04717a058ed9e71b68de3691495835e02ee522f3`.
[Owner Authorization](https://github.com/djconnect-music-dj/djconnect/actions/runs/48983800987) passed for that revision.

Core offers a profile-bound last-confirmed preview when the paired Samsung
reports Art Mode `off` and returns the matching thumbnail. The paired request
carries its own revision. The Apple client labels the fallback **Last confirmed
artwork**. [Apple consumer PR #671](https://github.com/djconnect-music-dj/djconnect-app/pull/671)
tracks Apple delivery.

The Samsung thumbnail read succeeded on the selected 55-inch Frame. The paired
HTTPS and SQLite proof used synthetic devices and covers revision matching and
private access. All 58 isolated Home Assistant executions and all 5,682
accounted Core tests ran successfully, with 11 declared skips in the Core suite.

The [source-main validation](https://github.com/djconnect-music-dj/djconnect/actions/runs/48984198443) and
[release workflow](https://github.com/djconnect-music-dj/djconnect/actions/runs/48984875340) passed. The published
[internal Core 4.1.28 artifact](https://github.com/djconnect-music-dj/djconnect/releases/tag/internal-ha-764a5d4f741011445982c6563c40980a7c87098a) matches all 405 source files.
Its SHA-256 is `ca0807ab496d47f9ebac8b99427ba8ee382c07e0a162a8bdb5292903e3b9e9d9`. The durable qualification record
has SHA-256 `2d9a54794964292750267136ffee4b2d160b9cbe20a08028aeec754152d4fd81` and passed all twelve checks.

HA Dev installed this release at `2026-12-12T14:24:23.341975+00:00` and both
capability endpoints returned 4.1.28. Independent readback verified all 405
source files and the 4.1.27 package and SQLite rollback copy. The installed
adapter read a matching 384 × 216 JPEG from the 55-inch Frame. Rendering in
the Apple app awaits the internal Apple build.
