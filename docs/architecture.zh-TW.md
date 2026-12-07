# AIFabric — 架構

> **語言:** [English](architecture.md) · [简体中文](architecture.zh-CN.md) · [繁體中文](architecture.zh-TW.md) · [日本語](architecture.ja.md)

> 本文是為一個 OpenAI 相容、**去中心化的 AI 算力網路**所寫的目標層級架構。每台節點都是對等節點：它在本機跑推論、廣播自己的容量、把請求路由給自己或任何其他節點、在節點之間容錯移轉之後再兜底到雲端，而這一切都不需要任何中央協調器。

本文描述的是系統的**預期設計**。凡是已經實作的部分，名稱都對照實際介面；凡是以後要達到的行為，都寫成設計目標，讓實作可以拿來對照衡量。下面的所有位址、模型名稱與拓撲都只是文件用的示意取值——請換成你自己的。

---

## 1. 這個系統是什麼

AIFabric 把叢集裡每台機器都當成地位相等的成員。沒有「領導」節點、沒有控制面代理，也沒有集中的對等節點資料庫。一台節點能扮演的兩個角色，其實是同一個角色從兩個面向來看：

- **推理主機**——本機的 Ollama 引擎加上每節點的遙測常駐程式（`aifabric.agent.create_agent_app`，透過 `aifabric agent` 執行），它的 `:9888/metrics` 把這台節點的即時容量回報給前來探測它的節點。
- **路由器 / 閘道**——OpenAI 相容的入口（`aifabric serve`），負責對進來的請求做分類並挑選目標。

因為一台節點**同時**跑兩者，它就能自己服務請求，或是轉發給任何廣播說自己更合適的節點。對稱是關鍵性質：擁有 `9B`、`4B` 與推理模型的機器，正是彼此做路由決策的那些機器。沒有任何特權節點會因為故障而拖垮整個叢集。

### 1.1 埠與端點（固定的契約）

| 元件 | 埠 | 用途 |
|-----------|------|---------|
| 閘道 | `:4000` | OpenAI 相容 API：`/v1/chat/completions`、`/v1/completions`、`/v1/models`、`/v1/metrics`，加上 `/health`、`/status`、`/v1/peers`、`/v1/announce` |
| 節點代理 | `:9888` | 每節點遙測：`/metrics`（受叢集金鑰保護）、`/health`（開放）——對等節點探測這些來判斷存活/GPU |

### 1.2 行程模型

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

`aifabric serve` 與 `aifabric agent` 在同一台主機上是**兩個分開的行程**。其一可以單獨執行（純代理只跑 `serve`；純貢獻者只跑 `agent`），但完整的對等節點會兩個都跑。

---

## 2. 拓撲——對等節點，沒有中心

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

每一條邊上的一切都是對稱的：每個箭頭都存在於兩個方向，沒有任何節點獲得特權排程。節點 A 有推理模型，所以它是 `REASONING` 任務的偏好目標——但那是 A 自己的代理所聲明、並被其他節點快取的*能力*，不是協調器硬派下來的角色。

### 2.1 「對等節點」是什麼意思

對等節點，就是任何滿足以下條件的節點：

1. 在本機的**節點表**裡（由設定中的 `peers[]` 播種、經由廣播式 gossip 學到，或是以 `self.node_id` 代表的節點自己）。
2. 最近被看到過，也就是距離它上次廣播還在 `peer_ttl_s` 之內。
3. 不在故障回退的隔離視窗內。

一台最近讓請求失敗的節點，會被登錄處的回退機制隔離，之後才重試。

---

## 3. 發現

發現是**分層且完全本機**的——沒有單一權威。每一層要不是為節點表播種，就是為它更新。節點表是快取，永遠不是由另一台節點擁有的真相來源。

### 3.1 自己

節點永遠知道自己。`self.node_id` 定義本機身分；其他節點存取它所使用的位址與埠是 `self.address` / `self.gateway_port` / `self.ollama_port`。這保證一台節點就算從未跟任何其他節點說過話，也永遠能路由給自己。

### 3.2 種子

YAML 設定裡的 `peers[]` 是啟動清單：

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

種子提供第一次接觸的點。第一次交換之後，種子身上沒有任何東西是權威的——種子只是新節點摸索進門的方式。

### 3.3 廣播式 gossip

