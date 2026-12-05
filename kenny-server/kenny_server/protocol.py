"""Pydantic models for every wire frame.

The wire contract is ``../docs/protocol.md`` and the golden frames in
``../docs/fixtures/``. These models validate against those fixtures (see
``tests/test_fixtures.py``); change a frame shape only when the contract changes.

A discriminated union on ``type`` covers all seven frame kinds. Use
:func:`parse_frame` to turn an inbound JSON object into a model and
:func:`dump_frame` to turn a model back into a JSON-ready dict.
"""

from __future__ import annotations

import math
from typing import Annotated, Any, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

# ---------------------------------------------------------------------------
# Shared / leaf types
# ---------------------------------------------------------------------------

Status = Literal["ok", "warn", "crit"]
OS = Literal["windows", "linux", "macos"]
ErrorCode = Literal[
    "timeout",
    "not_found",
    "exec_failed",
    "unsupported",
    "bad_args",
    "internal",
    "disabled",
    "blocked",
    # Agent voluntarily stepped back while a protected game is running on the
    # endpoint (anti-cheat coexistence); today only `screen_capture`. See ADR-0035.
    "paused",
]


def _reject_non_finite(value: Any) -> None:
    """Raise ``ValueError`` if a JSON-decoded value holds a NaN or infinity.

    Python's JSON parser, and pydantic's, accept ``NaN``/``Infinity`` and overflowing
    literals such as ``1e999``, but they are not JSON: a stored snapshot carrying one
    cannot be serialized back to the dashboard.
    """

    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, float):
            if not math.isfinite(item):
                raise ValueError("non-finite number in payload")
        elif isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)


class Section(BaseModel):
    """Base for every telemetry section payload.

    Each section carries a required ``status``/``summary`` plus arbitrary
    section-specific fields (allowed via ``extra='allow'``), so the server can
    aggregate fleet health without per-section domain logic.
    """

    model_config = ConfigDict(extra="allow")

    status: Status
    summary: str

    @model_validator(mode="after")
    def _finite_extras(self) -> "Section":
        _reject_non_finite(self.model_extra)
        return self


