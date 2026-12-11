# Independent compiled Relay Ask DJ observation

This is one local diagnostic slice, not the protected joint proof, a release
selector, deployable bytes, or a claim about a physical device. No workflow,
provider credentials, Cloudflare account, router, or Home Assistant data are
used. No customer data is accepted as input.

Run in a loopback-only process sandbox with Python test dependencies, Node 26,
and a separate clean checkout of the exact approved Relay SHA and tree.
Install that checkout's dependencies with `npm ci` before the offline run.

```sh
node tools/relay_joint_qualification/observe_compiled_ask.mjs \
  /absolute/path/to/clean-relay <relay-sha> <relay-tree>
```

The runner takes no module hashes or caller-supplied test frames. It freshly
compiles all four proposed Relay modules via the compiler in the exact Relay
checkout, hashes their bytes, and mounts the freshly built API module with real
Workerd/D1. The actual Core sender generates ordinary legacy iOS private Ask
DJ frames for two disjoint synthetic installations and owners with the same
device identifier. The relay's real bootstrap, installation, registration and
delivery handlers must target only the correct fixture in each case. The real
provider client creates each outbound request, but the Workerd fixture traps
all outbound requests and responds in-process with no external network. The
first scope's frame with the second scope's otherwise valid credential must get
403 before any provider attempt. No tokens, proof keys or captured request
bodies are included in output.

The runner does not attest the modern signed Ask path, any other channel,
seven actual Watch operations, the full negative matrix, a protected Final
run, or artifact provenance. It intentionally emits
`local_core_compiled_relay_ask_observation_v1` with
`joint_qualification_complete=false` and `activation_allowed=false`; the
Relay release consumer must not accept it. Checking an independently generated
module hash against a Relay compile-only artifact can identify build drift,
but that artifact is never consumed by this runner or accepted as proof.

## Cold Watch ordinary ACK staging trial (not native admission)

Run `node tools/relay_joint_qualification/observe_watch_receipt.mjs
/absolute/path/to/clean-relay <relay-sha>` inside the same loopback-only process
sandbox. Provide an interpreter with the Core Watch test dependencies via
`DJC_CORE_TEST_PYTHON` and OpenSSL on `PATH`.

This first checks the four exact official compiled modules with their stock
entry points; their three private authority and three stable-owner RPC probes
must remain denied. It then builds a **different, qualification-only** fixture
around the real Relay source helpers: private same-write D1 registration
capture, independent Core receipt validation, ES256 verification, and
stable-actor SQLite staging. The Python side reconstructs a new synthetic
committed Watch pair in real Core SQLite, checks its persisted config entry
and generation immediately before and after the matching Relay read, and signs
with a new ephemeral P-256 key. The harness independently provisions that
fixture's public key and exact pair binding out of band. Neither this fixture
provisioning nor the fixture's private receipt read is a hosted trusted port.

A fresh receipt must stage exactly once with zero recipient records, while
replay and a second receipt with an independently withdrawn exact actor
anchor must deny before claim. No provider is reachable; all Workerd
outbound operations would be counted and stopped. The report is explicitly
non-delivery. It does not show real Apple first-key/admission, exact official
Watch positive behavior, five-channel joint qualification, a Cloudflare
operator plane or signing custody, nor any production action.
