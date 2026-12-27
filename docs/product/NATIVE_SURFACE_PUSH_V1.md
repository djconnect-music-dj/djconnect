# Native surface push V1 — source preparation

The [online registration contract](WIDGET_ONLINE_REGISTRATION_V1.md) defines the
Core-clock WidgetKit and Smart Stack path and its extension read scope.

## Selected Watch consumers — 23 November 2026

The current user scope explicitly includes both Watch Moments notifications and
Watch Smart Stack refreshes. These are independent consumers. Smart Stack uses
the existing `watch_smart_stack` enrollment channel, surface token role `widget`,
platform `watchos`, extension `dev.djconnect.ios.watch.complications`, and widget
kind `DJConnectComplication`. Migration aliases do not enlarge the enrolled
target. It receives only the existing content-free `widget_reload` signal;
authorized content is read by the extension through the existing v4 background
read contract and original v3 native clock mapping. No iPhone Activity token or
iPhone cache supplies Watch authority or a replacement clock. An explicit Watch
task-owner adapter may support this existing platform, but requires the same
original Watch pairing, per-channel consent, issuer purpose, target digest,
read grant and original native clock qualification before becoming available.

Watch Moments retains its existing `watch.moment.notifications.v1` preference
and `djc-watch-moment/1` transport. A current original Moment locator opens that
exact Moment full screen; dismissing returns to the Watch main screen. It is
not permission for a Smart Stack registration, and Smart Stack consent is not
permission for alerts. Disabling either consumer fences its own pending work
before remote withdrawal and leaves independently selected channels eligible.
Unknown, revoked, expired or wrong-session locators never open a latest-Moment
substitute. Neither this selection nor source tests establishes APNs acceptance
or physical Watch rendering.

### Moment taps and delivery expiry

The existing `transport_expires_at_ms` limits dispatch, foreground presentation
and retries. When a user taps a delivered notification, iOS, iPadOS, macOS
and watchOS can ask the existing paired reader for the original Session and
Moment regardless of notification age. A tap never extends transport,
authorizes a new notification, replays a command or renews display rights.

Only the original, still authorized entry may open. Check the current pairing,
device preference, Profile, exact Session, Moment, retention and withdrawal
before accepting the answer. Reject malformed identifiers and invalid timestamps.
If the original is gone, leave it unavailable. A newer Moment cannot replace it.
A delayed tap alone confers no right to persist or restore a pending navigation.

## Automatic Core key custody selection — 23 November 2026

The requested production-equivalent enrollment must not depend on an operator
secret file or a hand-created positive witness. A concrete installation-owned
custodian may load the original private Core signing/binding keys from HA's
private atomic store, or create them once for a genuinely new installation
following an authenticated paired-device channel opt-in. Creating actual key
material is distinct from inventing an enrolled identity: an absent/unknown API
registration or delegation remains unavailable until its genuine verified ACK.
No key/reference from a test, old receipt or another installation is admitted.

Select the custodian only from the actual loaded installation credential/origin,
original durable pair, device/Profile/consent generations and current source.
Startup may wire a dormant service but performs no key or SDK operation merely
because a client is paired. Key creation records its original once-only durable
claim before generation/publication and never regenerates after an ambiguous
outcome. Preserve the same original key on retry/status; malformed custody,
installation/credential mismatch or missing original operation requires normal
recovery, not a replacement identity or an operator-file fallback. Private keys
stay in the owning HA service/store, never wire, logs or evidence.

The actual first-key/role/challenge/verification/registration chain remains
mandatory. A sealed winning registration ACK can carry its original custody
into the existing issuer lifecycle, but a separately current widget delegation,
channel target and field policy are still required by `WidgetIssuerOwner`.
Binding dialects are recomputed from their own original contract and real owner
objects; matching or copied hashes do not establish equivalence. Until the real
native and API decisions succeed, registration and provider dispatch stay closed.
This selects implementation of genuine missing production custody, not a waiver
of any gate or an assertion that positive enrollment already exists.

