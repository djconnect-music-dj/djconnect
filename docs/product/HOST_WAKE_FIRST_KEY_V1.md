# Installation first key and original host-wake deadlines

This is the owning Core bootstrap contract for the existing rich surface's
content-free host wake. It creates no operational enrollment or device grant.
The first App Attest key is an installation operation before Core `prepare`:
`prepare` already requires its genuine 32-byte SDK key identifier. Requiring an
enrolled key or a Core Session/push purpose before that first operation would
make bootstrap circular.

## Concrete local custody boundary

The Apple owner captures an actual local operator intent under the reviewed
signing/install/first-key effect plan, the selected physical installation's
original identity and generation, the exact signed artifact, and the actual
on-device task/lifecycle and SDK support. The effect owner is private local
runtime custody. It has no JSON/Codable affirmative constructor; an incoming
pairing body, QR key, matching hash or `approved: true` cannot instantiate it.
Core supplies no first-key permission endpoint or replacement local owner.

Before SDK scheduling, the same installation records a unique durable SDK-start
claim and its parent-directory durability. The original task and installation
generation remain current immediately before `generateKey` and at callback.
Only the original canonical SDK result, decoded to exactly32 bytes, becomes the
installation's key-reference DATA. It is not a native verification receipt,
clock qualification, operator enrollment or push capability. The private key
stays in the OS; no export, account/key search or QR-key fallback is introduced.

Lost response, cancellation, process restart or missing original custody yields
UNKNOWN/CLOSED. It does not automatically call `generateKey` again, clear the
claim or manufacture a new installation generation. Any separately authorized
recovery preserves the earlier outcome and its own actual target/authority.
The OS/profile must genuinely support the explicit App Attest environment;
APNs environment, DEBUG, get-task-allow and local key existence do not establish
that environment or the eventual attestation certificate's category/AAGUID.

## Ordinary paired production enrollment

The production client also starts first-key acquisition from a committed local
pair and the same device's confirmed, explicit Live Activity opt-in. The
shipping owner binds the original app installation, paired device and Profile,
the actual ActivityKit target and foreground SDK task, and the APNs environment
produced by the signed distribution. It commits a single SDK-start claim in
app-installation custody before acquiring a key. Losing the original after
that claim closes the attempt. A later reconnect, build upgrade or reply does
not create another first-key attempt for that installation.

Before the first-key claim, the app performs a paired GET to
`/api/djconnect/v1/push/native/readiness/live-activity-host` with the exact
`session_id`, signed-host `platform` and `apns_environment`. Core verifies the
durable pair, committed Profile and active Session, and the same enabled Live
Activity consent before and after a fresh authority read. Only an authenticated,
exact readiness result from the production API can return a positive response.
Core uses the installation's already loaded credential and the canonical
`/v1/push/host-app-wake/enrollment/readiness` route. An unavailable or unqualified
API returns unavailable to the app before the SDK claim. Readiness does not mint
an operation, permission, APNs target, signing key or credential.

This local choice permits key acquisition only. Production role and target
registration still require independently verified App Attest evidence,
the exact Core pairing and active Session, and the channel's original consent.
The protected operator path retains its separate reviewed installation
selection. Neither path borrows a WidgetKit or Smart Stack credential.

TestFlight and internal builds include the production connection by default.
The distribution's signed Apple environment selects its APNs lane. Core's
ordinary installation enrollment and the relay's stable signing policy select
the owning HA installation and its verifier. A new qualifying build, Apple
device, or HA installation does not require an individually deployed Core
package, a relay redeployment, or a build-specific dispatch key. Channel
consent starts off and withdrawal retires only that device's original purpose.

Signing, profile/capability changes, installation, launch, key creation and proof
submission are distinct concrete effects. Their actual candidate, profile and
target must be reviewed under current human effect authority. This source
contract and connecting a device are not substitute effect authorizations.

## From key reference to genuine enrollment

