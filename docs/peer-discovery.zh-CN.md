# 对等节点发现

> **语言:** [English](peer-discovery.md) · [简体中文](peer-discovery.zh-CN.md) · [繁體中文](peer-discovery.zh-TW.md) · [日本語](peer-discovery.ja.md)

本文档介绍 aifabric 如何发现、跟踪并让对等节点过期——涉及 `PeerRegistry`、`/v1/announce` 与 `/v1/peers` 这两个线上协议，以及扩大一个集群和引导一个封闭网络的操作配方。

aifabric 是一张去中心化的网络：没有协调器。每台节点都是对等节点，本地跑一个 Ollama 后端，通过节点代理广播自己的 GPU 状态，并把请求路由给自己或任意已知对等节点。发现（discovery）就是那层 gossip 黏合剂，让整张网络在没有单点故障的情况下保持一致。

> **实现状态。** 现在*已上线*的 `PeerRegistry`（peers.py）正是本文档 §6–§7 描述的那个更简单的模型：把一个 announce 主体合并进 dict、通过 `peer_ttl_s` 做 TTL 过期、以及一个汇报布尔 `available` 的 `/v1/peers` 快照。§1–§5 勾勒的是一个**理想中**更丰富的协议——`schema_version`、带最终写入者胜出保护的单调 `generation` 计数器、以及一套 `alive`/`stale`/`cooldown` 健康分类——它**还没实现**。请把 §1–§5 当作设计意图，而不是对今天就能调用的代码的描述。两者冲突时，以代码为准。

---

## 1. 对等节点注册表（PeerRegistry）

`PeerRegistry` 运行在网关进程里，是当前哪些对等节点有资格接流量的唯一事实来源。它是一个 `dict[node_id -> PeerRecord]`，带一把粗粒度锁，因为网关的 announce 循环和请求路由热路径会并发地碰它。

### 1.1 PeerRecord（对等节点记录）

`PeerRecord` 是一台节点权威的快照——由它自己的 announce 守护进程最近上报的样子。它是不可变的值对象：每次更新都会创建一个新记录，而不是改旧的那个（参见不可变性约定）。

```python
@dataclass(frozen=True)
class PeerRecord:
    # Schematic of the shipped `PeerState` (see peers.py); field names match the
    # real registry rather than an older internal model.
    node_id: str                 # stable, unique, non-reassignable identity
    address: str                 # externally routable host other nodes reach us on
    ollama_port: int             # port the peer's local Ollama inference listens on
    gateway_port: int            # the peer's gateway/API port
    metrics_port: int            # the peer's node-agent metrics port
    role: str                    # free-form soft hint, not authoritative
    cluster_key: str             # opaque token, never logged or echoed
    last_seen: float             # local recv epoch (gossip/announce arrival time)
    probed: bool                 # health known (via /metrics) vs assumed-from-config
    gpu_util: float | None       # last known GPU utilization, if probed
    vram_used_pct: float | None  # last known VRAM usage, if probed
    models: tuple[str, ...]      # model names this node can serve
    ttl: float                   # expires when now - last_seen > ttl
    down: bool                   # quarantined after a recent failure
    down_until: float            # releases from quarantine at this epoch
    failures: int                # consecutive probe/route failures
```

### 1.2 注册表操作

| 操作 | 行为 |
|-----------|----------|
| `upsert(record)` | 插入或替换某节点的记录，受 generation 保护（§3.4）约束。会刷新 `last_seen`。 |
| `get(node_id)` | 返回当前记录，若不存在则返回 `None`。 |
| `all()` | 返回所有尚未过期的记录的快照列表。 |
| `alive(now)` | 把 `all()` 过滤到满足 `now - last_seen <= ttl` **且** `now >= cooldown_until` 的记录。 |
| `alive_excluding(node_id)` | `alive()` 再去掉某个特定节点。用于故障转移的扇出。 |
| `mark_failed(node_id, now)` | 递增 `failures`，设置 `down` 并让 `down_until = now + backoff`，路由就会跳过它。 |
| `prune_expired(ttl, now)` | 丢弃比 `ttl` 更旧的记录（从不丢自己）。 |
| `merge_announce(payload, now)` | 按一个 announce 主体插入或刷新对等节点；会刷新 `last_seen`。 |

