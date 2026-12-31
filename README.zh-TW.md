# AIFabric

**面向本地模型任務的點對點路由器。**

> **語言:** [English](README.md) · [简体中文](README.zh-CN.md) · [繁體中文](README.zh-TW.md) · [日本語](README.ja.md)

AIFabric 將執行本地推論的機器接到同一個 OpenAI 相容端點。每台機器都是對等節點，報告自己的容量並接收請求。節點忙碌或離線時，路由器會嘗試下一個節點，只有明確設定雲端回退時才使用雲端服務。

把任意一個 OpenAI 相容用戶端指向任一節點，路由器就會把請求轉發給本節點或可用的對等節點。用戶端不必改程式碼，就能使用整張網路的運算資源。

![帶有並行准入的請求生命週期](docs/images/admission-flow.svg)

*路由完成後、呼叫後端之前檢查准入。限制以閘道行程計算；閘道不會在對等節點上預留容量。*

排隊中的聊天請求取得名額後會重新選擇路由。用戶端斷線時，閘道會移除佇列中的請求，或取消執行中的上游呼叫。若 Ollama 因達到 token 上限而停止，非串流回應與 SSE 都會傳回 `finish_reason="length"`。詳見[本機網路與模型測試](docs/socket-integration.md)。

## 它是什麼、不是什麼

