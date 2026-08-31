"""Routing decision: pick an ordered plan of concrete targets.

There is no hub. A node decides *for a request* which peer(s) should try it,
best-first, and the fallback executor walks the list. The order follows the
"4th-router" idea mapped onto capabilities instead of hard-coded role names:

  * simple          → a cheap peer serving ``simple`` first, then local, escalate.
  * reasoning/code_debug → local reasoning model first (unless local GPU busy),
                     then peer reasoning, then default models as fallback copies.
  * coding/agent/general → local default, then peer default, then peer simple.

Each plan item is self-describing (base/kind/model/api_key/node_id) so the
executor needs no config lookup — that decouples routing from the centralized
``settings.nodes`` and lets any node terminate a plan it built for you.
"""
from __future__ import annotations

from typing import Dict, List, Optional

from .backends import Target
from .classify import TaskType
from .config import Settings, resolve_api_key
from .peers import PeerRegistry, PeerState
from .common import DEFAULT_MAX_HOPS


_TASK_CAP = {
    TaskType.SIMPLE: "simple",
    TaskType.CODING: "coding",
    TaskType.CODE_DEBUG: "reasoning",
    TaskType.REASONING: "reasoning",
    TaskType.AGENT: "agent",
    TaskType.GENERAL: "general",
}


def task_cap(task: TaskType) -> str:
    return _TASK_CAP.get(task, "default")


def model_for(cfg, cap: str) -> str:
    """Model a peer serves for a capability, falling back to its default."""
    return getattr(cfg.models, cap, "") or cfg.models.default


def _plan_item(state: PeerState, model: str) -> Dict:
    """Build a self-describing plan item for a peer."""
    c = state.config
    return {
        "node_id": c.node_id,
        "node_key": "self" if state.is_self else c.node_id,
        "node_name": c.name,
        "model": model,
        "kind": c.kind,
        "base": c.ollama_base,
        "api_key": "",
    }


def decide(task: TaskType, settings: Settings, registry: PeerRegistry,
           self_busy: bool = False) -> List[Dict]:
    """Ordered best-first plan for a task, with symmetry + GPU-aware demotion.

    ``self_busy`` tells us the local GPU is saturated (from `LocalGpuMonitor`),
    so local heavy tiers are pushed back in favour of an idle peer.
    """
    self_state = registry.self_state()
    self_cfg = self_state.config
    cap = task_cap(task)
    self_model = model_for(self_cfg, cap)
    self_default = model_for(self_cfg, "default")

    others = registry.candidates(cap, include_self=False)
    others_default = registry.candidates("default", include_self=False)
    others_simple = registry.candidates("simple", include_self=False)

    # ordered candidate pairs, de-duplicated on (node_id, model)
    pairs: List[tuple[PeerState, str]] = []

    def add(state: PeerState, model: str):
        if not model:
            return
        if any(st.config.node_id == state.config.node_id and md == model for st, md in pairs):
            return
        pairs.append((state, model))

    if task == TaskType.SIMPLE:
        # cheap & fast first: any peer with a simple model, then local, escalate.
        for s in others:
            add(s, model_for(s.config, "simple"))
        add(self_state, self_model or self_cfg.models.simple)
        if not pairs:
            for s in others_simple:
                add(s, model_for(s.config, "simple"))
            add(self_state, self_cfg.models.simple)

    elif task in (TaskType.REASONING, TaskType.CODE_DEBUG):
        if not self_busy:
            add(self_state, self_model)          # local heavy reasoning first
        for s in others:                          # peer reasoning (leads if local busy)
            add(s, model_for(s.config, "reasoning"))
        if not self_busy:
            add(self_state, self_default)        # local default as a copy
        for s in others_default:
            add(s, model_for(s.config, "default"))
        if self_busy:
            add(self_state, self_default)        # busy: local default is last resort

    else:  # coding / agent / general
        if not self_busy:
            add(self_state, self_default)
        for s in others:
            add(s, model_for(s.config, cap))
        for s in others_default:
            add(s, model_for(s.config, "default"))
        for s in others_simple:                   # cheap escalation last
            add(s, model_for(s.config, "simple"))
        if self_busy:
            add(self_state, self_default)         # busy: local default as last resort

    return [_plan_item(st, md) for st, md in pairs]


