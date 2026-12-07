"""cli 模块测试: 子命令解析、无命令提示帮助、peers/models 输出、serve/agent 接线。"""

import pytest

from aifabric import cli
from aifabric.config import Models, PeerConfig, Settings


def make_settings():
    return Settings(
        self=PeerConfig(
            name="node-a",
            node_id="AAA",
            address="127.0.0.1",
            cluster_key="agent-secret",
            models=Models(default="qwen3.5:9b"),
        ),
        peers=[
            PeerConfig(
                name="node-b",
                node_id="BBB",
                address="100.1.2.3",
                models=Models(simple="qwen3.5:4b"),
            )
        ],
    )


def test_parser_creates_subcommands():
    p = cli.build_parser()
    for name in ("serve", "agent", "peers", "models"):
        sub = next(
            a for a in p._subparsers._actions if getattr(a, "choices", None) and name in a.choices
        )
        assert name in sub.choices


def test_main_prints_help_when_no_command(capsys):
    assert cli.main([]) == 2
    out = capsys.readouterr().out
    assert "usage:" in out and "serve" in out


def test_main_version(monkeypatch, capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["--version"])
    assert e.value.code == 0
    assert "aifabric" in capsys.readouterr().out


def test_cmd_peers_prints_snapshot(monkeypatch, capsys):
    monkeypatch.setattr("aifabric.cli._load", lambda args: make_settings())
    assert cli._cmd_peers(type("A", (), {"config": None})()) == 0
    out = capsys.readouterr().out
    assert "AAA" in out
    assert "BBB" in out
    assert "node-b" in out


def test_cmd_models_prints_self_and_peers(monkeypatch, capsys):
    monkeypatch.setattr("aifabric.cli._load", lambda args: make_settings())
    assert cli._cmd_models(type("A", (), {"config": None})()) == 0
    out = capsys.readouterr().out
    assert "this node:" in out
    assert "qwen3.5:9b" in out
    assert "node-b" in out


def test_cmd_serve_binds(monkeypatch):
    calls = {}
    monkeypatch.setattr("aifabric.cli._load", lambda args: make_settings())
    monkeypatch.setattr("aifabric.app.create_app", lambda settings: "app-stub")
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: calls.update(a=a, k=k))
    args = type("A", (), {"config": None, "host": None, "port": None, "log_level": "info"})()
    cli._cmd_serve(args)
    assert calls["a"] == ("app-stub",)
    # host/port resolved from settings: bind_host 127.0.0.1, gateway.port 4000
    assert calls["k"]["host"] == "127.0.0.1"
    assert calls["k"]["port"] == 4000


def test_cmd_serve_overrides_with_args(monkeypatch):
    calls = {}
    monkeypatch.setattr("aifabric.cli._load", lambda args: make_settings())
    monkeypatch.setattr("aifabric.app.create_app", lambda settings: "app-stub")
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: calls.update(k=k))
    args = type("A", (), {"config": None, "host": "0.0.0.0", "port": 5000, "log_level": "debug"})()
    cli._cmd_serve(args)
    assert calls["k"]["host"] == "0.0.0.0"
    assert calls["k"]["port"] == 5000


def test_cmd_agent_uses_metrics_port(monkeypatch):
    calls = {}
    monkeypatch.setattr("aifabric.cli._load", lambda args: make_settings())
    monkeypatch.setattr("aifabric.agent.create_agent_app", lambda settings: "agent-stub")
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: calls.update(a=a, k=k))
    args = type("A", (), {"config": None, "host": None, "port": None, "log_level": "info"})()
    cli._cmd_agent(args)
    assert calls["a"] == ("agent-stub",)
    # agent binds the metrics port (9888 default), not the gateway port
    assert calls["k"]["port"] == 9888
