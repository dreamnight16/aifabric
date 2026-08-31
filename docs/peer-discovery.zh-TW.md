# 對等節點發現

> **語言:** [English](peer-discovery.md) · [简体中文](peer-discovery.zh-CN.md) · [繁體中文](peer-discovery.zh-TW.md) · [日本語](peer-discovery.ja.md)

這份文件描述 aifabric 如何發現、追蹤並使對等節點過期——`PeerRegistry`、`/v1/announce` 與 `/v1/peers` 線路協定，以及擴充一個叢集、啟動一個封閉網路的操作做法。

aifabric 是一張去中心化的組網（mesh）：沒有協調器。每台節點都是一個對等節點，各自跑一個本機 Ollama 後端、透過節點代理廣播自己的 GPU 狀態，並把請求路由給自己或任何已知的對等節點。發現機制正是這張網站在沒有單一故障點的情況下、能靠 gossip 維持一致的那個黏合劑。

> **實作狀態。** 目前**已隨附**的 `PeerRegistry`（peers.py）是這份文件在 §6–§7 描述的比較簡單的模型：把一個廣播主體合併成 dict、透過 `peer_ttl_s` 做 TTL 過期，以及回傳布林值 `available` 的 `/v1/peers` 快照。§1–§5 勾勒的是一個**理想中**更豐富的協定——`schema_version`、帶 last-writer-wins 守衛的單調遞增 `generation` 計數器，以及 `alive`/`stale`/`cooldown` 健康分類法——這些**尚未實作**。請把 §1–§5 當作設計意圖，而不是你今天就能呼叫的程式碼描述。兩者衝突時，以程式碼為準。

---

## 1. PeerRegistry

`PeerRegistry` 住在閘道行程裡，是「目前哪些對等節點有資格接收流量」的唯一權威來源。它是一個帶粗粒度鎖的 `dict[node_id -> PeerRecord]`，因為閘道的廣播迴圈與請求路由的熱路徑會同時碰到它。

### 1.1 PeerRecord

`PeerRecord` 是某台節點最後由它自身的廣播常駐程式所回報的權威快照。它是一個不可變的值物件——每次更新都是建立一筆新記錄，而不是修改舊的（見不可變性慣例）。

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

### 1.2 註冊表操作

| 操作 | 行為 |
|-----------|----------|
| `upsert(record)` | 以 generation 守衛（§3.4）為條件，插入或取代某台節點的記錄。更新 `last_seen`。 |
| `get(node_id)` | 回傳目前的記錄；不存在則回傳 `None`。 |
| `all()` | 回傳所有未過期（非 `stale`）記錄的快照清單。 |
| `alive(now)` | 把 `all()` 過濾成 `now - last_seen <= ttl` **且** `now >= cooldown_until` 的記錄。 |
| `alive_excluding(node_id)` | `alive()` 減去某一台特定節點。用於容錯移轉的扇出。 |
| `mark_failed(node_id, now)` | 遞增 `failures`、設 `down` 與 `down_until = now + backoff`，讓路由避開它。 |
| `prune_expired(ttl, now)` | 丟棄（絕不是自身）超過 `ttl` 的記錄。 |
| `merge_announce(payload, now)` | 從一個廣播主體插入或重新整理某個對等節點；更新 `last_seen`。 |

`alive(now)` 是路由唯一會查詢的視圖。過期或隔離（quarantined）中的對等節點對路由而言不可見，即使它們仍可能被列在 `/v1/peers` 裡（兩者的差異見 §3.6）。

### 1.3 過期模型

一旦 `now - last_seen > peer_ttl_s`，某台節點就被視為**過期（stale）**。註冊表不會在那一刻同步地把它抹掉——它會保留這筆記錄，讓 `/v1/peers` 仍能把它顯示成降級/已過期，然後在寬限視窗之後由 `prune()` 移除。兩個獨立的時鐘足以讓它過期：

1. 節點自身的廣播間隔比 TTL 還長。
2. 閘道失去了節點代理（當機、網路分割）。

兩者都會自癒：下一次可接受的廣播會自動把該節點重新插回來。

### 1.4 冷卻 / 退避

