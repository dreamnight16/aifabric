# AIFabric — 架构

> **语言:** [English](architecture.md) · [简体中文](architecture.zh-CN.md) · [繁體中文](architecture.zh-TW.md) · [日本語](architecture.ja.md)

> **去中心化 AI 算力网络**的目标级架构，兼容 OpenAI。每台节点都是对称的对等节点：它在本地跑推理、广播自己的容量、把请求路由到自己或任意对等节点、在对等节点之间故障转移、最后兜底到云，这一切都不依赖任何中央协调器。

本文档描述系统的**预期设计**。凡是已有实现的，命名一律贴近实际接口；凡是尚属目标的行为，就作为设计目标写明，好让实现可以对照衡量。下面所有地址、模型名、拓扑都是说明用的文档区间值——请换成你自己的。

---

## 1. 这个系统是什么

AIFabric 把集群里的每台机器都当成平等的成员。没有"主"节点、没有控制面代理，也没有对等节点的中央数据库。一台节点能扮演的两个角色，其实是同一种角色从两个侧面看：

- **推理主机** —— 本地的 Ollama 引擎，加上每节点的遥测守护进程（`aifabric.agent.create_agent_app`，用 `aifabric agent` 运行），它的 `:9888/metrics` 向探测它的对等节点上报本节点的实时容量。
- **路由器 / 网关** —— 兼容 OpenAI 的入口点（`aifabric serve`），对进入的请求分类并挑选目标。

因为一台节点**两者都跑**，所以它既能自己服务请求，也能转发给任何广播了更合适能力的对等节点。对称性是关键性质：那些拥有 `9B`、`4B` 和推理模型的机器，正是彼此之间做路由决策的同一批机器。没有哪个特权节点会因为它的故障而拖垮整个集群。

### 1.1 端口与端点（固定契约）

| 组件 | 端口 | 用途 |
|-----------|------|---------|
| 网关 | `:4000` | 兼容 OpenAI 的 API：`/v1/chat/completions`、`/v1/completions`、`/v1/models`、`/v1/metrics`，外加 `/health`、`/status`、`/v1/peers`、`/v1/announce` |
| 节点代理 | `:9888` | 每节点遥测：`/metrics`（需集群密钥）、`/health`（开放）——对等节点据此探测存活/GPU |

### 1.2 进程模型

```
            aifabric serve                 aifabric agent
   ┌─────────────────────────────┐       ┌──────────────────────────┐
   │ config → peers → gpu monitor │      │  GPU sampler (gpu.py)    │
   │ classify → routing → backends│      │  → :9888/metrics          │
   │ fallback → app (ASGI)        │       │  → :9888/health          │
   │  │  Ollama (local)  ◄───────┼───────┼─► local Ollama engine    │
   │  └─► peer gateways          │       │                          │
   └─────────────────────────────┘       └──────────────────────────┘
```

`aifabric serve` 和 `aifabric agent` 在同一台主机上是**两个独立的进程**。一个可以不依赖另一个单独运行（纯代理只跑 `serve`；纯贡献者只跑 `agent`），但一个完整的对称对等节点两者都跑。

---

## 2. 拓扑 —— 对称对等节点，没有中心

```
          ┌────────── peer C ──────────┐
          │ serve  :4000               │
          │ agent  :9888               │
          │ models: 4B, 9B             │
          └──────────┬──▲──────────────┘
                     │  │ announce (gossip)
                     ▼  │
   ┌────────── peer A ──────────┐      ┌────────── peer B ──────────┐
   │ serve  :4000               │      │ serve  :4000               │
   │ agent  :9888               │      │ agent  :9888               │
   │ models: 4B, 9B, REASON     │◄────►│ models: 4B, 9B             │
   └──────────────┬─────────────┘      └──────────────┬─────────────┘
                  │  local Ollama                     │  local Ollama
                  ▼   (self-inference)                ▼   (self-inference)
```

每条边上的每样东西都是对称的：每个箭头双向存在，没有任何节点获得特权调度。节点 A 有推理模型，所以它是 `REASONING` 任务的优选目标——但那是 A 自己的代理宣告、被其他对等节点缓存的*能力*，而不是协调器强加的角色。

### 2.1 "对等节点"意味着什么

对等节点是满足以下任一条件的节点：