每台節點的閘道維護迴圈會定期把它的自述——模型、GPU 使用率/可用顯示記憶體、位址——POST 到它所認識的每個節點的 `/v1/announce` 端點（種子 `peers[]` 與任何 `broadcast_to` 目標）。節點代理本身是被推播的一方，不是推播方：對等節點探測它的 `:9888/metrics` 取得容量。**閘道**對外暴露 `/v1/announce`，讓其他節點可以直接向它發表。

兩個性質讓這成為 gossip 而非登錄處：

- **廣播會對本機節點集合進行多播**，受到 `discovery.broadcast_to` 約束、以 `discovery.max_peers` 為上限。節點會轉發它聽到的東西，於是知識會在叢集裡擴散開來。
- **廣播是自述，不是推到資料庫。** 接收方只更新本機快取項目。它*不會*成為其他節點狀態的中繼站。

流程：

```
peer A (gateway) --- POST /v1/announce {id,addr,cap} --> peer B gateway
                                                        │ upsert local cache
peer B gateway --- forwards announce (bounded) -------> peer C
```

### 3.4 存活時間

每個快取項目帶著 `last_seen`。任何比 `peer_ttl_s` 還舊的項目都會從候選集合中剔除（即使它的位址還留在設定裡，也不再路由給它），免得一台死掉的節點累積出「熟悉感」。`announce_interval_s` 是節點多久重新廣播一次，而 `peer_ttl_s` 必須是它的小倍數，這樣存活狀態才夠新鮮。

### 3.5 探測

節點把對等節點升格為候選之前，會先**探測**它：

- GET `:9888/health` → 存活狀態。
- GET `:9888/metrics`（帶版本的 JSON）→ 容量快照，包括 GPU 使用率與可用顯示記憶體百分比，以及該節點實際服務的模型清單。

探測失敗會在節點登錄處把該節點標成故障（`PeerRegistry.mark_failed(node_id)`），並在一個回退視窗內壓制它。回退可以防止一個忽上忽下的節點反覆擾動候選清單。

---

## 4. 路由決策——在每台節點上本機做出

`aifabric serve` 接收請求並產生一個**排序好的目標清單**。決策完全在本機：它只使用這台節點快取的節點表、這台節點的分類器、這台節點的政策。沒有任何往返去詢問別處的排程器。

### 4.1 順序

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

### 4.2 為候選清單排序

對一台本機節點而言，目標清單依照以下順序建構：

1. **自己**——如果本機 Ollama 有服務符合任務的模型，而且本機 GPU 不忙。本地優先，因為成本最低。
2. **其他節點**——由一個評分函式排序，給予以下項目獎勵：
   - 滿足分類出的 `TaskType` 的模型（`REASONING`/`CODE_DEBUG` 用的推理模型），
   - 高可用顯示記憶體 / 低使用率（來自帶版本的 `/metrics`），
   - 觀察到的低延遲 / 最接近的心跳。
3. **任何擁有所請求模型的節點**，作為較寬鬆的匹配。
4. **雲端**——`cloud.enabled`，按 `cloud.order` 給出的順序注入，或透過 `cloud.delegate`（轉發給一個自行處理路由的代理）。

`routing.max_attempts` 限定嘗試多少個目標；`routing.max_hops` 限定一個請求最多能轉發經過多少個閘道（請求裡的跳數計數器可以防止轉發迴圈）。

### 4.3 任務型態與模型的對應（示意）

分類器（`TaskType`）與每台節點服務的模型共同驅動這個對應。底下的示意容量只是佔位；真正的部署會依每台節點實際的 Ollama 模型來指定：

| TaskType | 意圖 | 目標模型（示意） |
|----------|--------|-----------------------|
| `simple` | 快速的事實查詢 / 重新命名 / 錯字 | 小模型 |
| `coding` | 一般的程式工作 | 中型模型 |
| `code_debug` | 深層堆疊追蹤 / 微妙 bug | 推理（中型） |
| `reasoning` | 數學 / 證明 / 圖論 / DP | 推理模型 |
| `agent` | 多步驟工具使用 | 中型模型 |
| `general` | 預設 | 中型模型 |

用戶端可以用兩個非標準請求欄位（`schemas.py`）**覆寫**啟發式規則：`task`（強制某個 TaskType）與 `prefer`（強制某個特定目標——例如模型名稱、`"backup"`、`"primary"`、`"4b"`）。這就是「第四層路由器」或測試工具如何確定性地固定一個決策。

### 4.4 本機 GPU 感知的降序

