# DJConnect push: integrale implementatieronde

Deze ronde volgt het [E2E-ontwerp](DJConnect-Push-E2E-Ontwerp.md).
De basis voor de vergelijking is Core `26d7bd0`, API `b99371e` en Apple
`ab98a0e`. Dat zijn bronrevisies, geen claims over actieve installaties.

## Core: transportbewijs

De bestaande producers behouden toestemming, exacte recipient, afgescheiden
ondertekeningsomgeving en eenmalige verzending. Core schrijft nu een uniforme,
begrensde debugregel op de bestaande bevestigingsgrenzen:

| Kanaal | Route | Wat een positieve regel bewijst |
| --- | --- | --- |
| Ask DJ | `ordinary_ios` | De gewone reply-producer kreeg een gevalideerde providerbevestiging, eventueel via de alleen-lezen status na verlies van de dispatchrespons. |
| Moments | `ordinary_ios` | De gewone iOS/iPadOS-producer kreeg een providerbevestiging voor het originele Moment. |
| WidgetKit | `widget_signal` | Core accepteerde een exacte, actuele bevestiging voor het reloadsignaal. |
| Live Activities | `activitykit_end` | Het terminale end-signaal kreeg een providerbevestiging; geen uitspraak over remote start of update. |
| Watch Smart Stack | `widget_signal` | Core accepteerde een bevestiging voor het watchOS-widgetdoel; geen uitspraak over plaatsing, ranking of rendering. |

De regel bevat alleen kanaal, route, eindtoestand en eventueel een gevalideerde
HTTP-status. Geen token, pairing-ID, gebruikersinhoud of ruwe fouttekst.
`unknown` betekent dat Core geen bruikbare bevestiging heeft. Het betekent niet
'provider wees af' en machtigt geen retry of fallback. Deze wijziging wijzigt
geen route, opt-in, token of relay-configuratie. Bij een herhaalde WidgetKit-
registratie geeft Core geen verouderde registratiegegevens terug als het
oorspronkelijke doel, de exacte bevoegdheid of de oppervlakmodus niet meer
overeenkomt. Het bewijs van de oorspronkelijke operatie blijft leesbaar voor
dezelfde authentieke operatie; er wordt niet opnieuw verzonden.

## Acceptatiegrens

- Test een Development- en een distributiebuild eerst tegen dezelfde HA. Het
  getekende artefact bepaalt sandbox/productie; het HA-label niet.
- Test daarna dezelfde getekende build tegen twee onafhankelijk gekoppelde HA's
  zonder Worker-versie of relayconfiguratie te wijzigen. Verwisselde pairing,
  profiel, token/realm of ingetrokken rechten moeten dicht blijven.
- Leg bron, artefact, installatie, Core/providerbewijs en zichtbare uitkomst
  apart vast. Voor alerts moet de tap het precieze resultaat openen; voor
  WidgetKit en Smart Stack is een zichtbare wijziging op het echte oppervlak
  nodig; voor de Live Activity moet elke geclaimde lifecyclefase zelf zichtbaar
  zijn. Simulator en synthetische provider bewijzen dit niet.
- Deze Core-code laat de native Mac ordinary-route en de remote ActivityKit
  start/update buiten de bestaande bevoegdheden ongemoeid. Ze mogen niet als
  ondersteund of end-to-end aanvaard worden gerapporteerd.


## Offline matrixcontrole

`python3 tools/verification/verify_push_review_evidence.py MATRIX.json` controleert
een geredigeerde, door de tester aangeleverde fysieke matrix. Structuur en
synthetische voorbeelden staan in `tests/test_push_review_evidence.py`. Neem
geen echte apparaat-ID's, tokens, adressen, APNs-payloads of screenshots op in
de openbare repo. Gebruik lokale verwijzingen naar afzonderlijk beoordeeld
bewijs. De tool controleert volledigheid en samenhang, geen echtheid van een
screenshot of handmatige waarneming. Een succesvolle fixture is geen
geaccepteerde productmatrix.


## Toegevoegde paden in Core 4.1.21

- `GET /api/djconnect/v1/push/channel-status` leest alleen de actuele, geauthenticeerde
  pairing en kanaalkeuzes. Een oudere Core biedt deze optionele readback niet.
- Mac gebruikt voor Ask DJ en Moments een aparte, gekwalificeerde development-lane
  met Mac-signing, sandbox en eigen providerroute. Onzekere uitkomst mag niet naar
  een oude of mobiele route terugvallen. Productie-Mac wordt niet uit sandboxbewijs afgeleid.
- Live Activities gebruiken na expliciete toestemming het afgeschermde
  `neutral_existing_activity_v1`-pad voor een al lokaal gestarte Activity. Dat pad
  verzendt alleen tijd-/revisiemetadata. Geen remote start, oude inhoud of nieuwe
  bevoegdheid door een bestaande terminale registratie.


## Onderhoud

Core gebruikt één herkenning voor een opaque Ask DJ-antwoord-ID, één
validatie voor providerstatus, en één strikt ActivityKit-receiptformat.
Update en end behouden elk hun eigen autorisatie en terminale semantiek.
De ongebruikte interne iOS-compatibiliteitswrapper is verwijderd; publiek
gebruikte oude routes en fail-closed grenzen blijven staan.

