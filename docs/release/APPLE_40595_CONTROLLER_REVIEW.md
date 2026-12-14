# Independent review request for internal iPad mini build 40595

The requested decision covers the exact controller and deployment sources below.
This record grants no signing, installation, activation, distribution or push
authority. Merging this record alone cannot enable the controller.

## Inputs

| Input | Exact value |
| --- | --- |
| Internal iPadOS version | 4.1.27 (40595) |
| Protected Apple main | `02e225aaf535b2f1ce78db3acbb8eeb2141de8e4` |
| Protected project-release-controller | `5f5d0db494fe5f57b148b0075b0480491ee85139` |
| Controller tree | `d7d986a8c455d65c6ceeba75b2cbb24e09674139` |
| Controller workflow Git blob | `a02475dda521178aef1ee2eb8216316a94d8197a` |
| Original iPad-only descriptor SHA-256 at Core `e88db607553c58744ef4f7e236bbddc458b23c63` | `23b8f7130532be04851b1a5518b4afa681d86e038d4ed2915be09d4f9dd78733` |
| Private distribution registry ID | `1444773078` |
| Private review draft ID | `481281567` |
| Review sources asset ID and bytes | `878534205` / 71689 |
| Review sources ZIP SHA-256 | `f4635ae205301623993ee3eff8924f5c04393ec9a3cd26ab0e5e03de8764a408` |
| Deployment adapter SHA-256 | `c08d6d1cbd078fa4a315b76341b6ef72b8e74c55c85457e11b658f6e78e48b8b` |
| Controller archive asset ID and bytes | `878534512` / 210521 |
| Controller archive SHA-256 | `79555db394ff03fd34ed894aa14e679754b84688df529b1f7264d49971658796` |

## Independent checks

1. Read both private review assets by immutable ID and verify sizes and hashes.
   Inspect the deployment adapter and the separate host, collector, publication
   and composition sources. The archive only embeds the adapter and the fixed
   controller modules. Keep private policy, credentials and device data outside Git.
2. Use a clean checkout of the exact protected controller revision and its
   `Tools/release/build_apple_project_controller.py`. Supply the independently
   verified adapter bytes and the adapter digest above. Compare all output
   bytes with the reviewed archive. A self-computed digest alone cannot approve it.
3. Check protected Apple CI 49150763428 and Final 49152291543 at attempt 1,
   unsigned package 49152349339 at attempt 3 and the exact signing descriptor on
   current protected Core main. Resolve the current Core head at qualification
   time. The review fixture records the earlier snapshot and carries no authority.
4. Independently qualify the actual job supervisor, process and runner binding,
   one-use collector, private asset access, signed package promotion, signing
   account, exclusive job-scoped writer and separate immutable readback principal.
   Exercise revocation, restart, duplicate claims, wrong targets, incomplete
   evidence pairs and unknown upload outcomes without delivery.
5. Record a separate protected approval binding the exact revision, archive,
   deployment policy and host qualification. Leave production pins unchanged
   until all gates pass. Changes to reviewed bytes require fresh review.

The 46 local tests include synthetic publication and role fixtures. They do
not establish operational custody. The Core descriptor permits receipt-only
review for the standalone iPad mini. A subsequent installation requires its
own protected approval of the signed archive, signed tree, signing job,
previous build and enrolled target. No Watch or other device is in scope.

## Additional internal signing requests

The [current descriptor](PLATFORM_4_1_APPLE_40595_SIGNING_DESCRIPTOR.json) preserves
the exact iPad mini request and adds four separate requests for iPad, iPhone with
paired Watch, Mac mini and MacBook. The standalone iPad review above applies only
to its original scope. Each controller must resolve one approved manifest by its
exact identifier, verify the target, signed role set, source and private asset,
and reject missing, ambiguous or stale selections. Never pick the first entry.

Approval of one target cannot authorize another. The paired iPhone request
requires the Watch host and complication. Both Macs require separate enrollment.
No request authorizes an installation, a push delivery or public distribution.
Before activating the expanded selection, independently review the multi-target
controller and any changed archive against the protected release policy.
