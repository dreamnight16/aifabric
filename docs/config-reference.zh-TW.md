# 設定參考

> **語言:** [English](config-reference.md) · [简体中文](config-reference.zh-CN.md) · [繁體中文](config-reference.zh-TW.md) · [日本語](config-reference.ja.md)

`aifabric` 從明確的 `AIFABRIC_CONFIG` 路徑、或工作目錄裡的 `config.yaml` 讀取 YAML 設定（JSON 也可以），否則退回內建預設值。下面每個欄位都對應到 `aifabric/config.py` 裡的 Pydantic schema——兩者永不脫節（這裡存在的欄位，那邊也存在，反之亦然）。

隨附的範本只有 `examples/config.single-node.yaml`（迴路、免鑑權——最快的試用方式）和 `examples/config.example.yaml`（雙節點、佔位的憑證/位址值）。

## 閘道

| 欄位 | 型態 | 預設值 | 含義 |
|-------|------|---------|---------|
| `bind_host` | `str` | `127.0.0.1` | OpenAI 相容路由監聽的位址。綁定非迴路值**需要**非空的 `gateway.api_key`（或 `AIFABRIC_API_KEY` 環境變數），否則節點拒絕啟動。 |
| `port` | `int` | `4000` | `/v1/*` 路由介面的埠。 |
| `api_key` | `str` | `""` | 用戶端透過 `Authorization: Bearer` 提供的金鑰。迴路可以留空；非迴路則必需。 |
| `api_key_env` | `str` | `AIFABRIC_API_KEY` | 當 `api_key` 為空時查詢的環境變數（執行期後備）。 |
| `cors_origins` | `list[str]` | `["*"]` | 允許的 CORS 來源。也接受逗號字串（`"*"` 或 `"a,b"`）。預設是萬用字元——公開發佈時請限制它。 |
| `extra_system_prompt` | `str` | `""` | 附加到所有經過本節點的系統提示字串前綴。 |
| `max_request_tokens` | `int?` | `null` | 保留（尚未強制）。 |

## Self（本節點）

這裡聲明 `self` 可達的服務埠及能力。欄位表見「對等節點」段落——`self` 只是形狀相同的 `PeerConfig`。

## 對等節點

`peers[]` 下的每個條目都是一個 `PeerConfig`。`self` 使用相同的形狀。

| 欄位 | 型態 | 預設值 | 含義 |
|-------|------|---------|---------|
| `node_id` | `str` | `""` | 穩定的 UUID。在 `self` 上留空 → 產生一個並持久化到 `.aifabric-state.json`。 |
| `name` | `str` | `""` | 在 `/v1/peers` 顯示的人類標籤（主機名），也用作路由標籤。 |
| `address` | `str` | `127.0.0.1` | 其他人存取本節點用的主機/IP（不含 scheme）。對 `self` 而言，是你想讓對等節點撥接的 overlay/公開位址。 |
| `gateway_port` | `int` | `4000` | 本節點路由（`:v1`）的埠。 |
| `ollama_port` | `int` | `11434` | 本節點本機 Ollama 的埠。 |
| `metrics_port` | `int` | `9888` | 本節點遙測代理的埠。 |
| `role` | `str?` | `null` | 軟性提示，非權威。 |
| `cluster_key` | `str` | `""` | 必須與所有對等節點一致的叢集金鑰；鑑權 `/v1/announce` + `/v1/peers`。留空會停用 gossip。 |
| `assume_available_when_unknown` | `bool` | `true` | 把從未探測過的對等節點視為可達（健康狀態從設定信）。 |
| `kind` | `str` | `ollama` | 這個對等節點如何跑推論。 |
| `gpu` | `GPUThreshold` | 見下方 | 此對等節點的忙碌門檻。 |
| `models` | `Models` | 見下方 | 路由能力 → 模型名。 |

### `models`

路由能力 → 服務該類別的模型。能力為空表示「這個對等節點無法服務該類別」。

| 欄位 | 預設值 |
|-------|---------|
| `default` | `""`（通用的萬用兜底） |
| `general` | `""` |
| `simple` | `""`（快速/便宜） |
| `coding` | `""`（穩定的程式碼工作） |
| `reasoning` | `""`（繁重的 CoT/數學） |
| `agent` | `""`（多步工具使用） |

### `gpu`（`GPUThreshold`）

| 欄位 | 預設值 | 含義 |
|-------|---------|---------|
| `util_high` | `85` | 使用率 % 達到/超過 → 忙碌。 |
| `util_low` | `60` | 低於此值（且顯示記憶體足夠）→ 不忙碌。 |
| `free_vram_low_pct` | `6` | 可用顯示記憶體 % 低於/等於 → 忙碌。 |
| `free_vram_high_pct` | `10` | 可用顯示記憶體 % 高於（且使用率低）→ 空閒。 |
| `probe_interval_s` | `5` | 本機 GPU 探測的間隔秒數。 |
| `enabled` | `true` | 若為 false，節點永不因 GPU 因素而自我降級。 |

這兩個觸發點構成一個遲滯帶，讓忙碌旗標不會在邊界處反覆切換。

