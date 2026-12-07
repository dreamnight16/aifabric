# 設定リファレンス

`aifabric` は、明示的な `AIFABRIC_CONFIG` パス、または作業ディレクトリの `config.yaml` から YAML 設定（JSON でも可）を読み取り、それ以外の場合は組み込みの既定値へフォールバックします。以下の各フィールドは `aifabric/config.py` の Pydantic スキーマに対応します。両者は決して乖離しません（ここに存在するフィールドはそちらにも存在し、その逆も同様です）。

> **言語:** [English](config-reference.md) · [简体中文](config-reference.zh-CN.md) · [繁體中文](config-reference.zh-TW.md) · [日本語](config-reference.ja.md)

同梱テンプレートは `examples/config.single-node.yaml`（ループバック、認証なし——いちばん手軽に試す形）と `examples/config.example.yaml`（2ノード、プレースホルダの資格情報/アドレス値）だけです。

## ゲートウェイ

| フィールド | 型 | 既定値 | 意味 |
|-------|------|---------|---------|
| `bind_host` | `str` | `127.0.0.1` | OpenAI 互換ルーターが待ち受けるアドレス。ループバック以外の値をバインドする場合、空でない `gateway.api_key`（または `AIFABRIC_API_KEY` 環境変数）が**必要**です。満たさないとノードは起動を拒否します。 |
| `port` | `int` | `4000` | `/v1/*` ルーターサーフェスのポート。 |
| `api_key` | `str` | `""` | クライアントが `Authorization: Bearer` で提示する秘密。ループバックなら空で構いません。ループバック外では必須です。 |
| `api_key_env` | `str` | `AIFABRIC_API_KEY` | `api_key` が空のときに参照される環境変数（実行時フォールバック）。 |
| `cors_origins` | `list[str]` | `["*"]` | 許可する CORS オリジン。カンマ区切り文字列も受け付けます（`"*"` または `"a,b"`）。既定はワイルドカードです。公開デプロイでは絞ってください。 |
| `extra_system_prompt` | `str` | `""` | このノードを通過するすべてのシステムプロンプトに前置される接頭辞。 |
| `max_request_tokens` | `int?` | `null` | 予約済み（まだ強制されません）。 |

## Self（このノード）

ここでは、`self` が到達可能なサービスポートと能力を宣言します。フィールドの表は `Peers` を参照してください。`self` は同じ形の `PeerConfig` にすぎません。

## ピア

`peers[]` の各エントリは `PeerConfig` です。`self` も同じ形を使います。

| フィールド | 型 | 既定値 | 意味 |
|-------|------|---------|---------|
| `node_id` | `str` | `""` | 安定した UUID。`self` では空にすると生成され、`.aifabric-state.json` に永続化されます。 |
| `name` | `str` | `""` | `/v1/peers` に表示される人間向けラベル（ホスト名）。ルーティングラベルとしても使われます。 |
| `address` | `str` | `127.0.0.1` | 他のノードがこのノードに到達するために使うホスト/IP（スキームなし）。`self` では、ピアがダイヤルするオーバーレイ/パブリックアドレス。 |
| `gateway_port` | `int` | `4000` | このノードのルーター（`:v1`）ポート。 |
| `ollama_port` | `int` | `11434` | このノードのローカル Ollama ポート。 |
| `metrics_port` | `int` | `9888` | このノードのテレメトリエージェントポート。 |
| `role` | `str?` | `null` | ソフトなヒント。権威はありません。 |
| `cluster_key` | `str` | `""` | すべてのピアと一致しなければならないグループ秘密。`/v1/announce` と `/v1/peers` を認証します。空にすると gossip は無効になります。 |
| `assume_available_when_unknown` | `bool` | `true` | 一度もプローブされていないピアを到達可能として扱います（健康状態は設定から信頼します）。 |
| `kind` | `str` | `ollama` | このピアが推論をどう実行するか。 |
| `gpu` | `GPUThreshold` | 後述 | このピアのビジー閾値。 |
| `models` | `Models` | 後述 | ルーティング能力 → モデル名。 |

### `models`

ルーティング能力 → そのクラスを提供するモデル。空の能力は「このピアはそのクラスを提供できない」ことを意味します。

| フィールド | 既定値 |
|---------|
| `default` | `""`（一般的な総合） |
| `general` | `""` |
| `simple` | `""`（高速/安価） |
| `coding` | `""`（安定したコード作業） |
| `reasoning` | `""`（重い CoT/数学） |
| `agent` | `""`（多段階のツール使用） |

### `gpu`（`GPUThreshold`）

| フィールド | 既定値 | 意味 |
|-------|---------|---------|
| `util_high` | `85` | 利用この%以上 → ビジー。 |
| `util_low` | `60` | これを下回る（VRAM が空いていれば）→ ビジーでない。 |
| `free_vram_low_pct` | `6` | 空き VRAM の%がこれ以下 → ビジー。 |
| `free_vram_high_pct` | `10` | 空き VRAM の%がこれを上回る（利用が低い場合）→ 空き。 |
| `probe_interval_s` | `5` | ローカル GPU プローブの間隔（秒）。 |
| `enabled` | `true` | false なら、このノードは GPU 理由で自身を降格しません。 |

この2つのトリガー点はヒステリシス帯を形成し、ビジーフラグが境界で揺れないようにします。

