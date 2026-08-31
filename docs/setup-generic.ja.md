# AIFabric — クロスプラットフォームのマルチノード構築

> **言語:** [English](setup-generic.md) · [简体中文](setup-generic.zh-CN.md) · [繁體中文](setup-generic.zh-TW.md) · [日本語](setup-generic.ja.md)

AIFabric は、分散型の OpenAI 互換 AI 計算ファブリックです。どのノードも対等ノードで、それぞれがローカル推論（例: Ollama）を実行し、`node-agent` 経由で自分の GPU 状態を広告し、リクエストを自分または利用可能な任意のピアへルーティングし、ピア間でフェイルオーバーした後、最後にクラウドへフォールバックします。

このガイドは汎用的でクロスプラットフォームです。プレースホルダー（IP アドレス、CIDR、キー、モデル名）はすべて自分の値に置き換えてください。

---

## 前提条件

- Python 3.10+（最近の安定版を推奨）
- `venv` と `pip` が利用可能であること
- ノードごとのローカル推論バックエンド（例: Ollama）は**任意**です——ノードはローカルで推論を提供しなくてもピア/クラウドへルーティングできます。ローカル推論を実行する場合は、後述の既定ポートに注意してください。
- オーバーレイ経由でノード間が到達可能であること（[ファイアウォール](#14-ファイアウォール例示オペレーター編集可能)を参照）

---

## 1. 仮想環境を作成する

システムの Python を汚さないよう、常に venv へインストールしてください。

```bash
python3 -m venv .venv
```

有効化します。macOS/Linux の場合:

```bash
source .venv/bin/activate
```

Windows では、使用しているシェルに対応する venv のアクティベーションスクリプトを使ってください（venv 内の Windows `Scripts` ディレクトリにあります）。Windows で Git Bash を使っている場合、上の POSIX 形式もそのまま機能します。

---

## 2. パッケージをインストールする

```bash
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
```

- `-e` はエディタブル（開発）モードでインストールするので、再インストールなしでソースの変更が反映されます。
- `[dev]` は開発/テスト用の追加パッケージを引き込みます。
- `python -m pip` は完全にクロスプラットフォームです——`PATH` に偶然最初にある `pip` や `python` に依存しません。

CLI が使えるか確認します:

```bash
aifabric --help
```

---

## 3. config.yaml を作成する

同梱される設定は `examples/config.example.yaml` **のみ**です。それを作業用の設定にコピーして編集してください。

```bash
cp examples/config.example.yaml config.yaml
```

Windows（PowerShell）の場合:

```powershell
Copy-Item examples/config.example.yaml config.yaml
```

最低限、以下を設定します:

- `gateway.bind_host` —— このノードに到達可能なオーバーレイアドレスに設定します（`127.0.0.1` ではなく）。ゲートウェイ*と*ノードエージェントの両方をピアから到達可能にするためです。
- `gateway.api_key` —— `gateway.bind_host` がループバックでない場合は**必須**です。
- `self.node_id` —— このノードの一意な ID。
- `self.cluster_key` —— ノード間の announce/peers を認証する共有秘密。
- `self.address` —— ピアがダイヤルすべき同じオーバーレイアドレス（`gateway_port` のゲートウェイと `metrics_port` のエージェントの両方に到達）。

---

## 4. ゲートウェイ（このノード）

トップレベルに `gateway` ブロックがあり、OpenAI 互換のルーター/ゲートウェイを制御します:

```yaml
gateway:
  bind_host: 127.0.0.1
  port: 4000
  api_key: "change-me-required-for-non-loopback"
  cors_origins: ["*"]
  extra_system_prompt: ""
```

> **セキュリティ:** ループバック以外のアドレス（`0.0.0.0` やオーバーレイ IP）にバインドする場合、`gateway.api_key` は**必須**です。純粋なループバックにバインドする場合は空のままでも構いません。

---

## 5. このノードの識別情報 / 広告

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

`cluster_key` はノード間の announce および peers エンドポイントを認証します。特定の peer エントリが上書きしない限り、クラスター内の**全ノードで同じ値**を使ってください。

---

## 6. ピア

その他の全ノードを `peers` に追加します:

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

- 各 peer エントリはグローバルの `self.cluster_key` を上書きできます。
- `role` は任意で、ノードの役割（例: peer/coordinator/worker）を表します。

---

## 7. 発見

```yaml
discovery:
  mode: gossip            # "static" (seed list only) | "gossip" (peer self-reports) | "both"
  announce_interval_s: 30
  peer_ttl_s: 300
  max_peers: 32
  broadcast_to: []        # extra "host:port" announce targets beyond the seeds
```

- `mode` —— `static` は設定の `peers[]` リストだけを使います（広告トラフィックなし）。`gossip` は自己報告をシードの `peers[]`/`broadcast_to` ターゲットへプッシュします。`both` は両方を組み合わせます。
- `announce_interval_s` —— ノードのゲートウェイがどれくらいの頻度で自分を再広告するか。
- `peer_ttl_s` —— 新しい広告なしでピアが有効とみなされる時間。
- `max_peers` —— 追跡/中継するピアの上限。
- `broadcast_to` —— アナウンス用の追加の `"host:port"` 宛先（CIDR ではありません）。

---

## 8. ルーティング

```yaml
routing:
  classify_with_model: true
  max_attempts: 3
  max_hops: 8
```

`max_attempts` は再試行/フェイルオーバーの回数を制限します。`max_hops` はリクエストが経由できるピアホップ数を制限します。`classify_with_model` は高速なキーワードルールの代わりに、そのノード自身のモデルを使ってリクエストを分類します。

---

## 9. 分類

```yaml
classify:
  locale: zh
  keyword_file: ""          # not yet wired; the classifier ships built-in zh+en keyword lists
```

分類器は組み込みの中国語+英語のキーワードヒューリスティックを使います。`locale` と `keyword_file` は前方互換のため宣言されていますが、まだ読み取られていません—— [`config-reference.ja.md`](config-reference.ja.md#未実装フィールド) を参照してください。

---

## 10. クラウドフォールバック（任意）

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

クラウドの API キーは `api_key_env` が指す環境変数**のみ**から読み取ります（例: `ANTHROPIC_API_KEY`、`DEEPSEEK_API_KEY`、`KIMI_API_KEY`）。`config.yaml` に秘密を置かないでください。またコミットも決してしないでください。

ゲートウェイを起動する前にシェルでキーをエクスポートします:

```bash
export ANTHROPIC_API_KEY="..."
export DEEPSEEK_API_KEY="..."
export KIMI_API_KEY="..."
```

Windows（PowerShell）の場合:

```powershell
$env:ANTHROPIC_API_KEY = "..."
$env:DEEPSEEK_API_KEY = "..."
```

---

## 11. ゲートウェイを起動する

```bash
aifabric serve
```

これは OpenAI 互換のルーター/ゲートウェイを実行します。既定のバインド先は `127.0.0.1:4000` です。

確認します:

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

ゲートウェイのエンドポイント:

- `POST /v1/chat/completions`
- `POST /v1/completions`
- `GET /v1/models`
- `GET /v1/metrics`
- `GET /health`、`GET /status`
- `GET /v1/peers`
- `POST /v1/announce`（ピアの自己報告）

> 認証: OpenAI 互換のサーフェス（`/v1/models`、`/v1/metrics`、`/v1/chat/completions`、`/v1/completions`）は `Authorization: Bearer <gateway.api_key>` を受け取ります。ピア連携ルート（`/v1/peers`、`/v1/announce`）は `X-Cluster-Key: <self.cluster_key>` を受け取ります。

---

## 12. 各ノードでノードエージェントを実行する

各マシンで（それぞれのチェックアウト、それぞれの `config.yaml` —— 一意な `self.node_id`、そしてそのノードのオーバーレイ IP に設定した `self.address` を使って）:

```bash
aifabric agent
```

ノードエージェントのデーモンが公開するもの:

- `GET /health` — 開放された生存プローブ
- `GET /metrics` — ノードごとのテレメトリ（GPU 使用率/VRAM、モデル）。`cluster_key` で保護。

`/v1/announce` や `/v1/peers` ルートは**ありません**——それらはゲートウェイ側（`:4000`）のもので、ピアが自己報告をプッシュする先です。

ローカルで確認します:

```bash
curl http://127.0.0.1:9888/health
curl http://127.0.0.1:9888/metrics
```

---

## 13. ピア / モデルの確認

```bash
aifabric peers    # list known peers
aifabric models   # list available/known models
```

---

## 14. ファイアウォール（例示、オペレーター編集可能）

ノード間のトラフィックに必要なポートだけを、オーバーレイ CIDR からのみ到達可能にすべきです。**以下の CIDR とホストはプレースホルダーです。** 実際のオーバーレイネットワーク、配備したポート、アドレスに置き換えてください。クラスターのオーバーレイ CIDR は通常、プライベート/非ルーティングの範囲です（例: WireGuard、ZeroTier、Tailscale、VPN のサブネット）—— あなたの環境に合わせて調整してください。

使用するポート:

- ゲートウェイ: `4000`
- ノードエージェント: `9888`
- Ollama（ローカル推論）: `11434`

**Linux (ufw):**

```bash
sudo ufw allow from 10.10.0.0/16 to any port 4000 proto tcp
sudo ufw allow from 10.10.0.0/16 to any port 9888 proto tcp
sudo ufw allow from 10.10.0.0/16 to any port 11434 proto tcp
```

**Linux (nftables):**

```bash
sudo nft add rule inet filter input ip saddr 10.10.0.0/16 tcp dport 4000 accept
sudo nft add rule inet filter input ip saddr 10.10.0.0/16 tcp dport 9888 accept
sudo nft add rule inet filter input ip saddr 10.10.0.0/16 tcp dport 11434 accept
```

**macOS (pfctl)** —— ルールファイルを書いて読み込みます:

```
pass in proto tcp from 10.10.0.0/16 to any port 4000
pass in proto tcp from 10.10.0.0/16 to any port 9888
pass in proto tcp from 10.10.0.0/16 to any port 11434
```

```bash
sudo pfctl -f /etc/pf.conf -e
```

**Windows ファイアウォール（PowerShell、管理者として）:**

```powershell
New-NetFirewallRule -DisplayName "aifabric gateway" -Direction Inbound -Action Allow -Protocol TCP -LocalPort 4000 -RemoteAddress 10.10.0.0/16
New-NetFirewallRule -DisplayName "aifabric agent"   -Direction Inbound -Action Allow -Protocol TCP -LocalPort 9888 -RemoteAddress 10.10.0.0/16
New-NetFirewallRule -DisplayName "aifabric ollama"  -Direction Inbound -Action Allow -Protocol TCP -LocalPort 11434 -RemoteAddress 10.10.0.0/16
```

ローカル操作のためループバック（`127.0.0.1`）は開いたままにします。`0.0.0.0` ではなくオーバーレイ IP にゲートウェイをバインドするのが望ましいです。ピアからは到達可能にしつつ、パブリックインターネットには公開しないためです。ループバック以外のアドレスへのバインドには `gateway.api_key` が必要です。

---

## セキュリティの注意点

- `gateway.api_key` はループバック以外のバインドでは**必須**です。ループバックを超えて公開するとき、空のままにしてはいけません。
- `cluster_key` は announce/peers を認証します。秘密に保ち、自分のノード間でのみ共有してください。
- クラウドの API キーは環境変数**のみ**から取得します（`ANTHROPIC_API_KEY`、`DEEPSEEK_API_KEY`、`KIMI_API_KEY`、…）。ソースや設定にハードコードしないでください。
- 秘密をコミットしないでください。`config.yaml`（および任意の `*.key`/`.env`）はバージョン管理の外に置いてください。
- 既定のゲートウェイ/エージェントのバインド先はループバック（`127.0.0.1`）です。意図的に変更してください。
- ファイアウォールのルールはオーバーレイ CIDR に限定し、`0.0.0.0/0` にはしないでください。