當觀察到某台節點在某個請求上失敗時，`PeerRegistry.mark_failed` 會把它隔離：設 `down`，並令 `down_until = now + backoff`（固定約 30 秒的退避，不是設定旋鈕）。隔離期間這筆記錄仍在，但會被排除在 `is_available` 之外，所以網路不會立刻往剛失敗的節點猛打。這個視窗是**時間性的**：一旦 `down_until` 經過，該節點就再次成為可重試的候選，不需任何人工介入——也毋須另外呼叫 recover。

### 1.5 活性

活性由**廣播更新（announce refresh）**驅動，而非專用的心跳探測：每台節點每隔 `discovery.announce_interval_s` 推送一次自述，`prune_expired` 則丟掉在 `discovery.peer_ttl_s` 內沒被更新的任何項目。如果某個對等節點只靠位址認識（健康未知）且 `discovery.probe_fallback` 開啟，路由器就會打一次那個對等節點的 `:9888/metrics`，以得知它的 GPU 並確認它還活著。缺少廣播加上 TTL 過期，就是「節點掛了」的訊號；下一次可接受的廣播會自動把它重新插回來。

---

## 2. 線路協定：`/v1/announce`

每台節點的路由維護迴圈（在 `aifabric serve` 裡）透過 `POST /v1/announce` 把自己的自述推給每個種子節點（以及任何 `discovery.broadcast_to` 目標）。任何節點也暴露同一個 `/v1/announce` 端點來**接收**某個對等節點的自述——所以你一介紹自己，全新的節點就認識你；它一廣播，你也立刻就認識它。

### 2.1 請求

`POST {:9888}/v1/announce`（節點代理目標）——以 `cluster_key` 鑑權。

`POST {:4000}/v1/announce`（閘道目標）——相同的主體語意，用於本機啟動，以及讓對等節點直接推給閘道。

標頭：

```
X-Cluster-Key: <cluster_key>
Content-Type: application/json
```

> **程式碼實況。** 在隨附程式碼裡，只有**閘道**（`:4000`）提供 `/v1/announce` 與 `/v1/peers`；節點代理（`:9888`）只提供 `/metrics` 與 `/health`。鑑權用的是 `X-Cluster-Key` 標頭（不是 `Authorization: Bearer`），且成功的廣播回傳 `200 {"ok": true, ...}`，永遠不是 `202`。下面更豐富的 `generation`/`schema_version` 外殼是設計意圖，尚未實作——程式碼的 `merge_announce` 接收的是扁平 JSON 主體。

主體（**AnnouncePayload**，`schema_version = 1`）：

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

| 欄位 | 型態 | 含義 |
|-------|------|---------|
| `schema_version` | int | 協定版本。接收端必須拒絕其不支援版本的載荷。目前版本是 `1`。 |
| `self.node_id` | str | 穩定的節點身分（通常是節點主機名稱或公鑰指紋）。 |
| `self.address` | str | 其他節點該用來存取本節點的主機。 |
| `self.ollama_port` | int | 本節點的 Ollama 推論埠。 |
| `self.gateway_port` | int | 本節點的 API/閘道埠。 |
| `self.metrics_port` | int | 本節點節點代理的指標/健康埠。 |
| `self.role` | str | `"peer"`、`"gateway"` 或 `"seed"`。 |
| `self.cluster_key` | str | 叢集/共享密鑰 token。 |
| `generation` | int | 每節點單調遞增的計數器，用來拒絕過期的幀（見 §3.4）。 |
| `gpu` | object | GPU 能力快照（見 architecture.zh-TW.md §4.4）。純 CPU 的節點可省略。 |
| `models` | array | 本節點提供的模型名稱。 |
| `announced_at` | float | 送端產生此載荷的 Unix 時間戳。 |

### 2.2 回應

成功時，理想中的接收端回傳 `202 Accepted`（而非 `200`），以表示*已接受處理、非同步調和*。目前**已隨附**的閘道回傳的是較簡單的 `200 {"ok": true, "node_id": "...", "self_id": "..."}`——`node_id` 是同步拼進去的，而今天就沒有回顯任何 `generation` 欄位。

