# Automatic native-surface registration after HA pairing

Status: human-selected product direction, jointly reviewed by owning API and
Apple. This document specifies lifecycle requirements, not a released wire
codec, implementation, credential, deployment or native delivery claim.

## Product flow

Normal successful Home Assistant device pairing automatically starts push
registration. There is no additional HA-owner, Profile-role or push-approval
screen. Required native platform permissions still use the ordinary OS flow.
The earlier proposal for a separate owner-approval action is superseded for
this flow; it must not be reintroduced as an implementation prerequisite.

The selected first presentation is playback status with its last-observed
timestamp. Titles, artwork, progress and a live/current guarantee are excluded.
The OS may retain an old display after a missed update or withdrawal; local
revocation does not promise remote notification delivery or OS erasure.

## A: paired-device enrollment

Start automatically from actual committed pairing, independently of an active
music Session or selected Profile. A successful HTTP pair response is not by
itself that commit: the current pending-flow response can say success with
setup_pending=true while holding pairing_received in RAM. The ordinary pair
handler updates runtime state and calls a synchronous config-entry updater;
that return does not certify durable storage of a new pairing authority.

Core must define the authoritative pairing/credential/entry commit and its
server-owned persistent pairing epoch, including uncertainty and restart.
Bind the real installation, Core instance, entry, device and client. Do not
substitute a client UUID, modified_at, a Profile revision, service boot counter
or a raw-token hash for this authority. A duplicate identical pair request or
lost pair response retains the same original epoch and operation; it must not
create a fresh lease. Actual replacement pairing or device-auth credential
replacement is a different authority transition.

Layer A grants device transport enrollment only. It grants no music status
read, event subscription, Profile access, Session content, native display,
Activity start or Activity update. The ordinary paired-device bearer can
authenticate its existing Core endpoint; it is not an issuer credential and
must not be forwarded or reused as one.

Separate parent transport identity from actual target readiness. A WidgetKit
token may not exist before widget placement. An Activity-update token requires
a genuine Activity. Missing targets remain pending/unavailable; never start an
Activity, invent an Activity ID, reuse app APNs as WidgetKit or select another
token role to manufacture enrollment success.

## B: later Session binding

When the actual authoritative Profile, source, active Session and settings are
available, bind a distinct narrower child to the exact original parent
enrollment ID, generation and pairing epoch. Capture real original witnesses
and revisions. No wildcard/latest Session, routing-hint entitlement, client
authority or synthetic Session may fill the gap. This happens automatically,
without another product approval screen.

The child's original validity is bounded by the parent and its own admitted
purpose, Session, source and settings. Later binding or native-token rotation
does not extend the original parent. Session/source/Profile/settings loss
retires the exact child synchronously before awaiting remote work; it need not
retire a still-valid device-only parent. Unpair, entry removal or replacement
of the HA device-auth credential retires the original parent and all children.
WidgetKit/APNs/Activity target-token rotation is a separate bounded target
operation under the same original parent validity, not that auth transition.
Observed A-to-B-to-A changes never restore an old pending operation.

## Required version, time and recovery decisions

The existing surface context/register v1/v2/v3 and frozen Core R9/API v2 are
Session-scoped. Preserve their exact codecs, rights and original evidence.
Layer A needs a separately versioned purpose/audience/domain and closed DTO;
no null/empty/fake Session or forged old owner-approval hash is permitted.

Before an operative codec is published, owning Core/API/Apple must select:

1. Exact pending-to-committed pairing metadata, authenticated reconnect/read
   route and non-secret epoch correlation, with no client-supplied authority.
2. Three distinct original bounds: short operation/native-proof submission
   cutoff, device-parent validity and narrower Session-child validity.
3. Automatic continuation after a definitively known terminal expiry under
   still-genuine current pairing, separately from an unknown or lost commit.
   A new admitted enrollment must never extend or replay the old one. A finite
   expiry with no continuation policy is insufficient for automatic use.
4. Existing paired-device migration and restart without inventing a historical
   epoch or forcing silent repair/re-pair. Unknown restore/rollback closes.
5. Exact status/error/confirmed outcomes, correlation and target generations.
   Read-only status cannot regenerate a handle, reset an attempt or extend time.
