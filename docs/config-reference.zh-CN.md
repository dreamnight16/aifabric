# 配置参考

> **语言:** [English](config-reference.md) · [简体中文](config-reference.zh-CN.md) · [繁體中文](config-reference.zh-TW.md) · [日本語](config-reference.ja.md)

`aifabric` 从显式传入的 `AIFABRIC_CONFIG` 路径读取 YAML 配置（JSON 也可以），
或者从工作目录下的 `config.yaml` 读取；否则回退到内置默认值。下面每一个字段
都对应 `aifabric/config.py` 里的 Pydantic schema——两者永不背离（这里存在的
字段在那里也存在，反过来也一样）。

随附的唯一模板是 `examples/config.single-node.yaml`（回环、免鉴权——最快的
试用方式）和 `examples/config.example.yaml`（双节点、占位凭证/地址）。

## 网关（Gateway）

| 字段 | 类型 | 默认值 | 含义 |
|-------|------|---------|---------|
| `bind_host` | `str` | `127.0.0.1` | OpenAI 兼容路由器监听的地址。绑定非回环地址**要求** `gateway.api_key`（或 `AIFABRIC_API_KEY` 环境变量）非空，否则节点拒绝启动。 |
| `port` | `int` | `4000` | `/v1/*` 路由器端面的端口。 |
| `api_key` | `str` | `""` | 客户端通过 `Authorization: Bearer` 提供的密钥。回环下留空即可；非回环下必需。 |
| `api_key_env` | `str` | `AIFABRIC_API_KEY` | 当 `api_key` 为空时（运行时回退）读取的环境变量。 |
| `cors_origins` | `list[str]` | `["*"]` | 允许的 CORS 来源。也接受逗号字符串（`"*"` 或 `"a,b"`）。默认是通配符——公开部署时请限制它。 |
| `extra_system_prompt` | `str` | `""` | 附加到经过本节点每条 system prompt 前面的前缀。 |
| `max_request_tokens` | `int?` | `null` | 保留（尚未强制）。 |

## 自身（Self，本节点）

声明 `self` 可达的服务端口与能力的地方。字段表见 `对等节点`——`self` 就是一个
形状相同的 `PeerConfig`。

## 对等节点（Peers）

`peers[]` 下的每一项都是一个 `PeerConfig`。`self` 使用相同的形状。

| 字段 | 类型 | 默认值 | 含义 |
|-------|------|---------|---------|
| `node_id` | `str` | `""` | 稳定的 UUID。`self` 上留空 → 生成一个并持久化到 `.aifabric-state.json`。 |
| `name` | `str` | `""` | 展示在 `/v1/peers` 中并用作路由标签的人类可读标签（主机名）。 |
| `address` | `str` | `127.0.0.1` | 其他人访问本节点的 主机/IP（不含 scheme）。对于 `self`，是你希望对等节点拨号的覆盖网/公开地址。 |
| `gateway_port` | `int` | `4000` | 本节点路由器（`:v1`）的端口。 |
| `ollama_port` | `int` | `11434` | 本节点本地 Ollama 的端口。 |
| `metrics_port` | `int` | `9888` | 本节点遥测代理 的端口。 |
| `role` | `str?` | `null` | 软提示，非权威。 |
| `cluster_key` | `str` | `""` | 必须与所有对等节点一致的群组密钥；为 `/v1/announce` + `/v1/peers` 做鉴权。留空则禁用 gossip。 |
| `assume_available_when_unknown` | `bool` | `true` | 把从未探测过的对等节点视为可达（健康状态直接从配置信任）。 |
| `kind` | `str` | `ollama` | 这台对等节点如何运行推理。 |
| `gpu` | `GPUThreshold` | 见下表 | 这台对等节点的繁忙阈值。 |
| `models` | `Models` | 见下表 | 路由能力 → 模型名。 |

### `models`

路由能力 → 服务该类别的模型。空能力表示"这台对等节点无法服务该类别"。

| 字段 | 默认值 |
|-------|---------|
| `default` | `""`（通用兜底） |
| `general` | `""` |
| `simple` | `""`（快速/廉价） |
| `coding` | `""`（稳定代码工作） |
| `reasoning` | `""`（重思考链/数学） |
| `agent` | `""`（多步工具调用） |

### `gpu`（`GPUThreshold`）

| 字段 | 默认值 | 含义 |
|-------|---------|---------|
| `util_high` | `85` | 利用率百分比达到/超过 → 繁忙。 |
| `util_low` | `60` | 低于此值（且显存空闲）→ 不繁忙。 |
| `free_vram_low_pct` | `6` | 空闲显存百分比达到/低于 → 繁忙。 |
| `free_vram_high_pct` | `10` | 空闲显存百分比高于（且利用率低）→ 空闲。 |
| `probe_interval_s` | `5` | 本地 GPU 探测的间隔秒数。 |
| `enabled` | `true` | 若为 false，该节点永不因 GPU 原因自降级。 |

这两个触发点形成一个滞回带，使繁忙标志不会在边界处来回翻转。

