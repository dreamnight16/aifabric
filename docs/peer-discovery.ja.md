# ピア発見

> **言語:** [English](peer-discovery.md) · [简体中文](peer-discovery.zh-CN.md) · [繁體中文](peer-discovery.zh-TW.md) · [日本語](peer-discovery.ja.md)

このドキュメントでは、aifabric がピアを発見・追跡・期限切れにする仕組み——`PeerRegistry`、`/v1/announce` と `/v1/peers` のワイヤプロトコル、クラスターを拡張して閉じたネットワークをブートストラップするための運用レシピを説明します。

aifabric は分散型メッシュです。コーディネーターは存在しません。各ノードは対等ノードで、ローカルの Ollama バックエンドを動かし、ノードエージェント経由で自分の GPU 状態を広告し、リクエストを自分または既知の任意のピアへルーティングします。発見は、メッシュが単一障害点なしに合意を保てるようにする gossip（ゴシップ）の接着剤です。

> **実装状況。** *出荷済みの* `PeerRegistry`（peers.py）は、このドキュメントの §6–§7 で説明するより単純なモデルです。アナウンス本文を dict にマージし、`peer_ttl_s` による TTL 期限切れ、boolean の `available` を報告する `/v1/peers` スナップショットからなります。§1–§5 は**将来を見据えた**より豊かなプロトコルのスケッチです——`schema_version`、最後書き込み優先のガード付きの単調な `generation` カウンター、そして `alive`/`stale`/`cooldown` のヘルス分類——これらは**まだ実装されていません**。§1–§5 は設計意図として捉え、今日呼び出せるコードの説明として扱わないでください。両者が矛盾する場合はコードを正とみなします。

---

## 1. PeerRegistry

`PeerRegistry` はゲートウェイプロセス内にあり、どのピアが現在トラフィックを受け取る資格があるのかの単一情報源です。`dict[node_id -> PeerRecord]` を粗い粒度のロックで保護したもので、ゲートウェイのアナウンスループとリクエストルーティングのホットパスが同時に触れるためです。

### 1.1 PeerRecord

`PeerRecord` は、ノード自体のアナウンスデーモンが最後に報告した通りの、そのノードの権威あるスナップショットです。これは不変の値オブジェクトです——各更新は古いものを書き換えるのではなく新しいレコードを作ります（immutability 規約を参照）。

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

### 1.2 レジストリ操作

| 操作 | 動作 |
|-----------|----------|
| `upsert(record)` | ノードのレコードを挿入または置き換える。generation ガード（§3.4）の対象。`last_seen` に触れる。 |
| `get(node_id)` | 現在のレコードを返す。なければ `None`。 |
| `all()` | 古くなっていない全レコードのスナップショットリストを返す。 |
| `alive(now)` | `now - last_seen <= ttl` **かつ** `now >= cooldown_until` のレコードだけに `all()` を絞り込む。 |
| `alive_excluding(node_id)` | `alive()` から特定ノードを除いたもの。フェイルオーバーのファンアウトに使う。 |
| `mark_failed(node_id, now)` | `failures` を増やし、`down` と `down_until = now + backoff` を設定する。ルーティングがそれをスキップするようになる。 |
| `prune_expired(ttl, now)` | `ttl` より古いレコードを削除する（自分自身は決して消さない）。 |
| `merge_announce(payload, now)` | アナウンス本文からピアを挿入または更新する。`last_seen` に触れる。 |

ルーティングが参照するのは `alive(now)` だけです。古いあるいは隔離中のピアは、`/v1/peers` にはまだ載っていてもルーティングには見えません（両者の違いは §3.6 を参照）。

### 1.3 期限切れモデル

ノードは、`now - last_seen > peer_ttl_s` になると**古い（stale）**と見なされます。レジストリはその瞬間に同期消去はせず、レコードを保持して `/v1/peers` が劣化/期限切れとして表示できるようにし、猶予ウィンドウの後に `prune()` がそれを取り除きます。次のふたつの独立したクロックは期限切れの理由として十分です:

1. ノード自身のアナウンス間隔が TTL より長い。
2. ゲートウェイがノードエージェントを失う（クラッシュ、ネットワーク分断）。

どちらも自己回復します。次に受理可能なアナウンスが自動的にそのノードを再挿入します。

### 1.4 クールダウン / バックオフ