`alive(now)` 是路由唯一会参考的视图。过期或处于隔离状态的对等节点对路由是不可见的，即使它们可能仍列在 `/v1/peers` 里（两者的区别见 §3.6）。

### 1.3 过期模型

一旦 `now - last_seen > peer_ttl_s`，某台节点就被视为**过期**。注册表不会在那个瞬间同步抹掉它——它保留记录，好让 `/v1/peers` 仍能把那台节点显示为降级/过期，然后在宽限期之后用 `prune()` 移除它。两个独立的时钟足以触发过期：

1. 节点自己的 announce 间隔比 TTL 还长。
2. 网关丢失了 NodeAgent（崩溃、网络分区）。

这两者都能自愈：下一次可接受的 announce 会自动把节点重新插回来。

### 1.4 冷却 / 退避

当观察到某节点处理请求失败时，`PeerRegistry.mark_failed` 会把它隔离：设置 `down` 并让 `down_until = now + backoff`（一个固定约 30 秒的退避，不是配置项）。隔离期间记录仍在，但被排除在 `is_available` 之外，这样整张网络不会立刻围攻一台刚失败的节点。这个窗口是**时间性的**：一旦 `down_until` 过去，节点就无需人为干预再次成为重试候选——不需要单独调用 recover。

### 1.5 存活

存活状态由 **announce 刷新**维持，而不是靠专门的心跳探测：每台节点每隔 `discovery.announce_interval_s` 推送一次自己的自述，而 `prune_expired` 会丢弃任何在 `discovery.peer_ttl_s` 内没有刷新的东西。如果某对等节点只通过地址认识（健康状态未知），且 `discovery.probe_fallback` 开启，路由器会探测一次该对等节点的 `:9888/metrics` 来了解它的 GPU 并确认它还活着。一次缺失的 announce 加上过期的 TTL，就是“节点下线”的信号；下一次可接受的 announce 会自动把它重新插回来。

---

## 2. 线上协议：`/v1/announce`

每台节点的路由器维护循环（在 `aifabric serve` 里）通过 `POST /v1/announce` 把自己的自述推送到每个种子对等节点（以及任何 `discovery.broadcast_to` 目标）。任何节点也会暴露同一个 `/v1/announce` 端点来**接收**某个对等节点的自述——所以你一介绍它，一台全新节点就认识了你；它一 announce，你也认识了它。

### 2.1 请求

`POST {:9888}/v1/announce`（节点代理目标）——用 `cluster_key` 鉴权。

`POST {:4000}/v1/announce`（网关目标）——载荷语义相同，用于本地引导，也用于对等节点直接推给网关。

请求头：

```
X-Cluster-Key: <cluster_key>
Content-Type: application/json
```

> **代码现实。** 在已上线的代码里，只有**网关**（`:4000`）提供 `/v1/announce` 和 `/v1/peers`；节点代理（`:9888`）只提供 `/metrics` 和 `/health`。鉴权用的是 `X-Cluster-Key` 请求头（而不是 `Authorization: Bearer`），一次成功的 announce 返回 `200 {"ok": true, ...}`，绝不会是 `202`。下面那个更丰富的 `generation`/`schema_version` 信封是设计意图，还没实现——代码里的 `merge_announce` 接受一个扁平的 JSON 主体。

主体（即 **AnnouncePayload**，`schema_version = 1`）：

```json
{
  "schema_version": 1,
  "self": {
    "node_id": "node-b",
    "address": "peers.example.net",
    "gateway_port": 4000,
    "ollama_port": 11434,
    "metrics_port": 9888,
    "role": "peer",
    "cluster_key": "replicated-secret"
  },
  "generation": 7,
  "gpu": {
    "kind": "cuda",
    "memory_gb": 24.0,
    "flops_tflops": 140.0,
    "healthy": true
  },
  "models": ["llama3.1:8b", "qwen2.5:14b"],
  "announced_at": 1760000000.123
}
```