After the first key, the real paired owner requests Core `prepare` with the
original SDK identifier and APNs token digest. The actual API's existing role
and pending/enrolled native state select immutable `native_proof_kind`.
The client never derives attestation/assertion choice from local key presence.
Core retains the issuer ACK, prepared SQLite ACK and original warm RAM before
publishing the prepared tuple. Private capabilities and API job IDs stay server
side. The retained R31 transcript gains no fields.

The original challenge and kind must match before one durably claimed native
proof operation. The real local effect owner checks the original installation,
signed host, task/lifecycle, supported SDK and its own original local resource
window before SDK entry and callback. Only the API's genuine certificate,
AAGUID/category, key/counter, policy and original nonce verification can admit
the result. Only a distinct durable target-registration ACK means registered.

## Clock ownership and exact guarantee

API owns the UTC deadlines for issuer, challenge, verification, registration
and dispatch. It rejects an issued timestamp later than its ORIGINAL request
capture and enforces expiry no later than original issued time plus the approved
cap. Later callbacks, later UTC observations and status cannot move those bounds;
actual current UTC and the independent SQL guards still apply at every effect.
Core retains its genuine live context and its own original wall/monotonic
ceilings, including the child's shorter wake ceiling after prepared handoff.
Core also retains an independent 30-second local proof-submission resource
ceiling from the original challenge request's pre-body wall/monotonic capture.
Challenge replies and fresh complete requests cannot restart it. The same
ceiling guards SQL claims/ACKs and HTTP disclosure; earlier acknowledged pending
verification can still be checked by status. Passing this local check does not
establish API nonce currentness or native admission.

Apple captures one actual ContinuousClock root before the first authorize and
uses only that local clock/domain for elapsed local resource checks. Related
contexts/rotations retain the minimum ORIGINAL local ceilings; loss or restart
is closed. It never converts received remote UTC or remaining TTL into a new
local deadline. No cross-OS rate factor, rho=1 assertion, receive-time reanchor
or generic clock-qualified boolean is used as authority.

The guarantee is local-current/once-at-start SDK custody and server-only
admission of its result. It does **not** claim that a local SDK call can never
start after an unknowable remote expiry: a delayed challenge can outlive its
API window while a separate local resource window is still open. Such a result
must be rejected by API without enrollment/registration or a replacement nonce.
A strict no-SDK-effect-after-remote-expiry claim would additionally need a real
clock/roundtrip bound; that stronger claim is not made by this contract.

Provider queue timing and actual device presentation before expiry are not
promised. APNs expiration retains the API-owned original deadline. The accepted
stale OS play-status observation grants no new server permission. This is one
rich surface with field-specific evidence/rights, not another reduced product
variant. Private Moment/artwork/licensed-field expiry or immediate revocation
requirements keep their existing separate gates; they are not relaxed here.

The first-key source, Core routes, actual receiving composition, native SDK
execution, provider receipt and installed user acceptance each retain their
own normal review, protected delivery and qualification. Synthetic operators,
keys or callbacks qualify no real native or provider action.

## Proposed production custody handoff before first prepare

Core already authenticates the installation to API `authorization/resolve`
using its existing installation credential. That operation only reads one
current operator role and its matching native policy or enrolled key. Core's
`prepare` reserves the original push child before that lookup. An unavailable
lookup cannot be recovered by sending another prepare for that parent with a
new operation ID. A new installation therefore needs a separate handoff before
its first prepare. This design is pending selection of a production custodian
and agreement across Core, API and Apple.

### Request and correlation

