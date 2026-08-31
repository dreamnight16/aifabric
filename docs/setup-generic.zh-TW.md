# AIFabric — 跨平台多節點安裝

> **語言:** [English](setup-generic.md) · [简体中文](setup-generic.zh-CN.md) · [繁體中文](setup-generic.zh-TW.md) · [日本語](setup-generic.ja.md)

AIFabric 是分散式、OpenAI 相容的 AI 算力網路（compute fabric）。每台節點都是對等節點：它在本地跑推論（例如 Ollama），透過 `node-agent` 廣播自己的 GPU 狀態，把請求路由到自己或任何可用的對等節點，在對等節點之間容錯移轉，最後再兜底到雲端。

本指南是通用、跨平台的。把每一個佔位符（IP 位址、CIDR、金鑰、模型名稱）換成你自己的值。

---

## 前置需求

- Python 3.10+（建議用近期較穩定的版本）
- 有 `venv` 和 `pip` 可用
- 每台節點上的本地推論後端（例如 Ollama）是**選用**的——節點可以不提供本地推論，只把請求路由到對等節點/雲端。如果你確實要跑本地推論，請留意下面的預設埠。
- 節點之間在你的 overlay 網路內要能互相連通（見[防火牆](#14-防火牆示意可由操作者調整)）

---

## 1. 建立虛擬環境

永遠裝在 venv 裡，免得弄髒系統直譯器。

```bash
python3 -m venv .venv
```

啟用它。在 macOS/Linux 上：

```bash
source .venv/bin/activate
```

在 Windows 上，請用你所用 shell 的 venv 啟用腳本（它在 venv 的 Windows `Scripts` 目錄裡）。如果你在 Windows 用 Git Bash，上面的 POSIX 形式也可以用。

---

## 2. 安裝套件

```bash
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
```

- `-e` 用可編輯（開發）模式安裝，改原始碼就能直接生效，不用重裝。
- `[dev]` 會把開發/測試相關的額外套件一起拉進來。
- `python -m pip` 完全跨平台——它不依賴哪個 `pip` 或 `python` 剛好排在 `PATH` 最前面。

確認 CLI 是否可用：

```bash
aifabric --help
```

---

## 3. 建立你的 config.yaml

隨附的唯一設定檔是 `examples/config.example.yaml`。把它複製成你的實際設定再編輯。

```bash
cp examples/config.example.yaml config.yaml
```

在 Windows（PowerShell）上：

```powershell
Copy-Item examples/config.example.yaml config.yaml
```

至少要設定：

- `gateway.bind_host`——設成本節點可被存取的 overlay 位址（不是 `127.0.0.1`），這樣閘道*和*節點代理都能被對等節點連到
- `gateway.api_key`——只要是 `gateway.bind_host` 不是迴路就**必需**
- `self.node_id`——本節點的唯一識別碼
- `self.cluster_key`——用於在節點之間鑑權 announce/peers 的共用密鑰
- `self.address`——對等節點撥接用的同一個 overlay 位址（既能連到 `gateway_port` 上的閘道，也能連到 `metrics_port` 上的代理）

---

## 4. 閘道（本節點）

頂層的 `gateway` 區塊控制這個 OpenAI 相容的路由器/閘道：

```yaml
gateway:
  bind_host: 127.0.0.1
  port: 4000
  api_key: "change-me-required-for-non-loopback"
  cors_origins: ["*"]
  extra_system_prompt: ""
```

> **安全：**如果你綁定到非迴路位址（`0.0.0.0` 或某個 overlay IP），`gateway.api_key` 就**必需**。純迴路綁定時可以留空。

---

## 5. 本節點身分 / 廣播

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

`cluster_key` 用來在節點之間鑑權 announce 與 peers 端點。除非某個對等節點條目另外覆寫，否則請在叢集裡的**每台節點用同一個值**。

---

## 6. 對等節點

把其他每一台節點都加到 `peers` 底下：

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

- 每個對等節點條目都可以覆寫全域的 `self.cluster_key`。
- `role` 是選用的，用來描述節點的功能（例如 peer/coordinator/worker）。

---

## 7. 發現

```yaml
discovery:
  mode: gossip            # "static" (seed list only) | "gossip" (peer self-reports) | "both"
  announce_interval_s: 30
  peer_ttl_s: 300
  max_peers: 32
  broadcast_to: []        # extra "host:port" announce targets beyond the seeds
```

- `mode`——`static` 只用設定裡的 `peers[]` 清單（沒有任何廣播流量）；`gossip` 把自述推送到種子 `peers[]`/`broadcast_to` 目標；`both` 兩者結合。
- `announce_interval_s`——閘道多久重新廣播一次自己。
- `peer_ttl_s`——沒有新廣播時，對等節點保持有效的時間。
- `max_peers`——追蹤/轉發對等節點的上限。
- `broadcast_to`——廣播用的額外 `"host:port"` 目標（不是 CIDR）。

---

## 8. 路由

```yaml
routing:
  classify_with_model: true
  max_attempts: 3
  max_hops: 8
```

`max_attempts` 限制重試/容錯移轉的次數；`max_hops` 限制一個請求最多經過多少個對等節點跳；`classify_with_model` 用本節點自己的模型來分類請求，而不是用快速的關鍵字規則。

---

## 9. 分類

```yaml
classify:
  locale: zh
  keyword_file: ""          # not yet wired; the classifier ships built-in zh+en keyword lists
```

分類器使用內建的中文 + 英文關鍵字啟發式。`locale` 和 `keyword_file` 是為了向前相容而聲明，但目前還沒被讀取——見 [`config-reference.md`](config-reference.zh-TW.md#尚未實作的欄位)。

---

## 10. 雲端兜底（選用）

```yaml
cloud:
  enabled: true
  # `order` lists provider NAMES (keys of `providers`), tried in order during
  # failover. Not tier labels like "local"/"peers".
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

雲端 API 金鑰**只**從 `api_key_env` 指定的環境變數讀取（例如 `ANTHROPIC_API_KEY`、`DEEPSEEK_API_KEY`、`KIMI_API_KEY`）。不要把密鑰寫進 `config.yaml`，也絕對不要提交。

啟動閘道前，先在你的 shell 匯出金鑰：

```bash
export ANTHROPIC_API_KEY="..."
export DEEPSEEK_API_KEY="..."
export KIMI_API_KEY="..."
```

在 Windows（PowerShell）上：

```powershell
$env:ANTHROPIC_API_KEY = "..."
$env:DEEPSEEK_API_KEY = "..."
```

---

## 11. 啟動閘道

```bash
aifabric serve
```

這會執行 OpenAI 相容的路由器/閘道。預設綁定是 `127.0.0.1:4000`。

驗證：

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

閘道端點：

- `POST /v1/chat/completions`
- `POST /v1/completions`
- `GET /v1/models`
- `GET /v1/metrics`
- `GET /health`、`GET /status`
- `GET /v1/peers`
- `POST /v1/announce`（對等節點自述）

> 鑑權：OpenAI 相容的表層（`/v1/models`、`/v1/metrics`、`/v1/chat/completions`、`/v1/completions`）吃 `Authorization: Bearer <gateway.api_key>`。對等節點聯盟（peer-federation）路由（`/v1/peers`、`/v1/announce`）吃 `X-Cluster-Key: <self.cluster_key>`。

---

## 12. 在每台節點上執行節點代理

在每台機器上（各自 checkout 一份、用自己的 `config.yaml`——`self.node_id` 唯一，`self.address` 設成那台節點的 overlay IP）：

```bash
aifabric agent
```

節點代理常駐程式暴露：

- `GET /health`——公開的存活探測
- `GET /metrics`——每節點遙測（GPU 使用率/顯示記憶體、模型）；由 `cluster_key` 控管

它**沒有** `/v1/announce` 或 `/v1/peers` 路由——那些是閘道側（`:4000`）的，也是對等節點推送自述去的地方。

在本機驗證：

```bash
curl http://127.0.0.1:9888/health
curl http://127.0.0.1:9888/metrics
```

---

## 13. 檢視對等節點 / 模型

```bash
aifabric peers    # 列出已知的對等節點
aifabric models   # 列出可用/已知的模型
```

---

## 14. 防火牆（示意，可由操作者調整）

只有跨節點流量需要的那些埠才該可被連到，而且只從 overlay CIDR 連入。**下面的 CIDR 與主機都是佔位符。**把它們換成你實際的 overlay 網路、部署的埠與位址。叢集的 overlay CIDR 通常是私有/不可路由的區段（例如 WireGuard、ZeroTier、Tailscale 或 VPN 子網）——請依照你的情況調整。

使用中的埠：

- 閘道：`4000`
- 節點代理：`9888`
- Ollama（本地推論）：`11434`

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

**macOS（pfctl）**——寫一個規則檔並載入：

```
pass in proto tcp from 10.10.0.0/16 to any port 4000
pass in proto tcp from 10.10.0.0/16 to any port 9888
pass in proto tcp from 10.10.0.0/16 to any port 11434
```

```bash
sudo pfctl -f /etc/pf.conf -e
```

**Windows 防火牆（PowerShell，以系統管理員身分）：**

```powershell
New-NetFirewallRule -DisplayName "aifabric gateway" -Direction Inbound -Action Allow -Protocol TCP -LocalPort 4000 -RemoteAddress 10.10.0.0/16
New-NetFirewallRule -DisplayName "aifabric agent"   -Direction Inbound -Action Allow -Protocol TCP -LocalPort 9888 -RemoteAddress 10.10.0.0/16
New-NetFirewallRule -DisplayName "aifabric ollama"  -Direction Inbound -Action Allow -Protocol TCP -LocalPort 11434 -RemoteAddress 10.10.0.0/16
```

留著迴路（`127.0.0.1`）給本機操作用。把閘道綁到 overlay IP 而非 `0.0.0.0`，這樣對等節點連得到、但又不會暴露到公開網際網路。綁到非迴路位址需要 `gateway.api_key`。

---

## 安全提醒

- `gateway.api_key` 在任何非迴路綁定下都**必需**。要暴露到迴路之外時，絕對不要留空。
- `cluster_key` 鑑權 announce/peers。請保密，只在你自己的節點之間共用。
- 雲端 API 金鑰**只**來自環境變數（`ANTHROPIC_API_KEY`、`DEEPSEEK_API_KEY`、`KIMI_API_KEY`、…）。絕對不要把它們硬編碼在原始碼或設定裡。
- 絕對不要提交密鑰。讓 `config.yaml`（以及任何 `*.key`/`.env`）保持在版本控制之外。
- 閘道/代理的預設綁定是迴路（`127.0.0.1`）。要改成別的就刻意去改。
- 防火牆規則只限定在 overlay CIDR，不要用 `0.0.0.0/0`。