1. 位于本地**对等节点表**中（由配置里的 `peers[]` 播种、通过 announce gossip 学会，或来自 `self.node_id` 的节点自身）。
2. 最近被见过，即在它最后一次 announce 之后的 `peer_ttl_s` 内。
3. 不在其故障退避隔离窗口内。

最近对请求出过错的节点，会在被重试之前由注册表的退避逻辑隔离起来。

---

## 3. 发现

发现是**分层的、完全本地化**的——没有单一权威。每一层要么播种对等节点表，要么刷新它。对等节点表是一个缓存，永远不会成为被另一台节点拥有的真相来源。

### 3.1 自身

节点永远认识自己。`self.node_id` 定义本地身份；其他节点用来访问它的地址和端口是 `self.address` / `self.gateway_port` / `self.ollama_port`。这保证了一台节点即使从未和任何节点说过话，也永远能路由到自己。

### 3.2 种子

YAML 配置里的 `peers[]` 是引导列表：

```yaml
peers:
  - node_id: a
    address: 198.51.100.1
    gateway_port: 4000
    ollama_port: 11434
    metrics_port: 9888
    role: primary
    cluster_key: "<same-cluster-secret>"
  - node_id: b
    address: 198.51.100.2
    gateway_port: 4000
    ollama_port: 11434
    metrics_port: 9888
```

种子提供了首批接触点。在第一次交换之后，种子的任何信息都不再是权威——种子只是新节点摸索进门的方式。

### 3.3 自述广播（gossip）

每台节点的网关维护循环会周期性地把自己的自述——模型、GPU 利用率/空闲显存、地址——POST 到它所知道的每个对等节点的 `/v1/announce` 端点（种子 `peers[]` 以及任何 `broadcast_to` 目标）。节点代理本身是被推送方，而不是推送方：对等节点探测它的 `:9888/metrics` 来获取容量。**网关**暴露 `/v1/announce`，好让对等节点能直接向它发布。

两个性质让它成为 gossip 而非注册表：

- **自述是多播给本地对等节点集合的**，受 `discovery.broadcast_to` 约束、以 `discovery.max_peers` 为上限。一台节点会把听到的转发出去，所以认识会扩散到整个集群。
- **自述是一次自我报告，而不是推送到某个数据库。** 接收方只更新一条本地缓存。它*不会*成为其他节点状态的转发站。

流程：

```
peer A (gateway) --- POST /v1/announce {id,addr,cap} --> peer B gateway
                                                        │ upsert local cache
peer B gateway --- forwards announce (bounded) -------> peer C
```

### 3.4 存活时间

每条缓存记录都带 `last_seen`。任何比 `peer_ttl_s` 更旧的记录都会从候选集合里剔除（即使它的地址还在配置里，也不再被路由到），从而防止一个死对等节点累积"熟脸度"。`announce_interval_s` 是一台节点多久重新自述一次，`peer_ttl_s` 必须是它的小倍数，好让存活状态保持新鲜。

### 3.5 探测

在把某个对等节点提升为候选之前，节点会**探测**它：

- GET `:9888/health` → 存活。
- GET `:9888/metrics`（带版本的 JSON）→ 容量快照，包括 GPU 利用率与空闲显存百分比，以及该对等节点实际提供的模型列表。

一次失败的探测会在对等节点注册表里把该节点标记为宕机（`PeerRegistry.mark_failed(node_id)`），并在一个退避窗口内屏蔽它。退避能防止一个抖动节点把候选列表搅得翻来覆去。

---

## 4. 路由决策 —— 每台节点上本地完成

`aifabric serve` 接收一个请求，产出一个**有序目标列表**。决策完全在本地：只用这台节点缓存的对等节点表、这台节点的分类器、这台节点的策略。无需往返询问别处的调度器。

### 4.1 流程

```
request (OpenAI-compatible)
   │
   ▼
[1] classify  → TaskType(simple|coding|code_debug|reasoning|agent|general)
   │          (routing.classify_with_model: off by default; on = model pass)
   ▼
[2] local GPU check  → if this GPU is busy (gpu.is_busy), de-rank self
   ▼
[3] order targets → peer-similarity + capacity + model presence
   ▼
[4] cap by max_attempts / max_hops
   ▼
[5] run_stream / run_chat over `targets` (fallback.py)
   │     └─ commit-on-first-chunk
   ▼
response (SSE or JSON) to client
```