The Apple first-key owner generates the key before a Core Session is needed.
For initial production Live Activity enrollment, the same owner then keeps
the genuine SDK identifier, current host APNs token digest and an ordinary
paired connection. After authorizing a current display parent, it retains the
complete intended existing `prepare` body and a distinct once-only handoff
UUID. The handoff request consists of integer `contract_version: 1`,
`handoff_id` as a canonical version 4 UUID distinct from the prepare operation
ID, and `prepare` using that existing closed body. Reject unknown or duplicate
fields. Its positive scope is `live_activity`, platform `ios` or `ipados`, and
the APNs environment selected by the independent approval for that signed
installation. An approved internal build may use APNs `sandbox` on production
HA-dev. The signed `aps-environment` entitlement is the APNs input, with
`development` corresponding to `sandbox`. API receiving must serve the same
selected environment. App Attest environment and launch category are separate
evidence. The SDK identifier is canonical standard Base64 of exactly 32
bytes. The APNs value
is the SHA-256 of the original token bytes. The device posts no raw APNs
token, Apple key material, entitlement assertion or operator fields.

Core must capture the actual ordinary pair and original request lifetime
before body IO, then bind the intended prepare to the existing warm display
parent. It derives the same closed `RoleScope` used by `authorization/resolve`
from the exact pair journal acknowledgement, linked owner, device and current
configured provider binding. Core and deployment custody supply their own
installation identity, principal record and policy hashes. The retained
handoff binds the handoff UUID, existing `request_sha256("prepare", prepare)`,
canonical role scope hash and the exact current Core originals. It has a separate bounded
once claim. Proposing a handoff neither reserves an existing push child nor
starts an issuer operation, and evidence stored for it does not restore a
retired parent or pair.

The internal Core validator retains the handoff UUID, prepare and role scope
hashes, signed artifact and environment receipt binding, and a domain-separated
intent hash that also includes the warm parent's generation. The configured
signed-installation owner receives the original Core capture and selects the
approved target, installation, platform and APNs environment independently
of the incoming body. Exact mismatch, missing selection or replacement of
the selected owner closes this validation. It keeps weak references to the
original request and owners. Inspection reparses the envelope and rechecks them
under the existing request deadline before yielding canonical role lookup
data. The existing prepare path uses the same role scope derivation. Durable
once storage and authenticated readback on a later request are separate from
this validator.

### Protected Core signed installation selection

An installation can load an independent signed-host snapshot through
`DJCONNECT_HOST_WAKE_SIGNED_INSTALLATIONS_FILE`. The owning Core process reads
an absolute owner-only regular file with purpose
`host-wake-signed-installations-v1`, a strictly increasing `revision`, an
original `expires_at_ms` and up to 64 `installations`. Each installation binds
the existing role's `owner_binding`, `device_binding`, `source_binding` and
`paired_subject_binding_sha256` to the selected host bundle, installation,
platform, APNs environment, signed artifact digest and environment receipt
digest. Core resolves these four bindings from the same current pair journal,
Profile, source and warm display parent that produce its role lookup.

The signed artifact establishes the protected installation's initial signing and
environment evidence. The independently selected API native policy verifies
Apple's actual App Attest evidence for any subsequent build admitted under that
policy. Generating a receipt or pushing a new build carries no automatic
device consent. Replacement or loss of a signed snapshot closes existing
handoffs in that Core process. An already observed revision stays closed after
withdrawal. The protected publisher owns new revisions. The runtime selector
supplies the existing internal typed handoff with signed-host data, while
publisher setup, operator readback and native enrollment remain separate steps.

### Current Core consent witness

The owner-side handoff inspector can read the actual issued display original
and its immutable generation, display profile, intent and role-scope hashes,
the exact prepared role lookup and the independently selected signed-host
evidence. The witness is private in-process data available only through the
same original paired task. It has no affirmative wire constructor. It retains
the original authorize request digest and uses the original display generation
as its identity. This Core contract has no separate numeric consent revision.

The request's reported UTC ceiling is the earlier of the original display
deadline and the original handoff request's 30-second deadline. It does not
replace Core's independent monotonic check or the signed-host owner's own
expiry. The protected operator must obtain a fresh inspection at its decision
and effect boundary. A copy of a previous successful inspection, an ended
request, a replacement task or a closed original display purpose cannot
supply this readback.

### Authenticated operator readback