| 字段 | 类型 | 含义 |
|-------|------|---------|
| `schema_version` | int | 协议版本。接收方必须拒绝其不支持的版本的载荷。当前版本是 `1`。 |
| `self.node_id` | str | 稳定的节点身份（通常是节点主机名或公钥指纹）。 |
| `self.address` | str | 其他节点应当用来访问这台节点的主机。 |
| `self.ollama_port` | int | 这台节点上的 Ollama 推理端口。 |
| `self.gateway_port` | int | 这台节点上的 API/网关端口。 |
| `self.metrics_port` | int | 这台节点上的节点代理指标/健康端口。 |
| `self.role` | str | `"peer"`、`"gateway"` 或 `"seed"`。 |
| `self.cluster_key` | str | 集群/共享密钥 token。 |
| `generation` | int | 每节点的单调计数器，用来拒绝过期的帧（见 §3.4）。 |
| `gpu` | object | GPU 能力快照（见 architecture.zh-CN.md §4.4）。仅 CPU 的节点可省略。 |
| `models` | array | 这台节点服务的模型名。 |
| `announced_at` | float | 发送方生成此载荷的 Unix 时间戳。 |

### 2.2 响应

成功时，理想中的接收方返回 `202 Accepted`（而非 `200`），用来表示*已接受处理、将异步对账*。**已上线**的网关返回更简单的 `200 {"ok": true, "node_id": "...", "self_id": "..."}`——node_id 被同步拼接进去，今天不会回显 `generation` 字段。

```
HTTP/1.1 202 Accepted        (aspirational)
Content-Type: application/json

{ "ok": true, "node_id": "node-b", "generation": 7, "received": 1760000001.000 }
```

若验证或鉴权失败：

| 状态 | 含义 |
|--------|---------|
| `401 Unauthorized` | 缺失/无效的 `X-Cluster-Key`——`cluster_key` 不匹配，或一个非回环网关没有配置 `api_key`。 |
| `400 Bad Request` | `schema_version` 不受支持，或必填字段缺失/格式错误。 |
| `409 Conflict` | `node_id` 与一个已声明不同身份的集群成员冲突。 |

### 2.3 无载荷注册

同一个端点，用一个空 JSON 对象 `{}` 调用时，就是一次**探测**：接收方回以它当前对 `self` 的看法，这样一台新节点就能通过问一台已有节点“你是谁”来得知集群的种子。这就是一台全新对等节点在没有硬编码种子（见 §5）的情况下完成引导的方式。

---

## 3. 线上协议：`/v1/peers`

`GET /v1/peers` 端点返回注册表快照。它是只读的，一台新节点、或一台丢失了状态的过期节点，就是靠它来刷新自己对集群的看法。

### 3.1 响应

`GET /v1/peers`——对任意非回环绑定，用 `cluster_key` 鉴权。

```json
{
  "schema_version": 1,
  "generation": 12,
  "as_of": 1760000001.000,
  "self": {
    "node_id": "node-a",
    "address": "peers.example.net",
    "gateway_port": 4000
  },
  "peers": [
    {
      "node_id": "node-b",
      "address": "peers.example.net",
      "gateway_port": 4000,
      "ollama_port": 11434,
      "metrics_port": 9888,
      "role": "peer",
      "schema_version": 1,
      "generation": 7,
      "gpu": { "kind": "cuda", "memory_gb": 24.0, "healthy": true },
      "models": ["llama3.1:8b"],
      "last_seen": 1760000000.900,
      "status": "alive",
      "ttl_remaining_s": 59.9,
      "cooldown_remaining_s": 0.0
    }
  ]
}
```

| 字段 | 类型 | 含义 |
|-------|------|---------|
| `schema_version` | int | 信封的协议版本。 |
| `generation` | int | 单调的集群计数器——任何成员变更都会递增，这样客户端能廉价地判断“自上次轮询以来有没有变化？”。 |
| `as_of` | float | 服务端快照时间。 |
| `self` | object | 提供服务节点自身的身份，好让对等节点对账它自己广播的地址/角色。 |
| `peers` | array | 注册表持有的所有记录。 |
| `peers[].status` | string | `"alive"`、`"stale"` 或 `"cooldown"`。 |
| `peers[].ttl_remaining_s` | float | `ttl - (now - last_seen)`——在没有任何刷新的情况下还有多久过期。 |
| `peers[].cooldown_remaining_s` | float | `max(0, cooldown_until - now)`——这台节点还有多久离开隔离。 |