### 4.2 排序候选列表

对本地节点而言，目标列表按以下顺序构建：

1. **自身** —— 如果本地 Ollama 提供了匹配任务类型的模型，且本地 GPU 不忙。本地优先，因为成本最低。
2. **对等节点** —— 按一个评分函数排序，它奖励：
   - 满足分类所得 `TaskType` 的模型（`REASONING`/`CODE_DEBUG` 用推理模型），
   - 高的空闲显存 / 低利用率（来自带版本的 `/metrics`），
   - 低的观测延迟 / 最近的心跳。
3. **任何提供所请求模型的节点**，作为较弱的匹配。
4. **云** —— `cloud.enabled`，按 `cloud.order` 给出的顺序注入，或经由 `cloud.delegate`（转发给一个自己做路由的代理）。

`routing.max_attempts` 限制尝试多少个目标；`routing.max_hops` 限制一个请求最多能穿过多少个网关（请求里的一个跳数计数器防止转发循环）。

### 4.3 任务类型的模型映射（示例）

分类器（`TaskType`）和每台节点提供的模型共同驱动映射。下面这些填充容量只是占位符；真实部署会依据每台节点实际有的 Ollama 模型来指派：

| TaskType | 意图 | 目标模型（占位） |
|----------|--------|-----------------------|
| `simple` | 快速的事实性/重命名/错别字 | 小模型 |
| `coding` | 常规代码工作 | 中等模型 |
| `code_debug` | 深度堆栈追踪 / 微妙 bug | 推理（中等） |
| `reasoning` | 数学 / 证明 / 图 / DP | 推理模型 |
| `agent` | 多步工具使用 | 中等模型 |
| `general` | 默认 | 中等模型 |

客户端可以用两个非标准请求字段（`schemas.py`）**覆盖**启发式：`task`（强制一个任务类型）和 `prefer`（强制某个特定目标——例如一个模型名、`"backup"`、`"primary"`、`"4b"`）。"第四层路由器"或测试装置就是靠这个确定性地固定决策。

### 4.4 本地 GPU 感知的去排名

`gpu.is_busy()` 采样本地加速器。它采用**滞回**（分开的高/低阈值），这样忙/闲翻转不会在边界附近来回震荡，而且它只做*降低自身排名*。它从不会因为一次读取失败就把负载推到别处——如果采样失败，节点就假定自己不忙，把请求留在本地，而不是白白外送。

### 4.5 有界准入与背压

准入在鉴权、请求校验和路由之后、`run_chat` / `run_stream` 接触后端之前检查。默认关闭（`routing.max_inflight: 0`）。启用后，网关进程内最多有 `max_inflight` 个请求持有槽位；最多再有 `max_waiters` 个请求按 FIFO 等待槽位，每个请求最多等 `queue_timeout_s` 秒。等待队列满返回 `503 server_busy`；等待超时返回 `503 queue_timeout`。

槽位属于整个响应，而不是某一次后端尝试：流式响应持有槽位直到流结束、客户端断开或请求取消；非流式响应持有到 `run_chat` 返回；旧版 `/v1/completions` 处理函数在其直连 Ollama 调用期间也持有同一租约。释放是幂等的，并且直接把槽位交给最老的等待者，等待者不需要和新到的请求竞争。全部状态都在事件循环上，不用全局锁串行化请求处理。

这个限制是**每个网关进程**的，不是集群配额。网关把对等目标直接派发到该节点的 Ollama 端点，而不是经过对方的网关，所以接收节点自己的 `max_inflight` 不适用于这次调用，本网关也不在对等节点上预留容量。若需要整张网络的统一上限，请在前置代理或部署层做限制。

---

## 5. 吐出第一块即提交的故障转移

流式响应是最难的部分。已经收到 `data: {...}` 的客户端没法倒回，所以一旦有任何一个字节的补全被交了出去，aifabric 就**提交**给那个目标。

### 5.1 非流式（`run_chat`）

有序目标列表按顺序遍历。对等节点上的一个可重试传输故障（`httpx.HTTPError`、`BackendError`、`OSError`）会把那个 `node_key` 标记为失败，并转向下一个候选。翻译层里真正的 bug——一个 `ValueError`、一次 schema 不匹配——**不会**被当成"节点宕机"；它会大声地向外传播（`→ 500`），因为在另一台节点上悄悄重跑一个坏请求会掩盖这个缺陷。如果所有候选都失败，客户端会得到一个 `NoBackendAvailable` 错误。

