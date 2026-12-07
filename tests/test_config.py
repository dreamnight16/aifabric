"""config 模块测试: 加载、node_id 持久化、cors 拆分、cloud.enabled 门控、resolve_api_key。"""

from aifabric.config import (
    CloudConfig,
    CloudProvider,
    GatewayConfig,
    PeerConfig,
    Settings,
    load_settings,
    resolve_api_key,
)


def test_load_yaml(tmp_path, monkeypatch):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "gateway:\n  port: 4100\n  cors_origins: '*'\n"
        "self:\n  node_id: node-o\n  name: origin\n  address: 10.0.0.5\n  cluster_key: k\n"
        "peers:\n  - node_id: node-p\n    address: 10.0.0.6\n",
        encoding="utf-8",
    )
    s = load_settings(str(cfg))
    assert s.gateway.port == 4100
    assert s.gateway.cors_origins == ["*"]
    assert s.self.node_id == "node-o"
    assert s.peers[0].node_id == "node-p"


def test_cors_comma_string_split():
    s = Settings(gateway=GatewayConfig(cors_origins="https://a.local,https://b.local"))
    assert s.gateway.cors_origins == ["https://a.local", "https://b.local"]


def test_node_id_generated_and_persisted(tmp_path, monkeypatch):
    monkeypatch.setenv("AIFABRIC_STATE", str(tmp_path / "st.json"))
    s = load_settings(None)  # no config -> built-in defaults
    assert s.self.node_id
    s2 = load_settings(None)  # second load reuses persisted id
    assert s2.self.node_id == s.self.node_id
    assert (tmp_path / "st.json").exists()


def test_node_id_respected_when_pinned():
    s = Settings(self=PeerConfig(node_id="pinned"))
    assert s.self.node_id == "pinned"


def test_cloud_enabled_gating():
    s = Settings(
        cloud=CloudConfig(
            enabled=False,
            order=["x"],
            providers={"x": CloudProvider(name="x", kind="openai", model="m", api_key_env="X")},
        )
    )
    assert s.cloud.enabled is False


def test_resolve_api_key_from_env(monkeypatch):
    p = CloudProvider(name="d", kind="openai", model="m", api_key_env="DEEPSEEK_API_KEY")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sekret")
    assert resolve_api_key(p) == "sekret"


def test_resolve_api_key_ignores_inline(monkeypatch):
    """Red-line: credentials come from the environment ONLY. An inline key on
    disk must not be honoured (it would be a committed secret)."""
    p = CloudProvider(
        name="d", kind="openai", model="m", api_key_env="DEEPSEEK_API_KEY", api_key="inline"
    )
    monkeypatch.setenv("DEEPSEEK_API_KEY", "env")
    assert resolve_api_key(p) == "env"


def test_resolve_api_key_inline_alone_is_empty(monkeypatch):
    """Even with an inline key but no env var, we return '' — never the disk secret."""
    p = CloudProvider(name="d", kind="openai", model="m", api_key="inline")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    assert resolve_api_key(p) == ""
