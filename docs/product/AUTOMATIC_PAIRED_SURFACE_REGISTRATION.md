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

## Proposed recovery for an existing Apple pairing

This draft covers explicit repair when ordinary iOS/iPadOS pairing still works
and Core can prove that the original native pairing record is terminally
retired. Normal pairing and push enrollment keep their existing automatic
flow. Restart, HTTP 503, missing metadata, an unknown commit or pending
withdrawal cannot initiate repair.

1. An authenticated Home Assistant owner selects the existing DJConnect
   ConfigEntry. Core verifies a uniquely bound, enabled, loaded entry for the
   same device and client type as the ordinary pairing. It captures the exact
   original entry, credential generation, HA installation and terminal
   native record. Core issues an unpredictable single-use challenge with a
   bounded lifetime. A Profile role, previous pairing code, app installation
   ID or approval for another device cannot substitute for owner selection.
2. The user explicitly confirms in the same app while it authenticates with
   the original paired credential and supplies that challenge. Core
   compares the captured coordinates before staging and again at commit.
   Reject ambiguous matches, challenge reuse and changes to the installation,
   entry, device, client type or credential generation, including changes
   away and back. Reserve the original operation durably before staging a
   replacement. An identical replay reads that operation, and different
   input cannot join or replace it.
3. Stage a fresh Core-generated credential in protected storage. The app
   confirms durable receipt before commit. Until commit, the original
   credential continues to authenticate ordinary operations and the staged
   credential can authenticate only its original receipt confirmation and
   operation status. Keep credential bytes out of operation receipts, logs
   and API payloads. Definitively failed or expired staging leaves the
   ordinary pairing intact.
4. Synchronously fence the original native generation and all its queued
   enrollment, publication and read work before the first commit await.
   Replace the ordinary credential on the same entry. Preserve the app
   installation identity, ConfigEntry, Profile/backend binding, settings
   and server-side history. The old native row remains terminal. Require
   authoritative durable readback of the replacement entry binding and a
   fresh server-owned pairing generation before declaring success. Local
   fencing and verified provider-side withdrawal are separate outcomes.
5. After a lost reply, the same app reads only the original operation's
   outcome using its staged or committed credential. The old credential may
   read pending status while current. After replacement it cannot obtain the
   new credential or a positive outcome. After restart, reconcile the same
   pending operation against authoritative durable evidence. An unknown or
   partial outcome leaves native work closed and creates neither a second
   generation nor a new challenge. An acknowledged replacement uses the
   ordinary automatic enrollment flow. WidgetKit starts off at revision 0
   and requires a fresh explicit in-app opt-in before first-key work. Other
   channels retain separate authorization and inherit no retired grant.

Core uses the authenticated HA owner-session and existing app pair as the
separate gates described below. Apple gives the user explicit confirmation
before sending the ticket, and only acknowledges staging after device-only
Keychain readback. API ownership still verifies exact withdrawal and
admission for the old and new generations. Status, consent GET, existing
`/pair` retry and HA restart do not create a replacement generation.

Qualification needs owner-only and app-only rejection, cross-device challenge
use, expired or conflicting confirmation, concurrent repairs, credential
change before confirmation, stale native callbacks, lost replies before and
after commit and restart at each durable write boundary. Assert preservation
of Profile and settings, successful ordinary authentication by the new
credential, denial for the retired credential, one generation across replay
and WidgetKit remaining off until a fresh choice is committed and read back.

### Explicit owner-to-app handoff

The Home Assistant owner opens the existing DJConnect iPhone or iPad entry's
settings, selects **Repair the iPhone or iPad widget connection**, and
confirms **Create QR code**. The live, authenticated owner request produces
the same ticket as the API below. The QR is shown only on the terminal
options-flow result. Selecting the option or opening the form creates
nothing.

All operations here require HTTPS and no query parameters. The authenticated
active Home Assistant owner uses a normal HA session bearer to send
`{"contract_version":1,"entry_id":"<existing-entry-id>"}` to
`POST /api/djconnect/v1/push/native/pair-recovery/widgetkit/prepare`.
Core accepts only an enabled and loaded iOS entry with the exact saved ordinary
pair and a terminal native PairJournal row. The current ordinary binding
and the retired native binding can differ for the same entry. Core binds
the challenge and staged credential to the separately authenticated
current ordinary pair. If that exact ordinary binding has no terminal row,
the entry must have precisely one retired native row and zero recorded
ones. The ordinary pair can still be authenticated for explicit recovery
while its passive native fence is closed. That fence remains closed
for ordinary rich traffic. Any later invalidation changes the
original authorization witness. Native history conveys no ordinary
authentication or API permission.
The response contains exactly
`contract_version`, `operation_id`, `original_generation`, `binding_digest`
and `challenge`. The challenge is 32 random bytes represented as canonical
unpadded base64url, valid for five minutes. It is a private pairing QR or
explicit local handoff, not a URL, device credential, or push grant.

After explicit app confirmation, the app posts that exact object to
`/api/djconnect/v1/push/native/pair-recovery/widgetkit/confirm` using the
existing paired HTTPS origin, exact iOS device identity headers and original
ordinary bearer. Core holds a single replacement in its private, atomic HA
staging store and returns exactly `contract_version`, `operation_id`,
`original_generation`, `binding_digest`, `state:"staged"`,
`replacement_generation` and `credential`. The staged credential is
generated with 32 random bytes in the same base64url representation and
is accepted only in the original recovery operation until the new pair is
committed. Repeating the same valid confirmation returns the same stage.

After an exact local Keychain readback, the app submits
`contract_version`, `operation_id`, `original_generation`, `binding_digest`,
`replacement_generation` and `credential_sha256` to the same prefix's
`/commit` endpoint, using the staged credential as bearer. Core verifies
the staged credential and exact receipt, including its hash. This attests
app receipt via the protected channel. Normal native key enrollment remains
separate. Core reserves the commit before changing the ordinary credential
on that same entry using Home Assistant's config API. After reading back
the actual saved HA configuration and reloaded entry, Core atomically
records the new PairJournal ACK and the terminal recovery outcome. A
successful commit returns the status receipt described below.

If an interruption leaves configuration and SQLite between writes, the
same app can retry that exact commit. It can finish a previously reserved
commit only when the exact replacement is already durably present for the
same entry. It cannot repeat the mutation or mint another replacement.
Before commit Core requires the original live authorization fence.
Restart, re-pairing or replacement of that fence invalidates the unused
ticket. An unused, expired stage can be revoked by an authenticated owner
before reserving a fresh operation. An unknown operation that began
commit remains closed for reconciliation.

### Committed iOS WidgetKit status readback

The paired HTTPS `POST /api/djconnect/v1/push/native/pair-recovery/widgetkit/status`
takes a JSON object with exactly `contract_version: 1`, `operation_id`,
`original_generation` and `binding_digest`. Use the existing iOS device
identity headers and the replacement ordinary bearer. UUIDs are canonical
lowercase UUIDv4. The original binding digest is the lowercase hexadecimal
PairJournal binding.

The success response echoes those four fields and adds `state: "committed"`,
`replacement_generation` and `credential_sha256`. The latter is the
lowercase hexadecimal SHA-256 of the exact replacement bearer credential
without the HTTP authorization scheme. Success requires the terminal recovery
row for the same HA entry, the matching current replacement generation and
durable readback from Home Assistant configuration and PairJournal. The
response carries no credential. Missing, staged, ambiguous or superseded
operations cannot return a positive receipt. Retries have no write or
enrollment effect. This endpoint does not implement owner selection, staging
or commit.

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