ノードがリクエスト失敗として観測されると、`PeerRegistry.mark_failed` がそれを隔離します。`down` が設定され、`down_until = now + backoff`（固定の約30秒のバックオフ。設定つまみではない）になります。隔離中もレコードは残りますが `is_available` から除外されるため、メッシュが失敗直後のノードをすぐに叩き続けることはありません。ウィンドウは**時間的**です。`down_until` が過ぎれば、手動介入なしにそのノードは再試行候補に戻ります——個別の回復呼び出しは不要です。

### 1.5 生存確認

生存確認は専用のハートビートプローブではなく、**アナウンスの更新**によって行われます。各ノードは `discovery.announce_interval_s` ごとに自己報告をプッシュし、`prune_expired` は `discovery.peer_ttl_s` 内に更新されなかったものを破棄します。ピアがアドレスだけからしか知られていて（健康状態が不明）、`discovery.probe_fallback` がオンの場合、ルーターはそのピアの `:9888/metrics` を一度プローブして GPU を取得し、生存を確認します。アナウンス欠如と期限切れ TTL の組み合わせが「ピアダウン」のシグナルです。次の受理可能なアナウンスが自動的にそれを再挿入します。

---

## 2. ワイヤプロトコル: `/v1/announce`

各ノードのルーター保守ループ（`aifabric serve` 内）は、`POST /v1/announce` 経由で各シードピア（および任意の `discovery.broadcast_to` ターゲット）へ自分の自己報告をプッシュします。どのノードも同じ `/v1/announce` エンドポイントを**受信**用に公開します——したがって、真新しいノードはあなたが紹介した瞬間にあなたを知り、あなたはそれがアナウンスした瞬間にそれを知ります。

### 2.1 リクエスト

`POST {:9888}/v1/announce`（ノードエージェント対象）—— `cluster_key` で認証。

`POST {:4000}/v1/announce`（ゲートウェイ対象）—— 同じペイロードの意味論。ローカルブートストラップと、ピアがゲートウェイへ直接プッシュする場合に使う。

ヘッダー:

```
X-Cluster-Key: <cluster_key>
Content-Type: application/json
```

> **コードの現実。** 出荷済みコードでは**ゲートウェイ**（`:4000`）だけが `/v1/announce` と `/v1/peers` を提供します。ノードエージェント（`:9888`）が提供するのは `/metrics` と `/health` だけです。認証は `X-Cluster-Key` ヘッダー（`Authorization: Bearer` ではありません）で、成功したアナウンスは決して `202` ではなく `200 {"ok": true, ...}` を返します。下のより豊かな `generation`/`schema_version` エンベロープは設計意図であり、まだ実装されていません——コードの `merge_announce` はフラットな JSON 本文を受け取ります。

本文（**AnnouncePayload**、`schema_version = 1`）:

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

| フィールド | 型 | 意味 |
|-------|------|---------|
| `schema_version` | int | プロトコルバージョン。受信者は対応していないバージョンのペイロードを必ず拒否しなければなりません。現在のバージョンは `1`。 |
| `self.node_id` | str | 安定したノード同一性（通常はノードのホスト名、または公開鍵フィンガープリント）。 |
| `self.address` | str | 他ノードがこのノードへ到達するために使うホスト。 |
| `self.ollama_port` | int | このノード上の Ollama 推論ポート。 |
| `self.gateway_port` | int | このノード上の API/ゲートウェイポート。 |
| `self.metrics_port` | int | このノード上のノードエージェントのメトリクス/ヘルスポート。 |
| `self.role` | str | `"peer"`、`"gateway"`、または `"seed"`。 |
| `self.cluster_key` | str | クラスター/共有シークレットトークン。 |
| `generation` | int | ノードごとの単調カウンター。古いフレームの拒否に使う（§3.4 参照）。 |
| `gpu` | object | GPU 能力のスナップショット（architecture.ja.md §4.4 参照）。CPU のみノードでは任意。 |
| `models` | array | このノードが提供するモデル名。 |
| `announced_at` | float | 送信者がこのペイロードを生成した Unix エポック。 |

### 2.2 レスポンス

成功時、将来を見据えた受信者は、*処理を受け付け、後で非同期に調整される*ことを示すために `202 Accepted`（`200` ではなく）を返します。**出荷済みの**ゲートウェイはもっと単純な `200 {"ok": true, "node_id": "...", "self_id": "..."}` を返します——node_id は同期で埋め込まれ、今日 `generation` フィールドはエコーされません。