## 发现（Discovery）

| 字段 | 类型 | 默认值 | 含义 |
|-------|------|---------|---------|
| `mode` | `str` | `gossip` | `static`（仅种子列表，无广播流量）、`gossip`（向种子 + `broadcast_to` 自述）、或 `both`。 |
| `announce_interval_s` | `float` | `30` | 本节点多久自述一次。 |
| `peer_ttl_s` | `float` | `300` | 没有新自述时，对等节点还能保持存活多久。 |
| `max_peers` | `int` | `32` | 内存中对等节点注册表的上限。 |
| `probe_fallback` | `bool` | `true` | *已声明；尚未接入 HTTP 探测*——见"尚未实现"表。 |
| `broadcast_to` | `list[str]` | `[]` | 种子列表之外额外的 `host:port` 广播目标。 |

## 云（Cloud）

| 字段 | 类型 | 默认值 | 含义 |
|-------|------|---------|---------|
| `enabled` | `bool` | `true` | 云兜底的主开关。 |
| `order` | `list[str]` | `[]` | 按顺序尝试的云厂商**名称**（匹配 `providers` 的键）。 |
| `delegate` | `bool` | `true` | 向对等节点广播本节点的云。 |
| `max_hops` | `int` | `2` | 经过对等节点转发时的最大委派深度。 |
| `providers` | `dict` | `{}` | 具名的 `CloudProvider` 条目。 |

### `providers.*`（`CloudProvider`）

| 字段 | 类型 | 默认值 | 含义 |
|-------|------|---------|---------|
| `name` | `str` | — | 厂商标签（必须匹配 `order` 中的一个键）。 |
| `base_url` | `str` | `""` | API 基地址。后端自己拼接路径——给 Anthropic URL 加 `/v1` 会叠加，**不要**加。 |
| `api_key_env` | `str` | `""` | 存放密钥的环境变量。**密钥只能来自环境。** |
| `api_key` | `str` | `""` | **被忽略。** 磁盘上的内联密钥被刻意不采信（那会被提交进仓库的密钥）。 |
| `model` | `str` | `""` | 该厂商服务的默认模型。 |
| `kind` | `str` | `openai` | `openai`（OpenAI 兼容的 `/chat/completions`）或 `anthropic`（Messages API）。 |
| `enabled` | `bool` | `true` | 开关该厂商。 |

## 路由（Routing）

| 字段 | 类型 | 默认值 | 含义 |
|-------|------|---------|---------|
| `max_hops` | `int` | `2` | 最大委派深度。 |
| `max_attempts` | `int` | `0` | 每个请求尝试的计划目标上限（`0` = 不限）。 |
| `classify_with_model` | `bool` | `false` | *已声明；尚未接入*——分类器始终基于关键词。 |
| `prefer_hint` | `str` | `auto` | *已声明；尚未读取。* |
| `timeout_s` | `float` | `30` | *已声明；尚未读取。*真正的对外超时是 `backends.HTTP_TIMEOUT`（连接 5 秒，读取 600 秒）。 |
| `rate_per_minute` | `int` | `0` | 每**客户端主机**每分钟的请求上限（`0` = 关闭）。每个直连主机一个桶；`X-Forwarded-For` 被刻意不信任。 |
| `max_inflight` | `int` | `0` | 本网关进程同时派发到后端的请求上限（`0` = 关闭）。 |
| `max_waiters` | `int` | `0` | 按 FIFO 等待槽位的请求上限（要求 `max_inflight > 0`）。 |
| `queue_timeout_s` | `float` | `5` | 等待槽位的最长秒数（`max_waiters > 0` 时必须 `> 0`）。 |

## 分类（Classify）

| 字段 | 类型 | 默认值 | 含义 |
|-------|------|---------|---------|
| `locale` | `str` | `zh` | *已声明；尚未读取。*分类器自带中文+英文关键词表。 |
| `keyword_file` | `str?` | `null` | *已声明；尚未读取。*外部关键词覆盖尚未接入。 |

## 尚未实现的字段（Not-yet-implemented）

这些字段存在于 schema 中是为了向前兼容，但在 `0.1.0` 里是惰性的。开启它们
没有任何效果。当文档把它们描述成"可用"时，请以代码为准。

| 字段或行为 | 状态 |
|-------------------|--------|
| `discovery.probe_fallback` | 已声明，从未读取——对等节点的健康直接从配置信任（`assume_available_when_unknown`），不发送 HTTP 探测。 |
| `routing.classify_with_model` | 已声明，从未读取——`classify.py` 是纯关键词启发式。 |
| `routing.prefer_hint`, `routing.timeout_s` | 已声明，从未读取。 |
| `classify.locale`, `classify.keyword_file` | 已声明，从未读取。 |
| `gateway.max_request_tokens` | 已声明，未强制。 |
| `models.agent`, *对等节点 `proxy`* | schema 中不存在 `proxy` 字段，`agent` 模型能力与其他一样被路由。 |
