# AI cost overview v1

The About page can read estimated DJConnect AI costs for the last 30 rolling days.
Core attributes observed provider work to the authorized Profile and feature.
Measurement starts with the release that enables it. The amounts cover DJConnect
activity on this Home Assistant installation, even when another app uses the same key.

## Paired client contract

`GET /api/djconnect/v1/ai/usage/costs` uses the normal paired-device bearer
and `X-DJConnect-Device-ID` headers. The optional `X-DJConnect-Client-Type`
must match the pairing. The required `X-DJConnect-Profile-ID` is the client's
expected current binding, never an authorization or Profile selector. Missing
or invalid expectation returns `400`. A stale expectation returns
`409 profile_binding_changed` before reading the ledger. Core rechecks pairing
and binding after the read. The private, non-cacheable success response includes
the exact `profile_id`; clients validate it against their current Profile before
presenting any amount. The route takes no query or body.

```json
{
  "profile_id": "profile-exact-server-visible",
  "currency": "EUR",
  "window_days": 30,
  "channels": [
    {"id": "ask_dj", "estimated_cost_eur": 2.00, "partial": false},
    {"id": "tts", "estimated_cost_eur": null, "partial": true},
    {"id": "stt", "estimated_cost_eur": 0.003, "partial": false},
    {"id": "music_canvas", "estimated_cost_eur": 0.18, "partial": true},
    {"id": "dj_session", "estimated_cost_eur": null, "partial": false},
    {"id": "other", "estimated_cost_eur": null, "partial": false}
  ]
}
```

A number is the subtotal of measured costs. A null means there is no measured
amount in the window. An observed invocation with missing usage or pricing
sets `partial`. A partial numeric channel can have additional unpriced usage
or uncertainty about the applied pricing.
Do not infer a comprehensive account total, show token counts, or substitute
a zero for a null. Clients format any estimate in EUR according to their locale.

## Measurement

- Ask DJ, DJ session contributions, Profile-owned Track Insight and paired
  VibeCast generation read the configured OpenAI conversation agent's
  ephemeral usage trace. Track Insight and VibeCast appear in Other. The service
  request's unique HA context must match the trace. Unpriced models, missing
  provider counts and evicted traces leave the invocation unpriced. Ordinary
  HA conversation, unaffiliated requests and guest contexts are not attributed.
- Direct paired Ask DJ transcription reads the duration actually consumed by
  the qualified OpenAI speech entity. Typed HA AI tasks and speech generation
  are observed at their existing provider boundaries. Their current HA
  interfaces return results without billable usage.
- Music Canvas reads the completed image call in the same HA AI Task chat
  session. The [OpenAI image output calculator](https://developers.openai.com/api/docs/guides/image-generation#calculating-costs)
  prices supported GPT Image models using the resolved quality and original
  dimensions. The estimate is partial because Home Assistant does not expose
  the remaining prompt and Responses model charges. Missing or automatic
  quality metadata and unpriced models leave the image unpriced. A prepared
  image is counted when generated. Reuse does not record another call.
- Current supported text rates are the standard uncached short/long-context
  [GPT-6 Luna list rates](https://developers.openai.com/api/docs/models/gpt-6-luna).
  STT uses the published
  [GPT-Transcribe duration rate](https://developers.openai.com/api/docs/models/gpt-transcribe)
  or the listed duration estimates for
  [GPT-4o Transcribe](https://developers.openai.com/api/docs/models/gpt-4o-transcribe)
  and [GPT-4o Mini Transcribe](https://developers.openai.com/api/docs/models/gpt-4o-mini-transcribe).
  Provider cache discounts, optional tool fees, service tier changes and
  taxes may affect the invoice. The provider trace omits the tier actually
  applied. Automatic tier uses the standard-list estimate with an uncertainty
  indicator. Explicit alternate tiers remain unpriced. Enabled web search or
  code interpreter also makes the estimate partial. USD estimates use the
  [ECB reference rate](https://www.ecb.europa.eu/stats/policy_and_exchange_rates/euro_reference_exchange_rates/html/eurofxref-graph-usd.en.html)
  of 1.0907 USD/EUR for 1 December 2026.
- The private ledger holds the Profile hash, timestamp, channel, estimated
  amount and whether pricing was incomplete. It stores no model payloads,
  prompts, audio, tokens, trace ID or billing credential. Records are excluded
  at 30 days and pruned on new activity. The 20,000 recorded calls per Profile
  cap bounds local storage and retains an incompleteness indicator within the
  affected window.
