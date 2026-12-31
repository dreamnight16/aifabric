# AIFabric

**ローカルモデルの処理を振り分けるピアツーピアルーター。**

> **言語:** [English](README.md) · [简体中文](README.zh-CN.md) · [繁體中文](README.zh-TW.md) · [日本語](README.ja.md)

AIFabric はローカル推論を実行するマシンを、ひとつの OpenAI 互換エンドポイントに接続します。各マシンは対等ノードとして容量を通知し、リクエストを受け取ります。ノードが使用中またはオフラインの場合は別のノードを試し、明示的に設定されている場合のみクラウドへ切り替えます。

任意の OpenAI 互換クライアントをいずれかのノードに向けると、ルーターがそのノードまたは利用可能なピアへリクエストを転送します。クライアント側のコードを変えずに、ファブリック全体の計算資源を使えます。

![同時実行の上限付きリクエストライフサイクル](docs/images/admission-flow.svg)

*ルーティング後、バックエンド呼び出し前に受け入れ判定を行います。上限はゲートウェイプロセス単位で、ゲートウェイはピアの容量を予約しません。*

待ち行列に入ったチャットは、実行枠を取得した時点で経路を再選択します。クライアントが切断すると、ゲートウェイは待機中の要求を取り除くか、実行中の上流呼び出しをキャンセルします。Ollama が出力トークンの上限に達した場合、通常応答と SSE の両方で `finish_reason="length"` を返します。[ローカルでの通信・推論テスト](docs/socket-integration.md)を参照してください。

## それが何であり、何でないか