`gpu.is_busy()` 取樣本機加速器。它使用**遲滯**（分開的高/低門檻），所以忙碌/閒置的切換不會在邊界上來回震盪，而且它永遠只*降低自己*。讀取失敗時它也絕不把負載送到別處——如果取樣失敗，節點就假定自己不忙，繼續把請求留在本地，而不是無端卸載出去。

### 4.5 有界准入與背壓

准入在鑑權、請求驗證和路由之後、`run_chat` / `run_stream` 接觸後端之前檢查。預設關閉（`routing.max_inflight: 0`）。啟用後，閘道行程內最多有 `max_inflight` 個請求持有槽位；最多再有 `max_waiters` 個請求依 FIFO 等待槽位，每個請求最多等 `queue_timeout_s` 秒。等待佇列滿回傳 `503 server_busy`；等待逾時回傳 `503 queue_timeout`。

槽位屬於整個回應，而不是某一次後端嘗試：串流回應持有槽位直到串流結束、用戶端斷線或請求取消；非串流回應持有到 `run_chat` 回傳；舊版 `/v1/completions` 處理函式在其直連 Ollama 呼叫期間也持有同一租約。釋放是冪等的，並且直接把槽位交給最老的等待者，等待者不需要和新到的請求競爭。全部狀態都在事件迴圈上，不用全域鎖序列化請求處理。

這個限制是**每個閘道行程**的，不是叢集配額。閘道把對等目標直接派發到該節點的 Ollama 端點，而不是經過對方的閘道，所以接收節點自己的 `max_inflight` 不適用於這次呼叫，本閘道也不在對等節點上預留容量。若需要整張網路的統一上限，請在前置代理或部署層做限制。

---

## 5. 一吐出第一個區塊就提交的容錯移轉

串流回應是困難的部分。一個已經收到 `data: {...}` 的用戶端無法倒回，所以一旦有完成內容的位元組交了出去，aifabric 就**提交**給那個目標。

### 5.1 非串流（`run_chat`）

排序好的目標清單會依序走完。節點上可重試的傳輸錯誤（`httpx.HTTPError`、`BackendError`、`OSError`）會把那個 `node_key` 標成失敗，然後移到下一個候選。轉譯層裡真正的 bug——`ValueError`、schema 不符——**不會**被當成「節點掛了」；它會大聲地傳播出去（`→ 500`），因為在另一台節點上默默重跑一個壞請求會掩蓋掉缺陷。如果所有候選都失敗，用戶端會拿到 `NoBackendAvailable` 錯誤。

### 5.2 串流（`run_stream`）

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

這個約定恰好是三條規則：

1. 目標只能在**第一塊之前就失敗**時被跳過。
2. 一旦 `started` 為真且已經產出一塊，失敗就是致命的並會被重新拋出——絕不會有默默的串流中途切換。
3. 雲端目標與 Ollama 走同一條串流路徑（`cloud_stream`）：OpenAI 相容與 Anthropic 的 SSE 逐塊轉換。雲端目標只要在第一塊之前失敗（連線、非 2xx、空流），仍然會被跳過。

這就帶來**第一字節之前的容錯移轉、第一字節之後的穩定**。

---

## 6. 遙測流程——沒有中心

沒有要抓取的 Prometheus/收集器/管理器。每台節點同時是生產者與消費者。

- **生產者：**每台節點代理暴露 `:9888/metrics`（帶版本的 JSON，例如 `/metrics?version=1`）與 `/health`。節點是從閘道的維護迴圈**廣播**自己（`POST /v1/announce`），而不是從代理廣播。
- **消費者：**一台*路由*節點會在需要時才拉取那些端點——在探測時、把節點升格為候選前。它不會對每個節點維持一條長命的收集管線。

後果：

- **拉取，而不是推播彙總。** 路由器用的指標是按需抓取的，所以在決策當下資料只有幾秒舊，也沒有需要擴充的中央時間序列。
- **故障隔離。** 如果某台節點的代理掛了，只有那台節點的遙測熄滅；其他每台節點照常路由。沒有任何匯流端的故障能讓整張組網停擺。
- **節點表就是共享狀態，而且它是靠 gossip 複製的，不是被協調的。** 每台節點擁有自己的副本，並從中重新推出決策。沒有從主讀取的機制。

```
      (no central collector; each arrow is a lazy pull or a self-report)
   A:9888/metrics ◄────────────┐ (pull at probe time)
      ▲                       ├──► B:4000 (router)
      └──► B:9888/metrics ◄────┘
```

---

## 7. 安全態勢

安全是強制且沒得商量的。