class ResponseError(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: ErrorCode
    message: str


class RegisterMeta(BaseModel):
    model_config = ConfigDict(extra="allow")

    hostname: str
    os: OS
    version: str
    # Normalized CPU arch (``x86_64``/``aarch64``); optional so legacy agents that
    # predate #139 still register. Absent -> `_norm_arch` in distribution.py
    # defaults to x86_64.
    arch: str | None = None
    # Release channel the binary was built as (``stable``/``dev``); optional so
    # legacy/no-channel agents that predate ADR-0048 still register. Absent ->
    # callers treat it as ``stable`` (see `registry.Agent.channel`).
    channel: str | None = None


# ---------------------------------------------------------------------------
# Frames
# ---------------------------------------------------------------------------


class Register(BaseModel):
    """``register`` frame: agent -> server, right after connect.

    From v0.8 the agent puts ``protocol`` and a fresh ``client_nonce`` on the
    wire to select the mutual-auth handshake; ``token`` is optional/legacy and
    only honoured during the migration window (``KENNY_ALLOW_TOKEN_AUTH``).
    """

    model_config = ConfigDict(extra="forbid")

    type: Literal["register"] = "register"
    agent_id: str
    protocol: str | None = None
    client_nonce: str | None = None
    token: str | None = None
    meta: RegisterMeta


class Challenge(BaseModel):
    """``challenge`` frame: server -> agent, the server's signed nonce (auth step 2).

    ``sig_alg`` is absent in the legacy Ed25519-only form and
    ``"ed25519+ml-dsa-65"`` in the hybrid form (v0.24, ADR-0076), which also
    carries the ML-DSA-65 signature and the server's ML-DSA-65 public key.
    """

    model_config = ConfigDict(extra="forbid")

    type: Literal["challenge"] = "challenge"
    sig_alg: str | None = None
    server_nonce: str
    server_sig: str
    server_pq_sig: str | None = None
    server_pq_public_key: str | None = None


class Auth(BaseModel):
    """``auth`` frame: agent -> server, the agent's signature (auth step 3).

    Mirrors :class:`Challenge`: the hybrid form adds ``sig_alg``,
    ``agent_pq_sig`` and ``agent_pq_public_key``.
    """

    model_config = ConfigDict(extra="forbid")

    type: Literal["auth"] = "auth"
    sig_alg: str | None = None
    agent_sig: str
    agent_pq_sig: str | None = None
    agent_pq_public_key: str | None = None


class Request(BaseModel):
    """``request`` frame: server -> agent, invoke one capability tool."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["request"] = "request"
    id: str
    tool: str
    args: dict[str, Any] = Field(default_factory=dict)


class Response(BaseModel):
    """``response`` frame: agent -> server, result/error for a ``request``."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["response"] = "response"
    id: str
    ok: bool
    result: dict[str, Any] | None = None
    error: ResponseError | None = None


class Telemetry(BaseModel):
    """``telemetry`` frame: agent -> server, pushed snapshot."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["telemetry"] = "telemetry"
    agent_id: str
    collected_at: str
    snapshot: dict[str, Section]


class Log(BaseModel):
    """``log`` frame: agent -> server, a structured log line."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["log"] = "log"
    agent_id: str
    at: str
    level: Literal["error", "warn", "info", "debug", "trace"]
    target: str
    message: str
    fields: dict[str, Any] | None = None

    @field_validator("fields")
    @classmethod
    def _finite_fields(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        _reject_non_finite(value)
        return value


class PolicyRule(BaseModel):
    """One deny rule (shared catalog shape; also used by the ``policy`` frame)."""

    model_config = ConfigDict(extra="forbid")

    id: str
    applies_to: Literal["powershell", "posix", "self_protection", "path"]
    pattern: str
    reason: str


class ShellPolicy(BaseModel):
    """The fleet's shell execution mode, carried on the ``policy`` frame (ADR-0064).

    Deny rules answer "what must never run"; this answers "what may run at all".
    Under ``allowlist`` a shell command must match an ``allow`` entry **in full** —
    see ``PolicyEngine`` for the matching, which both implementations mirror.
    """

    model_config = ConfigDict(extra="forbid")

    mode: Literal["unrestricted", "allowlist", "off"] = "unrestricted"
    allow: list[PolicyRule] = Field(default_factory=list)


class Policy(BaseModel):
    """``policy`` frame: server -> agent, operator's append-only extra deny rules.

    ``shell`` is optional and omitted when unset, so a frame that carries no shell
    policy is byte-identical to a pre-0.18 one. ``collect`` (v0.20, ADR-0069) is the
    per-host map of telemetry section -> whether this agent collects it; it is
    likewise omitted when unset, so a frame without it is byte-identical to v0.19.
    """

    model_config = ConfigDict(extra="forbid")

    type: Literal["policy"] = "policy"
    rules: list[PolicyRule] = Field(default_factory=list)
    shell: ShellPolicy | None = None
    collect: dict[str, bool] | None = None


class Ping(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["ping"] = "ping"


class Pong(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["pong"] = "pong"


Frame = Annotated[
    Union[
        Register,
        Challenge,
        Auth,
        Request,
        Response,
        Telemetry,
        Log,
        Policy,
        Ping,
        Pong,
    ],
    Field(discriminator="type"),
]

_FRAME_ADAPTER: TypeAdapter[Frame] = TypeAdapter(Frame)


def parse_frame(data: dict[str, Any] | str | bytes) -> Frame:
    """Parse a JSON object (dict, str, or bytes) into the matching frame model."""

    if isinstance(data, (str, bytes, bytearray)):
        return _FRAME_ADAPTER.validate_json(data)
    return _FRAME_ADAPTER.validate_python(data)


def dump_frame(model: BaseModel) -> dict[str, Any]:
    """Serialize a frame model into a JSON-ready dict (omitting unset/None)."""

    return model.model_dump(mode="json", exclude_none=True)
