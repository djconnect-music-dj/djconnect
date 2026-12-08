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