Core exposes `POST /api/djconnect/v1/host-wake/operator/consent` for the
independently selected API operator. It accepts a closed canonical JSON
request with version `djc-host-wake-operator-consent/1`, audience
`djconnect-host-wake-operator`, the existing Core installation ID, exact
API authorization ID, original handoff ID, prepare and scope digests, the
two original signed-host digests, a fresh 32-byte nonce and an original UTC
issue/expiry window of at most 30 seconds.

Core verifies an independent per-install P-256 API public key before looking
up the handoff or reserving the nonce. The API side pins a different P-256
public key for the Core response. Signatures use SHA-256 ECDSA with canonical
unpadded base64url IEEE P1363 bytes. The request header is
`x-djconnect-operator-consent-signature` and the response header is
`x-djconnect-core-consent-signature`. Signing prepends the distinct
`DJC-HOST-WAKE-CONSENT-REQUEST-V1` or
`DJC-HOST-WAKE-CONSENT-RESPONSE-V1` line and a newline to the canonical body.
The request and response keys are distinct from the ordinary pairing,
installation bearer, App Attest and existing API operator role credentials.

The signed callback task moves only reviewed request data into a waiting
original paired task. That original task inspects the actual retained
handoff, exact paired entry and warm display purpose and signs a response
only if the original, role scope and selected signed host still match.
The response binds the exact request digest and nonce, original purpose,
operation, generation and authorize digest, handoff intent and signed-host
digests, original display deadline, original handoff deadline and actual
observation time. The response carries no bearer, SDK key ID, APNs token,
rich frame, authorization record or native enrollment. A second valid
callback needs a different nonce and the same original authorization ID.
Unknown, revoked, expired and replayed requests do not receive a signature.

The owning HA process can load a dedicated installation configuration from the
owner-only file in `DJCONNECT_HOST_WAKE_OPERATOR_CONSENT_FILE`. Its purpose
is `host-wake-operator-consent-v1`; it binds `installation_id` to
`api_verify_spki_b64url` and `core_signing_pkcs8_b64url`. Use independently
provisioned private custodians and one explicit operator communication path.
The callback never opens or extends the original paired task. It makes no
operator authorization, native policy, first-grant record or APNs change.
No paired caller can ask this callback to sign arbitrary consent or create
its own operator role.

### Paired notification and role readiness

`POST /api/djconnect/v1/session/rich/push/handoff` accepts the closed paired
handoff above and captures the actual paired lifetime before reading its body.
With an explicitly provisioned `api_intake_origin` in the same owner file,
Core sends one signed intent to that fixed HTTPS origin's
`/v1/push/host-app-wake/operator/consent-intents` path. The endpoint is not
derived from the device, request body, redirect or ordinary API origin.
The enclosing Core task retains its original 30-second ceiling throughout.
It never retries a lost notification or opens a second handoff for that
same display purpose.

The intent is the existing version and audience with exact installation and
handoff IDs, prepare and scope digests, the exact closed role scope as data,
original purpose, operation and generation, original authorize digest,
selected signed-host digests, intent digest, fresh nonce, original handoff
deadline and observed time. Core signs it with the original response key and
the `DJC-HOST-WAKE-CONSENT-INTENT-V1` domain. The protected operator intake
validates that per-install key and exact assignment before consuming the
nonce and accepting a job. Its canonical signed 202 acknowledgement carries
version, audience, exact intent digest, nonce, handoff ID, independently
selected authorization ID and acceptance time. The ACK uses the
`DJC-HOST-WAKE-CONSENT-INTENT-ACK-V1` domain and the separate API request key.
Both domains are followed by a newline before the canonical JSON.

The acknowledgement admits the queue only. After an authenticated readback,
Core performs a bounded independent `authorization/resolve` read using the
existing paired installation credential. That read must confirm the same
operator authorization ID and exact scope with a current native policy or
enrolled key. Core can otherwise return pending or a closed error and never
claims readiness from its own signature. A handoff-managed original rejects
prepare before readiness and accepts only the original matched prepare digest
and independent operator authorization. Its ordinary prepare checks that
authorization again before issuer work. Already independently pre-approved
flows use their existing prepare route. Runtime keys, operator assignment,
private queues and physical acceptance remain separate deployment gates.

