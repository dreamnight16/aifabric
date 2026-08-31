# -*- coding: utf-8 -*-
"""routing 模块测试: 去中心 plan 决策、prefer 精确选型、busy 降权、cloud 回退。"""
import pytest

from aifabric.config import Models, PeerConfig, Settings, CloudProvider, CloudConfig
from aifabric.peers import PeerRegistry
from aifabric.routing import finalize_plan, task_cap
from aifabric.classify import TaskType


def make_2_node_cloud(cloud=True):
    selfcfg = PeerConfig(name="node-a", node_id="AAA", address="127.0.0.1",
                         models=Models(default="qwen3.5:9b", reasoning="deepseek-r1:14b", coding="qwen3.5:9b"))
    peer = PeerConfig(name="node-b", node_id="BBB", address="100.1.2.3",
                      models=Models(simple="qwen3.5:4b", default="qwen3.5:9b"))
    cloud_cfg = CloudConfig(
        enabled=cloud,
        order=["anthropic"],
        providers={"anthropic": CloudProvider(name="anthropic", kind="anthropic",
                                              base_url="https://api.anthropic.com/v1",
                                              model="claude-sonnet-5", api_key_env="ANTHROPIC_API_KEY")},
    )
    s = Settings(self=selfcfg, peers=[peer], cloud=cloud_cfg)
    return s, PeerRegistry(s)


def plan_keys(plan):
    return [(p["node_key"], p["model"]) for p in plan]


def test_task_cap_mapping():
    assert task_cap(TaskType.REASONING) == "reasoning"
    assert task_cap(TaskType.CODE_DEBUG) == "reasoning"
    assert task_cap(TaskType.SIMPLE) == "simple"
    assert task_cap(TaskType.CODING) == "coding"
    assert task_cap(TaskType.GENERAL) == "general"
    assert task_cap(TaskType.AGENT) == "agent"


def test_simple_prefers_cheap_peer_first():
    s, r = make_2_node_cloud(cloud=False)
    plan = finalize_plan(TaskType.SIMPLE, s, r)
    assert plan_keys(plan)[0] == ("BBB", "qwen3.5:4b")  # cheap peer leads
    assert ("self", "qwen3.5:9b") in plan_keys(plan)    # escalate to local default


def test_reasoning_prefers_local_model():
    s, r = make_2_node_cloud(cloud=False)
    plan = finalize_plan(TaskType.REASONING, s, r)
    assert plan_keys(plan)[0] == ("self", "deepseek-r1:14b")


def test_reasoning_does_not_failover_without_peer_copy():
    # node-b has no reasoning model; busy local still keeps local default last
    s, r = make_2_node_cloud(cloud=False)
    plan = finalize_plan(TaskType.REASONING, s, r, self_busy=True)
    keys = plan_keys(plan)
    assert ("BBB", "deepseek-r1:14b") not in keys       # peer can't serve it
    assert ("self", "deepseek-r1:14b") not in keys      # busy demoted
    assert ("self", "qwen3.5:9b") in keys               # local default as last resort


def test_busy_coding_demotes_self_and_keeps_last_resort():
    s, r = make_2_node_cloud(cloud=False)
    plan = finalize_plan(TaskType.CODING, s, r, self_busy=True)
    keys = plan_keys(plan)
    assert keys[0][0] == "BBB"                          # peer leads when local busy
    assert ("self", "qwen3.5:9b") in keys               # self still a fallback copy


def test_prefer_4b_selects_cheap_peer_exactly():
    s, r = make_2_node_cloud(cloud=False)
    plan = finalize_plan(TaskType.CODING, s, r, prefer="4b")
    assert plan_keys(plan)[0] == ("BBB", "qwen3.5:4b")  # exact simple-cap, not 9b


def test_prefer_reasoning_selects_self_exactly():
    s, r = make_2_node_cloud(cloud=False)
    plan = finalize_plan(TaskType.SIMPLE, s, r, prefer="reasoning")
    assert plan_keys(plan)[0] == ("self", "deepseek-r1:14b")


def test_prefer_model_name_routes_to_declarer():
    s, r = make_2_node_cloud(cloud=False)
    plan = finalize_plan(TaskType.CODING, s, r, prefer="deepseek-r1:14b")
    assert plan_keys(plan)[0] == ("self", "deepseek-r1:14b")


def test_prefer_unknown_ignored():
    s, r = make_2_node_cloud(cloud=False)
    no_pref = finalize_plan(TaskType.CODING, s, r)
    with_pref = finalize_plan(TaskType.CODING, s, r, prefer="doesnotexist")
    assert plan_keys(no_pref) == plan_keys(with_pref)


def test_cloud_fallback_appended_when_enabled_with_key():
    import os
    os.environ["ANTHROPIC_API_KEY"] = "test-key"
    s, r = make_2_node_cloud(cloud=True)
    plan = finalize_plan(TaskType.SIMPLE, s, r)
    assert plan[-1]["node_key"] == "cloud:anthropic"
    assert plan[-1]["api_key"] == "test-key"
    del os.environ["ANTHROPIC_API_KEY"]


def test_cloud_fallback_skipped_when_disabled():
    s, r = make_2_node_cloud(cloud=False)
    plan = finalize_plan(TaskType.SIMPLE, s, r)
    assert all(p["node_key"] != "cloud:anthropic" for p in plan)


def test_cloud_fallback_skipped_without_key():
    s, r = make_2_node_cloud(cloud=True)  # ANTHROPIC_API_KEY not set
    plan = finalize_plan(TaskType.SIMPLE, s, r)
    assert all(p["node_key"] != "cloud:anthropic" for p in plan)


def test_plan_items_are_self_describing():
    s, r = make_2_node_cloud(cloud=False)
    plan = finalize_plan(TaskType.CODING, s, r)
    for item in plan:
        assert "model" in item and "kind" in item
        assert item["model"] and item["kind"]
        # peer items carry their own base; self points at loopback ollama
        assert item["base"].startswith("http://")