```
HTTP/1.1 202 Accepted        (aspirational)
Content-Type: application/json

{ "ok": true, "node_id": "node-b", "generation": 7, "received": 1760000001.000 }
```

検証または認証の失敗時:

| ステータス | 意味 |
|--------|---------|
| `401 Unauthorized` | `X-Cluster-Key` の欠落または不正——`cluster_key` が一致しないか、ループバック以外のゲートウェイに `api_key` が設定されていない。 |
| `400 Bad Request` | `schema_version` が未対応か、必須フィールドの欠落 / 形式不正。 |
| `409 Conflict` | すでに別の同一性を表明したクラスターメンバーとの `node_id` 不一致。 |

### 2.3 ペイロードなし登録

空の JSON オブジェクト `{}` で呼ばれる同じエンドポイントは**プローブ**です。受信者は `self` の現在の見解を返すので、新ノードは既存ノードに「あなたは誰？」と尋ねてクラスターのシードを学べます。これが硬直したシードなしに新しいピアがブートストラップする方法です（§5 参照）。

---

## 3. ワイヤプロトコル: `/v1/peers`

`GET /v1/peers` エンドポイントはレジストリスナップショットを返します。読み取り専用で、新ノード、または状態を失った古いノードがクラスターの見解を更新する方法です。

### 3.1 レスポンス

`GET /v1/peers` —— ループバック以外のバインドでは `cluster_key` で認証。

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

| フィールド | 型 | 意味 |
|-------|------|---------|
| `schema_version` | int | エンベロープのプロトコルバージョン。 |
| `generation` | int | クラスターの単調カウンター。メンバーシップ変更のたびに増えるので、クライアントは「前回のポーリングから何か変わったか」を安価に検出できます。 |
| `as_of` | float | サーバー側のスナップショット時刻。 |
| `self` | object | 提供側ノード自身の同一性。ピアが自分の広告済みアドレス/役割を調整できるようにする。 |
| `peers` | array | レジストリが保持する全レコード。 |
| `peers[].status` | string | `"alive"`、`"stale"`、または `"cooldown"`。 |
| `peers[].ttl_remaining_s` | float | `ttl - (now - last_seen)`——更新がなければ、このレコードが期限切れになるまであとどれだけか。 |
| `peers[].cooldown_remaining_s` | float | `max(0, cooldown_until - now)`——このノードが隔離を抜けるまであとどれだけか。 |

### 3.2 `status` の意味

- `alive` —— TTL 内かつクールダウン中でない。ルーティング対象。
- `stale` —— TTL を超えているが、依然として prune の猶予ウィンドウ内。ルーティング対象ではないが、復帰しうると運用者が見られるよう一覧には残る。
- `cooldown` —— TTL 内だが `node_down_cooldown` によって隔離中。ルーティング対象ではない。

ルーティングは常に `alive` ピアだけを使います。`stale` と `cooldown` は運用上の可視性であり、ルーティング対象ではありません。

### 3.3 ゲートウェイとノードエージェントがそれぞれ公開するもの

| エンドポイント | ポート | 目的 |
|----------|------|---------|
| `GET /v1/peers` | ゲートウェイ `:4000` | クライアント/運用者向けのクラスター全体のレジストリスナップショット（`X-Cluster-Key`）。 |
| `POST /v1/announce` | ゲートウェイ `:4000` | ピアの自己報告を取り込む（`X-Cluster-Key`）。`200` を返す。 |
| `GET /health` | ノードエージェント `:9888` | 生存プローブ。ピアがノードが生きていることを確認するのに使う。 |
| `GET /metrics` | ノードエージェント `:9888` | ノードごとのテレメトリ JSON（GPU 使用率/VRAM、モデル）。`X-Cluster-Key` でゲートされる。 |

ノードエージェントは**プローブ対象**です。ピアはその `/metrics`（と `/health`）を容量/生存確認のために取得します。ゲートウェイはクライアント向けコンポーネント（OpenAI 互換 API を提供）であると同時に、ワイヤ向けコンポーネントでもあります（上で説明した `:9888` でホストされる `/v1/announce` と `/v1/peers` は、今日のノードエージェントには**存在しません**——それらは `:4000` のゲートウェイが提供します）。単一ノードが両方を動かすため、ノードの `gateway_port` と `metrics_port` は独立しています。

### 3.4 Generation（`gen`）と古いアナウンスの拒否