### 3.2 `status` 的语义

- `alive`——在 TTL 内且未处于冷却。有资格参与路由。
- `stale`——超出 TTL 但仍处在 prune 宽限窗口内。没有资格参与路由，仍会列出来，好让运维看到它可能要回来。
- `cooldown`——在 TTL 内，但被 `node_down_cooldown` 隔离。没有资格参与路由。

路由只用 `alive` 状态的对等节点。`stale` 和 `cooldown` 是给运维看的可见性，不是路由资格。

### 3.3 网关和节点代理各自暴露什么

| 端点 | 端口 | 用途 |
|----------|------|---------|
| `GET /v1/peers` | 网关 `:4000` | 面向客户端/运维的集群级注册表快照（`X-Cluster-Key`）。 |
| `POST /v1/announce` | 网关 `:4000` | 收取一个对等节点自述（`X-Cluster-Key`）；返回 `200`。 |
| `GET /health` | 节点代理 `:9888` | 存活探测；对等节点用它确认一台节点在线。 |
| `GET /metrics` | 节点代理 `:9888` | 每节点遥测 JSON（GPU 利用率/显存、模型）；用 `X-Cluster-Key` 门控。 |

节点代理是**探测目标**：对等节点抓它的 `/metrics`（和 `/health`）来获取容量/存活。网关既是对客户端的那一部分（提供 OpenAI 兼容 API），也是面对线上协议的那一部分（上面描述的、挂在 `:9888` 上的 `/v1/announce` 和 `/v1/peers` **现在并不存在于**节点代理上——它们由网关在 `:4000` 提供）。一台节点同时跑两者，所以一台节点的 `gateway_port` 与 `metrics_port` 是相互独立的。

### 3.4 Generation（`gen`）与过期 announce 拒绝

每当某台节点的物理或广播状态变化时（拉了新模型、GPU 状态变了、地址变了、角色变了），它都会递增自己的 `generation` 计数器。监听方为每个 `node_id` 保留最后一次接受的 generation，并应用**带 generation 保护的最终写入者胜出**：

```
Accept an announce IFF:
  (a) node_id is new, OR
  (b) announce.generation >= peer.generation, OR
  (c) announce.generation < peer.generation
      AND (now - peer.last_seen) > peer.ttl        # stale record, replace it
```

这可以防止一个延迟或乱序到达的帧覆盖掉更新的帧。因为帧可能经由网络乱序到达、且对等节点是异步广播的，所以决定哪份自述才权威的是 generation 编号——而不是到达时间。任何携带 `generation < stored` 的帧都会以一个 `ignored` 标志被丢弃（仍然是 `202`，这样发送方知道它已被接收，不会陷入恐慌式重试循环）。当帧是重复的时候，可以用一个短路的 `204 No Content` 代替 `202`，以节省带宽。

### 3.5 TTL 与两个时钟

`peer_ttl_s`（配置 `discovery.peer_ttl_s`）控制一条记录在没有刷新时被信任多久。记录里有两个时间戳：

- `last_seen`——*本地*接收时间。TTL 就是按它计算的，所以监听端一侧的网络抖动会立刻反映出来。
- `announced_at`——*发送方*的发送时间，留着做诊断和时钟偏差启发式。它从不用于过期。

每次有效的 announce 都会刷新 `last_seen = now`。心跳成功也会在不做完整 announce 的情况下刷新 `last_seen`。

> **经验法则：** 让 `announce_interval_s` 稳稳地低于 `peer_ttl_s`（例如每 30 秒 announce 一次、TTL 300 秒——这是已上线的默认值）。如果 `announce_interval_s` 超过了 `peer_ttl_s`，这台节点会在注册表里进进出出、来回摇摆。

### 3.6 注册表 vs `/v1/peers` 列表

这两者刻意不同，方便运维做诊断：

- **注册表**（`alive()`）是那个小的、有路由资格的子集。
- **`/v1/peers`** 是更大的、供诊断的超集：它包含 `stale` 和 `cooldown` 记录，再加上 `ttl_remaining_s` 和 `cooldown_remaining_s`，好让人（或一个 UI）看出*为什么*某台节点没有被路由到。