6. Genuine purpose-specific management admission, original clock witnesses,
   and a selected durable-before-effect adapter/commit-uncertainty protocol.

No numerical TTL is selected by this direction record. Do not copy old 30s,
UUID operation windows, legacy eight-hour lifetimes or Source153's fifteen-minute
delegation as a new policy. Actual caps of any selected dependency still apply;
in particular Source153's original owner action and fifteen-minute limit cannot
be bypassed by renaming its route. New A/B authority requires its own admission.

Capture original operations, witnesses and qualified deadlines before scheduling.
Reserve one-use durable state before irreversible effect. Unknown commit, lost
reply or cancellation is not permission for a fresh UUID, native acquisition,
renewed budget or cached-secret recovery. Preserve global counters for the same
actual key across re-pair and management epochs. Missing genuine management,
clock, persistence, native or provider facts leaves positive enrollment closed.

## Ordinary paired transport candidate

Core can prepare the API paired transport original for an ordinary iOS or
macOS pairing with a current durable PairJournal record and the installation
credential from that same loaded and persisted entry. The portable Moment
owner and device commitments derive from the current committed Profile link
and exact device. A dedicated private P-256 key belongs to that installation
credential. A transport receipt carries no native target, consent or dispatch
authority.

The candidate paired prefix is `/api/djconnect/v1/push/native/paired-transport/`.
Bootstrap accepts `{version:1}` or the same object with the genuine trusted
`bootstrap_proof`. It returns only `{version:1,state:"ready"}` or
`{version:1,state:"pending"}` following an own-entry credential save. The
missing-proof response is HTTP 428 `{"error":"native_transport_bootstrap_proof_required"}`.
This path needs no visible notification token or WidgetKit choice.

Challenge takes `{version:1,apns_environment}` and returns
`{version:1,challenge,original}` using the closed API #326 fields. Register
takes `{version:1,operation_id,apple_proof}`; its `apple_proof` contains only
`key_id_b64` and `proof_b64`. Core signs the same original transcript and
returns the verified API-shaped receipt. The original Core operation is
claimed before the first send. A lost register reply can be recovered with the
same proof while this original remains live. Retirement closes the exact
original locally even if the API reply is lost. Restart never reconstructs an
in-flight clock from the private key or historical claim.

The candidate status operation takes
`{version:1,operation_id,apns_environment}` and reads the exact current
original with the same own installation credential. For an older operation
under the same verified binding, Core returns only API-confirmed terminal
status. Apple may request `X-DJConnect-Paired-Transport-Status: 2` on this
read. Core forwards the request to the API. The API returns
`expired_unregistered` only when the exact original challenge has elapsed and
the original has no registration receipt. The response retains the original
challenge expiry and the version 1 body shape.

With this explicit state and matching expiry, Apple can recover even when it
staged an App Attest submission before the reply was lost. Apple preserves
the predecessor journal and requires a fresh Apple key. Replacement remains
bound to the same pair, Profile, signed environment and Core key, and is
blocked by any locally established key or receipt. A legacy `expired` reply
still permits replacement only before a submission was staged.
Authenticated `absent` for the current original allows retry of that exact
original from a fresh challenge. Through status contract 2, an established key
with elapsed evidence returns `stale`. Pending, registered, stale, retired or
unknown status does not authorize replacement. Retirement stays terminal for
that ordinary pairing generation.

### Recovery after the original Apple evidence expires

A paired iOS or iPadOS client can request status contract 3 with
`X-DJConnect-Paired-Transport-Status: 3`. The response still uses the version 1
body. Relay reports `expired_apple_evidence` only for an exact, previously
registered pair whose original Apple evidence has expired under a current
signed release. Temporary certificate-status expiry, missing evidence,
catalog rejection and withdrawal do not permit replacement.

A recovery challenge adds the exact `expired_predecessor_id` to the ordinary
Core request. Core journals one operation and attaches the original Core
key’s signature over the successor, predecessor and pairing binding. Relay
checks the same installation, device, Profile binding, pairing generation
and Core key before issuing a challenge. One successor can hold the slot,
and a lost reply preserves that operation. An expired unregistered successor
can be replaced while the original recovery authority still holds.
Withdrawal closes the entire pairing generation.