各ノードは、物理的または広告された状態が変わるたびに（新モデル取得、GPU 状態の変化、アドレス変更、役割変更）自分の `generation` カウンターを増やします。リスナーは `node_id` ごとに最後に受理した generation を保持し、**generation ガード付きの最後書き込み優先**を適用します:

```
Accept an announce IFF:
  (a) node_id is new, OR
  (b) announce.generation >= peer.generation, OR
  (c) announce.generation < peer.generation
      AND (now - peer.last_seen) > peer.ttl        # stale record, replace it
```

これは、遅延したり順序が入れ替わったフレームが新しいものを上書きするのを防ぎます。フレームはネットワーク上で順序が乱れて到着し、ピアは非同期に gossip するため、どの自己報告が権威あるかを決めるのは到着時刻ではなく generation 番号です。`generation < 保存されたもの` を運ぶフレームは `ignored` フラグ付きで破棄されます（依然として `202` なので、送信者は受信されたと知り、パニックループで再試行を繰り返すことはありません）。フレームが重複の場合、帯域を節約するために `202` の代わりに短絡の `204 No Content` が返されることがあります。

### 3.5 TTL とふたつのクロック

`peer_ttl_s`（設定 `discovery.peer_ttl_s`）は、更新なしにレコードが信頼される時間を制御します。レコードにはふたつのタイムスタンプがあります:

- `last_seen` —— *ローカルの*受信時刻。TTL はこれを基準に計算されるので、リスナー側のネットワークの揺らぎが即座に反映されます。
- `announced_at` —— *送信者の*送信時刻。診断とクロックスキュー分布のヒューリスティックのために保持されます。期限切れに使われることはありません。

有効なアナウンスはすべて `last_seen = now` を更新します。ハートビート成功も完全なアナウンスなしで `last_seen` を更新します。

**経験則:** `announce_interval_s` を `peer_ttl_s` より余裕を持って短くしてください（例: 30秒ごとにアナウンス、TTL 300秒——これが出荷時の既定です）。もし `announce_interval_s` が `peer_ttl_s` を超えると、ノードはレジストリへ出入りして振動します。

### 3.6 レジストリと `/v1/peers` 一覧の違い

これらは運用者が診断できるように意図的に異なります:

- **レジストリ**（`alive()`）はルーティング対象となる小さなサブセット。
- **`/v1/peers`** はより大きな診断用のスーパーセット。`stale` と `cooldown` のレコード、さらに `ttl_remaining_s` と `cooldown_remaining_s` を含むので、人間（または UI）がノードがなぜルーティングされないのかを*見られる*。

---

## 4. 3番目のピアを追加する

成長は加算的で分散的です。クラスターにすでにふたつのノード、`node-a` と `node-b` があり、双方が互いにアナウンスしているとします。`node-c` の追加は、`node-a` と `node-b` の既存の `discovery.max_peers` と `discovery.announce_interval_s` 以外に何の変更も必要としません——新ノードは参加し、gossip によって自動的に拾われます。

### 4.1 `node-c` を設定する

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

### 4.2 立ち上げる

```bash
# 1. Ensure Ollama serves the models it intends to offer.
ollama pull llama3.1:8b

# 2. Start the node-agent (per-node telemetry daemon)
aifabric agent --config ./config.example.yaml

# 3. Start the gateway/router
aifabric serve --config ./config.example.yaml
```

最初の `announce_interval_s` のティック（≤30秒）で、`node-c` は自己報告を `node-a` と `node-b` へプッシュします。両者がそれを upsert します。`node-c` の初回の `GET /v1/peers` プルで、`node-a` の `self` とクラスター全体の見解も受け取ります。1インターバル以内に、3ノードすべてがコーディネーターなしの3ノードメッシュに合意します。

### 4.3 検証

```bash
# From node-c — should list node-a and node-b as "alive"
aifabric peers

# From node-a — should now list node-c
curl -H "Authorization: Bearer replicated-secret" \
     http://127.0.0.1:4000/v1/peers
```

### 4.4 node-c の設定だけを変えればいい理由

announce/peers がピアツーピアなので、メッシュは gossip によって自己回復します。既存ノードへの唯一の厳密な制約は、`discovery.max_peers` が新メンバーを保持するのに十分大きいことです。ノードは対称です。中央で編集する名簿ファイルはありません。

### 4.5 `peers[]` のスタティックエイリアス