- **API 金鑰**對任何非迴路的綁定都是必需的。預設綁定是 `127.0.0.1`；如果把 `gateway.bind_host` 改成非迴路的介面，就必須有 `gateway.api_key`，否則閘道拒絕啟動。用戶端在 `/v1/*` 上以 Bearer token 提供它。
- **叢集金鑰**用來鑑權對等節點控制面。`peer.cluster_key` 與 `peers[]` 中每個條目的 `cluster_key` 必須一致；`/v1/announce` 與 `/v1/peers` 會驗證它。叢集金鑰不符或缺失的節點，不會被信任參與 gossip。
- **雲端金鑰只從環境讀取。** `provider.api_key_env` 指名一個環境變數（例如 `ANTHROPIC_API_KEY`、`DEEPSEEK_API_KEY`、`KIMI_API_KEY`）。沒有任何廠商金鑰可以出現在 YAML 設定裡。這個套件拒絕從磁碟讀取雲端憑證。
- **永遠不要提交機密。** 所有設定都以隨附的設定範本（`config.example.yaml`、`config.single-node.yaml`）形式釋出；真正的金鑰放在環境變數裡。

---

## 8. 實例——跨節點規劃一個 `REASONING` 任務

叢集裡有三台對等節點。位址只是文件範圍的示意。

| 節點 | 服務 | GPU 狀態 | 備註 |
|------|--------|-----------|-------|
| A | small、mid，加推理模型 | 閒置 | 推理節點 |
| B | small、mid | **忙碌**（高使用率） | 比較不想接負載 |
| C | small、mid | 閒置 | 備援 |

設定草圖（符合所述 schema）：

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

### 步驟 1——分類

用戶端呼叫節點 A 的閘道：

```
POST /v1/chat/completions
{ "model": "auto",
  "messages": [{"role":"user","content":"证明这个动态规划的正确性, 并给出复杂度分析"}],
  "stream": true }
```

因為 `classify_with_model` 關閉，而提示裡含有動態規劃 / 證明 / 複雜度的關鍵字，本機分類器回傳 `REASONING`。（用戶端也可以改設 `"task": "reasoning"` 來強制。）

### 步驟 2——建構排序好的候選清單（全在節點 A 上）

- **自己（A）：**有推理模型；本機 GPU *閒置* → 不降序。排第一。
- **節點 B：**只有 small/mid；而且它的指標顯示**高使用率** → 被容量項懲罰；也缺少推理模型。
- **節點 C：**只有 small/mid；GPU 閒置但沒有推理模型 → 只是寬鬆匹配。

A 上的排序清單：`[A(reasoning), C(mid), B(mid), cloud(...)]`——以 `max_attempts = 3` 為上限，所以只有在三台節點都失敗時才會嘗試雲端。

### 步驟 3——以一吐出第一塊就提交的方式分派

`run_stream` 從目標 A（自己）開始。Ollama 打開串流，隨著第一塊 `data:` 發出，`started` 變成 **true**——節點 A 現在被提交了。補全內容串流回用戶端。基於安全，回應**不帶任何拓撲標記**——那些會暴露是哪台實體節點服務了請求的 `node`/`backend`/`system_fingerprint` 欄位刻意省略（見 [security.zh-TW.md](security.zh-TW.md)）。

### 步驟 4——容錯移轉分支（實際會有何不同）

假設換成 A 自己的推理模型載入失敗，而且在任何一塊之前*就*回傳了 `httpx.HTTPError`。然後：

1. `registry.mark_failed("a")` 把 A 記為故障，並在固定的回退視窗內隔離它。
2. 因為 `started` 仍然是 false，迴圈會**落到底下**的下一個候選 C。
3. 探測 C 的 `:9888/health`；它是健康的；記下它的 `:9888/metrics` 快照（閒置、無推理模型）；在 C 上打開串流。C 成為被提交的目標，用戶端從 C 取得有效的串流。

如果 C 也失敗，迴圈就會試 B，最後才是雲端。如果 B 的本機 GPU 忙，那是 B 的*決定*——當請求落到 B 上，B 會依自己的政策重新路由，遵守 `max_hops = 2`，讓被轉發的請求不會迴圈。

### 結果

```
client ──(1) classify REASONING──► A
                                   │ (2) order targets: [A, C, B, cloud]
                                   │ (3) try A ──first chunk──► COMMIT
                                   │      (A serves it locally)
                                   ▼
                              chunks stream to client
```

---

## 9. 這跟匯聚-放射（hub-and-spoke）路由器有何不同