def _cloud_item(name: str, settings: Settings) -> Optional[Dict]:
    provider = settings.cloud.providers.get(name)
    if not provider or not provider.enabled:
        return None
    key = resolve_api_key(provider)
    base = provider.base_url or ""
    return {
        "node_id": "",
        "node_key": f"cloud:{name}",
        "node_name": name,
        "model": provider.model,
        "kind": provider.kind,
        "base": base,
        "api_key": key,
    }


def add_cloud_fallback(plan: List[Dict], settings: Settings) -> List[Dict]:
    """Append the origin's cloud providers as a last resort (no key → skip)."""
    result = list(plan)
    if not settings.cloud.enabled or not settings.cloud.providers:
        return result
    for name in settings.cloud.order:
        item = _cloud_item(name, settings)
        if item and item["api_key"]:
            result.append(item)
    return result


def finalize_plan(task: TaskType, settings: Settings, registry: PeerRegistry,
                  prefer: Optional[str] = None, self_busy: bool = False) -> List[Dict]:
    plan = decide(task, settings, registry, self_busy=self_busy)
    if prefer:
        override = _resolve_prefer(prefer, registry)
        if override:
            key = (override["node_id"], override["model"])
            plan = [override] + [p for p in plan if (p["node_id"], p["model"]) != key]
    plan = add_cloud_fallback(plan, settings)
    return plan


def _cap_target(registry: PeerRegistry, cap: str, prefer_self: bool) -> Optional[Dict]:
    """Resolve a capability to a concrete target WITHOUT default-model fallback.

    Only nodes that *declare* the capability (>= its exact model) qualify, so a
    `prefer` for "simple"/"4b" never silently lands on a node's default 9B.
    """
    self_state = registry.self_state()
    self_model = getattr(self_state.config.models, cap, "")
    if prefer_self and self_model:
        return _plan_item(self_state, self_model)
    others = registry.candidates(cap, include_self=False)
    if others:
        return _plan_item(others[0], getattr(others[0].config.models, cap, ""))
    if not prefer_self and self_model:
        return _plan_item(self_state, self_model)
    return None


def _resolve_prefer(prefer: str, registry: PeerRegistry) -> Optional[Dict]:
    """Map a `prefer` hint to a concrete self-describing target, or None."""
    p = prefer.strip().lower()
    self_state = registry.self_state()
    self_cfg = self_state.config

    if p in ("4b", "simple", "mini"):
        return _cap_target(registry, "simple", prefer_self=False)
    if p in ("9b", "backup", "local"):
        return _cap_target(registry, "default", prefer_self=False)
    if p in ("primary", "best", "default"):
        return _cap_target(registry, "default", prefer_self=True)
    if p in ("reasoning", "r1", "14b", "deep"):
        return _cap_target(registry, "reasoning", prefer_self=True)

    # Interpret as an explicit model name: route to whichever node declares it.
    for nid, s in registry._peers.items():
        for field_name in ("default", "general", "simple", "coding", "reasoning", "agent"):
            if p == getattr(s.config.models, field_name, ""):
                return _plan_item(s, p)
    return None  # unknown hint → ignore (never misroute to arbitrary backup)


def build_targets(plan: List[Dict]) -> List[Target]:
    """Convenience: plan items → Target objects for the executor."""
    return [
        Target(
            node_id=item.get("node_id", ""),
            node_key=item.get("node_key", item.get("node_id", "")),
            node_name=item.get("node_name", ""),
            model=item["model"],
            kind=item.get("kind", "ollama"),
            base=item.get("base", ""),
            api_key=item.get("api_key", ""),
        )
        for item in plan
    ]