---

## 4. 加入第三台对等节点

扩容是增量式、去中心化的。假设一个集群已有两台节点 `node-a` 和 `node-b`，两者已经在互相 announce。加入 `node-c` 不需要改动 `node-a` 或 `node-b`，只要它们现有的 `discovery.max_peers` 和 `discovery.announce_interval_s` 够用——新节点加入后会被 gossip 自动拾取。

### 4.1 配置 `node-c`

```yaml
# examples/config.example.yaml  (adapted for node-c)

gateway:
  bind_host: 127.0.0.1        # MUST be 127.0.0.1 (or a loopback alias) unless api_key is set
  port: 4000
  api_key: ""                 # REQUIRED if bind_host is not loopback; see Security below
  cors_origins: ["*"]
  extra_system_prompt: ""

self:
  node_id: "node-c"
  address: "peers.example.net"         # externally routable address
  gateway_port: 4000                   # this node's own router/OpenAI port
  ollama_port: 11434                   # this node's own Ollama port
  cluster_key: "replicated-secret"     # must match every other node

peers:
  - node_id: "node-a"
    address: "peers.example.net"
    gateway_port: 4000
    ollama_port: 11434
    metrics_port: 9888
    role: "peer"
    cluster_key: "replicated-secret"
  - node_id: "node-b"
    address: "peers.example.net"
    gateway_port: 4000
    ollama_port: 11434
    metrics_port: 9888
    role: "peer"
    cluster_key: "replicated-secret"

discovery:
  mode: "gossip"              # this node actively gossips outward
  announce_interval_s: 30
  peer_ttl_s: 300
  max_peers: 32
  broadcast_to: []          # extra announce targets as "host:port"; empty = none
```

### 4.2 启动它

```bash
# 1. Ensure Ollama serves the models it intends to offer.
ollama pull llama3.1:8b

# 2. Start the node-agent (per-node telemetry daemon)
aifabric agent --config ./config.example.yaml

# 3. Start the gateway/router
aifabric serve --config ./config.example.yaml
```

在第一个 `announce_interval_s` 周期（≤30 秒）内，`node-c` 把自己的自述推给 `node-a` 和 `node-b`。两者都 upsert 它。在 node-c 第一次 `GET /v1/peers` 拉取时，它也收到 `node-a` 的 `self` 和完整的集群视图。在一个周期以内，三台节点就达成一个没有协调器的三节点网络。

### 4.3 验证

```bash
# From node-c — should list node-a and node-b as "alive"
aifabric peers

# From node-a — should now list node-c
curl -H "Authorization: Bearer replicated-secret" \
     http://127.0.0.1:4000/v1/peers
```

### 4.4 为什么只有 node-c 的配置变了

因为 announce/peers 是点对点的，所以这张网络靠 gossip 自愈。对现有节点唯一的硬性约束，是 `discovery.max_peers` 要足够大，装得下新成员。节点是对称的：没有一份需要集中编辑的名册文件。

### 4.5 `peers[]` 里的静态别名

`peers[]` 里那些可选的静态条目构成一个**静态别名注册表**，是完整 announce 的一种替代方案，适合那些可信、长命、地址稳定的节点。一台节点可以把另一台节点列在这里，这样即使在第一条 announce 到达之前——或者 announce 流量短暂丢失时——整张网络仍然知道要去探测那个地址。`role` 是可选的，默认值是 `"peer"`。你通常只想在这里放少量*种子*节点（见 §5），而不是每台节点都放。

```yaml
peers:
  - node_id: "node-seed"
    address: "seed.example.net"
    gateway_port: 4000
    ollama_port: 11434
    metrics_port: 9888
    role: "seed"
```

`peers[]` 里的静态条目可以和 announce 记录对账：一旦 announce 派生的记录到达，`upsert` 会优先采用它，但如果 announce 停止了，仍会保留静态条目作为探测的兜底目标。

---

## 5. 引导一个封闭网络

**封闭网络**是不向公网广播成员关系、也没有知名服务的集群。要引导一个这样的网络，你需要一个**种子**——一小撮从一开始就互相认识、其他任何人都能被一次性指向的节点。