### 5.2 流式（`run_stream`）

```
for target in targets:
    started = False
    try:
        stream = ollama_stream(target, ...) if target.kind == "ollama" \
            else cloud_stream(target, ...)
        async for chunk in stream:
            started = True
            yield chunk, target     # ← first chunk handed to client
        if not started:
            raise BackendError("stream ended without any chunk")
        return
    except RETRYABLE as e:
        if target.kind == "ollama":
            registry.mark_failed(target.node_key)
        if started:
            raise                  # COMMITTED: cannot fall back now
        # else: no chunk emitted yet → fall through to next candidate
```

契约就是这三条规则：

1. 一个目标**只有在吐出第一块之前**失败才可能被跳过。
2. 一旦 `started` 为真、一块已被交出，失败就是致命的、会原样再抛——绝不做静默的流中途切换。
3. 云目标与 Ollama 走同一条流式路径（`cloud_stream`）：OpenAI 兼容与 Anthropic 的 SSE 逐块转换。云目标只要在首块之前失败（连接、非 2xx、空流），仍然会被跳过。

这就得到**第一字节之前故障转移，第一字节之后保持稳定**。

---

## 6. 遥测流 —— 没有中心

没有 Prometheus/采集器/管理器去抓取。每台节点既生产也消费。

- **生产者：** 每个节点代理暴露 `:9888/metrics`（带版本的 JSON，例如 `/metrics?version=1`）和 `/health`。一台节点是从它网关的维护循环里**自述**自身的（`POST /v1/announce`），而不是从代理那里。
- **消费者：** *路由*节点按需拉取这些端点——在探测时、在把某个对等节点提升为候选之前。它不维护一条通向每个对等节点的长生命周期采集管线。

后果：

- **拉取，而不是推送汇整。** 路由器用到的指标是按需拉取的，所以在决策的那一刻数据只有几秒钟新，也没有中央时序需要扩容。
- **故障隔离。** 如果某台节点的代理死了，只有那台节点的遥测消失；其他每台节点照常路由。不会有哪个 sink 的故障让整张网络停摆。
- **对等节点表是共享状态，靠 gossip 复制，而不是靠协调。** 每台节点拥有自己的副本，并据此重新推导决策。没有 read-from-master。

```
      (no central collector; each arrow is a lazy pull or a self-report)
   A:9888/metrics ◄────────────┐ (pull at probe time)
      ▲                       ├──► B:4000 (router)
      └──► B:9888/metrics ◄────┘
```

---

## 7. 安全姿态

安全是强制性的，没有商量余地。

- **API 密钥**是任何非回环绑定所必需的。默认绑定是 `127.0.0.1`；如果 `gateway.bind_host` 被改成非回环接口，就必须有 `gateway.api_key`，否则网关拒绝启动。客户端在 `/v1/*` 上以 Bearer token 提供它。
- **集群密钥**为对等节点控制面做鉴权。`peer.cluster_key` 和 `peers[].cluster_key` 的每一条都必须一致；`/v1/announce` 和 `/v1/peers` 会校验它。集群密钥不匹配或缺失的节点，gossip 上不被信任。
- **云密钥只来自环境。** `provider.api_key_env` 指明一个环境变量（如 `ANTHROPIC_API_KEY`、`DEEPSEEK_API_KEY`、`KIMI_API_KEY`）。任何云厂商密钥都不能出现在 YAML 配置里。这个包拒绝从磁盘读取云凭证。
- **绝不提交密钥。** 所有配置都以随附的配置模板发布（`config.example.yaml`、`config.single-node.yaml`）；真正的密钥存放在环境里。

---

## 8. 完整示例 —— 一个跨对等节点规划的 `REASONING` 任务

集群里有三台对等节点。地址都是文档区间的示意。

| 节点 | 提供的模型 | GPU 状态 | 备注 |
|------|--------|-----------|-------|
| A | 小、中等，+ 推理模型 | 空闲 | 推理节点 |
| B | 小、中等 | **忙**（高利用率） | 不太想接负载 |
| C | 小、中等 | 空闲 | 备用节点 |

配置示意（符合上述 schema）：