## 発見

| フィールド | 型 | 既定値 | 意味 |
|-------|------|---------|---------|
| `mode` | `str` | `gossip` | `static`（シードリストのみ、アナウンストラフィックなし）、`gossip`（シードへ自己報告 + `broadcast_to`）、または `both`。 |
| `announce_interval_s` | `float` | `30` | このノードが自身を広告する頻度。 |
| `peer_ttl_s` | `float` | `300` | 新鮮なアナウンスを受け取らずにピアが生存し続ける時間。 |
| `max_peers` | `int` | `32` | メモリ内のピアレジストリの上限。 |
| `probe_fallback` | `bool` | `true` | *宣言済みですが HTTP プローブにも未配線*——「未実装」テーブルを参照。 |
| `broadcast_to` | `list[str]` | `[]` | シードリストを超えた追加の `host:port` アナウンス対象。 |

## クラウド

| フィールド | 型 | 既定値 | 意味 |
|-------|------|---------|---------|
| `enabled` | `bool` | `true` | クラウドフォールバックのマスタースイッチ。 |
| `order` | `list[str]` | `[]` | 順番に試すプロバイダー**名**（`providers` のキーと照合されます）。 |
| `delegate` | `bool` | `true` | このノードのクラウドをピアに広告するか。 |
| `max_hops` | `int` | `2` | ピア経由で転送する際の委譲の最大深度。 |
| `providers` | `dict` | `{}` | 名前付き `CloudProvider` エントリ。 |

### `providers.*`（`CloudProvider`）

| フィールド | 型 | 既定値 | 意味 |
|-------|------|---------|---------|
| `name` | `str` | — | プロバイダーのラベル（`order` のキーと一致している必要）。 |
| `base_url` | `str` | `""` | API ベース。バックエンドがパスを自分で追記します。Anthropic の URL に `/v1` を**付けないでください**（二重になります）。 |
| `api_key_env` | `str` | `""` | キーを保持する環境変数。**キーは環境変数からのみ取得します。** |
| `api_key` | `str` | `""` | **無視されます。** ディスク上のインラインキーは意図的に尊重されません（コミットされた秘密になるため）。 |
| `model` | `str` | `""` | このプロバイダーが提供する既定モデル。 |
| `kind` | `str` | `openai` | `openai`（OpenAI 互換の `/chat/completions`）または `anthropic`（Messages API）。 |
| `enabled` | `bool` | `true` | このプロバイダーを有効にするか。 |

## ルーティング

| フィールド | 型 | 既定値 | 意味 |
|-------|------|---------|---------|
| `max_hops` | `int` | `2` | 委譲の最大深度。 |
| `max_attempts` | `int` | `0` | リクエストごとに試す計画ターゲットの上限（`0` = 無制限）。 |
| `classify_with_model` | `bool` | `false` | *宣言済み・未配線*——分類器は常にキーワードベース。 |
| `prefer_hint` | `str` | `auto` | *宣言済み・未読。* |
| `timeout_s` | `float` | `30` | *宣言済み・未読。* 実際の送信タイムアウトは `backends.HTTP_TIMEOUT`（接続5秒、読み取り600秒）。 |
| `rate_per_minute` | `int` | `0` | *クライアントホストごと*の毎分リクエスト上限（`0` = 無効）。直接ホストごとに1バケット。`X-Forwarded-For` は意図的に信用されません。 |
| `max_inflight` | `int` | `0` | このゲートウェイプロセスが同時にバックエンドへディスパッチするリクエスト上限（`0` = 無効）。 |
| `max_waiters` | `int` | `0` | FIFO でスロットを待つリクエスト上限（`max_inflight > 0` が必要）。 |
| `queue_timeout_s` | `float` | `5` | 待機者が待てる最大秒数（`max_waiters > 0` のとき `> 0` が必要）。 |

## 分類

| フィールド | 型 | 既定値 | 意味 |
|-------|------|---------|---------|
| `locale` | `str` | `zh` | *宣言済み・未読。* 分類器は組み込みの中国語+英語キーワードリストを同梱しています。 |
| `keyword_file` | `str?` | `null` | *宣言済み・未読。* 外部キーワードによる上書きは未配線。 |

## 未実装フィールド

これらは前方互換のためスキーマに存在しますが、`0.1.0` 時点では不活性です。有効にしても効果はありません。ドキュメントがこれらを「有効」と記述している箇所があれば、コードを正とみなしてください。

| フィールドまたは挙動 | 状態 |
|-------------------|--------|
| `discovery.probe_fallback` | 宣言済みだが読まれない。ピアの健康状態は設定から信頼され（`assume_available_when_unknown`）、HTTP プローブは送られません。 |
| `routing.classify_with_model` | 宣言済みだが読まれない。`classify.py` は純粋なキーワードヒューリスティック。 |
| `routing.prefer_hint`, `routing.timeout_s` | 宣言済みだが読まれない。 |
| `classify.locale`, `classify.keyword_file` | 宣言済みだが読まれない。 |
| `gateway.max_request_tokens` | 宣言済み、強制されない。 |
| `models.agent`、*ピアの `proxy`* | `proxy` フィールドはスキーマに存在せず、`agent` モデル能力は他の能力と同様にルーティングされます。 |
