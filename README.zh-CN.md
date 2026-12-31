# AIFabric

**面向本地模型任务的点对点路由器。**

> **语言:** [English](README.md) · [简体中文](README.zh-CN.md) · [繁體中文](README.zh-TW.md) · [日本語](README.ja.md)

AIFabric 把运行本地推理的机器接到同一个 OpenAI 兼容端点后面。这里没有中央协调器：每台机器都是对等节点，报告自己的容量并接收请求。某个节点忙或离线时，路由器会尝试下一个节点，只有明确配置了云端回退时才会继续往外走。

把任意一个 OpenAI 兼容客户端指向任意节点，路由器就会把请求转发给本节点或可用的对等节点。客户端不用改代码，就能用到整张网络的算力。

![带并发准入的请求生命周期](docs/images/admission-flow.svg)

*路由完成后、调用后端之前检查准入。限制按网关进程计算；网关不会在对等节点上预留容量。*

排队的聊天请求获得名额后会重新选路。客户端断开时，网关会撤销排队请求或取消进行中的上游调用。Ollama 因输出达到 token 上限而停止时，普通响应和 SSE 都会返回 `finish_reason="length"`。见[本机网络与模型测试](docs/socket-integration.md)。

## 它是什么，不是什么

- **与模态无关的网络。** 节点发现、路由、故障转移这一层层不关心载荷是什么——它们只搬运*算力*。**第一种（也是 `0.2.0` 里唯一的）已实现载荷是文本大模型推理**，走 Ollama 和 OpenAI 兼容的云厂商。图像、向量、语音后端尚未实现，接入它们属于后续工作。
- **不是推理引擎。** AIFabric 自己不跑模型；它把请求路由到各节点背后的 Ollama 和云后端。
- **不是中心。** 没有控制器。每台节点都是对等节点。

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)
[![CI](https://github.com/dreamnight16/aifabric/actions/workflows/ci.yml/badge.svg)](https://github.com/dreamnight16/aifabric/actions/workflows/ci.yml)

---

## 为什么做

- **用好现有硬件。** 闲置 GPU 会成为私有集群中的另一条路由。
- **OpenAI 兼容。** 直接兼容你已经在用的 SDK、库和工具。把 `aifabric` 塞进现有的 `base_url` 槽位就能用。
- **本地优先、隐私。** 在你明确委托给某个对等节点或云之前，你的提示词一直待在自己的硬件上。
- **故障转移。** 节点繁忙或不可用时，请求可以转向其他健康节点；云端回退需要明确配置。

---

## 快速开始

需要 Python 3.10+，以及每个要跑推理（文本大模型载荷）的节点上都装一个本地的 [Ollama](https://ollama.com)。

```bash
# 1. 安装包（可编辑模式，从仓库根目录）
git clone https://github.com/dreamnight16/aifabric.git
cd aifabric
pip install -e .

# 2. 生成节点配置
#    单节点、只走回环、无需鉴权：
cp examples/config.single-node.yaml config.yaml
#    （或拷贝完整的两节点模板再填：）
# cp examples/config.example.yaml config.yaml
#    单节点用原样配置即可跑。组网的话，把 `gateway.bind_host` 改成本节点可被
#    访问的地址，设一个非空的 `gateway.api_key`，再设 `self.cluster_key`
#    —— 参见 examples/config.example.yaml。

# 3. 在本节点启动网关（路由 / OpenAI 端点）
aifabric serve

# 4. 在每台要加入网络的节点上运行代理（announce + 指标守护进程）
aifabric agent
```

`aifabric serve` 默认把 OpenAI 兼容网关绑在 `127.0.0.1:4000`。`aifabric agent` 在 `127.0.0.1:9888` 启动每节点的遥测守护进程（它的 `/metrics` 就是对等节点检查 GPU/负载用的）。网关的维护循环才是真正向种子节点广播本节点的部分，所以只要在第二台机器上跑 `aifabric serve`，它就成为可被发现的节点（见[对等节点模型](#对等节点模型)）。

### CLI 参考

| 命令 | 用途 |
|---------|---------|
| `aifabric serve` | 在本节点运行路由/网关 |
| `aifabric agent` | 在本节点运行 announce/指标守护进程 |
| `aifabric peers` | 列出网关当前认识的对等节点 |
| `aifabric models` | 列出整张网络里可用的模型 |

---

## 对等节点模型

每台节点角色都相同——没有指定的"中心"。一台节点跑两个进程：

1. **网关**（`aifabric serve`，端口 `:4000`）——暴露 OpenAI API、对请求分类、构建路由计划、分发到目标节点、处理故障转移。
2. **节点代理**（`aifabric agent`，端口 `:9888`）——每节点的遥测守护进程，回应对等节点的探测：它的 `/metrics` 上报该节点的 GPU 利用率/显存和它能提供的模型。

一个请求这样流过网关：

1. **分类**——提示词被确定性关键词/评分启发式映射到任务类型（`simple`、`coding`、`code_debug`、`reasoning`、`agent`、`general`）。模型辅助的分类通道（`routing.classify_with_model`）声明了但**还没接上**——分类器目前总是基于关键词（见[当前的局限](#当前的局限)）。
2. **选目标池**——任务类型决定由哪些节点/模型来接手（比如琐碎请求用一个小本地模型，数学证明用推理模型）。
3. **分发**——网关通过 HTTP 调用自己或某个对等节点。
4. **故障转移**——如果目标宕机或饱和，请求就换到下一个候选，再到配置的 `cloud.order` 里的云厂商。

对流式来说有两个安全性质很重要：一条流只在**吐出第一块之前**才切换。一旦网关已经向客户端发掉第一个 token，它就锁定在那条来源上了——客户端没法倒回一个还没写完的 SSE 流，所以做流中途切换是刻意避免的。云厂商也走同一条流式路径：OpenAI 兼容与 Anthropic 的 SSE 逐块转换，不会压成单个合成块。

---

## 单节点示例

最简单的网络就是一台节点对着自己的本地 Ollama 说话。这对应随附的 `examples/config.single-node.yaml`：

```yaml
gateway:
  bind_host: 127.0.0.1
  port: 4000
  api_key: ""            # 任何非回环绑定都必需
  cors_origins: ["*"]    # 默认是通配；请限制为你客户端的来源
  extra_system_prompt: ""

self:
  node_id: ""             # 留空 -> 生成一个 UUID 并持久化一次
  name: node-a
  address: 127.0.0.1      # 别人访问这台节点用的主机（这里填你的 Tailscale IP）
  gateway_port: 4000
  ollama_port: 11434
  metrics_port: 9888
  cluster_key: change-me
  models:
    default: qwen3.5:9b
    simple:  qwen3.5:4b
    reasoning: deepseek-r1:14b

peers: []                 # 单节点：暂时没有要广播的

routing:
  classify_with_model: false
  max_attempts: 3
  max_hops: 4
  timeout_s: 30

classify:
  locale: en
  keyword_file: ""
```

然后完全像你对 OpenAI 那样跟它对话：

```bash
aifabric serve
aifabric agent
```

```bash
curl http://127.0.0.1:4000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "auto",
    "messages": [{"role": "user", "content": "Explain what a mesh network is."}]
  }'
```

`model: "auto"`（默认值）让 aifabric 自己挑模型。请求带上 `stream: true` 就能得到一段 `chat.completion.chunk` 对象的 SSE 流，形状和 OpenAI 一致。

---

## 双节点示例

再加一台也跑 Ollama、`aifabric serve`、`aifabric agent` 的机器——这里叫它 `node-b`——并给每台节点一个指向对方的 `peers` 条目。节点 A 的 `config.yaml`：

```yaml
gateway:
  bind_host: <node-a-host>      # 必须是对等节点拨号用的地址（如 Tailscale IP），
                                # 不能是 127.0.0.1——否则跨节点路由不工作
  port: 4000
  api_key: <node-a-api-key>     # 因为 bind_host 不是回环，所以必需
  cors_origins: ["*"]
  extra_system_prompt: ""

self:
  node_id: node-a
  name: node-a
  address: <node-a-host>        # 节点 b 如何访问到节点 a（Tailscale/主机名）
  gateway_port: 4000
  ollama_port: 11434
  metrics_port: 9888
  cluster_key: shared-mesh-secret
  models:
    default: qwen3.5:9b
    reasoning: deepseek-r1:14b
  gpu:
    enabled: true
    util_high: 85
    util_low: 60
    free_vram_low_pct: 6
    free_vram_high_pct: 10

peers:
  - node_id: node-b
    name: node-b
    address: <node-b-host>      # 从节点 a 可达的主机名或 IP
    gateway_port: 4000
    ollama_port: 11434
    metrics_port: 9888
    cluster_key: shared-mesh-secret
    models:
      default: qwen3.5:9b
      simple: qwen3.5:4b

discovery:
  mode: gossip                  # static | gossip | both
  announce_interval_s: 30
  peer_ttl_s: 300
  max_peers: 32
  broadcast_to: []              # 显式"host:port"目标，向外广播
```

节点 B 的 `config.yaml` 与之对称，`self.node_id` 设为 `node-b`，`peers` 里只写 `node-a`。`discovery.mode` 设成 `gossip` 时，每台节点周期性地推送自己的自述、也接受别人的广播，所以网络在没有控制器的情况下也能自己保持饱满。任何超过 `peer_ttl_s` 窗口的对等节点都会被驱逐。

一个通常由 node-b 提供的模型请求，会跨线路发到 node-b：

```bash
curl http://node-a:4000/v1/chat/completions \
  -d '{"model": "auto", "messages": [{"role": "user", "content": "Write a quicksort in Rust."}]}'
```

如果 node-b 宕机或它的 GPU 忙，网关就回退到计划里剩下的部分——包括云，只要 `cloud.enabled: true`。

---

## 端点

### 网关（`aifabric serve`，默认 `:4000`）

| 方法 | 路径 | 说明 |
|--------|------|-------------|
| `POST` | `/v1/chat/completions` | OpenAI 兼容的对话补全（流式与非流式） |
| `POST` | `/v1/completions` | OpenAI 兼容的旧版补全 |
| `GET`  | `/v1/models` | 整张网络可用的模型（需 `api_key`） |
| `GET`  | `/v1/metrics` | 请求/错误计数、准入快照与节点快照（需 `api_key`） |
| `GET`  | `/health` | 网关存活探测（免鉴权） |
| `GET`  | `/status` | 网关、节点、路由健康总览（需 `cluster_key`） |
| `GET`  | `/v1/peers` | 本网关当前认识的对等节点（需 `cluster_key`） |
| `POST` | `/v1/announce` | 收取一个对等节点自述（需 `cluster_key`）；返回 `200 {"ok": true, ...}` |

### 节点代理（`aifabric agent`，默认 `:9888`）

| 方法 | 路径 | 说明 |
|--------|------|-------------|
| `GET`  | `/metrics` | 每节点遥测（GPU 利用率/显存、模型）。除非绑回环且没配 key，否则需 `cluster_key`。 |
| `GET`  | `/health` | 节点代理存活探测（免鉴权，最小化） |

错误以 OpenAI 风格的信封返回，配标准状态码——`401` 表示坏/缺 `api_key` 或 `cluster_key`，`429` 表示命中速率限制，`413` 表示请求体过大，`502` 表示后端失败，`503` 表示准入失败（队列满时 `server_busy`，等待超时时 `queue_timeout`）或计划里没有目标能完成该请求。

---

## 非标准字段

aifabric 保持与 OpenAI 线上兼容，并给请求/响应载荷加了几个可选字段。

**请求——`ChatCompletionRequest`：**

| 字段 | 类型 | 含义 |
|-------|------|---------|
| `task` | `string` | 完全覆盖分类。取值 `simple`、`coding`、`code_debug`、`reasoning`、`agent`、`general` 之一。跳过启发式分类器。 |
| `prefer` | `string` | 显式指定目标节点或模型，比如节点 id、`"primary"`、`"backup"`、像 `"9b"` 这样的模型大小标签，或某个具体模型名。绕过路由启发式。 |

推理后端返回的响应字段也照样可见：

- `reasoning_content`——当所服务的模型吐出推理轨迹时，它会带着被返回的 `message`（以及流的第一个 `delta`）一起出现，客户端可以按需展示或丢弃。

`task` 和 `prefer` 适合由外部路由逻辑决定分派、不依赖内置启发式的场景；不设置它们就使用自动分类器和路由器。

---

## 如何加入一个对等节点

有两种把节点带进网络的方式：

1. **显式 `peers[]` 条目。** 在节点 `config.yaml` 里加一块：

   ```yaml
   peers:
     - node_id: node-c
       address: <node-c-host>
       gateway_port: 4000
       ollama_port: 11434
       metrics_port: 9888
       role: primary            # 可选
       cluster_key: shared-mesh-secret
   ```

   然后在新节点上跑 `aifabric serve` 和 `aifabric agent`。新节点必须用同一个 `cluster_key`，这样它的 announce/peers 调用才能通过鉴权。

2. **自动发现。** 把 `discovery.mode` 设成 `gossip`（或 `both`），让节点每隔 `announce_interval_s` 向 `peers[]` 种子（外加任何 `broadcast_to` 的 `"host:port"` 目标）广播自己，并且每台节点在 `peer_ttl_s` 内跟踪对等节点，超过就当作过期驱逐。`static` 模式只用 `peers[]` 种子列表，不发任何广播流量。

用任意一台节点上的 `aifabric peers` 验证网络是否已饱满。

---

## 配置与安全

- **`api_key`** 在 `gateway` 里、只要 `bind_host` 不是 `127.0.0.1`/`::1` 就**必需**。默认绑定是回环，那里空 key 也可以。
- 对等节点和每个 `peers[]` 条目里的 **`cluster_key`** 用来给 announce/peers 通信做鉴权；key 不一致就会被拒绝。
- **云凭证从不存放在** `config.yaml`。每个云厂商从 `provider.api_key_env` 指定的环境变量里读 key（如 `ANTHROPIC_API_KEY`、`DEEPSEEK_API_KEY`、`KIMI_API_KEY`）。
- 永远不要提交 `config.yaml` 或任何 `.env`。仓库忽略这两者。
- **速率限制默认关闭**，启用时（`routing.rate_per_minute`）是*每个直连客户端主机*一个桶。路由器刻意**不信任** `X-Forwarded-For`——那是一个客户端能伪造的请求头——所以放在反向代理后面时，所有客户端共用一个桶。若需要按用户配额，请在前面加一个按客户端的限流器。
- **有界准入默认关闭**；将 `routing.max_inflight` 设为大于 0 可限制本网关进程内同时派发到后端的请求数。最多 `routing.max_waiters` 个请求按 FIFO 等待 `routing.queue_timeout_s` 秒；队列满返回 `503 server_busy`，等待超时返回 `503 queue_timeout`。流式响应在流结束、客户端断开或取消前一直持有槽位。这是**进程内限制，不是集群配额**：对等目标由网关直接连接，本网关不会在对等节点上预留容量。
- 请求体上限 8 MiB（超过返回 `413`），在任何解析之前强制。

随附模板是 `examples/config.single-node.yaml`（回环、免鉴权——最快的试用方式）和 `examples/config.example.yaml`（完整双节点、占位凭证模板）。每个设置都记录在 [`docs/config-reference.md`](docs/config-reference.zh-CN.md)。

---

## 当前的局限

aifabric 是 `0.2.0`。以下配置字段在 schema 中声明并带默认值，但运行时不会读取，开启无效。完整清单见 [`docs/config-reference.md`](docs/config-reference.zh-CN.md) 的“尚未实现的字段”表格：

- `discovery.probe_fallback`——声明了；对等节点的健康直接从配置里信（`assume_available_when_unknown`），不发送 `/metrics` 探测。
- `routing.classify_with_model`、`routing.prefer_hint`、`routing.timeout_s`——声明了，没读。实际对外超时是 `backends.HTTP_TIMEOUT`。
- `classify.locale`、`classify.keyword_file`——声明了，没读；分类器自带中文+英文关键词表。
- `gateway.max_request_tokens`——声明了，没强制。
- 未知模型的请求返回 `503`（没有后端匹配），而不是 `404` `ModelNotFound`——`errors.py` 里的类型化错误存在，但从未被抛出。

准入上限是生效的，但刻意只作用于本进程：它是进程内保护，不是集群配额，也不在对等节点上预留容量。

---

## 文档

详细指南在 [`docs/`](docs/)：

- [`docs/config-reference.md`](docs/config-reference.zh-CN.md) —— 每个配置字段，含默认值
- [`docs/architecture.md`](docs/architecture.zh-CN.md) —— 设计：对等节点、无中心
- [`docs/peer-discovery.md`](docs/peer-discovery.zh-CN.md) —— 节点如何互相发现与忘记
- [`docs/security.md`](docs/security.zh-CN.md) —— 安全契约与威胁模型
- [`docs/setup-generic.md`](docs/setup-generic.zh-CN.md) —— 跨平台多节点安装
- [`docs/socket-integration.md`](docs/socket-integration.md) —— 真实 socket 的准入/SSE 测试及其边界（英文）

本文档是起点。

## License

MIT——见 [LICENSE](LICENSE)。
