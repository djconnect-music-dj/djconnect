# Push notifications

## Current Core contract and diagnostics

Contract authority: [Apple Push Notifications](../../API_CONTRACT.md#apple-push-notifications)
and the owning central API contract. This summary relocates the former HACS
README explanation; it does not amend the protocol or prove native delivery.

iOS, macOS and Apple Watch clients register APNs tokens through
`POST /api/djconnect/v1/push/register`. If Home Assistant does not yet have a
per-install `djci_` relay token, the Apple client obtains a central-issued
short-lived `djcboot_` proof from the trusted Apple pairing issuer and includes
it in the `/push/register` payload. Home Assistant exchanges that transient
proof for a per-install token through `/v1/install/token`, stores only the
`djci_` token and then registers the APNs device with the relay. Home Assistant
does not locally mint, request or store bootstrap proofs. It validates the
paired client identity and forwards only redacted registration metadata to the
DJConnect relay; APNs provider keys and raw APNs tokens are never stored in Home
Assistant.

Development-signed Apple builds may send `push_environment: "development"` when
their APNs entitlement targets the sandbox. DJConnect normalizes that to
canonical `sandbox` in relay calls, status and registration responses. Production
builds must send `push_environment: "production"`. If registration reports
`missing_bootstrap_proof`, the Apple client should request a fresh proof from
the trusted Apple issuer and retry `/push/register` with `bootstrap_proof`. If
registration reports `invalid_bootstrap_proof`, `bootstrap_proof_expired`,
`bootstrap_proof_used`, `install_id_mismatch` or `bootstrap_rate_limited`,
request a fresh proof or pair the app with Home Assistant again, then retry push
registration. The legacy `/push/bootstrap` endpoint returns
`bootstrap_proof_unavailable`; HA/HACS never calls central proof-issuer routes
and never has relay, pairing-issuer or APNs provider secrets.
When Music DNA is enabled, Home Assistant sends at most one daily
`music_discovery_ready` APNs wake/sync hint around 08:00 local time with
`body:"Je nieuwe aanbevelingen staan klaar!"`, `open_target:"music_discovery"`
and a deeplink to Ontdek. Clients should open Ontdek and refresh the Music
Discovery backend feed; the push never contains recommendation contents.
Home Assistant also refreshes Music DNA and the Music Discovery cache
server-side about once per hour when Music DNA is enabled, using compact
Spotify recently-played/top profile data as recommendation seeds.

### Ordinary iPhone and iPad Moments

The portable Core producer can prove a newly committed Moment for the exact
Profile, paired device and active session. It uses the installation's existing
relay credential and ordinary registered Core signing key. An authenticated
pair status can restore the producer's recipient evidence after a restart. The
challenge binds the original Moment and pairing generation for at most five
seconds. The relay checks the device's current Moments preference before sending.
Core makes one dispatch attempt for the occurrence and keeps it spent if the
outcome is uncertain.

The signed Moment envelope may include a `moment_title_kind` from the DJ Moment
catalogue or `music_announcement`. Relay uses the event locale to render that
fixed label in the notification title. This applies to both the ordinary Apple
routes and the owned Watch route. The body and original Moment destination
continue to come from the existing transport. Roll out the Relay decoder first
so it can receive both the legacy envelope and the typed envelope from Core.

The existing Moment publisher currently uses its configured authority. Selecting
the portable producer requires qualification of the production relay, provider
and recipient enrollment. The source addition leaves publication behavior in
place until those dependencies are available.

### Live Activity host enrollment

An ordinarily paired iPhone or iPad can prepare the host's App Attest role
through the Core prefix `/api/djconnect/v1/push/native/live-activity/host-wake/`.
It submits the four `POST` operations `witness/challenge`, `witness/confirm`,
`role/challenge` and `role/complete` after normal Live Activity consent. Core
binds each operation to the existing device, Profile, session, and consent
generation. The existing installation key proves the pairing and a dedicated
role key proves Core's request to the relay. The app supplies its own neutral
assertion and separate App Attest role key.

The verified role is proof of host enrollment only. Push delivery still
requires a current app wake target and the relay's separate send authorization.
Core retires the locally retained attempt when Live Activity consent is turned
off. It forwards the exact prior ON generation through the ordinary relay
withdrawal route when the existing pairing is still registered. Core reads the
committed ON and OFF decisions and the existing paired transport from storage,
so this does not depend on retaining the role attempt across a restart.

When an ordinary target original is available, registration must use the
retained UIKit token hash, a fresh witness for the same consent and session, and
the verified native role. The original also requires independently issued HA
origin, identity policy and deployment policy hashes. The ordinary role
receipt itself supplies the signed Apple environment receipt only.

### Paired proof for individual iPhone and iPad alert preferences

Core can capture an explicit Ask DJ or Moments choice from the authenticated
iOS device. The proof uses the existing registered neutral pairing, its Core
key and the current committed Profile. It includes the original relay
registration ID and consent generation when changing or withdrawing an
existing channel. A registration proof binds a digest of its APNs token. A
withdrawal carries only the channel and exact preceding receipt.

The proof uses the stable neutral operation and the Core key already in private
custody. After a Core restart it reads the durable original and confirms that
the relay still considers it registered. The app supplies the original neutral
operation ID through the authenticated request. The relay challenge binds the
complete canonical request for up to five seconds. Core signs one challenge for
that capture and keeps the attempt spent if its response is lost.

A transport rotation proves the prior registration and the digest of the new
token as a separate action. It carries no channel choice. Core applies a signed
request once. If its result is uncertain, Core asks the relay to read back the
same proof while the original pairing and Profile are still current.

The paired route is `POST /api/djconnect/v1/push/native/installation/alerts/consent`.
Core stores the exact signed proof before sending the change. The store holds
the digest of the APNs token and excludes the token and relay credential.
After a restart the app can use `POST /api/djconnect/v1/push/native/installation/alerts/consent/status`
to recover the receipt with the same current paired transport, Profile and
Apple realm. Readback is a query against the original proof and performs no
new mutation. A successor paired transport needs its own authorized readback
before it can recover the older proof.

The app must retain the opaque receipt and generation for each channel before
it uses these routes. macOS and watchOS require their own verified issuer policy.
Existing alert routes continue to serve their current callers.

### Administrator diagnostics

The `APNs registratie` diagnostic sensor and `djconnect.test_apns_push` developer
action report readiness and errors. The action supports dry-run, or an explicitly
requested test event. Readiness is not proof of delivery. Keep the original
redaction boundaries: no APNs tokens, bootstrap proofs, bearer or install-token
values in diagnostics or reports. Pairing/transport, relay registration and
native push/voice acceptance are separate.

## Historical reconstruction (preserved)

The following July2026 reconstruction is historical evidence, including retired
client references, not current user setup guidance:

````text
# Push Notifications

## Apple Push Flow

`CONFIRMED_CODE` HA has `push.py` and HTTP routes:

- `POST /api/djconnect/v1/push/bootstrap`
- `POST /api/djconnect/v1/push/register`
- `POST /api/djconnect/v1/push/unregister`

`CONFIRMED_CODE` HA forwards registration/unregistration/events to the central
API using install tokens when available. It redacts push tokens in logs and
persists push status, not raw APNs tokens.

`CONFIRMED_CODE` Central API exposes install-token/bootstrap-proof routes and
push register/unregister/event routes. APNs registrations are stored in D1 with
token hash and encrypted token fields. Push delivery uses APNs sandbox or
production endpoint based on environment.

```mermaid
sequenceDiagram
  participant Apple as Apple client
  participant HA as HA DJConnect
  participant API as djconnect-api
  participant APNs as Apple APNs
  Apple->>HA: push bootstrap/register payload
  HA->>API: /v1/install/token or /v1/push/register
  API->>API: store install/APNs registration in D1
  HA->>API: /v1/push/event
  API->>APNs: alert push
```

## Non-Apple Clients

`CONFIRMED_CODE` HA `push.py` supports Apple client types only. Windows tests
explicitly check no Apple/APNs push bootstrap flow is introduced.

## Unknowns

`UNKNOWN` Actual Apple entitlements/background mode configuration was not fully
verified in this pass.

## Verification Mapping

`APPLE-*`, `PRIVACY-*`, `NETWORK-*`, `RELEASE-*`.
````