The Apple client stages a fresh App Attest key and proof for the new
challenge, then promotes its key only after validating the successor’s
registration receipt. Pairing and channel consents remain independently
owned and enforced. This recovery applies to the neutral transport receipt.
Each native target and its delivery route still requires its own admission.

### Relay refresh of Apple certificate status

Ordinary iOS and iPadOS delivery may refresh the Apple receipt-signer
certificate status for an already registered device. Core uses a separate
relay operation after reading the exact retained receipt near or after its
status expiry. It signs the operation, pair binding and previous verification
deadline with the original Core key. The relay checks the current installation
credential and signed distribution, then verifies fresh Apple CRL and OCSP
evidence. The result remains bounded by the original Apple receipt and device
certificate validity.

The initial receipt remains in custody. A new status verification changes only
the current evidence deadline for the same operation. In-flight delivery
checks retain their original bounds. A refresh neither opens a new App Attest
enrollment nor changes a registration, a channel preference or any
Session-scoped expiry. A lost refresh reply is resolved with status readback.
An unavailable or withdrawn witness grants no additional delivery time.

An older Apple build may already have the exact successful enrollment in its
protected journal. A later build sends that same attestation through
`restore-evidence`. Core signs its digest from the original pair. The relay
compares the prior Apple key digest and transcript, revalidates the Apple
receipt at its recorded issuance window, checks current Apple certificate
status and verifies the original release is still eligible. It retains only
the public Apple signer certificates for later checks. A pure status read
never sends a refresh request. An application update can resume this
enrollment without generating a replacement App Attest key.

Verification beyond the original Apple receipt or device certificate
validity requires a separately qualified Apple receipt or key transition.

Core routes these operations to the owning installation service. Positive
enrollment requires the protected API composition and signed Apple consumer.
The API issuer verifies the genuine bootstrap authority for fresh
installations. A legacy bootstrap proof alone cannot attest the underlying
pairing or signed app.

The production agreement is release-family based. An Apple client installed
through its standard signed Development or TestFlight pipeline and paired to
a fresh Home Assistant installation must be able to reach this transport with
every other push channel off. Qualify the actual signed app identity and APNs
environment for each supported family and verify the ordinary installation
credential exchange on a fresh pair. Administrative review binds the family and
its security policy. Routine builds and new installations use normal pairing
and attestation without an individual allowlist, extra secret, or API/Core
redeploy. Each channel still checks its own consent and target before delivery.

### Playback changes after host wake registration

After Core verifies the relay's correlated UIKit target receipt, it may
subscribe to playback changes on the target's original Session Broadcast.
A change in track, playback state, displayed metadata, artwork URL or
eligible contribution can trigger a content-free app wake.
Position ticks and duplicate playback observations do not emit another wake.
Before signing the relay's dispatch challenge, Core rechecks the original
device pairing, Profile and Session, consent generation, and verified HA
origin. The subscription and pending work end with withdrawal, session end,
or expiration of the original evidence. An uncertain dispatch is never
replayed.

The client must independently retain an admitted read for the same Activity.
Provider acceptance gives no evidence that Apple scheduled the app or that
the Activity was refreshed. This dispatch uses the existing validity bounds
for target and role evidence.

### Playback on an existing Live Activity

A separate private playback registration can update the Lock Screen and
Dynamic Island from the same ActivityKit content state. Only the original
target with explicit playback consent may receive track metadata and position.
The neutral registration stays status-only. When a track runs longer than
the 120-second observation window, Core can send a new qualified observation
after 90 seconds if it advances the source expiry. A seek of at least five
seconds can trigger an earlier update. Neither path extends the original
target lifetime or relies on a timer to invent a new observation.

If the challenge is deferred before dispatch, Core drops the sample. After
the cooldown a new observation of that track can qualify even when the
position follows the expected timeline. An uncertain dispatch retires the
updater. The independent end operation retains its own authority.

## Signed mobile WidgetKit selection

For a project role, an iPhone or iPad specifies its own signed build in
`project_release_build`, its platform in `project_release_platform` (`ios` or
`ipados`) and its explicit `apns_environment` on native pair registration and
on the renewal challenge. Both use the paired `ios` client type. A renewal
also supplies the prior `current_publication_operation_id`. These fields
select evidence. They grant no rights on their own.

