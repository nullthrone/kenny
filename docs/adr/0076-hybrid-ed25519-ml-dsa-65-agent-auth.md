# 0076. Hybrid Ed25519 + ML-DSA-65 signatures for mutual agent⇄server authentication

- Status: accepted
- Boundary moved: **the auth model** — the agent⇄server handshake signatures (ADR-0022)
  become crypto-agile and hybrid: the signature algorithm is named on the wire, each side
  holds an ML-DSA-65 key next to its Ed25519 key, and a hybrid signature authenticates only
  when both halves verify.
- Builds on: [ADR-0022](0022-mutual-agent-auth-ed25519.md)
- Date: 2026-12-04

## Context and Problem Statement

ADR-0022 authenticates both ends of the tunnel with Ed25519 signatures over a shared
transcript. Ed25519 falls to a cryptographically relevant quantum computer: whoever runs
one can forge the server's signature (and push `request` frames that run commands on a
family PC) or an agent's (and impersonate it). Unlike key exchange, a signature cannot be
broken retroactively, so the deadline is the day such a machine exists, not today — but
the fleet must already speak a post-quantum algorithm by then, and agents in the field
move only through the self-update path (ADR-0013), on their own schedule. The wire format
also names no algorithm, so it cannot change algorithms without a breaking handshake.

The question is how to make the handshake post-quantum safe without breaking a mixed
fleet: old agents against a new server, new agents against an old server, and installs
whose Ed25519 keys are already enrolled and pinned.

## Considered Options

- **Hybrid Ed25519 + ML-DSA-65, additive**: name the algorithm (`sig_alg`), add an
  ML-DSA-65 signature and public key to `challenge`/`auth`, sign a new v2 transcript with
  both keys, require both to verify; advertise support through `register.protocol`.
- **ML-DSA-65 only**, replacing Ed25519 in one breaking step.
- **Composite keys as one opaque blob** (one key, one signature field, IETF composite
  ML-DSA encoding).
- **Wait** until a post-quantum signature is needed and change then.

## Decision Outcome

Chosen option: **hybrid Ed25519 + ML-DSA-65, additive**, because it stays secure if
either algorithm holds (ML-DSA is young; Ed25519 is not quantum-safe), keeps every
installed Ed25519 pin and enrollment valid, and lets old and new peers interoperate.

- **Algorithm identifier:** `challenge.sig_alg` / `auth.sig_alg`, absent for the legacy
  Ed25519 form and `ed25519+ml-dsa-65` for the hybrid form. The hybrid form signs the v2
  transcripts (`kenny-mutual-auth-v2`, binding `sig_alg`, both nonces, `agent_id` and the
  ML-DSA-65 public keys), so a legacy signature cannot serve as half of a hybrid one.
- **Negotiation:** an agent advertises hybrid support with `register.protocol >= "0.24"`.
  `register` keeps its shape because a pre-0.24 server rejects unknown `register` and
  `auth` fields; the agent answers in the form the `challenge` uses.
- **Keys:** ML-DSA-65 (FIPS 204) private keys are stored as their 32-byte seed. The agent
  generates its seed on first start of a 0.24 binary, next to the untouched Ed25519 key;
  the server generates its seed on first start (or takes `KENNY_SERVER_PQ_PRIVATE_KEY`)
  and keeps the Ed25519 identity. Each side learns the other's ML-DSA-65 public key on the
  first hybrid handshake, authenticated by the Ed25519 key it already trusts (the
  installed pin, the enrolled key), and refuses a different key afterwards.
- **Transition policy:** by default the server accepts pre-0.24 agents with the legacy
  handshake and the agent accepts a pre-0.24 server's legacy `challenge`. Once the fleet
  runs 0.24 the operator sets `KENNY_REQUIRE_HYBRID_AGENT_AUTH=1` on the server (which
  also refuses the legacy token path) and `KENNY_REQUIRE_HYBRID_AUTH=1` on the agents;
  from then on an Ed25519-only signature never authenticates.
- **Libraries:** aws-lc-rs on the agent and pyca/cryptography >= 48 on the server, both
  production-grade; RustCrypto `ml-dsa` is unaudited and not used. The cryptography 47.0.0
  wheel ships without ML-DSA, hence the floor of 48 and a startup check.
- **Bump:** `PROTOCOL_VERSION` → `0.24`. Golden vectors in
  `docs/fixtures/vectors/mutual_auth_hybrid.json` hold a Python-made server and a
  Rust-made agent ML-DSA-65 signature, and each side verifies both.

### Consequences

- Good, because once the require switches are on, forging a handshake needs breaking both
  Ed25519 and ML-DSA-65.
- Good, because nothing breaks on upgrade: no installer change, no re-enrollment, no pin
  change, and old/new agents and servers interoperate in both directions.
- Good, because the algorithm is now on the wire, so a later change is another `sig_alg`.
- Bad, because until the switches are on, the hybrid form protects nothing against a
  quantum forger: such an attacker answers with the legacy form, which is still accepted.
  The switches are the operator's step and must come before such an attacker exists.
- Bad, because the ML-DSA-65 keys are learned on first use under Ed25519 rather than
  pinned out of band, so that first contact must happen while Ed25519 is still sound
  (an explicit `--server-pq-pubkey` pin avoids it for an agent).
- Bad, because the handshake grows by about 13 KB (two 3309-byte signatures and two
  1952-byte public keys, base64) and the agent links AWS-LC, a C library built from
  source (no NASM needed on Windows with prebuilt NASM objects).
- Bad (rejected alternatives): **ML-DSA only** would brick every pre-0.24 peer and bets
  everything on a young algorithm. **Composite blobs** hide the algorithm pair inside one
  encoding and need a composite implementation in both languages; two named fields reuse
  the two audited primitives directly. **Waiting** leaves no time to roll a fleet that
  updates on its own schedule.

## More Information

- Contract: `docs/protocol.md` (§ Transport, `challenge`, `auth`, *Hybrid transcripts
  (v2)*, *Signature algorithm policy*, § Versioning v0.24); fixtures
  `docs/fixtures/{challenge_hybrid,auth_hybrid}.json`, vectors
  `docs/fixtures/vectors/mutual_auth_hybrid.json`.
- Implementation: server — `kenny-server/kenny_server/{keystore,protocol,registry,tunnel,config}.py`;
  agent — `kenny-agent/src/{keys,protocol,config,tunnel,service}.rs`.
- Follow-ups: carry the server ML-DSA-65 public key in installers and the Linux install
  script so new agents pin it out of band; turn the require switches on by default in a
  later release, once no pre-0.24 agent remains.