| 能力 | 匯聚-放射路由器 | aifabric（去中心化） |
|------------|----------------------|-------------------------|
| **控制面** | 中央協調器指示放射端 | 沒有協調器；每台節點自己決定 |
| **節點登錄處** | 中央資料庫 / 管理器是唯一的真相來源 | gossip + TTL + 種子；每台節點擁有一個快取 |
| **遙測** | 放射端推向集中收集器；中心掛了它就暴露在風險中 | 每台節點代理暴露指標；路由器**拉取**。沒有會故障的中心 |
| **路由決策** | 中央排程器分派工作 | 每台節點本機分類並排序自己的目標清單 |
| **中心故障** | 叢集退化：所有路由停止 | 只有那台節點停下；所有其他節點繼續路由，它的負載被重新吸收 |
| **入口** | 一切流經中心 | 任何節點都是有效的入口；所有節點都是對等的 |
| **規模建構** | 擴充中心，再加放射端 | 加節點；組網靠 gossip 成長，沒有要擴充的中央容量 |
| **節點資訊狀態** | 權威，但集中在單一來源 | 靠 gossip 最終一致，但有韌性且本機 |

匯聚-放射路由器優化的是單一玻璃窗格的集中控制，代價是單一故障點與中央熱點。aifabric 優化的是**自主性與存活能力**：任何節點都能當入口、任何節點都能承接請求，叢集的知識靠 gossip 複製而不是協調。

---

## 10. 模組地圖

Python 套件（`aifabric/`）把上面的各項職責組織起來：

| 模組 | 職責 |
|--------|----------------|
| `config` | 載入並驗證 YAML（`gateway`、`self`、`peers[]`、`discovery`、`cloud`、`routing`、`classify`）；執行迴路/api_key/cluster_key 的安全規則 |
| `peers` | 節點登錄處：自己 + 種子 + gossip 更新 + TTL 淘汰，加上存活狀態（`is_available`）與 `mark_failed` 回退狀態 |
| `routing` | 建構排序好的目標清單（分類 → 容量排序 → 上限） |
| `backends` | `Target` 模型與傳輸：`ollama_stream` / `ollama_typed` / `cloud_stream` / `cloud_chat` |
| `classify` | 提示 → `TaskType` 啟發式（可選的模型通道） |
| `errors` | `BackendError`、`NoBackendAvailable`，以及可重試與 bug 的區別 |
| `schemas` | OpenAI 相容的請求模型 + `task` / `prefer` 覆寫 |
| `fallback` | 目標清單執行器：`run_chat` 回退 + `run_stream` 一吐第一塊即提交 |
| `gpu` | 本機 GPU 忙碌取樣（帶遲滯）；只降低自己 |
| `app` | ASGI 閘道：`/v1/*`、`/health`、`/status`、`/v1/peers`、`/v1/announce` |
| `cli` | `aifabric serve` / `agent` / `peers` / `models` |

每節點的遙測常駐程式位於 `aifabric/agent.py`（`create_agent_app`），暴露 `:9888` 的介面（`/metrics`、`/health`）。`:4000` 上的路由器應用暴露 OpenAI API 加上節點交換介面（`/v1/announce`、`/v1/peers`），而它的維護迴圈才是推播本節點自述的地方。

---

## 11. 設計不變量

要讓架構正確，這些性質必須成立：

1. **對稱性。** 沒有節點擁有其他節點沒有的角色。誰都能服務或路由。
2. **本機決策。** 路由永遠不需要對遠端權威做同步提問；目標清單可以從本機節點表算出來。
3. **無中央狀態。** 節點表靠 gossip + TTL 複製，永遠不被協調。一台節點只要有自己的設定就能自給自足。
4. **開始後就提交。** 串流回應一旦送出第一塊，就絕不重新指向。
5. **安全先於便利。** 非迴路綁定需要 API 金鑰；叢集金鑰鑑權節點介面；雲端憑證只從環境取得。
6. **暫時性傳輸與故障的可區辨性。** 可重試的傳輸錯誤會落到下一個目標；轉譯/邏輯 bug 則大聲浮現，而不是被默默當成「節點故障」掩蓋掉。
7. **帶有安全性的本地偏置。** 除非自己的 GPU 真的忙，否則節點把負載留在本地；取樣失敗時也絕不卸載。
8. **有界的成長。** gossip 有上限（`max_peers`、`broadcast_to`）、跳數有上限（`max_hops`）、嘗試次數有上限（`max_attempts`），過期的節點則由 `peer_ttl_s` 淘汰。