Core signs a fresh nonce and the exact first-key receipt, publication,
build, platform and APNs environment under
`DJC-MOBILE-PROJECT-WIDGET-ROLE-STATUS-V1`. The Relay checks the signed host
and extension against the unrevoked project release and the current native
key. Internal mobile uses sandbox APNs and development App Attest. TestFlight
uses production for both. The existing Mac status transcript remains separate.

If Relay rejects the prior publication lookup, Core can compare up to four
recent durable publications from the same credential, pair and current
WidgetKit consent revision. Only a fresh Relay response for the exact
receipt, build and nonce can select the current publication. Recovery then
requires a new challenge, Apple assertion and winning Relay acknowledgement.

Core checks the correlated response again before accepting a successor.
The `project_widget_role` result identifies the admitted platform, build,
publication, role and both environments. A requested role that lacks
authority cannot fall back to a successful first-key-only result. A WidgetKit
token, active grant, placement and current content remain separate requirements.

## WidgetKit consent and automatic credential candidate

After ordinary pairing, Core may obtain and persist its own installation
credential. The application makes no operator or credential provisioning
request. The paired bootstrap response confirms durable storage only.
Push starts off. Each device chooses WidgetKit, Live Activities, Moments
and Watch Smart Stack independently wherever the channel is supported.
The device's WidgetKit choice does not grant a retained Session read,
a push destination or delivery admission.

The first HA-dev candidate uses the paired bearer, `X-DJConnect-Device-ID`
and `X-DJConnect-Client-Type` at
`/api/djconnect/v1/push/native/consent/widgetkit`. GET returns
`{contract_version: 1, enabled: false, revision: 0}` for an original
pair with no explicit choice. POST takes exactly `contract_version`,
`enabled`, `operation_id` (canonical UUIDv4) and `expected_revision`.
It returns the committed choice and revision with the same `operation_id`.
Every new accepted intent advances the revision, including an explicit off
intent on a scope already off. An identical replay returns its original
result, while conflicting content or a stale new request returns HTTP 409.
The application reads current state after POST before it starts first-key
work, including when reconciling a lost reply.

Consent is stored under the original pairing and a replacement pair starts
off. A consent write fences open first-key operations. Delivery requires
separate exact owner, target and publication admission, and verification of
provider-side withdrawal. The first-key and consent candidate stays closed
until HA-dev selects its private machine authority. A local Core consent
receipt does not attest an Apple device, authorize any other channel or
prove provider delivery.

## Definitive retirement and explicit new consent

A paired WidgetKit consent read returns HTTP 409 with
`{"error":"native_widget_registration_revoked"}` only when the same
authenticated HA entry has a durably retired current Widget generation and
no active record. An unavailable, pending, or ambiguous record remains 503.
An app or Watch can persistently turn only the affected switch off after the
definitive result.

A new user enable uses the ordinary WidgetKit consent endpoint with
`enabled:true`, `expected_revision:0`, and a fresh operation UUID. Core
atomically records a new Widget-only generation and its revision-1 consent
for that same current pairing. The previous native generation and consent
stay retired. The ordinary credential, Profile and session history are
untouched. Restart restores the new recorded generation without granting
Live Activity authority. The usual first-key, API policy, Apple and
delivery checks still run on the new generation.

Ordinary Ask DJ and DJ Moments notifications use the exact receipt returned
by the central APNs registration. Core queries it using the same device's
own installation credential. Authenticated terminal status adds
`push_registration_id`, `push_revoked_registration_id`, and the exact
`push_revoked_categories` to the paired status. Ordinary registration may
also return that terminal information with HTTP 409 for the same exact
record. An explicit enable sends `replaces_revoked_registration_id` through
the ordinary command and only accepts a different centrally acknowledged
receipt. Pending provisioning or a missing credential or receipt resets
stale registration status and leaves functional consent unchanged.

An explicit Watch category list controls Ask DJ only. A Watch with only
Moments selected may register a token with an empty ordinary category list.
Moments delivery still requires the separate signed Watch preference for that
recipient. Delayed registration or withdrawal responses cannot replace a
receipt after its owning pair or recorded receipt changes.

