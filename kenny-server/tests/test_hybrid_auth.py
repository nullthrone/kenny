"""Hybrid Ed25519 + ML-DSA-65 agent authentication (ADR-0076, contract v0.24).

Covers the key store (server ML-DSA-65 identity, per-agent ML-DSA-65 key learned
on first use, both halves required), the tunnel's algorithm policy (hybrid for
``protocol >= 0.24``, legacy for older agents, ``KENNY_REQUIRE_HYBRID_AGENT_AUTH``)
and the seam between the ``cryptography`` pin in ``pyproject.toml`` and what the
installed backend can actually do.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import socket
import sqlite3
from pathlib import Path

import pytest
import uvicorn
import websockets
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.asymmetric.mldsa import (
    MLDSA65PrivateKey,
    MLDSA65PublicKey,
)

from kenny_server.keystore import (
    SIG_ALG_HYBRID,
    KeyStore,
    build_agent_transcript_v2,
    build_server_transcript_v2,
    build_transcript,
    mldsa65_backend_check,
)
from kenny_server.main import build_app

ROOT = Path(__file__).resolve().parents[2]
VECTORS = json.loads((ROOT / "docs" / "fixtures" / "vectors" / "mutual_auth_hybrid.json").read_text())
B = base64.b64decode


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


def _agent_keys() -> tuple[Ed25519PrivateKey, MLDSA65PrivateKey]:
    return (
        Ed25519PrivateKey.from_private_bytes(B(VECTORS["agent_seed_b64"])),
        MLDSA65PrivateKey.from_seed_bytes(B(VECTORS["agent_pq_seed_b64"])),
    )


def _vector_agent_transcript() -> bytes:
    server_t = build_server_transcript_v2(
        VECTORS["sig_alg"],
        VECTORS["agent_id"],
        B(VECTORS["client_nonce_b64"]),
        B(VECTORS["server_nonce_b64"]),
        B(VECTORS["server_pq_public_key_b64"]),
    )
    return build_agent_transcript_v2(server_t, B(VECTORS["agent_pq_public_key_b64"]))


async def _store(tmp_path, monkeypatch, name: str = "keys.sqlite") -> KeyStore:
    monkeypatch.setenv("KENNY_SERVER_PRIVATE_KEY", VECTORS["server_seed_b64"])
    monkeypatch.setenv("KENNY_SERVER_PQ_PRIVATE_KEY", VECTORS["server_pq_seed_b64"])
    store = KeyStore(str(tmp_path / name))
    await store.connect()
    return store


# -- dependency seam ---------------------------------------------------------


def test_cryptography_pin_supports_mldsa65() -> None:
    """The pyproject floor is a release whose wheels ship ML-DSA-65, and the
    installed backend can generate a key (it raises UnsupportedAlgorithm when not)."""

    pyproject = (ROOT / "kenny-server" / "pyproject.toml").read_text()
    match = re.search(r'"cryptography>=(\d+)', pyproject)
    assert match is not None, "cryptography must be a pinned runtime dependency"
    assert int(match.group(1)) >= 48
    mldsa65_backend_check()


# -- key store -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_server_pq_identity_from_env_matches_vectors(tmp_path, monkeypatch) -> None:
    store = await _store(tmp_path, monkeypatch)
    try:
        assert store.server_pq_public_key_b64() == VECTORS["server_pq_public_key_b64"]
        server_t = build_server_transcript_v2(
            VECTORS["sig_alg"],
            VECTORS["agent_id"],
            B(VECTORS["client_nonce_b64"]),
            B(VECTORS["server_nonce_b64"]),
            store.server_pq_public_key_raw(),
        )
        # Ed25519 is deterministic; ML-DSA signing is randomized, so verify instead.
        assert store.sign_transcript(server_t) == VECTORS["server_sig_b64"]
        MLDSA65PublicKey.from_public_bytes(store.server_pq_public_key_raw()).verify(
            B(store.sign_transcript_pq(server_t)), server_t
        )
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_upgrade_keeps_ed25519_identity_and_adds_pq_identity(tmp_path, monkeypatch) -> None:
    """A database from before v0.24 keeps its Ed25519 seed and enrolled keys; the
    ML-DSA-65 identity is generated once on first start and then reloaded."""

    monkeypatch.delenv("KENNY_SERVER_PRIVATE_KEY", raising=False)
    monkeypatch.delenv("KENNY_SERVER_PRIVATE_KEY_FILE", raising=False)
    monkeypatch.delenv("KENNY_SERVER_PQ_PRIVATE_KEY", raising=False)
    monkeypatch.delenv("KENNY_SERVER_PQ_PRIVATE_KEY_FILE", raising=False)
    path = tmp_path / "old.sqlite"
    con = sqlite3.connect(path)
    con.executescript(
        "CREATE TABLE agent_keys (agent_id TEXT PRIMARY KEY, public_key TEXT NOT NULL, "
        "enrolled_at TEXT, prev_public_key TEXT, prev_expires_at TEXT);"
        "CREATE TABLE server_identity (id INTEGER PRIMARY KEY CHECK (id = 1), "
        "seed_b64 TEXT NOT NULL);"
    )
    con.execute(
        "INSERT INTO server_identity (id, seed_b64) VALUES (1, ?)", (VECTORS["server_seed_b64"],)
    )
    con.execute(
        "INSERT INTO agent_keys (agent_id, public_key) VALUES (?, ?)",
        (VECTORS["agent_id"], VECTORS["agent_public_key_b64"]),
    )
    con.commit()
    con.close()

    store = KeyStore(str(path))
    await store.connect()
    try:
        assert store.server_public_key_b64() == VECTORS["server_public_key_b64"]
        pq1 = store.server_pq_public_key_b64()
        assert len(B(pq1)) == 1952
        assert await store.has_pq_key(VECTORS["agent_id"]) is False
    finally:
        await store.close()

    again = KeyStore(str(path))
    await again.connect()
    try:
        assert again.server_pq_public_key_b64() == pq1
    finally:
        await again.close()


@pytest.mark.asyncio
async def test_verify_hybrid_records_key_on_first_use(tmp_path, monkeypatch) -> None:
    store = await _store(tmp_path, monkeypatch)
    try:
        await store.enroll(VECTORS["agent_id"], VECTORS["agent_public_key_b64"])
        assert await store.has_pq_key(VECTORS["agent_id"]) is False
        # The golden signatures: Ed25519 from the vector, ML-DSA-65 made by the Rust agent.
        assert await store.verify_hybrid(
            VECTORS["agent_id"],
            _vector_agent_transcript(),
            VECTORS["agent_sig_b64"],
            VECTORS["agent_pq_sig_b64"],
            VECTORS["agent_pq_public_key_b64"],
        )
        assert await store.has_pq_key(VECTORS["agent_id"]) is True
        # And again, now against the recorded key.
        assert await store.verify_hybrid(
            VECTORS["agent_id"],
            _vector_agent_transcript(),
            VECTORS["agent_sig_b64"],
            VECTORS["agent_pq_sig_b64"],
            VECTORS["agent_pq_public_key_b64"],
        )
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_verify_hybrid_requires_both_halves(tmp_path, monkeypatch) -> None:
    store = await _store(tmp_path, monkeypatch)
    try:
        await store.enroll(VECTORS["agent_id"], VECTORS["agent_public_key_b64"])
        t = _vector_agent_transcript()
        bad_ed = _b64(b"\x00" * 64)
        bad_pq = _b64(b"\x00" * 3309)
        args = (VECTORS["agent_id"], t)
        assert not await store.verify_hybrid(
            *args, bad_ed, VECTORS["agent_pq_sig_b64"], VECTORS["agent_pq_public_key_b64"]
        )
        assert not await store.verify_hybrid(
            *args, VECTORS["agent_sig_b64"], bad_pq, VECTORS["agent_pq_public_key_b64"]
        )
        assert not await store.verify_hybrid(
            *args, VECTORS["agent_sig_b64"], "", VECTORS["agent_pq_public_key_b64"]
        )
        assert not await store.verify_hybrid(
            *args, VECTORS["agent_sig_b64"], VECTORS["agent_pq_sig_b64"], "not base64!"
        )
        # A failed attempt never records a key.
        assert await store.has_pq_key(VECTORS["agent_id"]) is False
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_verify_hybrid_refuses_a_different_pq_key(tmp_path, monkeypatch) -> None:
    store = await _store(tmp_path, monkeypatch)
    try:
        ed, _pq = _agent_keys()
        await store.enroll(VECTORS["agent_id"], VECTORS["agent_public_key_b64"])
        assert await store.verify_hybrid(
            VECTORS["agent_id"],
            _vector_agent_transcript(),
            VECTORS["agent_sig_b64"],
            VECTORS["agent_pq_sig_b64"],
            VECTORS["agent_pq_public_key_b64"],
        )
        # Someone holding the Ed25519 key but a different ML-DSA-65 key.
        other = MLDSA65PrivateKey.generate()
        other_pub = other.public_key().public_bytes_raw()
        server_t = build_server_transcript_v2(
            SIG_ALG_HYBRID, VECTORS["agent_id"], b"\x01" * 32, b"\x02" * 32, b"\x03" * 1952
        )
        t = build_agent_transcript_v2(server_t, other_pub)
        assert not await store.verify_hybrid(
            VECTORS["agent_id"], t, _b64(ed.sign(t)), _b64(other.sign(t)), _b64(other_pub)
        )
        # A re-key resets the ML-DSA-65 record.
        await store.rotate(VECTORS["agent_id"], VECTORS["agent_public_key_b64"])
        assert await store.has_pq_key(VECTORS["agent_id"]) is False
    finally:
        await store.close()


# -- tunnel ------------------------------------------------------------------


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _Server:
    def __init__(self, app, port: int) -> None:
        self.server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
        )
        self._task: asyncio.Task | None = None

    async def __aenter__(self) -> "_Server":
        self._task = asyncio.create_task(self.server.serve())
        while not self.server.started:
            await asyncio.sleep(0.02)
        return self

    async def __aexit__(self, *exc) -> None:
        self.server.should_exit = True
        if self._task is not None:
            await self._task


async def _connect(app, port: int, protocol: str, *, legacy_reply: bool = False):
    """Run one handshake as agent ``example-pc``; return ``(ws, challenge)``."""

    ed, pq = _agent_keys()
    agent_id = VECTORS["agent_id"]
    ws = await websockets.connect(f"ws://127.0.0.1:{port}/agent/ws")
    client_nonce = b"\x33" * 32
    await ws.send(
        json.dumps(
            {
                "type": "register",
                "agent_id": agent_id,
                "protocol": protocol,
                "client_nonce": _b64(client_nonce),
                "meta": {"hostname": "X", "os": "linux", "version": "0.1.0"},
            }
        )
    )
    try:
        challenge = json.loads(await ws.recv())
    except websockets.ConnectionClosed:
        return ws, None
    server_nonce = B(challenge["server_nonce"])
    server_ed = Ed25519PublicKey.from_public_bytes(B(VECTORS["server_public_key_b64"]))
    if challenge.get("sig_alg") == SIG_ALG_HYBRID:
        server_pq_pub = B(challenge["server_pq_public_key"])
        server_t = build_server_transcript_v2(
            SIG_ALG_HYBRID, agent_id, client_nonce, server_nonce, server_pq_pub
        )
        server_ed.verify(B(challenge["server_sig"]), server_t)
        MLDSA65PublicKey.from_public_bytes(server_pq_pub).verify(
            B(challenge["server_pq_sig"]), server_t
        )
        if legacy_reply:
            await ws.send(json.dumps({"type": "auth", "agent_sig": _b64(ed.sign(server_t))}))
        else:
            agent_pq_pub = pq.public_key().public_bytes_raw()
            agent_t = build_agent_transcript_v2(server_t, agent_pq_pub)
            await ws.send(
                json.dumps(
                    {
                        "type": "auth",
                        "sig_alg": SIG_ALG_HYBRID,
                        "agent_sig": _b64(ed.sign(agent_t)),
                        "agent_pq_sig": _b64(pq.sign(agent_t)),
                        "agent_pq_public_key": _b64(agent_pq_pub),
                    }
                )
            )
    else:
        t = build_transcript(agent_id, client_nonce, server_nonce)
        server_ed.verify(B(challenge["server_sig"]), t)
        await ws.send(json.dumps({"type": "auth", "agent_sig": _b64(ed.sign(t))}))
    return ws, challenge


async def _accepted(ws) -> bool:
    """True when the server answers the handshake with the policy frame."""

    try:
        frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
    except websockets.ConnectionClosed as exc:
        assert exc.rcvd is not None and exc.rcvd.code == 4401
        return False
    return frame.get("type") == "policy"


@pytest.mark.asyncio
async def test_hybrid_handshake_for_a_v024_agent(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("KENNY_SERVER_PRIVATE_KEY", VECTORS["server_seed_b64"])
    monkeypatch.setenv("KENNY_SERVER_PQ_PRIVATE_KEY", VECTORS["server_pq_seed_b64"])
    port = _free_port()
    app = build_app(db_path=str(tmp_path / "hy.sqlite"))
    async with _Server(app, port):
        await app.state.key_store.enroll(VECTORS["agent_id"], VECTORS["agent_public_key_b64"])
        ws, challenge = await _connect(app, port, "0.24")
        assert challenge is not None and challenge["sig_alg"] == SIG_ALG_HYBRID
        assert challenge["server_pq_public_key"] == VECTORS["server_pq_public_key_b64"]
        assert await _accepted(ws)
        await ws.close()
        assert await app.state.key_store.has_pq_key(VECTORS["agent_id"]) is True


@pytest.mark.asyncio
async def test_legacy_auth_in_reply_to_hybrid_challenge_is_refused(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("KENNY_SERVER_PRIVATE_KEY", VECTORS["server_seed_b64"])
    port = _free_port()
    app = build_app(db_path=str(tmp_path / "strip.sqlite"))
    async with _Server(app, port):
        await app.state.key_store.enroll(VECTORS["agent_id"], VECTORS["agent_public_key_b64"])
        ws, challenge = await _connect(app, port, "0.24", legacy_reply=True)
        assert challenge is not None and challenge["sig_alg"] == SIG_ALG_HYBRID
        assert not await _accepted(ws)


@pytest.mark.asyncio
async def test_pre_024_agent_still_gets_the_legacy_handshake(tmp_path, monkeypatch) -> None:
    """Mixed fleet: an agent that predates v0.24 authenticates as before."""

    monkeypatch.setenv("KENNY_SERVER_PRIVATE_KEY", VECTORS["server_seed_b64"])
    monkeypatch.delenv("KENNY_REQUIRE_HYBRID_AGENT_AUTH", raising=False)
    port = _free_port()
    app = build_app(db_path=str(tmp_path / "old.sqlite"))
    async with _Server(app, port):
        await app.state.key_store.enroll(VECTORS["agent_id"], VECTORS["agent_public_key_b64"])
        ws, challenge = await _connect(app, port, "0.23")
        assert challenge is not None and "sig_alg" not in challenge
        assert set(challenge) == {"type", "server_nonce", "server_sig"}
        assert await _accepted(ws)
        await ws.close()


@pytest.mark.asyncio
async def test_require_hybrid_refuses_legacy_agents(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("KENNY_SERVER_PRIVATE_KEY", VECTORS["server_seed_b64"])
    monkeypatch.setenv("KENNY_REQUIRE_HYBRID_AGENT_AUTH", "1")
    port = _free_port()
    app = build_app(db_path=str(tmp_path / "req.sqlite"))
    async with _Server(app, port):
        await app.state.key_store.enroll(VECTORS["agent_id"], VECTORS["agent_public_key_b64"])
        ws, challenge = await _connect(app, port, "0.23")
        assert challenge is None
        with pytest.raises(websockets.ConnectionClosed) as exc_info:
            await ws.recv()
        assert exc_info.value.rcvd.code == 4401

        ws, challenge = await _connect(app, port, "0.24")
        assert challenge is not None and challenge["sig_alg"] == SIG_ALG_HYBRID
        assert await _accepted(ws)
        await ws.close()
