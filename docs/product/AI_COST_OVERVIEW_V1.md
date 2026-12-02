# AI cost overview v1

The About page can read estimated DJConnect AI costs for the last 30 rolling days.
Core attributes observed provider work to the authorized Profile and feature.
Measurement starts with the release that enables it. The amounts cover DJConnect
activity on this Home Assistant installation, even when another app uses the same key.

## Paired client contract

`GET /api/djconnect/v1/ai/usage/costs` uses the normal paired-device bearer
and `X-DJConnect-Device-ID` headers. The optional `X-DJConnect-Client-Type`
must match the pairing. The caller cannot select a Profile or supply a body.
Core checks the committed device binding and active Profile before reading,
then rechecks both pairing and binding before returning a private, non-cacheable response.
Only costs are returned.

```json
{
  "currency": "EUR",
  "window_days": 30,
  "channels": [
    {"id": "ask_dj", "estimated_cost_eur": 2.00, "partial": false},
    {"id": "tts", "estimated_cost_eur": null, "partial": true},
    {"id": "stt", "estimated_cost_eur": 0.003, "partial": false},
    {"id": "music_canvas", "estimated_cost_eur": null, "partial": true},
    {"id": "dj_session", "estimated_cost_eur": null, "partial": false},
    {"id": "other", "estimated_cost_eur": null, "partial": false}
  ]
}
```

A number is the subtotal of measured costs. A null means there is no measured
amount in the window. An observed invocation with missing usage or pricing
sets `partial`. A partial numeric channel has additional unpriced usage.
Do not infer a comprehensive account total, show token counts, or substitute
a zero for a null. Clients format any estimate in EUR according to their locale.

## Measurement

- Ask DJ, DJ session contributions and Profile-owned Track Insight read the
  configured OpenAI conversation agent's ephemeral usage trace. The service
  request's unique HA context must match the trace. Unpriced models, missing
  provider counts and evicted traces leave the invocation unpriced. Ordinary
  HA conversation, unaffiliated requests and guest contexts are not attributed.
- Direct paired Ask DJ transcription reads the duration actually consumed by
  the qualified OpenAI speech entity. Typed HA AI tasks, speech generation and
  Music Canvas generation are observed at their existing provider boundaries.
  Their current HA interfaces return results without billable usage. The
  configured GPT-Image-2.5 Flare bills by image tokens and has no applicable
  fixed size/quality price table. A cache hit does not count as a new call.
- Current supported text rates are the standard uncached short/long-context
  [GPT-6 Luna list rates](https://developers.openai.com/api/docs/models/gpt-6-luna).
  STT uses the published
  [GPT-Transcribe duration rate](https://developers.openai.com/api/docs/models/gpt-transcribe)
  or the listed duration estimates for
  [GPT-4o Transcribe](https://developers.openai.com/api/docs/models/gpt-4o-transcribe)
  and [GPT-4o Mini Transcribe](https://developers.openai.com/api/docs/models/gpt-4o-mini-transcribe).
  Provider cache discounts, optional tool fees, service tier changes and
  taxes may affect the invoice. USD estimates use the
  [ECB reference rate](https://www.ecb.europa.eu/stats/policy_and_exchange_rates/euro_reference_exchange_rates/html/eurofxref-graph-usd.en.html)
  of 1.0907 USD/EUR for 1 December 2026.
- The private ledger holds the Profile hash, timestamp, channel, estimated
  amount and whether pricing was incomplete. It stores no model payloads,
  prompts, audio, tokens, trace ID or billing credential. Records are excluded
  at 30 days and pruned on new activity. The 20,000 recorded calls per Profile
  cap bounds local storage and retains an incompleteness indicator within the
  affected window.
