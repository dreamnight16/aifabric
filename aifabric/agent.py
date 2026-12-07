"""Per-node telemetry agent.

Every node is symmetric. The router app itself serves full peer state, but this
lean agent runs on the metrics port and is what peers probe to confirm a node is
up and read its GPU — useful when a peer is only known by address
(``discovery.probe_fallback``), before you've ever announced to it.

    GET /health   -> {"status": "ok"}
    GET /metrics  -> {"ok": bool, "gpu": {…}, "models": {…}}

Gate both behind the ``cluster_key`` when one is configured, so a stranger can't
enumerate your hardware or shovel unwanted probes at you.
"""

from __future__ import annotations

import hmac
import subprocess
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .common import LOCAL_HOSTS
from .config import Settings
from .errors import AuthenticationRequired


def gpu_info() -> dict | None:
    try:
        out = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,utilization.gpu,memory.used,memory.total",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=4,
        )
        if out.returncode != 0:
            return None
        lines = [line for line in out.stdout.strip().splitlines() if line.strip()]
        if not lines:
            return None
        name, util, used, total = (x.strip() for x in lines[0].split(","))
        return {
            "name": name,
            "util": float(util),
            "vram_used": float(used),
            "vram_total": float(total),
        }
    except Exception:
        return None


def _check_cluster(settings: Settings, request: Request) -> None:
    """Gate /metrics behind the cluster_key.

    Fail-closes whenever the agent is reachable off-loopback: a stranger must not
    be able to enumerate our hardware. If it is loopback-only and no cluster_key
    is configured, it is left open (a local operator reading their own probe).
    """
    expected = settings.self.cluster_key
    loopback_only = settings.gateway.bind_host in LOCAL_HOSTS
    if not expected:
        if loopback_only:
            return  # local operator, no group secret to verify against
        raise AuthenticationRequired("cluster_key not configured for a non-loopback agent")
    supplied = request.headers.get("x-cluster-key", "")
    if not hmac.compare_digest(supplied, expected):
        raise AuthenticationRequired()


def create_agent_app(settings: Settings) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        host = settings.gateway.bind_host
        if host not in LOCAL_HOSTS and not settings.self.cluster_key:
            raise RuntimeError(
                f"refusing to bind agent to {host}: non-loopback bind requires a "
                "non-empty cluster_key"
            )
        yield

    app = FastAPI(title="aifabric node-agent", version="0.1.0", lifespan=lifespan)

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/metrics")
    def metrics(request: Request):
        _check_cluster(settings, request)
        g = gpu_info()
        models = settings.self.models.model_dump(exclude_none=True)
        return {"ok": g is not None, "gpu": g, "models": models}

    # A malformed / unauthorized probe must read as a clean 401, not a 500 that
    # leaks the gating detail in a stack trace.
    @app.exception_handler(AuthenticationRequired)
    async def auth_handler(request: Request, exc: AuthenticationRequired):
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"message": exc.message, "type": exc.code, "code": exc.code}},
        )

    @app.exception_handler(Exception)
    async def generic_handler(request: Request, exc: Exception):
        return JSONResponse(
            status_code=500,
            content={
                "error": {
                    "message": "internal server error",
                    "type": "gateway_error",
                    "code": "gateway_error",
                }
            },
        )

    return app