`peers[]` の任意のスタティックエントリは**スタティックエイリアスレジストリ**を形成します。これは、信頼され長期稼働し安定したアドレス上にあるノードに対する完全なアナウンスの代替です。ノードはここに別のノードを列挙できるので、最初のアナウンスが届く前——ないしアナウンストラフィックが一時的に失われたとしても——メッシュはプローブすべきアドレスを依然として知っています。`role` は任意で、既定は `"peer"` です。一般に、ここには少数の*シード*ノードだけを置くべきで、すべてのノードを置くべきではありません（§5 参照）。

```yaml
peers:
  - node_id: "node-seed"
    address: "seed.example.net"
    gateway_port: 4000
    ollama_port: 11434
    metrics_port: 9888
    role: "seed"
```

`peers[]` のスタティックエントリはアナウンスレコードと調整可能です。`upsert` はアナウンス由来のレコードが届いたらそちらを優先しますが、アナウンスが止まった場合に備えてプローブ用のフォールバック対象としてスタティックエントリを保持します。

---

## 5. 閉じたネットワークのブートストラップ

**閉じたネットワーク（closed network）** とは、公開インターネットへのメンバーシップ gossip がなく、既知のサービスもないクラスターです。それをブートストラップするには**シード**——最初から互いを知っており、他の誰もが一斉に指し示せる少数のノード——が必要です。

### 5.1 シードを指定する

1〜3ノードを `seed` として選びます。ふたつの性質を満たす必要があります:

1. 変わらない**安定した到達可能アドレス**を持っている。
2. 自分たちのアナウンスデーモンを**最初に**動かし、互いにアナウンスする。

`role: "seed"` のノード（または既定のローカルノード。自分のループバック上では暗黙的に `role: "seed"` を持つ）だけが、無関係なノードによるブートストラップ対象として使えます。

### 5.2 シード集合が先にアナウンスする

各シードは自分の `self.node_id` を自分の `node_id` に設定し、`peers[]` リストに他のシードを含めます。起動時、シードは互いにアナウンスして初期の骨格を形成します:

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

### 5.3 新ノードをシードに向ける

参加ノードは*1つの*シードアドレスだけを必要とします。その `peers[]` は最小限で構いません:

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

`node-x` は完全なシード集合を**必要としません**。`GET /v1/peers`（またはペイロードなしの `/v1/announce` プローブ）でシードからクラスターの見解を引き出し、シードは `self` の同一性と発見された全ピアを返します。それ以降 `node-x` はシードだけでなく、見えるすべてのピアへ直接アナウンスするので、シードは通過点であり恒久的なハブではありません。

### 5.4 シードアドレスを使ったブートストラップの流れ

1. シードが起動して互いにアナウンスする → 骨格が形成される。
2. `node-x` が1つのシードを列挙した `peers[]` で開始する。
3. `node-x` がシードへアナウンスを `POST` する（→ `202`）。
4. `node-x` がシードから `GET /v1/peers` する → クラスター全体と `self` を学ぶ。
5. `node-x` が調整する。すべての `alive` ピアを自分のレジストリに挿入する。
6. 以降のティックで全ノードが新たに知った全ピアへアナウンスする。
7. すべてのノードが `2 × announce_interval_s` 以内に完全なメッシュへ収束する。

`node-x` はシードをエントリポイントとしてしか使わないため、メッシュは分散型のままです。ステップ5が完了すれば、`node-x` は他のどのピアと同様にシード経由でルーティングすることはもはやありません。

### 5.5 閉じたネットワークの前提条件

- **共有 `cluster_key`。** すべてのノードが同じ `cluster_key` を持たなければなりません。これが announce/peers の唯一の関門です。これは*ネットワークの同一性*であり、ユーザー資格情報ではありません。長いランダムなシークレットを使い、決してログに記録しないでください。
- **到達可能なアドレス。** ファンアウトメッシュでは、ノードは互いの広告済みポートに到達する必要があります。メッシュが NAT やプライベート RFC-1918 範囲にまたがる場合、`address` は*他方*が到達できるアドレスでなければならず、必ずしもそのノード自身のインターフェースである必要はありません。
- **シードの DNS または静的 IP。** シードは解決可能でなければなりません。それらは動的に発見できないネットワークの唯一の部品です。
- **`discovery.max_peers` の余裕。** 各ノードの `max_peers` ≥ 想定クラスターサイズを確保し、`broadcast_to`（アナウンスごとのファンアウト）が大規模クラスターでの群集事故（thundering herd）を避けるため妥当な上限以下であることを確認してください。

