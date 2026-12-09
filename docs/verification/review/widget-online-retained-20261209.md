# WidgetKit online retained contribution: Core review evidence

This is draft review evidence, not a successor to the published 4.1.21 qualification.
The patch routes the separately granted, current schema-4 Widget projection to the
same online read and change signal. Schema 2 continues to supply playback only on
the online path when the exact retained grant is absent or withdrawn. Non-online
and Watch paths are unchanged. No content is sent in the reload signal.

Exact base `65ac37d5ae82de547aa528f64d6389e9f669252f`. The 392 shipped files were
pinned before and after the isolated matrix. Only the two Core Widget runtime files
differ from the protected HA-dev rollback artifact. The 57 pinned SDK scenarios
passed in local labs using cached exact images, network disabled and synthetic
external inputs. Counts, source and raw-output digests and the unchanged original
provenance are in the adjacent [matrix](widget-online-retained-20261209-matrix.json)
and [derivation](widget-online-retained-20261209-derivation.json).
No live HA, native device, APNs delivery or permission claim follows.

The broad offline release test still rejects the existing authoritative receipt
set, which remains bound to the previously qualified source. Do not merge on this
draft record alone. Use the reviewed fresh adapter outputs to regenerate the
successor receipts, keep historical evidence unchanged, and require the protected
checks. The separate developer-host gate used a current agent-run canonical check
(exit 0, onboarding 4.5.15) under the repository owner's explicit one-rollout
permission. It is not represented as a developer-run check.
