# SwitchBot image access finalization — 2026-12-12

The owner authorized the protected merge of the pending SwitchBot change and
its normal repository finalization. The change integrates temporary HTTPS
image access with the existing Home Assistant administrator form.

Core PR [#1979](https://github.com/djconnect-music-dj/djconnect/pull/1979)
merged as `a10b2856129f9072a4b6aca0028f5841ccd062aa`. The merged tree
`3e3e87316690c5bdb9d233c090d35de8393f2aa8` equals the approved source tree
at `2af752be2902baf96b852bcd9c8521672161705a`.
[Owner Authorization](https://github.com/djconnect-music-dj/djconnect/actions/runs/48970663435)
passed for that exact candidate.

The Home Assistant SwitchBot frame form prefills the external HTTPS address
when temporary image access needs confirmation. One save stores the frame
settings and the initial address. Additional frames reuse the installation
address. An administrator can complete image access for an existing frame using
the same form. Dutch, English, German, French and Spanish share this behavior.

The [isolated HA replay](https://github.com/djconnect-music-dj/djconnect/actions/runs/48969980136)
passed all 58 scenarios, including the native options form and its SQLite
readback. The current qualification matrix binds 405 product files to the
exercised source. The two exact-candidate integration validation runs and the
cost-free Help preflight passed. The Help release scope remains 28 EN/NL leaves
with the 42 DE/FR/ES leaves unchanged and pending. The SwitchBot scenarios used
synthetic devices and zero model calls.

Exact-main [integration validation](https://github.com/djconnect-music-dj/djconnect/actions/runs/48971183453)
and [internal publication](https://github.com/djconnect-music-dj/djconnect/actions/runs/48971788808)
passed. The downloaded release archive matches all 405 qualified product
files. Its SHA-256 is `f31dc18f1efb5a12016ab4cccfcf40d341e864b5cbf3ea3aae17bcbe3f0ca91a`.
The independently verified durable evidence passed all twelve canonical checks
and has SHA-256 `a4a63774523e1322e00f6cfadc4779518ee1c87d322318d37ffef45a24e3639a`.

Repository State: `MERGED_RECONCILED` once this Finalization is merged and
verified on main. HA Dev installation and physical SwitchBot display
acceptance remain open. No new roadmap work is authorized in this record.