## Automatic enrollment for Apple push

Validate the same enrollment flow on HA-dev that a new production installation
will use. Start with ordinary app pairing and use the central API's existing
per-installation authentication. The approved test needs a fresh HA
installation and real paired Apple devices.

Push defaults to off. The user chooses separately for each device and channel.
The four channels are WidgetKit, Live Activities, Moments in the app, and
Watch Smart Stack. Pairing, a shared Profile, an OS notification permission and
a grant for local display or retained reads do not authorize push.

Core records the explicit choice under the current paired device. It binds each
authorization to the installation, device, pairing generation, consent
generation, channel and native target. The central API verifies that binding and
issues scoped credentials automatically. The Core and API lanes must qualify
the installation signing key, exact signed protocol and replay rules before
enabling issuance. The legacy bootstrap checks the request shape and limits its
rate. First trust additionally requires an independently verified original
pairing. Core and API must bind that proof to the enrolled signing key.
Evaluate reuse of the [existing native first-key flow](HOST_WAKE_FIRST_KEY_V1.md)
per platform. Apple uses the existing native renderer and proves the actual
target. Where the original pairing or platform proof is unavailable,
enrollment stays closed.

The Core pair journal captures the exact loaded ConfigEntry, including its
options. First-time central credential persistence replaces those options.
The automatic flow must complete that write before retaining the pair
acknowledgement for the native witness, or carry the same original pair
through only that verified credential write. A pending setup response,
status request, arbitrary options update or restored acknowledgement cannot
supply a replacement pairing witness.

Turning off one channel invalidates that device and channel's authorization
before awaiting remote withdrawal. Unpairing retires all authorizations for
that pairing. Renewal and recovery require current authorization and preserve
the original target scope. The API validates current authorization independently
of client and Core retries. The Watch preference and recovery chain stays
separate from WidgetKit. Live Activities use their own scope and field rights.

For each supported device and channel, capture the result of ordinary pairing,
opt-in, automatic enrollment, actual DJ publication, APNs acceptance, native
display or opening, and withdrawal. Verify the default-off case and that
withdrawing one device/channel leaves the other chosen scopes eligible. The
large widget receives a content-free refresh signal and reads the latest
authorized contribution through the existing v4 background read contract.

The isolated Cloudflare Access setup from #1528 remains in the historical test
evidence. The shipping Core runtime has no operator-mounted service token
setting. Customer installations use the central API and require no Cloudflare
configuration or operator action.

## Distribution and upgrade acceptance

The production relay serves currently supported TestFlight and development
distributions through the same account-independent enrollment routes. A fresh
Apple app connects to its owner's Home Assistant through ordinary pairing.
The owner then controls Ask DJ replies, Moments alerts, WidgetKit, Live
Activities and Watch Smart Stack independently on the devices that provide
each surface. The five push paths have separate acceptance evidence.

The owning platform selects APNs from each registration's verified app and
signing environment. TestFlight uses production APNs and Apple development
signing uses sandbox APNs. Both routes run against production infrastructure.
Enrollment and renewal use durable installation and pairing identity. An app
update within the same distribution retains the existing key and consent.
The signed build may enforce a supported minimum version. Every eligible later
build uses the same policy and does not require the operator to alter the relay
or provision a key. Switching distribution environments requires Apple to issue
the appropriate native credentials and keeps the two environments isolated.

Before marking a release operational, test a new ordinary pairing on a
separate HA installation and update an already paired installation from a
previous build. Exercise the supported iPhone, iPad, Mac and Watch surfaces
on both distributions where supplied. Run an actual DJ event with the app
backgrounded or the native system surface visible. Record provider acceptance
and the native result independently. In the upgrade case, verify stable
pairing, key and consent identity, plus continued delivery with the currently
valid APNs token. Exercise revocation of one channel and verify other enabled
channels still receive events. Record the signed distribution, exact build,
channel and device model without exporting identifiers, keys or tokens.