### Custodian and admission

A separately selected authenticated custody channel receives the binding
data under the exact current Core installation. API custody resolves the
installation credential to its actual record. The operator authenticates
independently, verifies the selected signed host artifact and environment
receipt, then applies the existing HMAC-only `operator/authorize` and
`operator/native-policy` contracts if policy permits. App Attest and APNs
environments stay separate. The policy's installation, target, native key
identifier and four role bindings must match the original handoff. Operator
IDs, key references, policy hashes, deadlines and approved signing identities
remain server-side. A paired caller's proposal and a structurally valid SDK
identifier provide no operator authority or native verification. A failure
or ambiguity in existing role lookup provides no proof that a new grant may
be created.

The reply carries integer `contract_version: 1`, `handoff_id`,
`prepare_request_sha256` and `state` as one of `pending`, `refused`, `expired`
or `role_ready`. It is tied to the exact handoff, pair generation, display
parent and prepare digest. Role-ready requires readback of the unique matching
API role and native policy. A separately authenticated request may observe the
same handoff while the original parent is still current. It cannot grant a fresh
window. Core verifies the actual existing API role again in ordinary prepare.
The first prepare uses the retained original body; a changed device, pairing,
provider, host installation, environment, key or token digest cannot reuse a
ready result. Existing pre-approved clients retain the existing seven-route
workflow. The existing R31 challenge, one-time native proof, distinct
registration receipt and content-free wake remain the only actual admission
path. Losing the original Apple or Core custody closes the handoff.

The selected custodian must be able to recheck the original Core handoff
at its approval boundary. Its publishing and admission scheme must keep a
handoff-managed grant distinguishable from an independently pre-approved grant,
including while the operator authorization exists but its native policy is
pending. Core must require the retained handoff for that first prepare. If the
parent or pair closes before readiness, the operator withdraws any provisional
grant using its existing authenticated withdrawal port. Later sessions use
their own current display parent through the existing prepare and API policy
checks only after the first enrollment genuinely succeeds.

### Qualification boundary

Approval may be asynchronous only within the genuine original owner windows.
Core and Apple enforce their respective original local deadlines, and the
operator and API enforce their own UTC deadlines. No received timestamp or
retry grants a new lifetime. A bounded authenticated status read must not
create grants, reopen a consumed attempt or return a credential. Core code
can reuse the existing prepare codec and role scope derivation. Shipping an
active handoff additionally requires the selected operator ingress, protected
signed-installation receipt source, exact Core-API principal binding and
cross-repository qualification. Cover mismatched scope and token digest,
ambiguous policies, duplicate submissions, cancellation, original-parent
withdrawal while approval is pending, unchanged clients with an existing
grant and real first attestation through physical APNs receipt. This proposal
does not provision a production target, key, operator channel or clock bound.

## Live Activity dispatch consent

Background wakes use a separate signed Core read at
`POST /api/djconnect/v1/host-wake/operator/dispatch-consent`. The relay selects
the owning installation from its protected assignment and signs the exact
canonical `djc-host-wake-dispatch-consent/1` request. The request names the
original authorization and purpose, their native original digest, the already
claimed wake operation and request digest, and a fresh 32-byte nonce. The
request has an original lifetime of at most 2.5 seconds.

Core matches the request to the actual in-flight Broadcast operation and
rechecks the original pairing, consent, session, and wake budget. The signed
response echoes the request, its digest, the observation time, and the earliest
applicable cutoff. Each original operation can produce one such response.
Retirement, expiry, an uncertain outcome, or a request for a different operation
leaves the relay without permission to send. Registration consent still has its
separate original purpose. The dispatch proof carries only authorization and
operation metadata.

The production relay must validate both signatures and the nonce and cutoff
before marking the original delivery attempt started. The signing identities
belong to the owning HA installation and relay service. A new app build does not
select different dispatch-signing identities.
