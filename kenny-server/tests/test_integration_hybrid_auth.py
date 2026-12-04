"""Real Rust<->Python hybrid mutual auth (ADR-0076, contract v0.24), no mock agent.

Spawns the actual compiled ``kenny-agent`` on the signature path against the real
server and checks the upgrade path end to end: an installation that holds only an
Ed25519 key (as every pre-0.24 agent does) connects, generates its ML-DSA-65 key,
completes the hybrid handshake (both halves verified on both sides), pins the server's
ML-DSA-65 key, and the server records the agent's. A second run with hybrid required
on both sides must still connect.

Skipped unless the agent binary is available (``KENNY_AGENT_BIN`` or the default
debug path); ``KENNY_E2E=1`` turns the skip into a failure, as in
``test_integration_e2e.py``.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import socket
import sys
from pathlib import Path

import pytest
import uvicorn

from kenny_server.main import build_app

REPO_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_BIN = REPO_ROOT / "kenny-agent" / "target" / "debug" / "kenny-agent"
VECTORS = json.loads(
    (REPO_ROOT / "docs" / "fixtures" / "vectors" / "mutual_auth_hybrid.json").read_text()
)
_REGISTER_POLLS = 150  # x 0.1 s


def _agent_bin() -> Path | None:
    env = os.environ.get("KENNY_AGENT_BIN")
    if env:
        candidate = Path(env)
    else:
        candidate = _DEFAULT_BIN.with_suffix(".exe") if sys.platform == "win32" else _DEFAULT_BIN
    return candidate if candidate.exists() else None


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


async def _run_until_online(app, binary: Path, port: int, key_file: Path, extra_env: dict) -> None:
    proc = await asyncio.create_subprocess_exec(
        str(binary),
        "--server",
        f"ws://127.0.0.1:{port}/agent/ws",
        "--agent-id",
        VECTORS["agent_id"],
        "--server-pubkey",
        VECTORS["server_public_key_b64"],
        "--telemetry-interval-secs",
        "3600",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={
            **os.environ,
            "RUST_LOG": "info",
            "KENNY_AGENT_KEY_FILE": str(key_file),
            **extra_env,
        },
    )
    try:
        for _ in range(_REGISTER_POLLS):
            agent = app.state.registry.get(VECTORS["agent_id"])
            if agent is not None and agent.online:
                return
            if proc.returncode is not None:
                break
            await asyncio.sleep(0.1)
        proc.kill()
        out, err = await proc.communicate()
        raise AssertionError(
            "real agent did not register\n" + out.decode(errors="replace")[-2000:]
            + err.decode(errors="replace")[-4000:]
        )
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        # Let the server notice the disconnect before the next run.
        for _ in range(50):
            agent = app.state.registry.get(VECTORS["agent_id"])
            if agent is None or not agent.online:
                break
            await asyncio.sleep(0.1)


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_real_agent_upgrades_to_hybrid_auth(tmp_path, monkeypatch) -> None:
    binary = _agent_bin()
    if binary is None:
        msg = f"agent binary not found (looked at {_DEFAULT_BIN}); build with `cargo build`"
        if os.environ.get("KENNY_E2E") == "1":
            pytest.fail(msg)
        pytest.skip(msg)

    monkeypatch.setenv("KENNY_SERVER_PRIVATE_KEY", VECTORS["server_seed_b64"])
    monkeypatch.delenv("KENNY_SERVER_PQ_PRIVATE_KEY", raising=False)
    monkeypatch.delenv("KENNY_REQUIRE_HYBRID_AGENT_AUTH", raising=False)
    # A pre-0.24 installation: only the Ed25519 seed on disk, enrolled server-side.
    key_file = tmp_path / "kenny-agent.key"
    key_file.write_bytes(base64.b64decode(VECTORS["agent_seed_b64"]))
    pq_key_file = tmp_path / "kenny-agent.mldsa65.key"
    pin_file = tmp_path / "kenny-agent.server-mldsa65.pub"

    port = _free_port()
    app = build_app(db_path=str(tmp_path / "hybrid.sqlite"))
    async with _Server(app, port):
        store = app.state.key_store
        await store.enroll(VECTORS["agent_id"], VECTORS["agent_public_key_b64"])

        await _run_until_online(app, binary, port, key_file, {})
        assert key_file.read_bytes() == base64.b64decode(VECTORS["agent_seed_b64"])
        assert len(pq_key_file.read_bytes()) == 32
        assert await store.has_pq_key(VECTORS["agent_id"])
        assert pin_file.read_text().strip() == store.server_pq_public_key_b64()

        # After the transition: hybrid required on both sides, still connects.
        monkeypatch.setenv("KENNY_REQUIRE_HYBRID_AGENT_AUTH", "1")
        await _run_until_online(app, binary, port, key_file, {"KENNY_REQUIRE_HYBRID_AUTH": "1"})