## Ordinary Live Activity consent

Live Activity push consent is a separate choice for each original iPhone or
iPad pairing. Core stores the choice against the authenticated pairing
generation. A fresh pairing starts disabled. Core requires the current revision
for each write and only acknowledges a replay while that exact choice is current.
The consent response records intent. Device and relay readiness have their own
proof and status.

Production enrollment must verify the Apple signing environment, the durable
installation identity and the ownership of the current ActivityKit instance.
The relay must recheck the separate consent and the original Session before it
may use that ActivityKit token. Republishing a WidgetKit consent, a historical
Live Activity token or an operator-selected test build grants no authority.

Ordinary direct ActivityKit enrollment uses the paired
`/api/djconnect/v1/push/native/live-activity/target` routes. The separate
`GET /readiness` verifies the current consent revision, active Session, and
the app's registered neutral transport before returning the API's
terminal-end-only readiness. It grants no token or send authority.

`POST /challenge` binds the actual ActivityKit ID, original presentation
identity and attributes, and update token digest to the current iPhone or
iPad pairing, locked display grant and exact durable Live Activity consent
generation. The challenge returns the unchanged API proof transcript inputs.
`POST /confirm` accepts only the captured update token and app proof while
the original is current. Core proves a separate private per-pair role key.
Only a first-role challenge permits proof of the neutral key in the separate
first-role possession domain. Each confirmation is once-only, and a token
replacement must name its exact previously confirmed registration.

The registered receipt establishes one ActivityKit target and its original
deadline. APNs delivery needs a separate live dispatch and provider receipt.
Rich update payloads additionally require the original permitted field-level
relay rights and their qualified codec.

The paired Host Wake owner can prepare a Core signature for the bilateral HTTPS
origin proof while the original native role, pairing, consent and Session are
current. It compares the claimed origin digest with the remote HTTPS origin in
the owning Home Assistant configuration and signs the closed nonce transcript
with the existing role key. The relay still needs an authenticated challenge
issuer that verifies the role signature and the matching Apple assertion and
consumes the challenge. The paired Core `POST` routes
`/api/djconnect/v1/push/native/live-activity/host-wake/origin/challenge` and
`/api/djconnect/v1/push/native/live-activity/host-wake/origin/confirm` use the
same local operation as the verified Host Wake role. The app supplies that
operation and its assertion. Core holds the relay credential and chooses the
configured HTTPS origin. It consumes the local confirmation before calling
the relay and requires the acknowledgement to match the issued challenge and
original authority deadline.

Role completion consumes its own neutral-key assertion. Before requesting the
origin challenge, a paired app asks Core for a successor witness using
`POST /api/djconnect/v1/push/native/live-activity/host-wake/witness/renew/challenge`
and confirms it on the corresponding `/confirm` route. Core retains the first
witness and role as the original authority and checks the successor against the
same pairing, native role key, live display purpose, consent and original
deadline. Once verified, the successor is the current witness for the origin
exchange. The app keeps using the original local operation to address these
routes.

After the origin is verified, the paired app requests an ordinary target
challenge using the original local role operation and the hash of its current
UIKit token. Core obtains the current relay policy for the exact origin receipt
and successor witness. It binds that policy to the original display purpose,
Profile and role, then returns the target challenge. Confirmation carries the
original UIKit token and the native role assertion. Core confirms only that
retained challenge and checks the relay's exact registration receipt and request
hash. An uncertain confirmation remains reserved for its original display
purpose in the running process. Repeating it cannot trigger a second request.

The terminal sender captures the confirmed target from the original active
Session before Core retires the display purpose. Only the same durable
Session's transition to `ENDED` releases that attempt. It rechecks the
owning pairing, installed credential, role key and consent generation before
signing a fresh bounded API challenge. A failed transition, changed consent,
expired target or uncertain send cannot replay the terminal effect. The
terminal request carries only the original target and correlation fields.

