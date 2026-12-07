"""Gateway-specific exceptions, mapped to OpenAI-compatible error envelopes."""

from __future__ import annotations


class GatewayError(Exception):
    """Base class. Rendered as an OpenAI-style error JSON."""

    status_code = 500
    code = "gateway_error"
    message = "Gateway error"

    def __init__(self, message: str | None = None, status_code: int | None = None):
        if message is not None:
            self.message = message
        if status_code is not None:
            self.status_code = status_code
        super().__init__(self.message)


class NoBackendAvailable(GatewayError):
    status_code = 503
    code = "no_backend_available"
    message = "No backend in the routing plan could complete the request."


class ServerBusy(GatewayError):
    status_code = 503
    code = "server_busy"
    message = "Gateway concurrency limit reached; retry later."


class QueueTimeout(GatewayError):
    status_code = 503
    code = "queue_timeout"
    message = "Timed out waiting for a concurrency slot."


class BackendError(GatewayError):
    status_code = 502
    code = "backend_error"
    message = "Backend failure."


class AuthenticationRequired(GatewayError):
    status_code = 401
    code = "invalid_api_key"
    message = "Invalid API key."


class ModelNotFound(GatewayError):
    status_code = 404
    code = "model_not_found"
    message = "Model not found."
