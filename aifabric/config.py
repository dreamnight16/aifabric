"""Decentralized configuration for aifabric.

A node is a symmetric peer. Its identity, its own capabilities (models it can
serve locally, GPU thresholds, ports others reach it on) live under ``self``;
every OTHER node it knows about — seed peers plus any it discovers via gossip —
lives under ``peers``. Lookups are by ``node_id`` (a stable UUID), not by a
hard-coded role name.

The only secrets are the gateway ``api_key`` (what clients must present) and the
``cluster_key`` (what peers must present to call ``/v1/announce`` or see
``/v1/peers``). Both may come from environment variables (see
``resolve_api_key``); never commit them.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import uuid
from pathlib import Path

from pydantic import BaseModel, Field, field_validator, model_validator

from .common import (
    DEFAULT_DISCOVERY,
    DEFAULT_GPU_THRESHOLD,
    DEFAULT_MAX_HOPS,
)


class GPUThreshold(BaseModel):
    """When a node's GPU is considered busy enough to offload to a peer.

    Two trigger points with a hysteresis band: idle→busy trips on util_high *or*
    low free VRAM; busy→idle clears only when util drops below util_low *and*
    free VRAM recovers above the high bar. This damps flip-flopping at the edge.
    """

    util_high: float = DEFAULT_GPU_THRESHOLD["util_high"]
    util_low: float = DEFAULT_GPU_THRESHOLD["util_low"]
    free_vram_low_pct: float = DEFAULT_GPU_THRESHOLD["free_vram_low_pct"]
    free_vram_high_pct: float = DEFAULT_GPU_THRESHOLD["free_vram_high_pct"]
    probe_interval_s: float = DEFAULT_GPU_THRESHOLD["probe_interval_s"]
    enabled: bool = True

    def as_dict(self) -> dict:
        return {
            "util_high": self.util_high,
            "util_low": self.util_low,
            "free_vram_low_pct": self.free_vram_low_pct,
            "free_vram_high_pct": self.free_vram_high_pct,
            "probe_interval_s": self.probe_interval_s,
        }


class Models(BaseModel):
    """Models this peer serves, keyed by the routing capability name.

    This is the per-peer replacement for the old centralized per-node strings.
    Only the capabilities a peer actually has need to be filled in; an empty
    model for a capability means "this peer cannot serve that class".
    """

    default: str = ""  # general catch-all
    general: str = ""
    simple: str = ""  # fast/cheap local or peer model
    coding: str = ""  # steady code-work model
    reasoning: str = ""  # heavy chain-of-thought / math
    agent: str = ""  # multi-step tool-use traffic


class PeerConfig(BaseModel):
    """A peer. Used both for ``self`` (this node) and for ``peers`` (others).

    ``address`` + the three ports describe how OTHERS reach this node. For
    ``self`` they should be the overlay/peer-reachable values; the gateway's own
    bind host/port live separately under ``gateway``.
    """

    node_id: str = ""  # stable UUID; "" for self => generated once
    name: str = ""  # human label (hostname)
    address: str = "127.0.0.1"  # reachable host name / overlay IP
    gateway_port: int = 4000  # that node's router :v1 surface
    ollama_port: int = 11434  # that node's local Ollama
    metrics_port: int = 9888  # that node's node-agent metrics
    role: str | None = None  # soft hint, not authoritative
    cluster_key: str = ""  # must match to announce/peer-live to us
    assume_available_when_unknown: bool = True
    gpu: GPUThreshold = GPUThreshold()
    models: Models = Models()
    kind: str = "ollama"  # how this peer does inference

    @property
    def ollama_base(self) -> str:
        return f"http://{self.address}:{self.ollama_port}"

    @property
    def metrics_url(self) -> str:
        return f"http://{self.address}:{self.metrics_port}/metrics"

    @property
    def router_base(self) -> str:
        return f"http://{self.address}:{self.gateway_port}"


class GatewayConfig(BaseModel):
    bind_host: str = "127.0.0.1"
    port: int = 4000
    api_key: str = ""  # "" => refuse non-loopback bind (security)
    api_key_env: str = "AIFABRIC_API_KEY"  # env lookup fallback
    cors_origins: list[str] = Field(default_factory=lambda: ["*"])
    extra_system_prompt: str = ""
    max_request_tokens: int | None = None

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _split_cors(cls, v):
        # Accept a bare string ("*" or "a,b") as a convenience alongside a list.
        if isinstance(v, str):
            return [o.strip() for o in v.split(",") if o.strip()]
        return v

    def resolved_api_key(self) -> str:
        return self.api_key or os.getenv(self.api_key_env, "").strip()


class DiscoveryConfig(BaseModel):
    mode: str = DEFAULT_DISCOVERY["mode"]  # static|gossip|both
    announce_interval_s: float = DEFAULT_DISCOVERY["announce_interval_s"]
    peer_ttl_s: float = DEFAULT_DISCOVERY["peer_ttl_s"]
    max_peers: int = DEFAULT_DISCOVERY["max_peers"]
    probe_fallback: bool = DEFAULT_DISCOVERY["probe_fallback"]  # /metrics probe on unknown
    broadcast_to: list[str] = Field(default_factory=list)  # extra announce targets


class CloudProvider(BaseModel):
    """A cloud backend the ORIGIN can delegate to. Key comes from env, not file."""

    name: str
    base_url: str = ""
    api_key_env: str = ""
    api_key: str = ""  # IGNORED: keys resolve from api_key_env only
    model: str = ""
    kind: str = "openai"  # openai | anthropic
    enabled: bool = True


class CloudConfig(BaseModel):
    enabled: bool = True  # master switch for cloud fallback
    order: list[str] = Field(default_factory=list)  # provider names to prefer
    delegate: bool = True  # advertise our cloud to peers?
    max_hops: int = DEFAULT_MAX_HOPS  # bounded delegation depth
    providers: dict[str, CloudProvider] = Field(default_factory=dict)


def validate_admission_limits(max_inflight: int, max_waiters: int, queue_timeout_s: float) -> None:
    """Reject admission settings that cannot have a coherent runtime meaning."""
    if max_inflight < 0:
        raise ValueError("routing.max_inflight must be >= 0")
    if max_waiters < 0:
        raise ValueError("routing.max_waiters must be >= 0")
    if not math.isfinite(queue_timeout_s) or queue_timeout_s < 0:
        raise ValueError("routing.queue_timeout_s must be finite and >= 0")
    if max_inflight == 0 and max_waiters > 0:
        raise ValueError("routing.max_waiters requires routing.max_inflight > 0")
    if max_waiters > 0 and queue_timeout_s <= 0:
        raise ValueError("routing.queue_timeout_s must be > 0 when routing.max_waiters > 0")


class RoutingConfig(BaseModel):
    max_hops: int = DEFAULT_MAX_HOPS
    max_attempts: int = 0  # cap on plan targets tried per request; 0 = unlimited
    classify_with_model: bool = False
    prefer_hint: str = "auto"
    timeout_s: float = 30.0
    rate_per_minute: int = 0  # per-client-IP request cap; 0 = disabled

    # Admission control is opt-in so existing single-node deployments keep
    # their previous unbounded behavior. Values are validated at construction
    # and again when create_app() builds the controller, because tests and
    # embedding code may mutate a Settings instance after validation.
    max_inflight: int = Field(default=0, ge=0)
    max_waiters: int = Field(default=0, ge=0)
    queue_timeout_s: float = Field(default=5.0, ge=0)

    @model_validator(mode="after")
    def _validate_admission(self) -> RoutingConfig:
        validate_admission_limits(self.max_inflight, self.max_waiters, self.queue_timeout_s)
        return self


class ClassifyConfig(BaseModel):
    locale: str = "zh"
    keyword_file: str | None = None  # optional external keyword overrides


class Settings(BaseModel):
    """Top-level config. ``self`` + ``peers`` are the decentralized backbone."""

    gateway: GatewayConfig = GatewayConfig()
    self: PeerConfig = PeerConfig()
    peers: list[PeerConfig] = Field(default_factory=list)
    discovery: DiscoveryConfig = DiscoveryConfig()
    cloud: CloudConfig = CloudConfig()
    routing: RoutingConfig = RoutingConfig()
    classify: ClassifyConfig = ClassifyConfig()


def resolve_api_key(provider: CloudProvider) -> str:
    """Cloud key: resolved from the environment ONLY.

    Provider credentials must never live on disk — an inline ``api_key`` in a
    committed config is a spilled secret. So the key is read from ``api_key_env``
    and the inline field is deliberately not honoured (it is kept only so a
    config file containing one still parses, but it is ignored).
    """
    if provider.api_key_env:
        return os.getenv(provider.api_key_env, "").strip()
    return ""


# ------------------------------------------------------------------ loading
def _state_path() -> Path:
    # Read the env at call time (not import time) so tests/runtime can override.
    return Path(os.getenv("AIFABRIC_STATE") or ".aifabric-state.json").resolve()


def _ensure_node_id(settings: Settings) -> Settings:
    """Give a node a stable identity.

    A node_id must survive restarts (peers map you by it). If the config doesn't
    pin one, we generate a UUID once and persist it to a small state file (from
    AIFABRIC_STATE env, else ./.aifabric-state.json), so the same node always
    advertises the same id.
    """
    if settings.self.node_id:
        return settings

    state_path = _state_path()
    if state_path.exists():
        try:
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            if saved.get("node_id"):
                settings.self.node_id = saved["node_id"]
                return settings
        except Exception:
            pass
    node_id = uuid.uuid4().hex
    settings.self.node_id = node_id
    with contextlib.suppress(Exception):
        state_path.write_text(json.dumps({"node_id": node_id}), encoding="utf-8")
    return settings


def load_settings(path: str | None = None) -> Settings:
    """Load Settings from a YAML/JSON config, env vars, or defaults.

    Resolution order: explicit ``path`` → ``AIFABRIC_CONFIG`` env → an existing
    ``config.yaml``/``config.yml``/``config.json`` in the cwd → built-in defaults.
    Secrets (api_key / cluster_key / cloud keys) are NOT required here; they are
    resolved lazily from env at use time so nothing secret lands on disk.
    """
    # If a `.env` is present (as README/setup docs instruct), load it so its
    # variables are available to the env-only secret resolution below. No-op
    # when the file is absent; never overrides already-set process env.
    try:
        from dotenv import load_dotenv

        load_dotenv()
    except Exception:
        pass  # python-dotenv missing is non-fatal; secrets then come from os.environ

    path = path or os.getenv("AIFABRIC_CONFIG", "")
    if not path:
        path = _find_config()
    data: dict = {}
    if path and Path(path).exists():
        data = _read_config(path)
    settings = Settings(**data)
    return _ensure_node_id(settings)


def _find_config() -> str:
    for name in ("config.yaml", "config.yml", "config.json"):
        if Path(name).exists():
            return name
    return ""


def _read_config(path: str) -> dict:
    suffix = Path(path).suffix.lower()
    if suffix in (".yaml", ".yml"):
        try:
            import yaml  # lazy import keeps JSON-only setups free of the dep
        except ImportError as e:
            raise RuntimeError("reading YAML config requires pyyaml (pip install pyyaml)") from e
        with open(path, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    with open(path, encoding="utf-8") as f:
        return json.load(f) or {}
