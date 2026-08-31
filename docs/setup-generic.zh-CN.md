# AIFabric — 跨平台多节点安装

> **语言:** [English](setup-generic.md) · [简体中文](setup-generic.zh-CN.md) · [繁體中文](setup-generic.zh-TW.md) · [日本語](setup-generic.ja.md)

AIFabric 是一个去中心化、OpenAI 兼容的 AI 算力网络。每台节点都是一个对等节点：它各自在本地跑推理（例如 Ollama）、通过 `node-agent` 广播自己的 GPU 状态、把请求路由到它自己或任何可用的对等节点、在对等节点之间做故障转移，最后兜底到云。

本指南是通用的、跨平台的。把每一处占位符（IP 地址、CIDR、密钥、模型名）都替换成你自己的值。

---

## 前置条件

- Python 3.10+（推荐用最近的稳定版）
- 可用的 `venv` 和 `pip`
- 每台节点上有一个本地推理后端（如 Ollama）是**可选的**——一台节点可以不在本地跑推理，直接把请求路由到对等节点/云。如果你确实要跑本地推理，注意下面提到的默认端口。
- 节点之间通过你的 overlay（覆盖网络）可达（见[防火墙](#14-防火墙示例由运维自行修改)）

---

## 1. 创建虚拟环境

始终安装到 venv 里，这样你绝不会污染系统解释器。

```bash
python3 -m venv .venv
```

激活它。macOS/Linux 上：

```bash
source .venv/bin/activate
```

Windows 上，用你所用 shell 对应的 venv 激活脚本（它位于 venv 的 Windows `Scripts` 目录下）。如果你在 Windows 上用 Git Bash，上面的 POSIX 形式同样适用。

---

## 2. 安装包

```bash
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
```

- `-e` 以可编辑（开发）模式安装，这样源码改动不用重装就立即生效。
- `[dev]` 拉入开发/测试用的可选依赖。
- `python -m pip` 是跨平台的——它从不依赖 `PATH` 上碰巧排在前面的 `pip` 或 `python`。

确认 CLI 可用：

```bash
aifabric --help
```

---

## 3. 创建你的 config.yaml

随包唯一附带的配置是 `examples/config.example.yaml`。把它拷贝成你的工作配置，再编辑。

```bash
cp examples/config.example.yaml config.yaml
```

Windows（PowerShell）上：

```powershell
Copy-Item examples/config.example.yaml config.yaml
```

至少要设置：

- `gateway.bind_host` — 设为这台节点可被访问的 overlay 地址（而不是 `127.0.0.1`），这样网关*和*节点代理都能被对等节点访问到
- `gateway.api_key` — 只要 `gateway.bind_host` 不是回环就**必需**
- `self.node_id` — 这台节点的唯一 ID
- `self.cluster_key` — 给节点间 announce/对等节点做鉴权的共享密钥
- `self.address` — 对等节点应拨号的同一个 overlay 地址（同时到达 `gateway_port` 上的网关和 `metrics_port` 上的代理）

---

## 4. 网关（本节点）

顶层 `gateway` 块控制 OpenAI 兼容的路由器/网关：

```yaml
gateway:
  bind_host: 127.0.0.1
  port: 4000
  api_key: "change-me-required-for-non-loopback"
  cors_origins: ["*"]
  extra_system_prompt: ""
```

> **安全：** 如果你绑定到非回环地址（`0.0.0.0` 或某个 overlay IP），`gateway.api_key` 就**必需**。纯回环绑定可以留空。

---

## 5. 这台节点的身份 / 自述

```yaml
self:
  node_id: node-a
  name: node-a
  address: 10.10.0.10
  gateway_port: 4000
  ollama_port: 11434
  metrics_port: 9888
  cluster_key: "shared-secret"
```

`cluster_key` 给节点间的 announce 和对等节点端点做鉴权。除非某个具体的对等节点条目覆盖了它，否则对集群里的**每台节点都用同样的值**。

---

## 6. 对等节点

把其他每台节点加到 `peers` 下：

```yaml
peers:
  - node_id: node-b
    address: 10.10.0.11
    gateway_port: 4000
    ollama_port: 11434
    metrics_port: 9888
    role: peer
    cluster_key: "shared-secret"
  - node_id: node-c
    address: 10.10.0.12
    gateway_port: 4000
    ollama_port: 11434
    metrics_port: 9888
    role: peer
    cluster_key: "shared-secret"
```

- 每个对等节点条目都可以覆盖全局的 `self.cluster_key`。
- `role` 是可选的，描述一台节点的功能（例如 peer/coordinator/worker）。

---

## 7. 发现

```yaml
discovery:
  mode: gossip            # "static"（只用种子列表） | "gossip"（对等节点自述） | "both"
  announce_interval_s: 30
  peer_ttl_s: 300
  max_peers: 32
  broadcast_to: []        # 除种子之外额外的 "host:port" 自述目标
```

- `mode` — `static` 只用配置里的 `peers[]` 列表（不产生任何 announce 流量）；`gossip` 把自述推给种子 `peers[]`/`broadcast_to` 目标；`both` 把两者合并。
- `announce_interval_s` — 一台节点的网关多久重新自述一次。
- `peer_ttl_s` — 在没有新鲜自述的情况下，一个对等节点保持有效多久。
- `max_peers` — 跟踪/转发对等节点的上限。
- `broadcast_to` — 额外的 `"host:port"` 自述目的地（不是 CIDR）。

---

## 8. 路由

```yaml
routing:
  classify_with_model: true
  max_attempts: 3
  max_hops: 8
```

`max_attempts` 限制重试/故障转移的次数；`max_hops` 限制一个请求最多经过多少次对等节点跳转；`classify_with_model` 用这台节点自己的模型来给请求分类，而不是用快速的关键词规则。

---

## 9. 分类

```yaml
classify:
  locale: zh
  keyword_file: ""          # 尚未接线；分类器自带内置的 zh+en 关键词表
```

分类器使用内置的中文 + 英文关键词启发式。`locale` 和 `keyword_file` 是为了向前兼容而声明，但尚未读取——见 [`config-reference.md`](config-reference.zh-CN.md#尚未实现的字段not-yet-implemented)。

---

## 10. 云兜底（可选）

```yaml
cloud:
  enabled: true
  # `order` 列出厂商名（`providers` 的键），故障转移时按顺序尝试。
  # 不是像 "local"/"peers" 那样的层级标签。
  order:
    - anthropic
    - deepseek
  delegate: false
  providers:
    anthropic:
      name: anthropic
      kind: anthropic
      base_url: https://api.anthropic.com
      model: claude-example-model
      api_key_env: ANTHROPIC_API_KEY
    deepseek:
      name: deepseek
      kind: openai
      base_url: https://api.deepseek.com/v1
      model: deepseek-chat
      api_key_env: DEEPSEEK_API_KEY
```

云 API 密钥**只**从 `api_key_env` 指定的环境变量读取（如 `ANTHROPIC_API_KEY`、`DEEPSEEK_API_KEY`、`KIMI_API_KEY`）。永远不要把密钥写进 `config.yaml`，也永远不要提交它。

在启动网关前，在 shell 里导出这些密钥：

```bash
export ANTHROPIC_API_KEY="..."
export DEEPSEEK_API_KEY="..."
export KIMI_API_KEY="..."
```

Windows（PowerShell）上：

```powershell
$env:ANTHROPIC_API_KEY = "..."
$env:DEEPSEEK_API_KEY = "..."
```

---

## 11. 启动网关

```bash
aifabric serve
```

这会运行 OpenAI 兼容的路由器/网关。默认绑定 `127.0.0.1:4000`。

验证：

```bash
curl http://127.0.0.1:4000/health
curl http://127.0.0.1:4000/status
curl http://127.0.0.1:4000/v1/models
curl http://127.0.0.1:4000/v1/peers
curl http://127.0.0.1:4000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $API_KEY" \
  -d '{"model":"example-model","messages":[{"role":"user","content":"hello"}]}'
```

网关端点：

- `POST /v1/chat/completions`
- `POST /v1/completions`
- `GET /v1/models`
- `GET /v1/metrics`
- `GET /health`、`GET /status`
- `GET /v1/peers`
- `POST /v1/announce`（对等节点自述）

> 鉴权：OpenAI 兼容面（`/v1/models`、`/v1/metrics`、`/v1/chat/completions`、`/v1/completions`）接 `Authorization: Bearer <gateway.api_key>`。对等节点联邦路由（`/v1/peers`、`/v1/announce`）接 `X-Cluster-Key: <self.cluster_key>`。

---

## 12. 在每台节点上运行节点代理

在每台机器上（各自独立的检出、各自的 `config.yaml`——`self.node_id` 唯一、`self.address` 设为该节点的 overlay IP）：

```bash
aifabric agent
```

节点代理守护进程暴露：

- `GET /health` — 开放的存活探测
- `GET /metrics` — 每节点的遥测（GPU 利用率/显存、模型）；用 `cluster_key` 门控

它**没有** `/v1/announce` 或 `/v1/peers` 路由——那些是网关侧（`:4000`），是对等节点推送自述的地方。

本地验证：

```bash
curl http://127.0.0.1:9888/health
curl http://127.0.0.1:9888/metrics
```

---

## 13. 查看对等节点 / 模型

```bash
aifabric peers    # 列出已知对等节点
aifabric models   # 列出可用/已知模型
```

---

## 14. 防火墙（示例，由运维自行修改）

只有跨节点流量需要的端口才应可访问，而且只从 overlay CIDR 访问。**下面的 CIDR 和主机都是占位符。** 把它们替换成你实际的 overlay 网络、所用的端口和地址。一个集群的 overlay CIDR 通常是私有的、不可路由的网段（例如 WireGuard、ZeroTier、Tailscale 或 VPN 子网）——按你的情况调整。

所用的端口：

- 网关：`4000`
- 节点代理：`9888`
- Ollama（本地推理）：`11434`

**Linux（ufw）：**

```bash
sudo ufw allow from 10.10.0.0/16 to any port 4000 proto tcp
sudo ufw allow from 10.10.0.0/16 to any port 9888 proto tcp
sudo ufw allow from 10.10.0.0/16 to any port 11434 proto tcp
```

**Linux（nftables）：**

```bash
sudo nft add rule inet filter input ip saddr 10.10.0.0/16 tcp dport 4000 accept
sudo nft add rule inet filter input ip saddr 10.10.0.0/16 tcp dport 9888 accept
sudo nft add rule inet filter input ip saddr 10.10.0.0/16 tcp dport 11434 accept
```

**macOS（pfctl）** — 写一个规则文件并加载：

```
pass in proto tcp from 10.10.0.0/16 to any port 4000
pass in proto tcp from 10.10.0.0/16 to any port 9888
pass in proto tcp from 10.10.0.0/16 to any port 11434
```

```bash
sudo pfctl -f /etc/pf.conf -e
```

**Windows 防火墙（PowerShell，以管理员身份）：**

```powershell
New-NetFirewallRule -DisplayName "aifabric gateway" -Direction Inbound -Action Allow -Protocol TCP -LocalPort 4000 -RemoteAddress 10.10.0.0/16
New-NetFirewallRule -DisplayName "aifabric agent"   -Direction Inbound -Action Allow -Protocol TCP -LocalPort 9888 -RemoteAddress 10.10.0.0/16
New-NetFirewallRule -DisplayName "aifabric ollama"  -Direction Inbound -Action Allow -Protocol TCP -LocalPort 11434 -RemoteAddress 10.10.0.0/16
```

保持回环（`127.0.0.1`）开放供本地操作。优先把网关绑定到 overlay IP，而不是 `0.0.0.0`，这样它能被对等节点访问到、又不暴露到公网。绑定到非回环地址需要 `gateway.api_key`。

---

## 安全提醒

- `gateway.api_key` 对任何非回环绑定都**必需**。在暴露到回环之外时，千万别留空。
- `cluster_key` 给 announce/对等节点做鉴权。保持它保密，只在你自己的节点之间分享。
- 云 API 密钥**只**来自环境变量（`ANTHROPIC_API_KEY`、`DEEPSEEK_API_KEY`、`KIMI_API_KEY`、…）。永远不要硬编码到源码或配置里。
- 永远不要提交密钥。把 `config.yaml`（以及任何 `*.key`/`.env`）排除在版本控制之外。
- 默认的网关/代理绑定是回环（`127.0.0.1`）。要改就刻意改。
- 把防火墙规则只限定到 overlay CIDR，不要用 `0.0.0.0/0`。