> 決してインターネットに身を晒さない閉じたネットワークでは、プライベートトンネル越しだけに届くエンドポイント上で `gateway.bind_host: 127.0.0.1` を保つべきです。任意の `bind_host` がループバック以外のアドレスに設定される場合、`api_key` が必要です——下の「セキュリティ」を参照。

---

## 6. セキュリティに関する注意

- **`api_key` はループバック以外のバインドでは必須です。** `gateway.bind_host` が `127.0.0.1`（または他のループバックエイリアス）でない場合、ゲートウェイは空でない `api_key` なしでは起動を拒否します。OpenAI 互換 API へのクライアントリクエストは、その場合 `Authorization: Bearer <api_key>` を運ぶ必要があります。
- **`cluster_key` は announce/peers を認証します。** `/v1/announce` と `/v1/peers` の両方（ゲートウェイ上）は、`X-Cluster-Key` ヘッダーの一致する `cluster_key` を要求します。誤ったまたは欠落したキーは `401` です。
- **シークレットをコミットしないでください。** `config.example.yaml` はプレースホルダ値のみで出荷します。実際の `api_key`/`cluster_key` 値は環境、または git 無視される帯域外の設定から来ます。
- **クラウドキーは環境からだけ来ます。** プロバイダー資格情報（例: `ANTHROPIC_API_KEY`、`DEEPSEEK_API_KEY`、`KIMI_API_KEY`）は環境から読み取られ、設定ファイルからは決して読み取られません。プロバイダーモデルは [`config-reference.ja.md`](config-reference.ja.md#クラウド) を参照してください。
- **既定はループバックです。** ゲートウェイとノードエージェントの両方のバインド既定値は `127.0.0.1` です。共有ネットワークへ晒されるのは明示的で誤設定しうる選択であり、初期状態ではありません。

---

## 7. リファレンス: 発見に影響する設定キー

| 設定パス | 既定値 | 意味 |
|-------------|---------|---------|
| `self.node_id` | — | このノードの安定した `node_id`。 |
| `self.address` | — | 他者がこのノードに到達するアドレス。 |
| `self.ollama_port` | `11434` | このノードの Ollama ポート。 |
| `self.cluster_key` | — | 共有シークレットのネットワークトークン。 |
| `discovery.mode` | `"gossip"` | `"gossip"`（シード/ブロードキャストへ自己報告）、`"both"`（gossip + スタティック）、または `"static"`（シードリストのみ）。 |
| `discovery.announce_interval_s` | `30` | このノードが自己報告をプッシュする頻度。 |
| `discovery.peer_ttl_s` | `300` | 更新なしにレコードが信頼される時間。 |
| `discovery.max_peers` | `32` | 保持する最大ピアレコード数。 |
| `discovery.broadcast_to` | `[]` | 追加のアナウンスターゲットの `"host:port"` 文字列。空 = なし。 |
| `discovery.probe_fallback` | `true` | 健康状態が不明な未知ピアの `/metrics` をプローブする。 |
| `routing.max_hops` | `2` | ピアツーピア委譲の深さの上限。 |
| `routing.timeout_s` | `30` | リクエスト全体のタイムアウト。 |
| `routing.rate_per_minute` | `0` | クライアント IP ごとのリクエスト上限。`0` = 無効。 |
| `peers[]` | `[]` | スタティックエイリアスレジストリ。`role` は任意で既定は `"peer"`。 |

---

## 8. トラブルシューティング早見表

| 症状 | 考えられる原因 |
|---------|--------------|
| ピアが `stale` に見えるのにプロセスは動いている | `announce_interval_s` ≥ `peer_ttl_s`、またはノードエージェントが動いていない。 |
| ピアが `unavailable` に見える | 最近リクエストに失敗し、バックオフの隔離ウィンドウ内にある。 |
| `/v1/peers` が `401` を返す | ループバック以外のバインドで `cluster_key` が誤っているか欠落している。 |
| ゲートウェイが起動を拒否する | `bind_host` がループバック以外なのに `api_key` が空。 |
| `node-x` がクラスターを学べない | シードに到達できないか、`node-x` の `peers[]` がシードの誤った `gateway_port` を列挙している。 |
| `generation` フレームが無視される | ピアが保存されたものより古い `generation` を送った（遅延/順序入れ替えフレーム）。エラーではない。 |
| 新ノードが拾われない | 既存ノードの `discovery.max_peers` が新メンバーに対して小さすぎる。 |