## 發現

| 欄位 | 型態 | 預設值 | 含義 |
|-------|------|---------|---------|
| `mode` | `str` | `gossip` | `static`（只靠種子清單，不送廣播流量）、`gossip`（向種子 + `broadcast_to` 自報），或 `both`。 |
| `announce_interval_s` | `float` | `30` | 本節點多頻繁地廣播自己。 |
| `peer_ttl_s` | `float` | `300` | 沒有新廣播時，對等節點存活多久。 |
| `max_peers` | `int` | `32` | 記憶體中對等節點登錄的數量上限。 |
| `probe_fallback` | `bool` | `true` | *已聲明；尚未接上 HTTP 探測*——見「尚未實作的欄位」表格。 |
| `broadcast_to` | `list[str]` | `[]` | 除種子清單外額外的 `host:port` 廣播目標。 |

## 雲端

| 欄位 | 型態 | 預設值 | 含義 |
|-------|------|---------|---------|
| `enabled` | `bool` | `true` | 雲端後備的總開關。 |
| `order` | `list[str]` | `[]` | 依序嘗試的廠商**名稱**（與 `providers` 的鍵比對）。 |
| `delegate` | `bool` | `true` | 向對等節點廣播本節點的雲端。 |
| `max_hops` | `int` | `2` | 經對等節點轉發時最大的委派深度。 |
| `providers` | `dict` | `{}` | 具名 `CloudProvider` 條目。 |

### `providers.*`（`CloudProvider`）

| 欄位 | 型態 | 預設值 | 含義 |
|-------|------|---------|---------|
| `name` | `str` | — | 廠商標籤（必須與 `order` 中的鍵相符）。 |
| `base_url` | `str` | `""` | API 根位址。後端自己會附加路徑——**不要**在 Anthropic URL 上加 `/v1`（會重複）。 |
| `api_key_env` | `str` | `""` | 存放金鑰的環境變數。**金鑰只從環境變數取得。** |
| `api_key` | `str` | `""` | **忽略。** 磁碟上內嵌的金鑰刻意不被採用（那是會被提交的機密）。 |
| `model` | `str` | `""` | 此廠商服務的預設模型。 |
| `kind` | `str` | `openai` | `openai`（OpenAI 相容的 `/chat/completions`）或 `anthropic`（Messages API）。 |
| `enabled` | `bool` | `true` | 切換此廠商。 |

## 路由

| 欄位 | 型態 | 預設值 | 含義 |
|-------|------|---------|---------|
| `max_hops` | `int` | `2` | 最大的委派深度。 |
| `max_attempts` | `int` | `0` | 每個請求嘗試的計畫目標上限（`0` = 無上限）。 |
| `classify_with_model` | `bool` | `false` | *已聲明；尚未接上*——分類器一律基於關鍵字。 |
| `prefer_hint` | `str` | `auto` | *已聲明；尚未讀取。* |
| `timeout_s` | `float` | `30` | *已聲明；尚未讀取。* 真正的對外逾時是 `backends.HTTP_TIMEOUT`（連線 5s、讀取 600s）。 |
| `rate_per_minute` | `int` | `0` | 每**用戶端主機**每分鐘的請求上限（`0` = 停用）。每個直接主機一個桶；`X-Forwarded-For` 刻意不信任。 |
| `max_inflight` | `int` | `0` | 本閘道行程同時派送到後端的請求上限（`0` = 停用）。 |
| `max_waiters` | `int` | `0` | 依 FIFO 等待槽位的請求上限（要求 `max_inflight > 0`）。 |
| `queue_timeout_s` | `float` | `5` | 等待槽位的最長秒數（`max_waiters > 0` 時必須 `> 0`）。 |

## 分類

| 欄位 | 型態 | 預設值 | 含義 |
|-------|------|---------|---------|
| `locale` | `str` | `zh` | *已聲明；尚未讀取。* 分類器內建中文+英文關鍵字表。 |
| `keyword_file` | `str?` | `null` | *已聲明；尚未讀取。* 外部關鍵字覆寫尚未接上。 |

## 尚未實作的欄位

這些為了向前相容而存在於 schema 中，但到了 `0.1.0` 仍是失效設定。開啟它們沒有任何效果。哪裡文件說它們是活的，以程式碼為準。

| 欄位或行為 | 狀態 |
|-------------------|--------|
| `discovery.probe_fallback` | 已聲明、從未讀取——對等節點健康狀態直接從設定信（`assume_available_when_unknown`），不送 HTTP 探測。 |
| `routing.classify_with_model` | 已聲明、從未讀取——`classify.py` 是純關鍵字啟發式。 |
| `routing.prefer_hint`、`routing.timeout_s` | 已聲明、從未讀取。 |
| `classify.locale`、`classify.keyword_file` | 已聲明、從未讀取。 |
| `gateway.max_request_tokens` | 已聲明、未強制。 |
| `models.agent`、*對等節點 `proxy`* | schema 中不存在 `proxy` 欄位，`agent` 模型能力也像其他一樣被路由。 |
