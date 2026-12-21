# Online WidgetKit and Smart Stack registration

A signed host submits the current WidgetKit token after normal DJConnect
pairing, per-device consent, native first-key enrollment and preparation
of the original widget purpose. The Watch uses its own paired identity and
confirmed Smart Stack display choice. Core verifies the signed relay role,
Profile, source, Session, token role, environment and target before registration.

`POST /api/djconnect/v1/push/surface/widget/register-online` takes the closed
version-1 widget registration body. Core captures the original submit and
purpose clocks before paired resolution and keeps both clocks on the server.
The exact registration operation is isolated from the two-request v3 entry
point. The existing journal, compare-and-set coordinate and relay checks
govern the effect. The response carries the operation ID and registration
status. It conveys no context handle, cross-clock budget or read credential.

The paired `widget/authorize-online-read` operation issues a credential for
the exact accepted online registration. The app stores it only in the
device-only shared Keychain. Host and extension match their signed Apple
environment. The saved record carries routing and comparison data. It grants
no local lease or ability to enroll a replacement after restart.

Each extension timeline render requests `widget/read-online` from the exact
paired HTTPS origin. Core validates the read-only credential, current
registration, original purpose and Session again. The Watch renders the
original Smart Stack projection and prepared artwork. iPhone, iPad and Mac
render the widget projection. A rejected online read cannot render an old
private cache. Turning the channel off deletes its local reader and withdraws
the server permission. Session end, pairing loss and expiry retire server
reads and signals. APNs carries a widget reload signal with no private
track data.

The original v3 context, registration and clock qualification stay independent.
Native trust, credential custody and physical APNs delivery require validation
on the signed build and its original Core and Worker releases.

An authenticated WidgetKit challenge may complete local key custody once if
the ordinary pairing has a durable first-key claim, its private key record
is absent, and the same enabled WidgetKit consent is current. Core verifies
that the pairing still matches and the WidgetKit publication journal has
no entry for it. Core records a separate durable recovery reservation and
keeps the original claim and pairing. A published attempt or a recovery
whose outcome is uncertain stays closed. Existing Widget-only epochs retain
their explicit re-enrollment flow.

## Expired first-key registration

A first-key challenge and its Apple evidence have independent deadlines. When
the app loses a registration receipt, it may ask for status while the original
challenge is current. After expiry it may request a new challenge for the same
current paired owner and WidgetKit consent. The submitted proof is never sent
again. A registered app can also request a fresh challenge when the stored
Apple evidence or certificate status has expired.

Relay refuses a new challenge while the active key has current evidence and
certificate status. A fresh registration retains the normal pairing and consent
checks and requires a newly verified Apple key, proof and challenge. Relay
retires the expired predecessor and revokes its associated roles in the same
database statement that commits the successor. Retired keys, receipts and
deadlines stay in the historical record. The current credential, original
pairing generation, owner and device bindings, Core key and policy must match.
Normal Core clock, source, role preparation and WidgetKit target requirements
apply to the successor independently of the predecessor.