- **モダリティ非依存のファブリック。** ピア発見・ルーティング・フェイルオーバーの層はペイロードが何かを気にしません。動かしているのは*計算*です。**最初に（そして `0.2.0` の時点で唯一）実装済みのペイロードはテキストLLM推論**で、Ollama および OpenAI 互換のクラウドプロバイダー経由です。画像・埋め込み・音声バックエンドは未実装で、対応は今後の作業です。
- **推論エンジンではない。** AIFabric 自身はモデルを配信しません。各ノードの背後にある Ollama やクラウドバックエンドへルーティングするだけです。
- **ハブではない。** コントローラーはありません。どのノードもピアです。

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)
[![CI](https://github.com/dreamnight16/aifabric/actions/workflows/ci.yml/badge.svg)](https://github.com/dreamnight16/aifabric/actions/workflows/ci.yml)

---

## なぜ

- **手持ちのハードウェアを使う。** 空いている GPU をプライベートクラスターの別ルートとして利用できます。
- **OpenAI 互換。** すでに使っている SDK・ライブラリ・ツールとそのまま動きます。既存の `base_url` のスロットに `aifabric` を差し込むだけで使えます。
- **ローカルファースト＆プライベート。** ピアやクラウドへ明示的に委任するまで、プロンプトは自分のハードウェアに留まります。
- **フェイルオーバー。** ノードが使用中または利用できない場合は別の正常なノードを試します。クラウドへの切り替えには明示的な設定が必要です。

---

## クイックスタート

Python 3.10+ と、推論（テキストLLMペイロード）を提供する各ノードにローカルの [Ollama](https://ollama.com) が必要です。

```bash
# 1. パッケージをインストール（エディタブル、リポジトリのルートから）
git clone https://github.com/dreamnight16/aifabric.git
cd aifabric
pip install -e .

# 2. ノード設定を作成
#    単一ノード、ループバックのみ、認証不要:
cp examples/config.single-node.yaml config.yaml
#    （または完全な2ノードテンプレートをコピーして埋める:）
# cp examples/config.example.yaml config.yaml
#    単一ノードはそのまま設定で動きます。メッシュにするなら
#    `gateway.bind_host` をこのノードに到達可能なアドレスに変え、
#    空でない `gateway.api_key` と `self.cluster_key` を設定してください
#    —— examples/config.example.yaml を参照。

# 3. このノードでゲートウェイ（ルーター / OpenAI エンドポイント）を起動
aifabric serve

# 4. メッシュに参加させる全てのノードでエージェントを実行（announce + メトリクスデーモン）
aifabric agent
```

`aifabric serve` は既定で OpenAI 互換ゲートウェイを `127.0.0.1:4000` にバインドします。`aifabric agent` は `127.0.0.1:9888` でノードごとのテレメトリデーモンを起動します（この `/metrics` がピアからの GPU/負荷のプローブ対象です）。実際にこのノードをシードピアへ広告しているのはゲートウェイのメンテナンスループなので、2台目で `aifabric serve` を実行するだけで、発見可能なノードになれます（[ピアモデル](#ピアモデル)を参照）。

### CLI リファレンス

| コマンド | 用途 |
|---------|---------|
| `aifabric serve` | このノードでルーター/ゲートウェイを実行 |
| `aifabric agent` | このノードで announce/メトリクスデーモンを実行 |
| `aifabric peers` | ゲートウェイが現在知っているピアを一覧 |
| `aifabric models` | メッシュ全体で利用可能なモデルを一覧 |

---

## ピアモデル

どのノードも役割は同一で、指定された「ハブ」はありません。ノードは2つのプロセスで構成されます:

1. **ゲートウェイ**（`aifabric serve`、ポート `:4000`）—— OpenAI API を公開し、リクエストを分類し、ルーティング計画を立て、対象へディスパッチし、フェイルオーバーを処理します。
2. **ノードエージェント**（`aifabric agent`、ポート `:9888`）—— ノードごとのテレメトリデーモンで、ピアのプローブに応答します。その `/metrics` はノードの GPU 使用率/VRAM と提供モデルを報告します。

リクエストはゲートウェイを次のように流れます:

1. **分類**—— プロンプトは決定的なキーワード/スコアリングのヒューリスティックでタスクタイプ（`simple`、`coding`、`code_debug`、`reasoning`、`agent`、`general`）に写像されます。モデル支援の分類パス（`routing.classify_with_model`）は宣言されていますが**まだ配線されていません**。分類器は常にキーワードベースです（[現在の制限](#現在の制限)を参照）。
2. **対象プールを選ぶ**—— タスクタイプがどのノード/モデルが扱うかを決めます（例: 些細なリクエストには小さなローカルモデル、数学の証明には推論モデル）。
3. **ディスパッチ**—— ゲートウェイが自分またはピアを HTTP で呼び出します。
4. **フェイルオーバー**—— 対象がダウンか飽和なら、リクエストは次の候補へ、さらに設定された `cloud.order` のクラウドプロバイダーへ移ります。

ストリーミングでは2つの安全性が重要です。ストリームの切り替えは**最初のチャンクが送出される前だけ**可能です。ゲートウェイがクライアントに最初のトークンを送ってしまうと、そのソースにコミットされます。クライアントは途中の SSE ストリームを巻き戻せないため、ストリーム途中のフェイルオーバーは意図的に避けられています。クラウドプロバイダーも同じ経路でストリーミングし、OpenAI 互換と Anthropic の SSE をチャンク単位で変換します（単一の合成チャンクにはしません）。

---

## 単一ノードの例

最も単純なメッシュは、1台のノードが自分のローカル Ollama と対話する形です。これは同梱の `examples/config.single-node.yaml` に対応します:

```yaml
gateway:
  bind_host: 127.0.0.1
  port: 4000
  api_key: ""            # ループバック以外があれば必須
  cors_origins: ["*"]    # 既定はワイルドカード; クライアントのオリジンに絞る
  extra_system_prompt: ""

self:
  node_id: ""             # 空 -> UUID を生成して一度だけ永続化
  name: node-a
  address: 127.0.0.1      # 他がこのノードに到達するホスト（Tailscale IP を使う)
  gateway_port: 4000
  ollama_port: 11434
  metrics_port: 9888
  cluster_key: change-me
  models:
    default: qwen3.5:9b
    simple:  qwen3.5:4b
    reasoning: deepseek-r1:14b

peers: []                 # 単一ノード: まだ広告するものはない

routing:
  classify_with_model: false
  max_attempts: 3
  max_hops: 4
  timeout_s: 30

classify:
  locale: en
  keyword_file: ""
```

そして OpenAI に対するのとまったく同じように対話できます:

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

`model: "auto"`（既定）で aifabric がモデルを選びます。`stream: true` を付ければ OpenAI と同じ形の `chat.completion.chunk` オブジェクトを持つ SSE ストリームを得られます。

---

## 2ノードの例

Ollama、`aifabric serve`、`aifabric agent` も動かす2台目を追加します——ここでは `node-b` とします——そして各ノードに相手を記述する `peers` エントリを1つ入れます。ノード A の `config.yaml`:

```yaml
gateway:
  bind_host: <node-a-host>      # ピアがダイヤルするアドレス（例: Tailscale IP）に
                                # すること。127.0.0.1 ではクロスノードルーティング不可
  port: 4000
  api_key: <node-a-api-key>     # bind_host がループバックでないため必須
  cors_origins: ["*"]
  extra_system_prompt: ""

self:
  node_id: node-a
  name: node-a
  address: <node-a-host>        # ノード b から node-a への到達方法（Tailscale/ホスト名）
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
    address: <node-b-host>      # node-a から到達可能なホスト名または IP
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
  broadcast_to: []              # 広告する明示的な「host:port」ターゲット
```

ノード B の `config.yaml` は対称で、`self.node_id: node-b`、`peers` には `node-a` のエントリだけを置きます。`discovery.mode: gossip` なら、各ノードは定期的に自己報告をプッシュし、受け取った広告を受理するので、コントローラーなしでもメッシュは満たされたままになります。`peer_ttl_s` のウィンドウ内に失敗したピアは追い出されます。

通常 node-b が提供するモデルのリクエストは、回線を越えて node-b へ送られます:

```bash
curl http://node-a:4000/v1/chat/completions \
  -d '{"model": "auto", "messages": [{"role": "user", "content": "Write a quicksort in Rust."}]}'
```

node-b がダウンか GPU ビジーなら、ゲートウェイは計画の残りへフォールバックします。`cloud.enabled: true` ならクラウドも含みます。

---

## エンドポイント

### ゲートウェイ（`aifabric serve`、既定 `:4000`）

| メソッド | パス | 説明 |
|--------|------|-------------|
| `POST` | `/v1/chat/completions` | OpenAI 互換のチャット補完（ストリーミング・非ストリーミング） |
| `POST` | `/v1/completions` | OpenAI 互換の旧式補完 |
| `GET`  | `/v1/models` | メッシュ全体で利用可能なモデル（`api_key` 必須） |
| `GET`  | `/v1/metrics` | リクエスト/エラーカウンタ、受け入れスナップショット、ピアのスナップショット（`api_key` 必須） |
| `GET`  | `/health` | ゲートウェイの生存プローブ（認証不要） |
| `GET`  | `/status` | ゲートウェイ・ピア・ルーティングの健全性概要（`cluster_key` 必須） |
| `GET`  | `/v1/peers` | このゲートウェイが現在知るピア（`cluster_key` 必須） |
| `POST` | `/v1/announce` | ピアの自己報告を取り込む（`cluster_key` 必須）; `200 {"ok": true, ...}` を返す |

### ノードエージェント（`aifabric agent`、既定 `:9888`）

| メソッド | パス | 説明 |
|--------|------|-------------|
| `GET`  | `/metrics` | ノードごとのテレメトリ（GPU 使用率/VRAM、モデル）。ループバックにバインドしキー未設定の場合を除き `cluster_key` 必須。 |
| `GET`  | `/health` | ノードエージェントの生存プローブ（認証不要、最小） |

エラーは標準ステータスコード付きの OpenAI 風エンベロープで返されます。`401` は不良/欠落の `api_key` または `cluster_key`、`429` はレート制限、`413` は本文が大きすぎる、`502` はバックエンド失敗、`503` は受け入れ失敗（キュー満杯なら `server_busy`、待機タイムアウトなら `queue_timeout`）、または計画内のどの対象もリクエストを完了できなかった場合。

---

## 非標準フィールド

aifabric は OpenAI とワイヤー互換を維持しつつ、リクエスト/レスポンスのペイロードにいくつか任意フィールドを追加します。

**リクエスト —— `ChatCompletionRequest`:**

| フィールド | 型 | 意味 |
|-------|------|---------|
| `task` | `string` | 分類を完全に上書きします。`simple`、`coding`、`code_debug`、`reasoning`、`agent`、`general` のいずれか。ヒューリスティック分類器をスキップします。 |
| `prefer` | `string` | 対象ノードやモデルを明示指定します。例: ノード id、`"primary"`、`"backup"`、`"9b"` のようなモデルサイズタグ、または具体モデル名。ルーティングヒューリスティックを迂回します。 |

推論バックエンドからのレスポンスフィールドもそのまま見えます:

- `reasoning_content` —— 配信モデルが推論トレースを出力すると、返される `message`（とストリームの最初の `delta`）に載って届くので、クライアントは好みに応じて表示または破棄できます。

`task` と `prefer` は、外部のルーティングロジックで行き先を決めたい場合に使えます。内蔵のヒューリスティックを使うなら両方とも未設定のままにして、自動分類器とルーターに任せてください。

---

## ピアの追加方法

ノードをメッシュに取り込む方法は2つあります:

1. **明示的な `peers[]` エントリ。** ノードの `config.yaml` にブロックを追加:

   ```yaml
   peers:
     - node_id: node-c
       address: <node-c-host>
       gateway_port: 4000
       ollama_port: 11434
       metrics_port: 9888
       role: primary            # 任意
       cluster_key: shared-mesh-secret
   ```

   そして新ノードで `aifabric serve` と `aifabric agent` を実行します。新ノードは同じ `cluster_key` を使う必要があります。そうしないと announce/peers 呼び出しが認証されません。

2. **発見。** `discovery.mode: gossip`（または `both`）を設定すると、ノードは `announce_interval_s` ごとに `peers[]` シード（および任意の `broadcast_to` の `"host:port"` ターゲット）へ自己広告し、各ノードは `peer_ttl_s` の間ピアを追跡し、古いものは追い出します。`static` モードは `peers[]` シードリストだけを使い、広告トラフィックを送りません。

どのノードでも `aifabric peers` でメッシュが満たされていることを確認できます。

---

## 設定とセキュリティ

- **`api_key`** は、`bind_host` が `127.0.0.1`/`::1` 以外である場合 `gateway` で**必須**です。既定のバインドはループバックで、そこでは空キーで構いません。
- ピアと各 `peers[]` エントリの **`cluster_key`** は announce/peers のやり取りを認証します。不一致のキーは拒否されます。
- **クラウド資格情報は `config.yaml` に保存しません。** 各クラウドプロバイダーは `provider.api_key_env` が指す環境変数からキーを読み取ります（例: `ANTHROPIC_API_KEY`、`DEEPSEEK_API_KEY`、`KIMI_API_KEY`）。
- `config.yaml` や `.env` をコミットしないでください。リポジトリは両方を無視します。
- **レート制限は既定でオフ**で、有効にすると（`routing.rate_per_minute`）*直接クライアントホストごと*に1バケットです。ルーターは意図的に `X-Forwarded-For` を**信用しません**。これはクライアントが偽装できるヘッダーだからです。リバースプロキシの背後では全クライアントが1バケットを共有します。ユーザーごとの割当が必要なら、手前のレイヤーにクライアント別リミッターを置いてください。
- **上限付きの受け入れは既定で無効**です。`routing.max_inflight` を 0 より大きくすると、このゲートウェイプロセスが同時にバックエンドへディスパッチするリクエスト数を制限します。最大 `routing.max_waiters` 件が FIFO で `routing.queue_timeout_s` 秒まで待機し、キューが満杯なら `503 server_busy`、待機がタイムアウトすれば `503 queue_timeout` を返します。ストリーミング応答は、ストリーム終了・クライアント切断・キャンセルのいずれかまでスロットを保持します。これは**プロセス内の制限であり、クラスタ全体のクォータではありません**。ピアの対象は直接呼び出され、このゲートウェイはピア上に容量を予約しません。
- リクエスト本文は8 MiBで上限（超過は `413`）。あらゆる解析の前に強制されます。

同梱テンプレートは `examples/config.single-node.yaml`（ループバック、認証なし——いちばん手軽に試す形）と `examples/config.example.yaml`（完全な2ノード、プレースホルダ資格情報テンプレート）です。各設定は [`docs/config-reference.md`](docs/config-reference.ja.md) に文書化されています。

---

## 現在の制限

aifabric は `0.2.0` で、一部の設定フィールドは前方互換のため存在しますが**実質的に不活性です**。スキーマで宣言され既定値が与えられていますが、ランタイムは尊重しません。有効にしても効果はありません。ドキュメントが「有効」と記述している箇所があれば、コードを正とみなしてください。正規の一覧は [`docs/config-reference.md`](docs/config-reference.ja.md) の「未実装フィールド」テーブルにあります。要約すると:

- `discovery.probe_fallback` —— 宣言済み。ピアの健康状態は設定から信頼され（`assume_available_when_unknown`）、`/metrics` プローブは送られません。
- `routing.classify_with_model`、`routing.prefer_hint`、`routing.timeout_s` —— 宣言済みだが読まれません。実際の送信タイムアウトは `backends.HTTP_TIMEOUT` です。
- `classify.locale`、`classify.keyword_file` —— 宣言済みだが読まれません。分類器は組み込みの中国語+英語キーワードリストを使います。
- `gateway.max_request_tokens` —— 宣言済みだが強制されません。
- 未知モデルのリクエストは `503`（マッチするバックエンドなし）を返します。`404` の `ModelNotFound` ではなく、`errors.py` には型付きエラーが存在しますが決して発生しません。

受け入れ上限は有効ですが、意図的にローカルです。プロセス内の保護であり、クラスタ全体のクォータでも、ピア上の容量予約でもありません。

---

## ドキュメント

詳細なガイドは [`docs/`](docs/) にあります:

- [`docs/config-reference.md`](docs/config-reference.ja.md) —— 全設定フィールド（既定値付き）
- [`docs/architecture.md`](docs/architecture.ja.md) —— 設計: 対等ノード、ハブなし
- [`docs/peer-discovery.md`](docs/peer-discovery.ja.md) —— ノードがどう互いを発見し忘れるか
- [`docs/security.md`](docs/security.ja.md) —— セキュリティ契約と脅威モデル
- [`docs/setup-generic.md`](docs/setup-generic.ja.md) —— クロスプラットフォームのマルチノード構築
- [`docs/socket-integration.md`](docs/socket-integration.md) —— 実ソケットの准入/SSE テストとその境界（英語）

この README が出発点です。

## License

MIT —— [LICENSE](LICENSE) を参照。
