"""Round-trip every golden fixture through protocol models.

CI / ``/contract-check`` greps for a test with "fixtures" in the name.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest
from pydantic import ValidationError
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from kenny_server.keystore import build_transcript
from kenny_server.policy import PolicyEngine
from kenny_server.protocol import dump_frame, parse_frame

FIXTURES_DIR = Path(__file__).resolve().parents[2] / "docs" / "fixtures"
FIXTURE_FILES = sorted(FIXTURES_DIR.glob("*.json"))
VECTORS_FILE = FIXTURES_DIR / "vectors" / "mutual_auth.json"
POLICY_VECTORS_FILE = FIXTURES_DIR / "vectors" / "policy_decisions.json"


def test_fixtures_dir_present() -> None:
    assert FIXTURE_FILES, f"no fixtures found in {FIXTURES_DIR}"


@pytest.mark.parametrize("path", FIXTURE_FILES, ids=lambda p: p.name)
def test_fixtures_round_trip(path: Path) -> None:
    original = json.loads(path.read_text())
    model = parse_frame(original)
    dumped = dump_frame(model)
    assert dumped == original, f"{path.name} did not round-trip:\n{dumped}\n!=\n{original}"


def test_mutual_auth_vectors_byte_exact() -> None:
    """Guard byte-exactness of the transcript + signatures against the Rust side.

    Rebuild the transcript from the golden vector inputs, assert it matches the
    recorded ``transcript_hex``, then assert the server signature verifies under
    the server public key and the agent signature under the agent public key.
    """

    v = json.loads(VECTORS_FILE.read_text())
    transcript = build_transcript(
        v["agent_id"],
        base64.b64decode(v["client_nonce_b64"]),
        base64.b64decode(v["server_nonce_b64"]),
    )
    assert transcript.hex() == v["transcript_hex"]

    server_pub = Ed25519PublicKey.from_public_bytes(
        base64.b64decode(v["server_public_key_b64"])
    )
    agent_pub = Ed25519PublicKey.from_public_bytes(
        base64.b64decode(v["agent_public_key_b64"])
    )
    # .verify raises on mismatch; absence of an exception is the assertion.
    server_pub.verify(base64.b64decode(v["server_sig_b64"]), transcript)
    agent_pub.verify(base64.b64decode(v["agent_sig_b64"]), transcript)


HYBRID_VECTORS_FILE = FIXTURES_DIR / "vectors" / "mutual_auth_hybrid.json"


def test_mutual_auth_hybrid_vectors_interop() -> None:
    """Joined seam for the hybrid handshake (ADR-0076) against the Rust agent.

    Rebuild both v2 transcripts with the server's builders, check them against
    the recorded length + SHA-256, check that pyca/cryptography derives the same
    ML-DSA-65 public keys from the seeds as aws-lc-rs did, and verify all four
    signatures. ``agent_pq_sig_b64`` was made by the Rust agent (aws-lc-rs), so a
    pass means a Rust-signed hybrid ``auth`` verifies here; the Rust test
    ``mutual_auth_hybrid_vectors_interop`` verifies the Python-made
    ``server_pq_sig_b64`` the same way. The hybrid fixture frames must carry
    exactly the vector values.
    """

    import hashlib

    from cryptography.hazmat.primitives.asymmetric.mldsa import (
        MLDSA65PrivateKey,
        MLDSA65PublicKey,
    )

    from kenny_server.keystore import (
        SIG_ALG_HYBRID,
        build_agent_transcript_v2,
        build_server_transcript_v2,
    )

    v = json.loads(HYBRID_VECTORS_FILE.read_text())
    assert v["sig_alg"] == SIG_ALG_HYBRID
    b = base64.b64decode
    server_pq_pub = b(v["server_pq_public_key_b64"])
    agent_pq_pub = b(v["agent_pq_public_key_b64"])
    assert (
        MLDSA65PrivateKey.from_seed_bytes(b(v["server_pq_seed_b64"]))
        .public_key()
        .public_bytes_raw()
        == server_pq_pub
    )
    assert (
        MLDSA65PrivateKey.from_seed_bytes(b(v["agent_pq_seed_b64"]))
        .public_key()
        .public_bytes_raw()
        == agent_pq_pub
    )

    server_t = build_server_transcript_v2(
        v["sig_alg"],
        v["agent_id"],
        b(v["client_nonce_b64"]),
        b(v["server_nonce_b64"]),
        server_pq_pub,
    )
    agent_t = build_agent_transcript_v2(server_t, agent_pq_pub)
    assert len(server_t) == v["server_transcript_len"]
    assert hashlib.sha256(server_t).hexdigest() == v["server_transcript_sha256"]
    assert len(agent_t) == v["agent_transcript_len"]
    assert hashlib.sha256(agent_t).hexdigest() == v["agent_transcript_sha256"]

    Ed25519PublicKey.from_public_bytes(b(v["server_public_key_b64"])).verify(
        b(v["server_sig_b64"]), server_t
    )
    Ed25519PublicKey.from_public_bytes(b(v["agent_public_key_b64"])).verify(
        b(v["agent_sig_b64"]), agent_t
    )
    MLDSA65PublicKey.from_public_bytes(server_pq_pub).verify(b(v["server_pq_sig_b64"]), server_t)
    # Rust-made (aws-lc-rs) agent signature, verified by Python.
    MLDSA65PublicKey.from_public_bytes(agent_pq_pub).verify(b(v["agent_pq_sig_b64"]), agent_t)

    challenge = json.loads((FIXTURES_DIR / "challenge_hybrid.json").read_text())
    assert challenge == {
        "type": "challenge",
        "sig_alg": v["sig_alg"],
        "server_nonce": v["server_nonce_b64"],
        "server_sig": v["server_sig_b64"],
        "server_pq_sig": v["server_pq_sig_b64"],
        "server_pq_public_key": v["server_pq_public_key_b64"],
    }
    auth = json.loads((FIXTURES_DIR / "auth_hybrid.json").read_text())
    assert auth == {
        "type": "auth",
        "sig_alg": v["sig_alg"],
        "agent_sig": v["agent_sig_b64"],
        "agent_pq_sig": v["agent_pq_sig_b64"],
        "agent_pq_public_key": v["agent_pq_public_key_b64"],
    }


# -- shared policy decision vectors (ADR-0019 / ADR-0020 / ADR-0064) ---------
#
# ``kenny_server/policy.py`` and ``kenny-agent/src/policy.rs`` are hand-written
# mirrors of each other. These vectors are the joined test: the Rust side runs
# the same file in ``policy::tests::shared_decision_vectors`` and must reach the
# same verdict for every case. A guard behaviour that is added on one side only
# fails here.

_POLICY_CASES = json.loads(POLICY_VECTORS_FILE.read_text())["cases"]


def test_policy_vectors_file_is_present() -> None:
    assert _POLICY_CASES, f"no cases found in {POLICY_VECTORS_FILE}"


@pytest.mark.parametrize("case", _POLICY_CASES, ids=lambda c: c["name"])
def test_policy_decision_vectors(case: dict) -> None:
    engine = PolicyEngine()
    engine.set_operator_rules(case["operator_deny"])
    shell = case["shell"]
    if shell is not None:
        engine.set_shell_policy(shell["mode"], shell["allow"])

    hit = engine.check(case["tool"], case["args"])
    verdict = "blocked" if hit is not None else "allow"
    assert verdict == case["expect"], (
        f"{case['name']}: expected {case['expect']}, got {verdict}"
        f"{' (' + hit[1] + ')' if hit else ''} — {case['why']}"
    )


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity", "1e999"])
def test_fixtures_telemetry_rejects_non_finite_numbers(literal: str) -> None:
    raw = (
        '{"type":"telemetry","agent_id":"a","collected_at":"t",'
        '"snapshot":{"disk":{"status":"ok","summary":"s","volumes":[{"x":%s}]}}}' % literal
    )
    with pytest.raises(ValidationError):
        parse_frame(raw)


def test_fixtures_log_rejects_non_finite_fields() -> None:
    raw = (
        '{"type":"log","agent_id":"a","at":"t","level":"info","target":"x",'
        '"message":"m","fields":{"v":NaN}}'
    )
    with pytest.raises(ValidationError):
        parse_frame(raw)