- **與模態無關的網路。** 節點發現、路由、容錯移轉這些層級不在乎載荷是什麼——它們只搬*算了*。**第一種（也是 `0.2.0` 裡唯一的）已實作的載荷是文字 LLM 推論**，走 Ollama 與 OpenAI 相容的雲端廠商。影像、向量、語音後端尚未實作，接入它們屬於後續工作。
- **不是推論引擎。** AIFabric 自己不跑模型；它把請求路由到各節點背後的 Ollama 與雲端後端。
- **不是中心。** 沒有控制器。每台節點都是對等節點。

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)
[![CI](https://github.com/dreamnight16/aifabric/actions/workflows/ci.yml/badge.svg)](https://github.com/dreamnight16/aifabric/actions/workflows/ci.yml)

---

## 為什麼要這樣做

- **使用現有硬體。** 閒置 GPU 可以成為私有叢集中的另一條路由。
- **OpenAI 相容。** 直接相容你已經在用的 SDK、函式庫與工具。把 `aifabric` 塞進現有的 `base_url` 槽位就能用。
- **本地優先、隱私。** 在你明確委託給某個對等節點或雲端之前，你的提示一直待在自己的硬體上。
- **故障轉移。** 節點忙碌或不可用時，請求可以轉向其他健康節點；雲端回退需要明確設定。

---

## 快速開始

需要 Python 3.10+，以及每台要跑推論（文字 LLM 載荷）的節點上都裝一個本地的 [Ollama](https://ollama.com)。

```bash
# 1. 安裝套件（可編輯模式，從儲存庫根目錄）
git clone https://github.com/dreamnight16/aifabric.git
cd aifabric
pip install -e .

# 2. 產生節點設定
#    單一節點、只走迴路、免鑑權：
cp examples/config.single-node.yaml config.yaml
#    （或複製完整雙節點範本再填：）
# cp examples/config.example.yaml config.yaml
#    單一節點用原樣設定即可跑。組網的話，把 `gateway.bind_host` 改成本節點可被
#    存取的位址、設一個非空的 `gateway.api_key`，再設 `self.cluster_key`
#    —— 參見 examples/config.example.yaml。

# 3. 在本節點啟動閘道（路由 / OpenAI 端點）
aifabric serve

# 4. 在每台要加入網路的節點上執行代理（announce + 指標常駐程式）
aifabric agent
```

`aifabric serve` 預設把 OpenAI 相容閘道綁在 `127.0.0.1:4000`。`aifabric agent` 在 `127.0.0.1:9888` 啟動每節點的遙測常駐程式（它的 `/metrics` 就是對等節點檢查 GPU/負載用的）。閘道的維護迴圈才是真正向種子節點廣播本節點的部分，所以只要在第二台機器上跑 `aifabric serve`，它足以成為可被發現的節點（見[對等節點模型](#對等節點模型)）。

### CLI 參考

| 指令 | 用途 |
|---------|---------|
| `aifabric serve` | 在本節點執行路由/閘道 |
| `aifabric agent` | 在本節點執行 announce/指標常駐程式 |
| `aifabric peers` | 列出閘道目前認識的對等節點 |
| `aifabric models` | 列出整張網路裡可用的模型 |

---

## 對等節點模型

每台節點角色都相同——沒有指定的「中心」。一台節點跑兩個行程：

1. **閘道**（`aifabric serve`，埠 `:4000`）——暴露 OpenAI API、對請求分類、建路由計畫、分派到目標節點、處理容錯移轉。
2. **節點代理**（`aifabric agent`，埠 `:9888`）——每節點的遙測常駐程式，回應對等節點的探測：它的 `/metrics` 上報該節點的 GPU 使用率/記憶體與它能提供的模型。

一個請求這樣流過閘道：

1. **分類**——提示被確定性關鍵字/評分啟發式映射到任務型態（`simple`、`coding`、`code_debug`、`reasoning`、`agent`、`general`）。模型輔助的分類通道（`routing.classify_with_model`）聲明了但**還沒接上**——分類器目前一律基於關鍵字（見[目前的限制](#目前的限制)）。
2. **選目標池**——任務型態決定由哪些節點/模型來接手（比如瑣碎請求用一個小本機模型，數學證明用推理模型）。
3. **分派**——閘道透過 HTTP 呼叫自己或某個對等節點。
4. **容錯移轉**——如果目標當機或飽和，請求就切到下一個候選，再到設定的 `cloud.order` 裡的雲端廠商。

對串流來說有兩個安全性質很重要：一條串流只在**吐出第一塊之前**才切換。一旦閘道已經對用戶端送出第一個 token，它就鎖定在那條來源上了——用戶端沒法倒回一個還沒寫完的 SSE 串流，所以在中途做串流內容錯移轉是刻意避免的。雲端廠商也走同一條串流路徑：OpenAI 相容與 Anthropic 的 SSE 逐塊轉換，不會壓成單一合成區塊。

---

## 單一節點範例

最簡單的網路就是一台節點對著自己的本機 Ollama 說話。這對應隨附的 `examples/config.single-node.yaml`：

```yaml
gateway:
  bind_host: 127.0.0.1
  port: 4000
  api_key: ""            # 任何非迴路綁定都必需
  cors_origins: ["*"]    # 預設是萬用字元；請限制為你用戶端的來源
  extra_system_prompt: ""

self:
  node_id: ""             # 留空 -> 產生一個 UUID 並持久化一次
  name: node-a
  address: 127.0.0.1      # 別人存取這台節點用的主機（這裡用你的 Tailscale IP）
  gateway_port: 4000
  ollama_port: 11434
  metrics_port: 9888
  cluster_key: change-me
  models:
    default: qwen3.5:9b
    simple:  qwen3.5:4b
    reasoning: deepseek-r1:14b

peers: []                 # 單一節點：暫時沒有要廣播的

routing:
  classify_with_model: false
  max_attempts: 3
  max_hops: 4
  timeout_s: 30

classify:
  locale: en
  keyword_file: ""
```

然後完全像你對 OpenAI 那樣跟它對話：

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

`model: "auto"`（預設值）讓 aifabric 自己挑模型。請求帶上 `stream: true` 就能取得一段 `chat.completion.chunk` 物件的 SSE 串流，形狀與 OpenAI 一致。

---

## 雙節點範例

再加一台也跑 Ollama、`aifabric serve`、`aifabric agent` 的機器——這裡叫它 `node-b`——並給每台節點一個指向對方的 `peers` 條目。節點 A 的 `config.yaml`：

```yaml
gateway:
  bind_host: <node-a-host>      # 必須是對等節點撥接用的位址（如 Tailscale IP），
                                # 不能是 127.0.0.1——否則跨節點路由不作用
  port: 4000
  api_key: <node-a-api-key>     # 因為 bind_host 不是迴路，所以必需
  cors_origins: ["*"]
  extra_system_prompt: ""

self:
  node_id: node-a
  name: node-a
  address: <node-a-host>        # 節點 b 如何存取到節點 a（Tailscale/主機名）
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
    address: <node-b-host>      # 從節點 a 可存取的完整主機名或 IP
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
  broadcast_to: []              # 明確的「host:port」目標，向外廣播
```

節點 B 的 `config.yaml` 與之對稱，`self.node_id` 設為 `node-b`，`peers` 裡只寫 `node-a`。`discovery.mode` 設成 `gossip` 時，每台節點週期性推送自己的自述、也接受別人的廣播，所以網路在沒有控制器的情況下也能自己保持飽滿。任何超過 `peer_ttl_s` 視窗的對等節點都會被淘汰。

一個通常由 node-b 提供的模型請求，會跨線路送到 node-b：

```bash
curl http://node-a:4000/v1/chat/completions \
  -d '{"model": "auto", "messages": [{"role": "user", "content": "Write a quicksort in Rust."}]}'
```

如果 node-b 當機或它的 GPU 忙，閘道就回退到計畫裡剩下的部分——包括雲端，只要 `cloud.enabled: true`。

---

## 端點

### 閘道（`aifabric serve`，預設 `:4000`）

| 方法 | 路徑 | 說明 |
|--------|------|-------------|
| `POST` | `/v1/chat/completions` | OpenAI 相容的對話補全（串流與非串流） |
| `POST` | `/v1/completions` | OpenAI 相容的舊版補全 |
| `GET`  | `/v1/models` | 整張網路可用的模型（需 `api_key`） |
| `GET`  | `/v1/metrics` | 請求/錯誤計數、准入快照與節點快照（需 `api_key`） |
| `GET`  | `/health` | 閘道存活探測（免鑑權） |
| `GET`  | `/status` | 閘道、節點、路由健康總覽（需 `cluster_key`） |
| `GET`  | `/v1/peers` | 本閘道目前認識的對等節點（需 `cluster_key`） |
| `POST` | `/v1/announce` | 收取一個對等節點自述（需 `cluster_key`）；回傳 `200 {"ok": true, ...}` |

### 節點代理（`aifabric agent`，預設 `:9888`）

| 方法 | 路徑 | 說明 |
|--------|------|-------------|
| `GET`  | `/metrics` | 每節點遙測（GPU 使用率/記憶體、模型）。除非綁迴路且沒設 key，否則需 `cluster_key`。 |
| `GET`  | `/health` | 節點代理存活探測（免鑑權，最小化） |

錯誤以 OpenAI 風格的信封回傳，配標準狀態碼——`401` 表示壞/缺 `api_key` 或 `cluster_key`，`429` 表示命中速率限制，`413` 表示請求主體過大，`502` 表示後端失敗，`503` 表示准入失敗（佇列滿時 `server_busy`，等待逾時時 `queue_timeout`）或計畫裡沒有目標能完成該請求。

---

## 非標準欄位

aifabric 保持與 OpenAI 線上相容，並給請求/回應載荷加了幾個選用欄位。

**請求——`ChatCompletionRequest`：**

| 欄位 | 型態 | 含義 |
|-------|------|---------|
| `task` | `string` | 完全覆蓋分類。取值 `simple`、`coding`、`code_debug`、`reasoning`、`agent`、`general` 之一。跳過啟發式分類器。 |
| `prefer` | `string` | 明確指定目標節點或模型，比如節點 id、`"primary"`、`"backup"`、像 `"9b"` 這樣的模型大小標籤，或某個具體模型名。繞過路由啟發式。 |

推理後端回傳的欄位也照樣可見：

- `reasoning_content`——當所服務的模型吐出一段推理軌跡時，它會跟著被回傳的 `message`（以及串流的第一個 `delta`）一起出現，用戶端可以視需要顯示或拋棄。

`task` 和 `prefer` 適合由外部路由邏輯決定分派、不依賴內建啟發式的場景；不設定它們就使用自動分類器與路由器。

---

## 如何加入一個對等節點

有兩種把節點帶進網路的方式：

1. **明確 `peers[]` 條目。** 在節點 `config.yaml` 裡加一塊：

   ```yaml
   peers:
     - node_id: node-c
       address: <node-c-host>
       gateway_port: 4000
       ollama_port: 11434
       metrics_port: 9888
       role: primary            # 選用
       cluster_key: shared-mesh-secret
   ```

   然後在新節點上跑 `aifabric serve` 和 `aifabric agent`。新節點必須用同一個 `cluster_key`，這樣它的 announce/peers 呼叫才能通過鑑權。

2. **自動發現。** 把 `discovery.mode` 設成 `gossip`（或 `both`），讓節點每隔 `announce_interval_s` 向 `peers[]` 種子（外加任何 `broadcast_to` 的 `"host:port"` 目標）廣播自己，並且每台節點在 `peer_ttl_s` 內追蹤對等節點，超過就當作過期淘汰。`static` 模式只用 `peers[]` 種子清單，不送任何廣播流量。

用任意一台節點上的 `aifabric peers` 驗證網路是否已飽滿。

---

## 設定與安全

- **`api_key`** 在 `gateway` 裡、只要 `bind_host` 不是 `127.0.0.1`/`::1` 就**必需**。預設綁定是迴路，那裡空 key 也可以。
- 對等節點和每個 `peers[]` 條目裡的 **`cluster_key`** 用來給 announce/peers 通訊做鑑權；key 不一致就會被拒絕。
- **雲端憑證從不存放**在 `config.yaml`。每個雲端廠商從 `provider.api_key_env` 指定的環境變數裡讀 key（如 `ANTHROPIC_API_KEY`、`DEEPSEEK_API_KEY`、`KIMI_API_KEY`）。
- 永遠不要提交 `config.yaml` 或任何 `.env`。儲存庫忽略這兩者。
- **速率限制預設關閉**，啟用時（`routing.rate_per_minute`）是*每個直接用戶端主機*一個桶。路由器刻意**不信任** `X-Forwarded-For`——那是一個用戶端能偽造的標頭——所以放在反向代理後面時，所有用戶端共用一個桶。若需要按使用者額度，請在前面加一個按用戶端的限流器。
- **有界准入預設關閉**；將 `routing.max_inflight` 設為大於 0 可限制本閘道行程內同時派送到後端的請求數。最多 `routing.max_waiters` 個請求依 FIFO 等待 `routing.queue_timeout_s` 秒；佇列滿回傳 `503 server_busy`，等待逾時回傳 `503 queue_timeout`。串流回應在串流結束、用戶端斷線或取消前一直持有槽位。這是**行程內限制，不是叢集配額**：對等目標由閘道直接連線，本閘道不會在對等節點上預留容量。
- 請求主體上限 8 MiB（超過回傳 `413`），在任何解析之前強制執行。

隨附範本是 `examples/config.single-node.yaml`（迴路、免鑑權——最快的試用方式）和 `examples/config.example.yaml`（完整雙節點、佔位憑證範本）。每個設定都記錄在 [`docs/config-reference.md`](docs/config-reference.zh-TW.md)。

---

## 目前的限制

aifabric 是 `0.2.0`。以下設定欄位在 schema 中宣告並帶預設值，但執行期不會讀取，開啟無效。完整清單見 [`docs/config-reference.md`](docs/config-reference.zh-TW.md) 的「尚未實作的欄位」表格：

- `discovery.probe_fallback`——聲明了；對等節點的健康直接從設定裡信（`assume_available_when_unknown`），不送 `/metrics` 探測。
- `routing.classify_with_model`、`routing.prefer_hint`、`routing.timeout_s`——聲明了，沒讀。實際對外逾時是 `backends.HTTP_TIMEOUT`。
- `classify.locale`、`classify.keyword_file`——聲明了，沒讀；分類器內建中文+英文關鍵字表。
- `gateway.max_request_tokens`——聲明了，沒強制。
- 未知模型的請求回傳 `503`（沒有後端相符），而不是 `404` `ModelNotFound`——`errors.py` 裡的型別化錯誤存在，但從未被拋出。

准入上限是生效的，但刻意只作用於本行程：它是行程內保護，不是叢集配額，也不在對等節點上預留容量。

---

## 文件

詳細指南在 [`docs/`](docs/)：

- [`docs/config-reference.md`](docs/config-reference.zh-TW.md) —— 每個設定欄位，含預設值
- [`docs/architecture.md`](docs/architecture.zh-TW.md) —— 設計：對等節點、無中心
- [`docs/peer-discovery.md`](docs/peer-discovery.zh-TW.md) —— 節點如何互相發現與忘記
- [`docs/security.md`](docs/security.zh-TW.md) —— 安全契約與威脅模型
- [`docs/setup-generic.md`](docs/setup-generic.zh-TW.md) —— 跨平台多節點安裝
- [`docs/socket-integration.md`](docs/socket-integration.md) —— 真實 socket 的准入/SSE 測試及其邊界（英文）

本文檔是起點。

## License

MIT——見 [LICENSE](LICENSE)。
