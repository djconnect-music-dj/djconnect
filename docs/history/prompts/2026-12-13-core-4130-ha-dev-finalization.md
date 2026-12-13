# Core 4.1.30 on HA Dev

[Source PR #1993](https://github.com/djconnect-music-dj/djconnect/pull/1993) added a consented Watch Smart Stack projection for playback detail and current contributions. The reviewed candidate `c4be771dd6703ed30818ef64dc61aa7f25cda970` and protected merge `afe0bb9c60dacdcb1435b19056c0421f8d73dae9` had the same tree. [Validation](https://github.com/djconnect-music-dj/djconnect/actions/runs/49103544126) and [release packaging](https://github.com/djconnect-music-dj/djconnect/actions/runs/49104212699) succeeded on the merge.

The [official package](https://github.com/djconnect-music-dj/djconnect/releases/tag/internal-ha-afe0bb9c60dacdcb1435b19056c0421f8d73dae9) matched the [qualified source files](../../verification/core-4130-watch-matrix-20261213.json). The archive SHA-256 was `1f3e03c7e470487349f9a6fe64b7026dc3f4bd4b81b0d1bc983eb6f02152c4c0`. The post-merge evidence SHA-256 was `7d57df7d6fc7c3acc26dd1a52c3e29a7895998c399d9d9dfba68b6a7b4daf38c`.

HA Dev had no open or opening DJ sessions when installation began. The configuration check passed. The installation receipt was recorded at `2026-12-13T11:56:25.237933+00:00`. Independent verification matched all 405 official files and checked five compressed renderer files against their source bytes. Local and external capabilities reported 4.1.30. Both WebSocket endpoints returned the authentication challenge.

The previous 4.1.29 package and installation metadata were preserved along with an offline SQLite snapshot. Both databases retained schema 27 and the playback index and passed quick and foreign key checks.

This verifies the Core installation on HA Dev. Native Watch registration, APNs acceptance and a visible Smart Stack update remain unverified.