### 5.1 指定种子

挑 1 到 3 台节点作为 `seed` 节点。它们必须满足两个性质：

1. 它们有个**稳定、可路由的地址**，不会改变。
2. 它们是**最先**运行自己 announce 守护进程的，并且互相 announce。

只有 `role: "seed"` 的节点（或者默认的本地节点，它在自己的回环上隐式带有 `role: "seed"`），才能被一台互不相关的节点当作引导目标。

### 5.2 种子集合先 announce

每个种子把自己的 `self.node_id` 设为它的 `node_id`，并让自己的 `peers[]` 列表包含其他种子。启动时，种子互相 announce，形成初始的骨架：

```yaml
# seed-a config
self:
  node_id: "node-seed-a"
  address: "seed-a.example.net"
  gateway_port: 4000
  ollama_port: 11434
  cluster_key: "replicated-secret"

peers:
  - node_id: "node-seed-b"
    address: "seed-b.example.net"
    gateway_port: 4000
    ollama_port: 11434
    metrics_port: 9888
    role: "seed"
    cluster_key: "replicated-secret"
```

```yaml
# seed-b config
self:
  node_id: "node-seed-b"
  address: "seed-b.example.net"
  gateway_port: 4000
  ollama_port: 11434
  cluster_key: "replicated-secret"

peers:
  - node_id: "node-seed-a"
    address: "seed-a.example.net"
    gateway_port: 4000
    ollama_port: 11434
    metrics_port: 9888
    role: "seed"
    cluster_key: "replicated-secret"
```

### 5.3 把新节点指向种子

一台加入的节点只需要*一个*种子地址。它的 `peers[]` 可以很精简：

```yaml
self:
  node_id: "node-x"
  address: "node-x.example.net"
  gateway_port: 4000
  ollama_port: 11434
  cluster_key: "replicated-secret"

peers:
  - node_id: "node-seed-a"        # single seed entrypoint
    address: "seed-a.example.net"
    gateway_port: 4000
    ollama_port: 11434
    metrics_port: 9888
    role: "seed"
    cluster_key: "replicated-secret"

discovery:
  mode: "gossip"
  announce_interval_s: 30
  peer_ttl_s: 300
```

`node-x` **不需要**完整的种子集合。它通过 `GET /v1/peers`（或无载荷的 `/v1/announce` 探测）从种子那里拉取集群视图，种子把 `self` 身份加上所有发现的对等节点一并交回。从那以后，`node-x` 直接向它看到的每个对等节点 announce，而不只对种子，所以种子只是一个交汇点，不是永久的枢纽。

### 5.4 带种子地址的引导序列

1. 种子（一个或多个）启动并互相 announce → 骨架形成。
2. `node-x` 以 `peers[]` 列出一个种子启动。
3. `node-x` 向种子 `POST` 一条 announce（→ `202`）。
4. `node-x` 从种子 `GET /v1/peers` → 得知整个集群 + `self`。
5. `node-x` 对账：把所有 `alive` 状态的对等节点插入自己的注册表。
6. 以后每个周期，所有节点都向所有新认识的对等节点 announce。
7. 每台节点都在 `2 × announce_interval_s` 内收敛成一张完整网络。

因为 `node-x` 只把种子当作入口，所以这张网络仍是去中心化的：一旦第 5 步完成，`node-x` 经过种子路由的程度不会超过经过任何其他对等节点。

### 5.5 封闭网络的前提条件

- **共享的 `cluster_key`。** 每台节点都必须带上同一个 `cluster_key`。这是 announce/peers 唯一的一道门。它是*网络身份*，不是用户凭据。用一个长随机密钥，并且永远不要记录它。
- **可达的地址。** 在一张扇出网络里，节点需要能互相访问彼此广播的端口。如果网络跨越一个 NAT 或私有 RFC-1918 地址段，那么 `address` 必须是*别人*能访问到的地址，而不一定是这台节点自己的接口地址。
- **种子的 DNS 或静态 IP。** 种子必须能解析。它们是整张网络中唯一无法动态发现的一块。
- **`discovery.max_peers` 的余量。** 确保每台节点的 `max_peers` ≥ 预期的集群规模，并且 `broadcast_to`（每次 announce 的扇出）≤ 一个合理的上限，以免在大集群上引发惊群效应。