An accepted OFF closes local terminal work for the previous consent
generation immediately. Core validates the exact adjacent durable ON and
OFF records before forwarding a negative proof. A confirmed role signs the
ordinary withdrawal with its dedicated role key. An in-flight first role
keeps only its exact original and short-lived challenge, without the APNs
token or Apple proof. For that original, the dedicated role candidate and
the recorded neutral transport key sign separate negative-only transcripts.
The relay tombstones the previous consent generation. A fresh ON has its
own generation and receives no authority from the withdrawal.

### Live Activity consent version 2

On iPhone and iPad use the existing paired bearer, `X-DJConnect-Device-ID`,
`X-DJConnect-Client-Type: ios` and exactly one
`X-DJConnect-Live-Activity-Consent-Contract: 2` on both methods at
`/api/djconnect/v1/push/native/consent/live-activity`. GET has no body.
Both methods return the same committed fields with `Cache-Control: no-store`.

| Response field | Rule |
|---|---|
| `contract_version` | Integer 2 |
| `enabled`, `revision` | Boolean choice and integer revision, initially false and 0 |
| `consent_epoch` | Opaque 64-character lowercase hexadecimal value for this Activity pairing generation |
| `operation_id` | Current canonical lowercase UUIDv4, present exactly when revision is positive |
| `activity_transport_epoch` | Present only on a [recovered Widget-only generation](AUTOMATIC_PAIRED_SURFACE_REGISTRATION.md#live-activity-after-widget-recovery), equal to `consent_epoch` even while disabled |

POST accepts exactly `contract_version` (2), `enabled`, `expected_revision`,
`expected_epoch` and `operation_id` as JSON. Use the revision and Activity
epoch returned by GET and a fresh UUIDv4 for each user choice. Core verifies
the durable ordinary entry and the current native generation. Each accepted
new operation advances the revision. Replaying the same current operation
with its original inputs returns the committed result. A different valid
epoch returns HTTP 409 `native_live_activity_consent_epoch_changed`. A stale
revision or reused Activity operation on the same entry, including an earlier
generation, returns HTTP 409 `native_live_activity_consent_conflict`.

After an uncertain write, read back and compare the epoch, operation,
revision and choice before enrollment. A changed generation requires a new
explicit choice. Keep version 2 throughout recovery. The existing version 1
contract remains available on ordinary pairings and cannot read or write a
recovered Widget-only generation. The epoch alone confers no authority.

## Original widget issuer-to-service adoption — 23 October 2026

This source candidate adds the internal WIDGET-ONLY join between the existing issuer lifecycle and the HA surface service. Ordinary startup still supplies no enrolled owner, retains an empty purpose map and advertises no operational push availability. There is no new HTTP/configuration/Store/client credential-import route, operator enrollment, signer factory, public API activation, provider call or Activity/external-content permission.

A separate required `WidgetIssuerOwner.validate_widget_adoption` port must attest the same original enrolled witness and exact service/owner/device/binding/Session/Broadcast/grant/source/policy context. The implementation captures the pending original service context before the first await, guards existing issuer awaits, adopts only the original winning RAM object with a final no-await check, and keeps original clocks, deadlines and budgets. Session end, unload, explicit local withdrawal and service close synchronously fence pending and adopted work. Historical issuer status and withdrawal retain their separate authority and cannot restore a bearer. Closed replay handles retain opaque identities, not the old Session/Broadcast, paired headers or authority.

The new isolated HA qualification exercises actual pairing/source/Session/Broadcast, SQL15/14, HTTP and real software ES256 with explicitly synthetic pre-enrolled owner/RPC boundaries. The two adversarial cases deny adoption before task scheduling and scrub a late actual paired response after unload; original acquisition is once-only and idempotent. All twelve previous HA groups also passed against the identical263 product snapshot; both owned disposable containers were removed. No host configuration, provider, model, native device or installed HA effect occurred.

Independent preliminary review found two P2 retention defects in the new candidate: retired handles retained the original live context, and a late paired response could refill authority after fencing. Both were corrected; original and corrected pure counterproofs plus GC/race regressions are retained. The first full run remains recorded as3433tests/three current-fixture source-pin FAIL/seven existing skips. Ten current fixtures now join fresh original HA receipts; all previous fixture bytes and RAWs remain preserved. The refreshed complete suite passed3436tests in96.002seconds with seven existing skips. Forty-eight focused service/lifecycle/race tests also pass; whole-source review remains separate. Earlier failures are not reused as PASS.

API production remains actualc048 with deployment39936190936 and separate health smoke39936315814. Source preparation does not activate the compiled-closed issuer or settle actual operator approval, enrollment, signer custody, Core service admission, Apple registration/native receipt or Live Activity rights. HA-dev remains the previous qualified262-file/schema15 installation; this263-file candidate is not installed. HA-production remains unchanged while its native configuration result is pending. All24 retained requests and nine later gates remain tracked in their own scopes; all22 operational service gates remain OPEN.

Peter's same sole-writer/thread/automation window ends today15:15Europe/Amsterdam=13:15UTC, cutoff13:05; safe checkpoint and PAUSE by13:15, no automatic extension. No further paid budget, retention scope or Root Pi/device action follows. This candidate needs exact whole-source and commit review, normal protected source delivery and a separate originally qualified Final before any installed claim.


This additive transport does not yet advertise an available end-to-end push
feature. The capability `surface_push_registration.available` is `false` until
operator-enrolled, original purpose credentials can be adopted through a
qualified issuer. Ordinary pairing and installation credentials do not establish
that permission. This candidate does not enrol an installation, provision a key,
contact APNs, start an Activity, or demonstrate native delivery.

## Platform and role boundary

Widget tokens and Live Activity update/start tokens are separate roles. The
closed platform matrix is generated by `surface_push_contract.capability()`;
WidgetKit push requires the supported OS generation. A Mac or Watch displaying
an iPhone Activity does not acquire an independent Activity update token. tvOS
has no widget role. An unsupported role/platform/target combination is rejected.
Live Activity external-content profiles remain unadmitted until the Apple/API
owners qualify their exact Attributes, ContentState, date/null encoding, target
and transport rights. A widget signal does not confer those content rights.

## Existing owner, original permission

The HA process holds one surface service. A registration must retain its paired
device, Profile owner, provider/source connection, original Session/Broadcast,
operator delegation, purpose capability, target and original absolute expiry.
Those bindings are captured before asynchronous authority resolution. A fresh
Runtime value object during normal playback does not replace the Broadcast.
A withdrawn original authority cannot become current again after an ABA change.

The relay accepts only the original, scoped RAM `djcs_` credential and exact
HTTPS origin. It never imports a credential from client JSON, repairs a token,
uses `djci_`, copies installation identity into the body, redirects, or retries
an uncertain mutation. Background reads use a separate `djcsurface_` credential
for exactly one original registration. It cannot perform mutations or mint new
permissions. Restart/unload loses both process-local credentials.

## Routes and bounded effects

All five paths are POST-only beneath `/api/djconnect/v1/push/surface/`:
`context`, `register`, `revoke`, `status`, and `read`. Each response, including
method/authentication/input failures, is no-store and no-referrer. Requests use a
closed, duplicate-key-free JSON schema, bounded UTF-8 input and a body deadline.
The context is unavailable when no original issuer purpose exists. Status is a
local receipt, not proof of provider delivery.

SQLite schema 14 adds the bounded surface effect journal on the existing
persistence owner. A confirmed reservation and `sent_unknown` commit precede a
remote attempt. Save failure, stale journal-owner CAS, cancellation or a lost
acknowledgement cannot establish a usable read grant or authorize a retry. The
journal contains hashes and bounded receipt coordinates, not APNs tokens,
content, paired headers or bearer secrets. Its original operation lifetime is
not extended by replay. The provider ACK must match the original operation,
registration generation/revision, state and absolute expiry.

An original revoke or token rotation fences the prior row and its watch before
waiting for a lock or journal save. The dispatch child also checks the exact
original row, coordinates, phase, expiry and current purpose before sending.
A late ACK cannot revive that row. Session end withdraws before persistence can
yield; entry unload withdraws before platform teardown can yield. Failed teardown
does not rearm the former permission. Expiry collection retires a watch even if
an idle/paused Session emits no further Broadcast event.

## Widget signals

An explicit Session end clears every background read credential before the
persistence await. On a committed end, Core may send one content-free reload
through each previously registered, still-current WidgetKit or Smart Stack
target. The signal uses the original recipient, generation and budget. A
failed commit sends no terminal signal. Rotation, consent withdrawal, expiry
or unload still fences dispatch. The terminal signal is best effort. A later
read or the original rendering expiry still clears an undelivered reload.

A confirmed widget registration subscribes to its original accepted Broadcast.
It sends only the closed `widget_reload` signal. No contribution text, playback
metadata, artwork or client identity is included. The extension separately reads
an already qualified passive projection under its original background grant.
There is no provider lookup, generation, new image acquisition or lease renewal
on a background read. Unprepared images remain unavailable.

Progress ticks, repeated snapshots and registration replay do not create a new
push intent. Display changes include playback pause/resume, recording identity,
mood, persona, presence and already accepted contributions. One HA-owned worker
retains at most one coalesced later original operation ID. IDs are timestamped in
the original callback before any await. Original attempt budgets include unknown
outcomes; a failed signal is not automatically resent. Shared task capacity,
registration capacity and payload limits remain bounded. Provider acceptance
means acceptance of that signal, not rendering or listening on a device.

### Recovery after a transient failure

A failed or uncertain send consumes only its original operation. A still-current
subscription may offer a later authoritative observation with its own operation
and source deadline. It must preserve the paired device, channel consent and
session. Revocation and session termination close that scope. Media freshness
remains independent of the lifetime of the session or registration.

Relay can report ActivityKit pre-dispatch backpressure with an explicit bounded
wait or mark an older revision superseded. These outcomes carry no APNs
acceptance. The original source deadline and exact target still apply when Core
reconsiders the current projection. The application cannot infer device
delivery from registration, from a checked dispatch, or from an APNs receipt.

A visible Moment or Ask DJ notification is a committed event. Rechecking an
unsigned challenge request can recover a temporary reservation error within the
original deadline. Another provider attempt requires a definitive, retryable
rejection of the exact event for the same recipient. Absence of a receipt is an
unknown delivery outcome. It never grants a second provider attempt. Ask DJ
keeps the original requesting device. Moment fan-out keeps a bounded queue and
rechecks the original profile, channel and recipient when each job can run.

## Qualification boundary

Current source checks include synthetic-boundary unit/SQLite races and an
isolated Home Assistant 2026.10.0 HTTP/Runtime/SQL qualification. The harness uses
real pairing, source fences, route registration, persistence and Broadcast
lifecycle. Issuer admission, external API replies and clock advancement are
explicit synthetic boundaries; it has no external network, installed HA state,
operator key, native client, APNs or device effect. Original failed regressions
and superseded receipts are retained separately.

Full coherent-source tests, refreshed original HA fixtures, exact independent
source review, qualified issuer adoption and Apple/API native interoperability
remain release gates. The candidate stays in the existing draft PR under the
human merge/deployment hold. No partial native-delivery or installed claim is
made by this document.

## Signed issuer and original lifecycle preparation (API 134 / 2a6)

`surface_issuer_wire.py` implements only the closed offline statement grammar,
exact POST route/action/domain serialization, canonical public P-256 key
thumbprint and raw64 ES256 verification against API's unchanged public vectors.
It uses HA's standard cryptography implementation; the wire never accepts DER,
padded base64url, extra/private JWK fields or a changed operation/route/scope.
The public test vectors are expired synthetic proofs with no enrolled key.
Valid signatures establish byte compatibility, not operator approval or current
owner, source, grant, Session or deadline authority.

The required-port lifecycle supplies no actual enrolled-key owner, key generator,
key custody, operator enrolment or service adoption. Its constructor requires
an independently qualified owner and transport; neither normal pairing nor a
boolean approval can fill that role. The live purpose map stays empty and the
public capability stays unavailable. Activity profiles remain closed.

`begin(original_operation_id)` synchronously captures the original owner/key
generation witness, source, origin, closed widget policy and both clocks before
the caller schedules acquisition. Its opaque in-process management handle is
accepted only by its original lifecycle; a clone or a handle from another
instance confers no authority. Schema15 adds a separate hash-only issuer stage
journal, with at most64 identities and no eviction to restore an attempt budget.
Definitive SQLite commits precede both the challenge and issue signer/network
attempts. They share one original UUID but retain separate signed-body digests.
Nonces, signatures, keys, raw identity fields and bearer credentials are not
stored. Cancellation after a definitive commit still blocks the next effect.

Every suspending boundary rechecks the same original authority and UTC plus
monotonic deadlines. The server's challenge deadline can start after network
latency; the accepted local deadline is capped at the earlier original
pre-await120-second limit, UUID lifetime and grant expiry. It is never anchored
to response arrival. Only an exact winning nonreplayed issue response, followed
by the committed issue stage and current original guards, produces a RAM purpose
with the original grant anchors. Lost or duplicate responses remain unavailable;
there is no reissue with a new operation or a reconstructed bearer after restart.

Historical status uses the retained original handle and issue UUID, with a
separate current enrolled-key status authority even after grant expiry. It
returns unavailable metadata and never restores readiness. Withdrawal closes
the local purpose before cancellation, storage, signer or network waits, then
requires its own enrolled-key authority and a fresh bounded UUID. A lifecycle
close synchronously scrubs every purpose and prevents late ACK adoption. A lost
key requires the owning operator's reconciliation; it does not create a new key.

The dedicated issuer HTTPS adapter makes one request with no ambient bearer,
cookies, environment proxy, redirect, bootstrap or retry. The lifecycle independently
verifies the original raw64 ES256 envelope before invoking it. Requests are bounded
to16KiB and replies to8KiB, with an original deadline and at most10seconds for
the signing/network phase. Automatic response decompression is disabled;
`Accept-Encoding: identity` is explicit. Nonidentity encoding, non-JSON media,
duplicate relevant headers, duplicate JSON fields, invalid UTF-8 and unsafe
numeric values cannot become an acknowledgement.

Isolated qualification exercises real ES256 and SQLite15 with an explicitly
synthetic pre-enrolled owner and RPC boundary. A separate actual aiohttp loopback
HTTPS harness executes the product adapter with synthetic DNS and a temporary
test TLS trust root/key in container RAM. It accepts ordinary JSON and rejects
compressed, wrong-media, duplicate-header, overlarge, malformed and redirected
responses. This does not prove actual operator custody, production DNS/TLS,
service adoption, APNs delivery, native rendering or an installed integration.

The relay response boundary also requires strict UTF-8 JSON with unique object
keys at every depth. Non-finite/ambiguous numeric values, invalid Unicode text
and over-deep objects are rejected before any ACK is interpreted. The bounded
single network attempt remains consumed on such a response; parsing never
normalizes conflicting fields into readiness or triggers another send.


## Actual isolated HTTP consumer fixture

`examples/client_contracts/surface_push_v1/actual-ha-wire.json` retains actual HA2026.10.0 HTTP request JSON and response bodies from the disposable producer harness, with exact product/harness and original RAW hashes. It covers unavailable/no-purpose context, registration winner and replay, generation-preserving revision+1 rotation, separate background reads, status, revoke and unknown-outcome replay. HEAD is status/header-only. Synthetic issuer/API boundaries are explicit. Fixture credentials and captured original timestamps are test data, never enrollment, a fresh lease or native delivery evidence. Do not replace original timestamps or mint a grant from this fixture.

Rotation retains the registration ID, generation and original expiry; only revision increments by exactly one. The `djcsurface_` read credential is separate from paired app authentication and issuer `djcs_` mutation authority. Unknown outcomes do not return a read credential or authorize a new operation retry.

## Ordinary device Widget consent and first-key entry — 23 November 2026

The ordinary Widgets settings entry is selected to use the existing paired Core
widget-consent operation, rather than retaining the debug trial as its only
writer. An explicit per-device Widgets choice supplies user intent only. The
client must read the current authoritative consent revision, submit one original
operation ID against that revision, and independently read back the matching
committed consent before attempting ordinary first-key enrollment. A local
UserDefaults flag or historical local-only choice is not SQLite consent, an
issuer purpose, a native clock permission or a push grant.

The ordinary enrollment helper consumes the actual authenticated production
challenge's strict audience and original context; it must not substitute the old
HA-dev audience, operator credential file or a trial argument. Only the genuine
App Attest/key proof and matching original Core/API registration acknowledgement
can complete enrollment. Failed or ambiguous consent/registration remains closed;
replay uses its original operation and deadline. Withdrawal uses the same actual
paired consent owner and its own confirmed operation, immediately closes the
local channel, and preserves required remote cleanup until independently
confirmed. Reenabling is a new explicit consent transition, not restored authority
from the previous local preference.

This selection promotes only the already existing Widget consent/first-key
entry. Live Activities, Moments alerts and Watch Smart Stack retain separate
per-device/channel consent, original issuer and native-platform qualification.
Widget consent or first-key acknowledgement grants none of those rights. The
original sealed purpose, pre-I/O clock capture, independently qualified clock
mapping, source expiry, per-target policy and original read lifetime still need
real producers; ordinary UI enrollment does not manufacture them. The owning
Apple implementation must test conflict, lost reply, withdrawal during each await,
context/pair/Profile changes and independent-readback mismatch, without extra
provider effects or positive restoration from a persisted local boolean.

### Widget consent generation binding

The paired Widget consent route supports contract version 2 on explicit
negotiation with `X-DJConnect-Widget-Consent-Contract: 2`. The current response
includes an opaque `consent_epoch` as well as `enabled` and `revision`. A
mutation carries `contract_version: 2`, `expected_epoch`, `expected_revision`,
`operation_id` and `enabled`. Core checks the epoch and revision before applying
consent. An epoch conflict reports `native_widget_consent_epoch_changed`.

An authenticated, definitively retired registration returns HTTP 409 with
`native_widget_registration_revoked` and its own terminal `consent_epoch`.
Only a fresh explicit enable after observing that terminal state may submit
revision zero against the terminal epoch. The new consent is revision one in a
new epoch. An old operation may retry with its exact original values after a
lost reply. Core acknowledges a transition replay only while that same decision
is still current. The client must discard an older pending intent when its
epoch no longer matches and use independent readback before enrollment.

The first successful version 2 mutation atomically fences version 1 consent
writes for the same ordinary pairing. Earlier clients can read the original
version 1 response and can continue their version 1 writes until that pairing
adopts version 2. A transient provider or network failure supplies no terminal
epoch. The generation binding changes no native first-key, device, issuer,
placement or clock authority.

## Widget registration recovery

Check the whole receipt, including the original operation, generation,
revision and target, before accepting a definitive token rejection. HTTP 502
alone has no revocation meaning. A transport failure or provider refusal
without a proved withdrawal cannot authorize replacement. Keep the last
confirmed reference through a temporary inventory gap. Require fresh native
inventory, current consent and exact online status before reuse or rotation.
After an uncertain publication, a status read may identify the same live
winner within the original limits. Never reissue a consumed assertion.

The Watch checks its own pairing and current passive grant when the last
rectangular Smart Stack card is removed or added. A new grant invalidates
the old local registration claim. The extension cannot renew a host grant.
A mirrored alert, foreground app and complication have separate results.