## Mac: gescheiden App Attest- en APNs-omgeving

Native macOS met het bestaande Apple Development-certificaat en profiel
kan een **production App Attest**-bewijs opleveren bij **sandbox APNs**.
Dat is geen productie-push en geen bewijs dat een bestaande verbinding of
een vrijgegeven build al deze route gebruikt.

- Alleen een gewone, actuele Mac-pairing met `apns_environment=sandbox`
  kan het verwachte beleid
  `attestation_profile=macos_sandbox_apns_production_app_attest_v1`
  aanvragen. Alleen challenge en status accepteren dit veld van het
  apparaat. Afwezig of afwijkend Mac-beleid opent geen v1-fallback.
- Core bindt het beleid aan de originele operation, pairing, eigenaar,
  installatiecredential en Core-sleutel. Het controleert de exacte echo
  in challenge, registratiebewijs en status. De oorspronkelijke
  challenge en opdracht zijn ondertekend. Oude Mac-journals blijven
  leesbaar als bytes maar geven geen nieuwe bevoegdheid. Een nog
  geldig Mac-bewijs kan via de bestaande ondertekende renewal worden
  ververst, alleen binnen de oorspronkelijke door de API gecontroleerde
  installatiebevoegdheid. Bij ontbrekend antwoord volgt één statusread,
  geen tweede renewal of toestemming voor een ander doel. iOS-v1-wire,
  status, renewal en ActivityKit blijven ongewijzigd.
- De centrale API valideert het Apple-bewijs en de koppeling met de
  toegestane, actuele Mac-build. Core behandelt Apple-bewijs als opaque
  en stuurt niet aan op een vertrouwde productie-push. De gewone
  consent-, Ask DJ- en Moment-wires blijven aan dezelfde bestaande
  transportoperation gebonden. Ontbrekend of verlopen Mac-bewijs leidt
  nooit tot een andere relay of een tweede verzending.
- De WidgetKit first-key/reauthorization en het aparte releasebewijs van
  de widget-extensie worden niet vervangen door gewone alertbewijzen.
  Het alleen-lezen vijfkanaalstatusscherm wijzigt geen rechten en bewijst
  geen zichtbare levering. Provideracceptatie en schermwaarneming
  blijven aparte bewijsstappen.

### Native Watch DJ Moments: separate private owner (offline candidate)

Watch **Moments alerts** and **Watch Smart Stack** are separate. A native Watch
ordinary APNs registration, an iPhone-mirrored banner, an existing Widget grant,
or the Watch's local switch cannot confirm native Moments delivery. The optional
`WatchMomentOwner` composition is deliberately absent by default; it neither
adds an HTTP endpoint nor enables legacy Watch alerts.

The eligible recipient is the current native Watch pair and normal owner
Profile, exact installation and Watch registration/realm, a separately verified
Watch alert first key and protected native release, and the same restore-owned
receiver/epoch/Core key with a current confirmed lifecycle choice. The existing
protected `DJC-WATCH-LIFECYCLE-V1` signed preference client uses the original
intent and receipt (incarnation, revision, enabled, sealed, operation and the
original body digest in trusted readback). A restore-owned lifecycle enrollment
at revision 0 can sign the first explicit ON. Its acknowledgment alone remains
unconfirmed for alerts until the separate Watch alert proof matches the exact
positive confirmed revision, operation and body digest. OFF fences local eligibility before
any await, including across token rotation. Lost/expired evidence leaves it
unconfirmed and never enables a background send. A production adapter must
durably fence staged OFF across restarts and must leave the named owner
unavailable if that durable boundary is unavailable.

Core signs only the original committed Planner publication with
`DJC-MOMENT-CORE-PUBLICATION-V1` and the separate audience
`djconnect-watch-moment-publication-v1`. The protected owner issues an exact,
one-use, at-most-five-second challenge, revalidates the same receiver and
consent before provider use, and never accepts a phone/Widget proof or a raw
client flag. Core will not retry a claimed event after an uncertain result;
the named actor also owns durable deduplication. No pair or install bearer goes
through this port. Revocation before dispatch prevents a send; an effect
already submitted to APNs cannot be unsent and is not reported as confirmed
display. The read-only five-channel endpoint may show `eligible` only from a
verified current actor receipt, not a local ON intent or provider response.
Signed physical Watch first-key support and visible Watch delivery remain
unproven; those are not established by this offline integration.

#### Paired Watch first-key transport boundary

The native Watch can prepare the narrow authenticated Core exchange
/api/djconnect/v1/push/native/watch-moments/{challenge,register,status}. It is an **unmounted** owner-only factory:
stock Core setup does not register these views and does not create an
authority, set a private hostname, or derive a grant from a preference/feature
flag or a bearer. The authenticated pair, normal Profile, current APNs
registration, independently verified signed ON and qualified Watch release
must match before and after each await. The local synchronous OFF fence
also closes first-key admission, even before the protected write reaches API.