```
HTTP/1.1 202 Accepted        (aspirational)
Content-Type: application/json

{ "ok": true, "node_id": "node-b", "generation": 7, "received": 1760000001.000 }
```

若驗證或鑑權失敗：

| 狀態碼 | 含義 |
|--------|---------|
| `401 Unauthorized` | 缺少/無效的 `X-Cluster-Key`——`cluster_key` 不符，或非迴路閘道沒有設定 `api_key`。 |
| `400 Bad Request` | `schema_version` 不受支援，或必填欄位缺失/格式錯誤。 |
| `409 Conflict` | `node_id` 與某個已宣告不同身分的叢集成員不符。 |

### 2.3 無載荷註冊

同一個端點，用空 JSON 物件 `{}` 呼叫時是一個**探測**：接收端會回覆它目前對 `self` 的看法，好讓新節點藉由問既有節點「你是誰？」來得知叢集的種子。這就是一個全新的對等節點在沒有硬編碼種子時進行啟動的方式（見 §5）。

---

## 3. 線路協定：`/v1/peers`

`GET /v1/peers` 端點回傳註冊表快照。它屬唯讀，是新節點、或失去狀態的過期節點重新整理其對叢集視圖的方式。

### 3.1 回應

`GET /v1/peers`——對任何非迴路綁定都以 `cluster_key` 鑑權。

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

| 欄位 | 型態 | 含義 |
|-------|------|---------|
| `schema_version` | int | 外殼的協定版本。 |
| `generation` | int | 單調遞增的叢集計數器——任何成員變動都會遞增，讓用戶端可以低成本地偵測「自上次輪詢以來有沒有變動？」。 |
| `as_of` | float | 伺服器端的快照時間。 |
| `self` | object | 提供服務節點自身的身分，好讓對等節點可以調和自己廣播出來的位址/角色。 |
| `peers` | array | 註冊表持有的所有記錄。 |
| `peers[].status` | string | `"alive"`、`"stale"` 或 `"cooldown"`。 |
| `peers[].ttl_remaining_s` | float | `ttl - (now - last_seen)`——在沒有更新的情況下，這筆記錄還有多久會過期。 |
| `peers[].cooldown_remaining_s` | float | `max(0, cooldown_until - now)`——這台節點還要多久才能離開隔離。 |

### 3.2 `status` 的語意

- `alive`——在 TTL 內且不在冷卻中。有資格被路由。
- `stale`——超過 TTL，但仍落在 prune 寬限視窗內。沒有資格被路由，仍會列出，讓操作者可以看見它可能回得來。
- `cooldown`——在 TTL 內，但被 `node_down_cooldown` 隔離。沒有資格被路由。

路由只用 `alive` 的對等節點。`stale` 與 `cooldown` 是操作上的可見性，而非路由資格。

### 3.3 閘道與節點代理各自暴露什麼

| 端點 | 埠 | 用途 |
|----------|------|---------|
| `GET /v1/peers` | 閘道 `:4000` | 給用戶端/操作者的全叢集註冊表快照（`X-Cluster-Key`）。 |
| `POST /v1/announce` | 閘道 `:4000` | 收取對等節點自述（`X-Cluster-Key`）；回傳 `200`。 |
| `GET /health` | 節點代理 `:9888` | 活性探測；對等節點用它確認某台節點還活著。 |
| `GET /metrics` | 節點代理 `:9888` | 每節點的遙測 JSON（GPU 使用率/顯示記憶體、模型）；以 `X-Cluster-Key` 控管。 |

節點代理是**探測目標**：對等節點抓它的 `/metrics`（與 `/health`）來衡量容量/活性。閘道則既是面對用戶端的元件（提供 OpenAI 相容 API），也是面對線路的元件（上面描述、由 `:9888` 對外提供的 `/v1/announce` 與 `/v1/peers`，今天在節點代理上**並不存在**——它們是由閘道在 `:4000` 提供）。單一節點同時跑兩者，所以一台節點的 `gateway_port` 與 `metrics_port` 是互相獨立的。

### 3.4 generation（`gen`）與過期廣播的拒絕

