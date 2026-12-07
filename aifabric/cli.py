"""Command-line interface for aifabric.

aifabric serve   --config config.yaml    run the router (a symmetric peer)
aifabric agent   --config config.yaml    run the lean telemetry agent (metrics port)
aifabric peers   --config config.yaml    print which peers this node sees
aifabric models  --config config.yaml    print the models this node can route to
aifabric --version
"""

from __future__ import annotations

import argparse
import json
import sys

from . import __version__


def _load(args):
    from .config import load_settings

    return load_settings(args.config)


def _cmd_serve(args) -> int:
    import uvicorn

    from .app import create_app

    settings = _load(args)
    # The CLI --host is the *effective* bind address; fold it back into settings
    # so the app's lifespan bind-safety guard validates what we actually bind.
    if args.host:
        settings.gateway.bind_host = args.host
    app = create_app(settings)
    host = settings.gateway.bind_host
    port = args.port or settings.gateway.port
    uvicorn.run(app, host=host, port=port, log_level=args.log_level)
    return 0


def _cmd_agent(args) -> int:
    import uvicorn

    from .agent import create_agent_app

    settings = _load(args)
    if args.host:
        settings.gateway.bind_host = args.host
    app = create_agent_app(settings)
    host = settings.gateway.bind_host
    port = args.port or settings.self.metrics_port
    uvicorn.run(app, host=host, port=port, log_level=args.log_level)
    return 0


def _cmd_peers(args) -> int:
    from .peers import PeerRegistry

    settings = _load(args)
    registry = PeerRegistry(settings)
    peers = registry.snapshot()
    print(
        json.dumps(
            {
                "node_id": registry.self_id,
                "self": {
                    "name": settings.self.name,
                    "address": settings.self.address,
                    "gateway_port": settings.self.gateway_port,
                    "models": settings.self.models.model_dump(exclude_none=True),
                },
                "peers": peers,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _cmd_models(args) -> int:
    from .peers import PeerRegistry

    settings = _load(args)
    registry = PeerRegistry(settings)
    print("this node:", registry.self_state().config.models.model_dump(exclude_none=True))
    for nid, s in registry._peers.items():
        if nid == registry.self_id:
            continue
        label = s.config.name or nid
        print(f"{label} ({nid}):", s.config.models.model_dump(exclude_none=True))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="aifabric", description="decentralized peer-to-peer LLM cluster router"
    )
    p.add_argument("--version", action="version", version=f"aifabric {__version__}")
    sub = p.add_subparsers(dest="cmd")

    def common(sp, default_port):
        sp.add_argument("--config", help="path to a YAML/JSON config file")
        sp.add_argument("--host", help="bind host (overrides config)")
        sp.add_argument(
            "--port", type=int, default=default_port, help="bind port (overrides config)"
        )
        sp.add_argument("--log-level", default="info")

    s = sub.add_parser("serve", help="run the router peer")
    common(s, None)
    s.set_defaults(func=_cmd_serve)

    a = sub.add_parser("agent", help="run the telemetry agent on the metrics port")
    common(a, None)
    a.set_defaults(func=_cmd_agent)

    p_peers = sub.add_parser("peers", help="print peers this node sees")
    p_peers.add_argument("--config", help="path to a YAML/JSON config file")
    p_peers.set_defaults(func=_cmd_peers)

    p_models = sub.add_parser("models", help="print routable models")
    p_models.add_argument("--config", help="path to a YAML/JSON config file")
    p_models.set_defaults(func=_cmd_models)

    return p


def main(argv: list | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 2
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