```yaml
gateway:
  bind_host: 198.51.100.1     # must be the address peers dial (A's own), not 127.0.0.1
  port: 4000
  api_key: "<node-a-api-key>"  # required because bind_host is not loopback; falls back to AIFABRIC_API_KEY env
  cors_origins: ["*"]         # default is wildcard; restrict to your clients' origins
self:
  node_id: ""                 # blank -> UUID auto-generated + persisted to .aifabric-state.json
  name: node-a
  address: 198.51.100.1       # host other nodes reach THIS node on
  gateway_port: 4000
  ollama_port: 11434
  metrics_port: 9888
  cluster_key: "<CLUSTER_SHARED_SECRET>"
  models:
    default: qwen3.5:9b
    simple:  qwen3.5:4b
    reasoning: deepseek-r1:14b
peers:
  - { node_id: <a>, name: node-b, address: 198.51.100.2, gateway_port: 4000, ollama_port: 11434, metrics_port: 9888 }
  - { node_id: <b>, name: node-c, address: 198.51.100.3, gateway_port: 4000, ollama_port: 11434, metrics_port: 9888 }
discovery:
  mode: gossip
  announce_interval_s: 30
  peer_ttl_s: 300
  max_peers: 32
  broadcast_to: []
routing:
  classify_with_model: false
  max_attempts: 3
  max_hops: 2
  timeout_s: 30
classify:
  locale: "zh"
  keyword_file: ""
```

### 第 1 步 —— 分类

客户端调用节点 A 的网关：

```
POST /v1/chat/completions
{ "model": "auto",
  "messages": [{"role":"user","content":"证明这个动态规划的正确性, 并给出复杂度分析"}],
  "stream": true }
```

因为 `classify_with_model` 关闭，且提示词里含有动态规划/证明/复杂度的关键词，本地分类器返回 `REASONING`。（客户端也可以改用 `"task": "reasoning"` 来强制指定。）

### 第 2 步 —— 构建有序候选列表（全部在节点 A 上）

- **自身（A）：** 有推理模型；本地 GPU *空闲* → 不被降排名。排第一。
- **对等节点 B：** 只有小/中等模型；而且它的指标显示**高利用率** → 被容量项扣分；也没有推理模型。
- **对等节点 C：** 只有小/中等模型；GPU 空闲但没有推理模型 → 仅软匹配。

节点 A 上的有序列表：`[A(reasoning), C(mid), B(mid), cloud(...)]` —— 以 `max_attempts = 3` 为上限，所以只有三个对等节点全失败时才会尝试云。

### 第 3 步 —— 带"第一块提交"的分发

`run_stream` 从目标 A（自身）开始。Ollama 打开流，随着第一块 `data:` 发出，`started` 变为**真**——节点 A 现在被提交了。补全流式地回到客户端。出于安全考虑，响应**不带任何拓扑标记**——那些会暴露是哪台物理节点服务了该请求的 `node`/`backend`/`system_fingerprint` 字段被刻意省略（见 security.zh-CN.md）。

### 第 4 步 —— 故障转移分支（会发生什么不同）

假设换一种情况：A 自己的推理模型加载失败，*并且*在吐出任何一块之前就返回了 `httpx.HTTPError`。那么：

1. `registry.mark_failed("a")` 把 A 记为宕机，并在固定的退避窗口内隔离它。
2. 因为 `started` 仍为假，循环**落到**下一个候选 C。
3. 探测 C 的 `:9888/health`；它是健康的；记下它的 `:9888/metrics` 快照（空闲、没有推理模型）；在 C 上打开流。C 成为被提交的目标，客户端从 C 得到一个有效流。

如果 C 也失败，循环会尝试 B，最后是云。如果 B 的本地 GPU 忙，那是 B *自己的决定*——当请求落到 B 上时，B 按自己的策略重新路由，遵守 `max_hops = 2`，这样被转发的请求不会形成循环。

### 结果

```
client ──(1) classify REASONING──► A
                                   │ (2) order targets: [A, C, B, cloud]
                                   │ (3) try A ──first chunk──► COMMIT
                                   │      (A serves it locally)
                                   ▼
                              chunks stream to client
```

---

## 9. 这与"中心-辐条"路由器有何不同