每台節點在其實體或廣播狀態改變時（拉了新模型、GPU 狀態變了、位址變了、角色變了）遞增自己的 `generation` 計數器。監聽端為每個 `node_id` 保留最後接受的 generation，套用**帶 generation 守衛的 last-writer-wins**：

```
Accept an announce IFF:
  (a) node_id is new, OR
  (b) announce.generation >= peer.generation, OR
  (c) announce.generation < peer.generation
      AND (now - peer.last_seen) > peer.ttl        # stale record, replace it
```

這能防止延遲或失序的幀覆蓋較新的那一幀。由於幀可能在網路上失序抵達、對等節點又非同步 gossip，所以決定哪份自述權威的是 generation 號——而不是抵達時間。任何帶 `generation < stored` 的幀都會被丟棄並加上 `ignored` 旗標（仍然是 `202`，好讓送端知道它已被收到、不會在恐慌迴圈裡重試）。當幀是重複時，也可能改回傳短路用的 `204 No Content` 而非 `202`，以節省頻寬。

### 3.5 TTL 與兩個時鐘

`peer_ttl_s`（設定 `discovery.peer_ttl_s`）控制一筆記錄在沒有更新的情況下被信任多久。記錄裡有兩個時間戳：

- `last_seen`——*本機*接收時間。TTL 就是對它計算的，所以監聽端一方的網路抖動會立即反映出來。
- `announced_at`——*送端*的送訊時間，保留給診斷與時鐘偏移啟發式。它從不用於過期。

每一次有效的廣播都把 `last_seen` 更新成 `now`。心跳成功也會更新 `last_seen`，而不需要一次完整廣播。

**經驗法則：** 讓 `announce_interval_s` 明顯低於 `peer_ttl_s`（例如每 30 秒廣播一次、TTL 300 秒——隨附的預設值）。一旦 `announce_interval_s` 超過 `peer_ttl_s`，該節點就會在註冊表裡進進出出地擺盪。

### 3.6 註冊表 vs `/v1/peers` 列表

這兩者刻意不同，方便操作者診斷：

- **註冊表**（`alive()`）是小的、可路由的子集。
- **`/v1/peers`** 是較大的、診斷性超集：它包含 `stale` 與 `cooldown` 記錄，再加上 `ttl_remaining_s` 與 `cooldown_remaining_s`，讓人（或 UI）可以看見*為何*某台節點沒有被路由到。

---

## 4. 加入第三台對等節點

擴充是加法式且去中心化的。假設某個叢集已有兩台節點 `node-a`、`node-b`，彼此都已在互向廣播。加入 `node-c` 不需要改動 `node-a` 或 `node-b`，只要它們既有的 `discovery.max_peers` 與 `discovery.announce_interval_s` 夠用即可——新節點加入後會自動被 gossip 收編。

### 4.1 設定 `node-c`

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

### 4.2 把它拉起來

```bash
# 1. Ensure Ollama serves the models it intends to offer.
ollama pull llama3.1:8b

# 2. Start the node-agent (per-node telemetry daemon)
aifabric agent --config ./config.example.yaml

# 3. Start the gateway/router
aifabric serve --config ./config.example.yaml
```

在第一次 `announce_interval_s` 滴答（≤30 秒）時，`node-c` 把自己的自述推給 `node-a` 與 `node-b`。兩者都會 upsert 它。在 `node-c` 第一次拉取 `GET /v1/peers` 時，它也收到 `node-a` 的 `self` 與完整的叢集視圖。一個間隔之內，三台節點就會在沒有協調器的情況下同意一張三節點組網。

### 4.3 驗證

```bash
# From node-c — should list node-a and node-b as "alive"
aifabric peers

# From node-a — should now list node-c
curl -H "Authorization: Bearer replicated-secret" \
     http://127.0.0.1:4000/v1/peers
```

### 4.4 為何只有 node-c 的設定要改

因為廣播/對等是點對點的，這張網路靠 gossip 自癒。對既有節點的唯一硬性限制，是 `discovery.max_peers` 必須大到足以容納新成員。節點是對稱的：沒有需要集中編輯的名冊檔案。

### 4.5 `peers[]` 裡的靜態別名

