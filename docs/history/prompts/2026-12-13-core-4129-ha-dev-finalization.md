# Core 4.1.29 on HA Dev

The performance and SQLite work landed in [PR #1989](https://github.com/djconnect-music-dj/djconnect/pull/1989). [Release PR #1990](https://github.com/djconnect-music-dj/djconnect/pull/1990) merged as `0a46085e63cb04ebc08fba00887cf61a24afdadd` after qualification of `c33fba2d1e31951cbc485f269abd520e4512f8c8`. The two Git trees matched. Core 4.1.29 includes the consolidated clean installer and the owner-scoped recent playback index in schema v27.

The release ran 58 isolated Home Assistant scenarios against 405 runtime files. The local suite accounted for 5,694 tests with 11 skips. The [official release](https://github.com/djconnect-music-dj/djconnect/releases/tag/internal-ha-0a46085e63cb04ebc08fba00887cf61a24afdadd) matched the qualified file manifest. The compressed package SHA-256 is `e5907a6428b2b26fd9b6d7b41e80c7c02b3702a5f3b1da00cb4589df4e6fe62f`. The durable post-merge qualification record SHA-256 is `5509a9596a1b3993cbcd2e9c329eb6632d712390fd0efefd9c597893ca2d2aa1`.

The HA Dev installation was recorded at `2026-12-13T07:46:20.199431+00:00`. Both local and external HTTP capabilities returned 4.1.29 and the WebSocket endpoints returned the authentication handshake. Independent disk checks confirmed all 405 package files and 5 generated renderer files. SQLite reported v27 with the expected playback index, a clean quick-check and no foreign-key violations.

The volume retains the verified previous 4.1.28 component and a pre-upgrade SQLite v26 backup. A synthetic recovery rehearsal preserved a session written after upgrading. Performance measurements remain scoped to the synthetic benchmarks.