Core validates the exact challenge original and owner ACK against that scope.
It forwards only the four opaque inner Apple proof fields once per request;
a lost reply uses only the distinct six-field status lookup. The private
durable API owner resolves the original and prevents re-verification of a
retained operation. No proof, key identifier, raw APNs token, or ordinary
pair bearer is written to a Core journal or log. A forwarded ACK does not
mutate five-channel readiness. The trusted positive status adapter still
must read and reproduce independently protected current actor evidence.

Before real activation, a code owner still has to compose the exact protected
Core-to-API authentication/transport (bound to action and canonical digest),
the signed Watch preference command/readback owner, and current receiver
and release observations. None is a public relay configuration or default
URL; none is inferred from Apple signing or the mere presence of this
module. Activation is a separate, governed HA-dev and physical acceptance step.

#### Paired Watch signed preference read/write boundary

Source-only paired GET and POST views now model the distinct
/api/djconnect/v1/push/native/watch-moments/preference entry point, still
omitted from stock Core’s registered views. GET does not infer a preference
from ordinary token registration, local UI or generic five-channel status; it
uses one signed lifecycle read against the exact admitted private owner.
A revision-zero actor receipt is explicit OFF with no operation, never an
implied opt-in. POST gates exact version, purpose, operation, expected revision
and desired Boolean, using the existing signed compare-and-set. A confirmed
write is read back independently with the exact operation, incremented revision
and desired Boolean before returning a consent ACK to the Watch. Pending OFF
fences local eligibility immediately even if the protected snapshot or
transport is unavailable or the submitted revision is stale. An exact write
may use its existing bounded identical replay to reconcile uncertainty; no
rebased command, old push channel or automatic ON is issued.

A v1 consent ACK is only the exact current actor choice (revision, optional
operation, enabled and sealed). Its absence or unknown outcome cannot assert
success, and it never implies native first-key, APNs or display. No timestamp
or command digest is invented from the short actor receipt. The protected
issuer, production durable adapter, stable named private binding, credentials
and qualified native Apple runtime remain independent activation prerequisites.

#### Independently authenticated pre-key Watch scope

A separately qualified Core composition can also construct the unmounted
/api/djconnect/v1/push/native/watch-moments/scope POST view. Its exact request
is `{version:1,scope,nonce,expected_consent_revision,expected_consent_operation}`
from the original authenticated Watch. The fresh nonce is 32 bytes; the
positive revision and operation from the Watch's last confirmed signed ON
must exactly match the current authoritative admission. Missing or invalid
fields are rejected; stale or mismatched confirmed choices never reach the
issuer. The Watch's comparison fields grant no authority and do not cross
the private issuer port. Its protected source must independently re-read the exact current stable owner,
signed positive choice and scoped APNs/release facts and supply a short-lived,
nonce-bound P-256 seal. Core verifies the deployment-pinned separate signing
key, current issuer generation, exact pairing/Profile, native Watch
registration/realm/source, the exact confirmed consent snapshot, and release
again after asynchronous work. The unchanged read-only reply never exposes
revision/operation, the seal, Core local pair fingerprints, issuer key, or any
transport bearer.
It does not learn consent from a preference ACK, create an App Attest
challenge, register a token, or publish a moment. OFF, issuer rotation,
token rotation and pair retirement close this path. The Watch must additionally
compare its current native APNs token hash, signed local build/release realm,
its original nonce and still-current local pair before progressing.

The API's existing protected Apple recipient grant includes the Apple key's
fingerprint and exact challenge hash; it is available only after the App
Attest operation starts. It must not be used as pre-key evidence. Production
still needs a separately approved pre-key authority reader/signature issuer
for this domain and a production adapter connecting the private lifecycle and
first-key services to exact private HA-dev authority. There is deliberately
no default signer, worker mount, route registration, credential, or flag.
The ordinary Ask DJ revocation receipt must not be cleared or bypassed to
obtain a Wake/Moments transport row; the independently proposed recovery lane
is not part of this source.


#### Default-off single Watch HA-dev owner assembly

A separately qualified HA-dev operator adapter can prepare the five Watch
views through `prepare_watch_moment_protected_assembly`. This is not a stock
setup path. Preparation is inert: no HA owner insertion, route registration,
credentials, public relay fallback, signing or HTTP requests. It accepts
only one independently verified Watch deployment admission. A host,
ordinary push token, user settings or recent connection cannot select it.
The admission pins the exact paired HA installation, Watch device, pairing
and normal Profile binding, stable receiver/key, signed release, sandbox
registration/digest and separate pre-key issuer; it has a bounded protected
deadline and a monotonic local fence.

An independently approved loader may register all five inert views via the
existing HA HTTP component, then explicitly bind the single owner. A partial
or failed mount never binds it. The owner fences every adapter entry and
post-await delivery/receipt against the same live admission, and rejects
other device/owner/receiver/role selections. Loss of the selected current
authority closes that assembly permanently, even if an old assignment
reappears. OFF still uses the separate signed lifecycle lane and retains
the existing local intent fence. The first rollout starts with a qualified
explicit Watch transport registration; a missing registration is not
bootstrapped from another lane. The abstract adapter does not invent the
real protected machine, signing custody or restore-owned receiver mapping.
