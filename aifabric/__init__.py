"""aifabric — a decentralized, peer-to-peer OpenAI-compatible LLM cluster router.

Every node runs the same binary and is a symmetric peer: it serves local
inference, advertises its own GPU state, routes a request to itself or any
available peer, fails over among peers then to cloud, and terminates requests
anywhere. There is no single hub.
"""

__version__ = "0.1.0"