> 一个从不向互联网暴露自己的封闭网络，应该把只经由私有隧道访问的端点的 `gateway.bind_host` 保持为 `127.0.0.1`。如果任何 `bind_host` 设为非回环地址，就需要一个 `api_key`——见下面的安全部分。

---

## 6. 安全说明

- **任何非回环绑定都必需 `api_key`。** 如果 `gateway.bind_host` 不是 `127.0.0.1`（或另一个回环别名），网关在没有非空 `api_key` 的情况下会拒绝启动。此后，发往 OpenAI 兼容 API 的客户端请求必须携带 `Authorization: Bearer <api_key>`。
- **`cluster_key` 给 announce/peers 做鉴权。** `/v1/announce` 和 `/v1/peers`（在网关上）都需要在 `X-Cluster-Key` 请求头里带上匹配的 `cluster_key`。错误或缺失的 key 会得到 `401`。
- **永远不要提交密钥。** 只随附带占位值的 `config.example.yaml`。实际 `api_key`/`cluster_key` 值来自环境变量，或一份被 git 忽略的带外配置。
- **云密钥只来自环境变量。** 厂商凭据（如 `ANTHROPIC_API_KEY`、`DEEPSEEK_API_KEY`、`KIMI_API_KEY`）从环境读取，绝不来自配置文件。厂商模型见 [`config-reference.zh-CN.md`](config-reference.zh-CN.md#cloud)。
- **默认是回环。** 网关和节点代理的绑定默认都是 `127.0.0.1`。暴露到共享网络是一个显式、可被误配置的选择，不是开箱即用的状态。

---

## 7. 参考：影响发现的配置项

| 配置路径 | 默认值 | 含义 |
|-------------|---------|---------|
| `self.node_id` | — | 这台节点稳定的 `node_id`。 |
| `self.address` | — | 别人访问这台节点用的地址。 |
| `self.ollama_port` | `11434` | 这台节点的 Ollama 端口。 |
| `self.cluster_key` | — | 共享密钥网络 token。 |
| `discovery.mode` | `"gossip"` | `"gossip"`（向种子/broadcast 自述）、`"both"`（gossip + 静态）或 `"static"`（只按种子列表）。 |
| `discovery.announce_interval_s` | `30` | 这台节点多久推送一次自述。 |
| `discovery.peer_ttl_s` | `300` | 一条记录在无刷新情况下被信任多久。 |
| `discovery.max_peers` | `32` | 最多保留多少条对等节点记录。 |
| `discovery.broadcast_to` | `[]` | 额外的 announce 目标，作为 `"host:port"` 字符串；空 = 没有。 |
| `discovery.probe_fallback` | `true` | 当某个对等节点健康未知时，探测它的 `/metrics`。 |
| `routing.max_hops` | `2` | 点对点委托深度的上限。 |
| `routing.timeout_s` | `30` | 每个请求的整体超时。 |
| `routing.rate_per_minute` | `0` | 每客户端 IP 的请求上限；`0` = 关闭。 |
| `peers[]` | `[]` | 静态别名注册表；`role` 可选，默认为 `"peer"`。 |

---

## 8. 故障排查快速参考

| 症状 | 可能的原因 |
|---------|--------------|
| 对等节点显示 `stale` 但进程还在 | `announce_interval_s` ≥ `peer_ttl_s`，或节点代理没在运行。 |
| 对等节点显示 `unavailable` | 它最近处理请求失败了，正处在退避隔离窗口内。 |
| `/v1/peers` 返回 `401` | 在非回环绑定上，`cluster_key` 错误或缺失。 |
| 网关拒绝启动 | `bind_host` 非回环但 `api_key` 为空。 |
| `node-x` 始终不知道集群 | 种子不可达，或 `node-x` 的 `peers[]` 里种子的 `gateway_port` 写错了。 |
| `generation` 帧被忽略 | 某个对等节点发来比已存更旧的 `generation`（延迟/乱序的帧）。不是错误。 |
| 新节点没被拾取 | 现有节点的 `discovery.max_peers` 对这位新成员来说太小。 |