`peers[]` 裡可選的靜態條目形成一個**靜態別名註冊表**，對可信任、長壽、位址穩定的節點是完整廣播的替代方案。節點可以在這裡列出另一台節點，如此即使第一次廣播還沒抵達——或廣播流量短暫中斷——這張網路仍知道該去探測哪個位址。`role` 是可選的，預設為 `"peer"`。你通常只想在這裡保留少數幾個*種子*節點（見 §5），而不是每一台節點。

```yaml
peers:
  - node_id: "node-seed"
    address: "seed.example.net"
    gateway_port: 4000
    ollama_port: 11434
    metrics_port: 9888
    role: "seed"
```

`peers[]` 裡的靜態條目可以與廣播記錄調和：一旦廣播衍生的記錄抵達，`upsert` 會優先採用它，但仍保留這筆靜態條目，作為萬一廣播停止時的探測後備目標。

---

## 5. 啟動封閉網路

**封閉網路**是一個不向公開網際網路輸出成員 gossip、也沒有知名服務的叢集。要啟動一個封閉網路，你需要一個**種子**——少數幾台一開始就彼此認識、而且可以讓大家都一起指向的節點。

### 5.1 選定種子

挑 1 到 3 台節點作為 `seed` 節點。它們必須滿足兩個性質：

1. 它們有**穩定、可路由的位址**，而且不會改變。
2. 它們是**最先**跑廣播常駐程式的，而且彼此互向廣播。

只有 `role: "seed"` 的節點（或預設本機節點——它在自身的迴路上隱式擁有 `role: "seed"`）才能被不相關的節點當作啟動目標。

### 5.2 種子集合先廣播

每個種子把自己的 `self.node_id` 設成它的 `node_id`，而它的 `peers[]` 清單包含其他種子。啟動時，種子彼此互向廣播，形成最初的骨架：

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

### 5.3 把新節點指向種子

一台加入中的節點只需要*一個*種子位址。它的 `peers[]` 可以很精簡：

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

`node-x` **不需要**完整的種子集合。它透過 `GET /v1/peers`（或無載荷的 `/v1/announce` 探測）從種子拉取叢集視圖，種子則交回 `self` 身分加上所有已發現的對等節點。從那之後，`node-x` 直接向它看到的每個對等節點廣播，而不只針對種子，所以種子是一個交會點，而非永久樞紐。

### 5.4 有了種子位址後的啟動順序

1. 種子啟動並互向廣播 → 形成骨架。
2. `node-x` 啟動時 `peers[]` 列出一個種子。
3. `node-x` 向種子 `POST` 一個廣播（→ `202`）。
4. `node-x` 從種子 `GET /v1/peers` → 得知整個叢集 + `self`。
5. `node-x` 調和：把所有 `alive` 對等節點插入自己的註冊表。
6. 之後每個滴答，所有節點都向所有新認識的對等節點廣播。
7. 每台節點在 `2 × announce_interval_s` 內收斂成一張完整組網。

因為 `node-x` 只把種子當作進入點，這張網路保持去中心化：一旦第 5 步完成，`node-x` 就不再比其他對等節點更常繞經種子路由。

### 5.5 封閉網路的前置條件

- **共享 `cluster_key`。** 每台節點都必須帶著同一個 `cluster_key`。這是廣播/對等唯一的一道閘。它是*網路身分*，不是使用者憑證。用一個長隨機密鑰，而且絕不記錄它。
- **可連通的位址。** 在一張扇形（fan-out）組網上，節點必須能連到彼此廣播出來的埠。如果組網跨越 NAT 或私有 RFC-1918 網段，`address` 必須是*別人*能連到的位址，而不必然是該節點自己的介面位址。
- **種子要有 DNS 或靜態 IP。** 種子必須能解析。它們是這張網路中無法被動態發現的那一部分。
- **`discovery.max_peers` 預留空間。** 確保每台節點的 `max_peers` ≥ 預期叢集大小，且 `broadcast_to`（每次廣播的扇出）≤ 一個合理上限，以免在大叢集上引發驚群效應（thundering herd）。