| 能力 | 中心-辐条路由器 | aifabric（去中心化） |
|------------|----------------------|-------------------------|
| **控制面** | 中央协调器指挥辐条 | 没有协调器；每台节点自己做决定 |
| **对等节点注册表** | 中央 DB / 管理器是唯一的真相来源 | gossip + TTL + 种子；每台节点拥有一份缓存 |
| **遥测** | 辐条推送到集中采集器；中心一死就暴露 | 每台节点代理暴露指标；路由器按需**拉取**。没有中心会失败 |
| **路由决策** | 中央调度器分配工作 | 每台节点本地分类并排序自己的目标列表 |
| **中心故障** | 集群降级：所有路由停止 | 只有那台节点停；其他所有对等节点照常路由，它的负载被重新吸收 |
| **入口点** | 一切都流经中心 | 任一对等节点都是合法入口点；所有对等节点对称 |
| **扩展构建** | 先扩容中心，再加辐条 | 加对等节点；网络靠 gossip 生长，没有中央容量需要扩容 |
| **对等节点信息的状态** | 权威，但集中且单一来源 | 靠 gossip 最终一致，但有弹性且本地化 |

中心-辐条路由器优化的是"单块玻璃"式的集中控制，代价是单点故障和一个中央热点。aifabric 优化的是**自主与生存能力**：任何节点都能当入口点，任何节点都能扛起请求，集群的知识靠 gossip 复制而非法协调。

---

## 10. 模块结构

Python 包（`aifabric/`）把上述职责组织起来：

| 模块 | 职责 |
|--------|----------------|
| `config` | 加载并校验 YAML（`gateway`、`self`、`peers[]`、`discovery`、`cloud`、`routing`、`classify`）；执行回环/api_key/cluster_key 的安全规则 |
| `peers` | 对等节点注册表：自身 + 种子 + gossip 更新 + TTL 驱逐，以及存活（`is_available`）与 `mark_failed` 退避状态 |
| `routing` | 构建有序目标列表（分类 → 容量排序 → 上限） |
| `backends` | `Target` 模型与传输：`ollama_stream` / `ollama_typed` / `cloud_stream` / `cloud_chat` |
| `classify` | 提示词 → `TaskType` 启发式（可选的模型通道） |
| `errors` | `BackendError`、`NoBackendAvailable`，以及可重试与 bug 的区分 |
| `schemas` | 兼容 OpenAI 的请求模型 + `task` / `prefer` 覆盖 |
| `fallback` | 目标列表执行器：`run_chat` 回退 + `run_stream` 第一块提交 |
| `gpu` | 带滞回的本地 GPU 忙采样；只降低自身排名 |
| `app` | ASGI 网关：`/v1/*`、`/health`、`/status`、`/v1/peers`、`/v1/announce` |
| `cli` | `aifabric serve` / `agent` / `peers` / `models` |

每节点的遥测守护进程位于 `aifabric/agent.py`（`create_agent_app`），暴露 `:9888` 接口（`/metrics`、`/health`）。`:4000` 上的路由器应用暴露 OpenAI API 以及对等节点交换接口（`/v1/announce`、`/v1/peers`），而它的维护循环正是推送本节点自述的地方。

---

## 11. 设计不变量

要让架构保持正确，这些性质必须成立：

1. **对称。** 没有哪台节点拥有其他节点欠缺的角色。谁都能服务或路由。
2. **本地决策。** 路由永远不需要向远程权威同步发问；目标列表能从本地对等节点表计算出。
3. **无中央状态。** 对等节点表靠 gossip + TTL 复制，从不协调。一台节点只凭自己的配置就自给自足。
4. **一旦开始就提交。** 流式响应一旦送出第一块，就绝不重新定向。
5. **安全先于便利。** 非回环绑定需要 API 密钥；集群密钥为对等节点接口做鉴权；云凭证只来自环境。
6. **瞬时传输故障与真实失败要区分。** 可重试的传输错误落到下一个目标；翻译/逻辑 bug 大声浮现，而不是被静默掩盖成"节点宕机"。
7. **带安全的本地偏向。** 节点把负载留在本地，除非它自己的 GPU 真的忙，而且绝不在采样失败时外送。
8. **有界增长。** gossip 有上限（`max_peers`、`broadcast_to`），跳数有上限（`max_hops`），尝试有上限（`max_attempts`），过期的对等节点会被 `peer_ttl_s` 驱逐。