### Live Activity after Widget recovery

An iPhone or iPad with a recovered Widget-only generation starts with Live
Activities off. The user can opt in separately through [Live Activity consent
version 2](NATIVE_SURFACE_PUSH_V1.md#live-activity-consent-version-2). Core
checks the ordinary HA entry and verifies in the consent transaction that the
recorded native generation still belongs to that exact ordinary pairing.
The old generation stays retired. Recovery preserves the WidgetKit choice.

Only when the consent response includes `activity_transport_epoch`, scope
the app's separate Activity transport key to that value. After confirming ON,
send exactly one `X-DJConnect-Activity-Transport-Epoch` with that value on each
request under `/api/djconnect/v1/push/native/paired-transport/`. The paired
request bodies keep version 1. This header belongs only to the client and
Core. A missing, duplicate or mismatched value blocks this recovery path.
Core rechecks the exact enabled Activity operation and revision. A transport
receipt on this path cannot register an Ask DJ or Moments recipient.

OFF closes earlier positive work immediately. The pairing epoch may remain
the same after another ON, but an unfinished challenge from the previous ON
cannot complete under the new consent. Use the existing authenticated
transport status and expiry rules. A pending attempt stays pending until
the relay can establish its outcome. Session, display, role, origin, target
and provider checks still apply independently.

## Qualification and ownership

Core owns committed pairing/epoch, actual scope and automatic server trigger;
API owns its separately authenticated purpose/admission and durable journal;
Apple owns actual SDK role readiness, closed codecs and automatic client work.
Their source, protected delivery, installation, provider and native acceptance
remain separate. Core1368/Final1369 and API159/Final160 are delivered DATA-only
primitives, not proof of the new integrated flow. HAdev is not updated by this
document. No production migration, key action, SDK call or device effect occurs.

Required causal cases include provisional pair success before commit; duplicate
pair after lost reply; device enrollment without Session or native target;
distinct auth-token and target-token rotations; actual source/Session retirement
during commit; expiry versus unknown outcome; re-pair with the same actual key;
and late A-to-B-to-A responses. Original failures and all existing contracts
retain their own scopes. Normal exact reviews, protected source, separate Final
and original qualification are required before any successor delivery claim.

### Alert recovery on a restored pair

The paired iOS and Mac clients can negotiate discovery on the existing
bodyless GET at `/api/djconnect/v1/push/native/installation/alerts/consent`.
Use exactly one `X-DJConnect-Alert-Consent-Contract: 2`. The no-store JSON
response contains `version: 2` and `not_dispatched_readback: true`. Only a
restored registration also returns `alert_transport_epoch`, an opaque
64-character lowercase hexadecimal generation identifier. The original GET
without negotiation stays unchanged. Discovery grants no alert permission.

On restored registrations send one `X-DJConnect-Alert-Transport-Epoch`
with that value on each alert-scoped paired-transport request, alert
confirmation and alert status request. Do not mix it with the Activity
header. Reject stale, missing, duplicate and foreign selectors. The app
can discover the generation even while Live Activity is off. Core verifies
the paired credential, the saved native generation and its relationship
to the current HA entry. A change invalidates outstanding work.

Use the same neutral paired key and journal for the same recovered HA
generation. The epoch identifies that generation across purposes. Relay
requires a unique active transport for the physical device. Retain the
existing device binding, attested original, signed status checks, renewal
protocol and expiry. Never revive a retired transport or copy an Activity
or Widget choice into either alert channel. The Activity header cannot
authorize an alert operation. Keep consent proofs and exact operation
readbacks separate for Ask DJ and Moments. A local preference, a previous
claim and a transport receipt cannot substitute for a channel receipt.
Withdrawal and revoked choices remain effective across renewal and restart.
A new owner cannot use the previous owner's authorization.

A renewal can outlive the expiry observed when the consent was recorded.
Keep the last independent channel claim, including a withdrawal, across
unrelated writes. An exact pending readback requires a currently registered
transport with the same original, owner, installation credential, environment
and generation. Recheck the durable binding after persisting the proof, before
applying it and after the Relay replies. A readback cannot extend a grant.