> 一套從不對外暴露到網際網路的封閉網路，應該在只用私有隧道就達得到的端點上維持 `gateway.bind_host: 127.0.0.1`。若任何 `bind_host` 設成非迴路位址，就必須有 `api_key`——見下方安全一節。

---

## 6. 安全注意事項

- **任何非迴路綁定都需要 `api_key`。** 若 `gateway.bind_host` 不是 `127.0.0.1`（或其他迴路別名），閘道在沒有非空 `api_key` 的情況下會拒絕啟動。對 OpenAI 相容 API 的用戶端請求因而必須帶上 `Authorization: Bearer <api_key>`。
- **`cluster_key` 用來鑑權廣播/對等。** `/v1/announce` 與 `/v1/peers`（在閘道上）都要求在 `X-Cluster-Key` 標頭裡帶相符的 `cluster_key`。錯誤或缺少金鑰就是 `401`。
- **絕不提交密鑰。** `config.example.yaml` 只放佔位值。真正的 `api_key`/`cluster_key` 值來自環境變數，或一份被 git 忽略的帶外設定。
- **雲端金鑰只從環境變數來。** 廠商憑證（例如 `ANTHROPIC_API_KEY`、`DEEPSEEK_API_KEY`、`KIMI_API_KEY`）只從環境讀取，從不來自設定檔。廠商模型見 [`config-reference.zh-TW.md`](config-reference.zh-TW.md#雲端)。
- **預設值是迴路。** 閘道與節點代理的綁定預設值都是 `127.0.0.1`。暴露到共享網路上是一個明確、可誤設的選擇，而非開箱即用的狀態。

---

## 7. 參考：影響發現的設定金鑰

| 設定路徑 | 預設值 | 含義 |
|-------------|---------|---------|
| `self.node_id` | — | 本節點穩定的 `node_id`。 |
| `self.address` | — | 別人存取本節點所用的位址。 |
| `self.ollama_port` | `11434` | 本節點的 Ollama 埠。 |
| `self.cluster_key` | — | 共享密鑰的網路 token。 |
| `discovery.mode` | `"gossip"` | `"gossip"`（向種子/廣播自述）、`"both"`（gossip + 靜態），或 `"static"`（僅種子清單）。 |
| `discovery.announce_interval_s` | `30` | 本節點多常推送一次自述。 |
| `discovery.peer_ttl_s` | `300` | 一筆記錄在沒有更新的情況下被信任多久。 |
| `discovery.max_peers` | `32` | 最多保留的對等節點記錄數。 |
| `discovery.broadcast_to` | `[]` | 額外的廣播目標，作為 `"host:port"` 字串；空 = 無。 |
| `discovery.probe_fallback` | `true` | 當某個對等節點的健康未知時，探測它的 `/metrics`。 |
| `routing.max_hops` | `2` | 點對點委派深度的上限。 |
| `routing.timeout_s` | `30` | 每個請求的總逾時。 |
| `routing.rate_per_minute` | `0` | 每個用戶端 IP 的請求上限；`0` = 停用。 |
| `peers[]` | `[]` | 靜態別名註冊表；`role` 可選，預設為 `"peer"`。 |

---

## 8. 疑難排解快速參考

| 症狀 | 可能原因 |
|---------|--------------|
| 對等節點顯示 `stale`，但程序還在跑 | `announce_interval_s` ≥ `peer_ttl_s`，或節點代理沒在跑。 |
| 對等節點顯示 `unavailable` | 它最近在某個請求上失敗，正在退避隔離視窗。 |
| `/v1/peers` 回傳 `401` | 非迴路綁定上的 `cluster_key` 錯誤或缺少。 |
| 閘道拒絕啟動 | `bind_host` 是非迴路，但 `api_key` 是空的。 |
| `node-x` 始終學不到叢集 | 種子連不上，或 `node-x` 的 `peers[]` 列了種子錯誤的 `gateway_port`。 |
| `generation` 幀被忽略 | 某個對等節點送了比已存還舊的 `generation`（延遲/失序的幀）。不是錯誤。 |
| 新節點沒被收編 | 既有節點的 `discovery.max_peers` 對新成員而言太小。 |
